/* Freefall Wayland input transport. SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/input-event-codes.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>

#include "virtual-pointer.h"

enum {
    MAX_OUTPUTS = 32,
    MAX_DIMENSION = 16384,
    MAX_REQUESTS = 128,
    WAIT_MS = 1000,
    IDLE_MS = 3500,
    HOLD_MS = 1250,
};

struct output {
    uint32_t id;
    struct wl_output *proxy;
    char name[128];
    bool removed;
    unsigned updates;
};

struct transport {
    struct wl_display *display;
    struct wl_registry *registry;
    struct output outputs[MAX_OUTPUTS];
    size_t noutputs;
    struct output *selected;
    unsigned selected_updates;
    uint32_t manager_id;
    bool pointer_available;
    bool output_limit;
    bool probe;
    struct zwlr_virtual_pointer_manager_v1 *manager;
    struct zwlr_virtual_pointer_v1 *pointer;
    bool positioned;
    bool held;
    bool discard_pending;
    uint64_t held_until;
    uint32_t width;
    uint32_t height;
};

static volatile sig_atomic_t stopped;

static void stop(int signum)
{
    (void)signum;
    stopped = 1;
}

static uint64_t milliseconds(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return 0;
    return (uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000;
}

static void sync_done(void *data, struct wl_callback *cb, uint32_t serial)
{
    (void)cb;
    (void)serial;
    *(bool *)data = true;
}

static const struct wl_callback_listener sync_listener = { .done = sync_done };

/* Poll input separately so a stuck compositor cannot block signal cleanup. */
static bool pump(struct wl_display *display, struct pollfd *input, uint64_t deadline)
{
    if (stopped)
        return false;
    while (wl_display_prepare_read(display) < 0) {
        if (wl_display_dispatch_pending(display) < 0 || stopped)
            return false;
    }
    const int flushed = wl_display_flush(display);
    if (flushed < 0 && errno != EAGAIN) {
        wl_display_cancel_read(display);
        return false;
    }
    struct pollfd events[] = {
        { .fd = wl_display_get_fd(display), .events = POLLIN | (flushed < 0 ? POLLOUT : 0) },
        { .fd = input ? input->fd : -1, .events = POLLIN }
    };
    uint64_t now = milliseconds();
    if (stopped || now >= deadline || poll(events, 2, (int)(deadline - now)) <= 0) {
        wl_display_cancel_read(display);
        return false;
    }
    if (events[0].revents & POLLIN) {
        if (wl_display_read_events(display) < 0 || wl_display_dispatch_pending(display) < 0)
            return false;
    } else {
        wl_display_cancel_read(display);
    }
    if (input)
        input->revents = events[1].revents;
    return !stopped && !(events[0].revents & (POLLERR | POLLHUP | POLLNVAL));
}

static bool synchronize_until(struct wl_display *display, uint64_t deadline)
{
    bool finished = false;
    struct wl_callback *cb = wl_display_sync(display);
    if (!cb)
        return false;
    if (wl_callback_add_listener(cb, &sync_listener, &finished) < 0) {
        wl_callback_destroy(cb);
        return false;
    }
    while (!finished && pump(display, NULL, deadline))
        continue;
    wl_callback_destroy(cb);
    return finished && !stopped && wl_display_get_error(display) == 0;
}

static bool synchronize(struct wl_display *display)
{
    return synchronize_until(display, milliseconds() + WAIT_MS);
}

static void output_geometry(void *data, struct wl_output *output, int32_t x, int32_t y,
                            int32_t pw, int32_t ph, int32_t subpixel,
                            const char *make, const char *model, int32_t transform)
{
    (void)data; (void)output; (void)x; (void)y; (void)pw; (void)ph;
    (void)subpixel; (void)make; (void)model; (void)transform;
}

static void output_mode(void *data, struct wl_output *output, uint32_t flags,
                        int32_t width, int32_t height, int32_t refresh)
{
    (void)data; (void)output; (void)flags; (void)width; (void)height; (void)refresh;
}

static void output_done(void *data, struct wl_output *output)
{
    (void)output;
    ++((struct output *)data)->updates;
}

static void output_scale(void *data, struct wl_output *output, int32_t factor)
{
    (void)data; (void)output; (void)factor;
}

static void output_name(void *data, struct wl_output *output, const char *name)
{
    (void)output;
    struct output *candidate = data;
    if (strlen(name) < sizeof(candidate->name))
        strcpy(candidate->name, name);
}

static void output_description(void *data, struct wl_output *output, const char *description)
{
    (void)data; (void)output; (void)description;
}

static const struct wl_output_listener output_listener = {
    .geometry = output_geometry,
    .mode = output_mode,
    .done = output_done,
    .scale = output_scale,
    .name = output_name,
    .description = output_description,
};

static void global(void *data, struct wl_registry *registry, uint32_t id,
                   const char *interface, uint32_t version)
{
    struct transport *t = data;
    if (strcmp(interface, zwlr_virtual_pointer_manager_v1_interface.name) == 0 && version >= 2) {
        t->manager_id = id;
        t->pointer_available = true;
    }
    if (t->probe || strcmp(interface, wl_output_interface.name) != 0 || version < 4)
        return;
    if (t->noutputs >= MAX_OUTPUTS) {
        t->output_limit = true;
        return;
    }
    struct output *candidate = &t->outputs[t->noutputs++];
    candidate->id = id;
    candidate->proxy = wl_registry_bind(registry, id, &wl_output_interface, 4);
    if (!candidate->proxy || wl_output_add_listener(candidate->proxy, &output_listener, candidate) < 0)
        candidate->removed = true;
}

static void global_remove(void *data, struct wl_registry *registry, uint32_t id)
{
    (void)registry;
    struct transport *t = data;
    if (t->manager_id == id)
        t->pointer_available = false;
    for (size_t i = 0; i < t->noutputs; ++i)
        if (t->outputs[i].id == id)
            t->outputs[i].removed = true;
}

static const struct wl_registry_listener registry_listener = {
    .global = global,
    .global_remove = global_remove,
};

static bool output_current(const struct transport *t)
{
    return t->pointer_available && t->selected && !t->selected->removed &&
           t->selected->updates == t->selected_updates && !t->output_limit;
}

static bool attach_pointer(struct transport *t, const char *name)
{
    if (!t->pointer_available || !synchronize(t->display))
        return false;
    for (size_t i = 0; i < t->noutputs; ++i) {
        struct output *candidate = &t->outputs[i];
        if (!candidate->removed && candidate->updates && strcmp(candidate->name, name) == 0) {
            if (t->selected)
                return false;
            t->selected = candidate;
            t->selected_updates = candidate->updates;
        }
    }
    if (!output_current(t))
        return false;
    t->manager = wl_registry_bind(t->registry, t->manager_id,
                                  &zwlr_virtual_pointer_manager_v1_interface, 2);
    if (!t->manager)
        return false;
    t->pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(
        t->manager, NULL, t->selected->proxy);
    return t->pointer && synchronize(t->display) && output_current(t);
}

static bool bounded_int(const char *text, long low, long high, int *number)
{
    if (*text != '-' && (*text < '0' || *text > '9'))
        return false;
    char *end;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno || end == text || *end || value < low || value > high)
        return false;
    *number = (int)value;
    return true;
}

static void send_button(struct transport *t, bool down)
{
    zwlr_virtual_pointer_v1_button(t->pointer, (uint32_t)milliseconds(), BTN_LEFT,
                                  down ? WL_POINTER_BUTTON_STATE_PRESSED : WL_POINTER_BUTTON_STATE_RELEASED);
    zwlr_virtual_pointer_v1_frame(t->pointer);
    t->held = down;
    if (down)
        t->held_until = milliseconds() + HOLD_MS;
}

static bool act(struct transport *t, char *line)
{
    char *rest;
    const char *verb = strtok_r(line, " ", &rest);
    const char *first = strtok_r(NULL, " ", &rest);
    const char *second = strtok_r(NULL, " ", &rest);
    const char *extra = strtok_r(NULL, " ", &rest);
    if (!verb || extra || stopped || !output_current(t))
        return false;

    int x, y;
    uint32_t time = (uint32_t)milliseconds();
    if (strcmp(verb, "move") == 0 && first && second &&
        bounded_int(first, 0, t->width - 1, &x) && bounded_int(second, 0, t->height - 1, &y)) {
        zwlr_virtual_pointer_v1_motion_absolute(t->pointer, time, (uint32_t)x, (uint32_t)y,
                                               t->width, t->height);
        zwlr_virtual_pointer_v1_frame(t->pointer);
        t->positioned = true;
    } else if (!first && strcmp(verb, "up") == 0 && t->held) {
        send_button(t, false);
    } else if (!first && t->positioned && !t->held && strcmp(verb, "click") == 0) {
        send_button(t, true);
        send_button(t, false);
    } else if (!first && t->positioned && !t->held && strcmp(verb, "down") == 0) {
        send_button(t, true);
    } else if (t->positioned && !t->held && first && !second && strcmp(verb, "scroll") == 0 &&
               bounded_int(first, -10, 10, &x) && x != 0) {
        zwlr_virtual_pointer_v1_axis_source(t->pointer, WL_POINTER_AXIS_SOURCE_WHEEL);
        zwlr_virtual_pointer_v1_axis_discrete(t->pointer, time, WL_POINTER_AXIS_VERTICAL_SCROLL,
                                            wl_fixed_from_int(x * 15), x);
        zwlr_virtual_pointer_v1_frame(t->pointer);
    } else {
        return false;
    }
    uint64_t deadline = milliseconds() + WAIT_MS;
    if (t->held && t->held_until < deadline)
        deadline = t->held_until;
    /* Flush immediately after checking cancellation. If cancellation wins
       before this flush, cleanup must not send the pending action. */
    if (stopped || wl_display_flush(t->display) < 0) {
        t->discard_pending = true;
        return false;
    }
    return synchronize_until(t->display, deadline) && output_current(t);
}

/* 0 denotes EOF, 1 a complete line, and -1 malformed input or lost transport. */
static int request(struct transport *t, char *line, size_t capacity)
{
    const uint64_t deadline = t->held ? t->held_until : milliseconds() + IDLE_MS;
    struct pollfd input = { .fd = STDIN_FILENO, .events = POLLIN };
    for (size_t length = 0; length + 1 < capacity;) {
        if (!pump(t->display, &input, deadline) || !output_current(t))
            return -1;
        if (!(input.revents & (POLLIN | POLLHUP)))
            continue;
        char ch;
        ssize_t count = read(STDIN_FILENO, &ch, 1);
        if (count < 0 && (errno == EAGAIN || errno == EINTR))
            continue;
        if (count <= 0)
            return count == 0 && !length ? 0 : -1;
        if (ch == '\n') {
            line[length] = '\0';
            return 1;
        }
        if (ch < ' ' || ch > '~')
            return -1;
        line[length++] = ch;
    }
    return -1;
}

static void cleanup(struct transport *t)
{
    if (!t->display)
        return;
    if (t->pointer) {
        if (t->held && !t->discard_pending && !wl_display_get_error(t->display))
            send_button(t, false);
        zwlr_virtual_pointer_v1_destroy(t->pointer);
    }
    if (t->manager)
        zwlr_virtual_pointer_manager_v1_destroy(t->manager);
    for (size_t i = 0; i < t->noutputs; ++i)
        if (t->outputs[i].proxy)
            wl_output_release(t->outputs[i].proxy);
    if (t->registry)
        wl_registry_destroy(t->registry);
    /* The compositor also destroys the virtual device on socket close. */
    if (!t->discard_pending)
        (void)wl_display_flush(t->display);
    wl_display_disconnect(t->display);
}

static int serve(struct transport *t)
{
    if (puts("ready") == EOF)
        return 1;
    for (unsigned i = 0; i < MAX_REQUESTS; ++i) {
        char line[80];
        int received = request(t, line, sizeof(line));
        if (!received || stopped)
            return 0;
        if (received < 0)
            return 1;
        if (strcmp(line, "quit") == 0) {
            if (t->held) {
                send_button(t, false);
                if (!synchronize(t->display))
                    return 1;
            }
            return puts("ok") == EOF;
        }
        if (!act(t, line) || puts("ok") == EOF)
            return 1;
    }
    return 1;
}

int main(int argc, char **argv)
{
    struct transport t = {0};
    t.probe = argc == 2 && strcmp(argv[1], "--probe") == 0;
    int width = 0, height = 0;
    if (!t.probe && (argc != 5 || strcmp(argv[1], "--pointer") != 0 ||
                     !*argv[2] || strlen(argv[2]) >= sizeof(t.outputs[0].name) ||
                     !bounded_int(argv[3], 1, MAX_DIMENSION, &width) ||
                     !bounded_int(argv[4], 1, MAX_DIMENSION, &height)))
        return 2;

    (void)setvbuf(stdout, NULL, _IONBF, 0);
    struct sigaction handler = { .sa_handler = stop };
    struct sigaction ignore = { .sa_handler = SIG_IGN };
    if (sigemptyset(&handler.sa_mask) < 0 || sigemptyset(&ignore.sa_mask) < 0 ||
        sigaction(SIGTERM, &handler, NULL) < 0 || sigaction(SIGINT, &handler, NULL) < 0 ||
        sigaction(SIGPIPE, &ignore, NULL) < 0)
        return 1;
    const pid_t parent = getppid();
    if (!t.probe && (parent <= 1 || prctl(PR_SET_PDEATHSIG, (unsigned long)SIGTERM) < 0 ||
                     parent != getppid()))
        return 1;

    t.display = wl_display_connect(NULL);
    if (t.display)
        t.registry = wl_display_get_registry(t.display);
    int result = 1;
    if (t.registry && wl_registry_add_listener(t.registry, &registry_listener, &t) == 0 &&
        synchronize(t.display)) {
        if (t.probe) {
            result = puts(t.pointer_available ? "pointer=2" : "pointer=0") == EOF;
        } else {
            t.width = (uint32_t)width;
            t.height = (uint32_t)height;
            if (attach_pointer(&t, argv[2]))
                result = serve(&t);
        }
    }
    cleanup(&t);
    if (result && !t.probe && !stopped)
        (void)puts("error");
    return result;
}
