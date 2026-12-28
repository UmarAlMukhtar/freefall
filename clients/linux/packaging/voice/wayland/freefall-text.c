/* Freefall literal Wayland text input. SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include <glib.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>

#include "input-method.h"

enum {
    MAX_CHARACTERS = 512,
    MAX_BYTES = MAX_CHARACTERS * 4,
    ACTIVATION_MS = 650,
    COMMIT_SETTLE_MS = 350,
    /* The enums below are defined by zwp_text_input_v3. */
    SENSITIVE_HINTS = 0x40 | 0x80,
    PASSWORD_PURPOSE = 8,
    PIN_PURPOSE = 9,
    TERMINAL_PURPOSE = 13,
};

/* zwp_input_method_v2.commit_string allows at most 4000 UTF-8 bytes. */
_Static_assert(MAX_BYTES <= 4000, "literal must fit in one Wayland text commit");

struct seat {
    uint32_t seat_name;
    unsigned seats;
    struct wl_seat *seat;
    uint32_t manager_name;
    struct zwp_input_method_manager_v2 *manager;
    bool removed;
};

struct input {
    uint32_t serial;
    bool active;
    bool active_next;
    bool unavailable;
    bool selected;
    bool protected;
};

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    struct seat *state = data;
    if (!version)
        return;
    if (strcmp(interface, wl_seat_interface.name) == 0) {
        if (++state->seats != 1)
            return;
        state->seat_name = name;
        state->seat = wl_registry_bind(registry, name, &wl_seat_interface, 1);
    } else if (strcmp(interface, zwp_input_method_manager_v2_interface.name) == 0) {
        if (state->manager) {
            state->removed = true;
            return;
        }
        state->manager_name = name;
        state->manager = wl_registry_bind(registry, name, &zwp_input_method_manager_v2_interface, 1);
    }
}

static void removed(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)registry;
    struct seat *state = data;
    if (name == state->seat_name || name == state->manager_name)
        state->removed = true;
}

static const struct wl_registry_listener registry_listener = {
    .global = global,
    .global_remove = removed,
};

static bool live(const struct seat *state)
{
    return state->seats == 1 && state->seat && state->manager && !state->removed;
}

static void activate(void *data, struct zwp_input_method_v2 *method)
{
    (void)method;
    struct input *state = data;
    state->active_next = true;
    state->selected = false;
    state->protected = false;
}

static void deactivate(void *data, struct zwp_input_method_v2 *method)
{
    (void)method;
    struct input *state = data;
    state->active_next = false;
    state->active = false;
}

static void surrounding(void *data, struct zwp_input_method_v2 *method, const char *text,
                        uint32_t cursor, uint32_t anchor)
{
    (void)method;
    (void)text;
    struct input *state = data;
    state->selected = cursor != anchor;
}

static void change_cause(void *data, struct zwp_input_method_v2 *method, uint32_t cause)
{
    (void)data;
    (void)method;
    (void)cause;
}

static void content_type(void *data, struct zwp_input_method_v2 *method,
                         uint32_t hint, uint32_t purpose)
{
    (void)method;
    struct input *state = data;
    state->protected = (hint & SENSITIVE_HINTS) || purpose == PASSWORD_PURPOSE ||
                       purpose == PIN_PURPOSE || purpose >= TERMINAL_PURPOSE;
}

static void done(void *data, struct zwp_input_method_v2 *method)
{
    (void)method;
    struct input *state = data;
    state->active = state->active_next;
    ++state->serial;
}

static void unavailable(void *data, struct zwp_input_method_v2 *method)
{
    (void)method;
    struct input *state = data;
    state->unavailable = true;
}

static const struct zwp_input_method_v2_listener input_listener = {
    .activate = activate,
    .deactivate = deactivate,
    .surrounding_text = surrounding,
    .text_change_cause = change_cause,
    .content_type = content_type,
    .done = done,
    .unavailable = unavailable,
};

static bool read_literal(char utf8[MAX_BYTES + 1])
{
    unsigned char size[2];
    if (fread(size, 1, sizeof(size), stdin) != sizeof(size))
        return false;
    const size_t length = ((size_t)size[0] << 8) | size[1];
    if (length == 0 || length > MAX_BYTES || fread(utf8, 1, length, stdin) != length ||
        !g_utf8_validate(utf8, (gssize)length, NULL) || g_utf8_strlen(utf8, (gssize)length) > MAX_CHARACTERS)
        return false;
    for (const char *p = utf8; p < utf8 + length; p = g_utf8_next_char(p)) {
        const gunichar ch = g_utf8_get_char(p);
        if ((ch != ' ' && !g_unichar_isgraph(ch)) ||
            g_unichar_type(ch) == G_UNICODE_FORMAT || g_unichar_type(ch) == G_UNICODE_PRIVATE_USE)
            return false;
    }
    return true;
}

static bool safe(const struct seat *seat, const struct input *input)
{
    return live(seat) && input->active && !input->unavailable && !input->selected && !input->protected;
}

static uint64_t milliseconds(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return 0;
    return (uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000;
}

static bool receive_until(struct wl_display *display, uint64_t deadline)
{
    if (wl_display_prepare_read(display) < 0)
        return wl_display_dispatch_pending(display) >= 0;
    const uint64_t now = milliseconds();
    struct pollfd event = { .fd = wl_display_get_fd(display), .events = POLLIN };
    if (now == 0 || now >= deadline || poll(&event, 1, (int)(deadline - now)) <= 0 ||
        !(event.revents & POLLIN)) {
        wl_display_cancel_read(display);
        return false;
    }
    return wl_display_read_events(display) >= 0 && wl_display_dispatch_pending(display) >= 0;
}

/* Some compositors send text-input.enter only once an input method appears.
 * Give the focused app one bounded opportunity to enable its text input. */
static bool wait_activation(struct wl_display *display, const struct seat *seat,
                            const struct input *input)
{
    const uint64_t start = milliseconds();
    if (start == 0)
        return false;
    const uint64_t deadline = start + ACTIVATION_MS;
    while (!input->active && !input->unavailable && live(seat) && receive_until(display, deadline))
        continue;
    return safe(seat, input);
}

/* A sync acknowledges compositor dispatch, but a multi-process app may still
 * be applying the text in another process. An immediate text-input.leave can
 * cancel that composition. Allow its next update before releasing the IME. */
static void settle_commit(struct wl_display *display, const struct seat *seat,
                          const struct input *input, uint32_t serial)
{
    const uint64_t start = milliseconds();
    if (start == 0)
        return;
    const uint64_t deadline = start + COMMIT_SETTLE_MS;
    while (input->serial == serial && safe(seat, input) && receive_until(display, deadline))
        continue;
}

static bool transfer(struct wl_display *display, const struct seat *seat, const char *literal)
{
    struct input state = {0};
    struct zwp_input_method_v2 *method =
        zwp_input_method_manager_v2_get_input_method(seat->manager, seat->seat);
    if (!method)
        return false;
    bool dispatched = false;
    char approval[3];
    if (zwp_input_method_v2_add_listener(method, &input_listener, &state) == 0 &&
        wl_display_roundtrip(display) >= 0 && wait_activation(display, seat, &state)) {
        const uint32_t serial = state.serial;
        if (puts("freefall-text-ready-v1") >= 0 && fflush(stdout) == 0 &&
            fread(approval, 1, sizeof(approval), stdin) == sizeof(approval) &&
            memcmp(approval, "go\n", sizeof(approval)) == 0 &&
            wl_display_roundtrip(display) >= 0 && safe(seat, &state) && state.serial == serial) {
            zwp_input_method_v2_commit_string(method, literal);
            zwp_input_method_v2_commit(method, serial);
            dispatched = wl_display_roundtrip(display) >= 0;
            if (dispatched)
                settle_commit(display, seat, &state, serial);
        }
    }
    zwp_input_method_v2_destroy(method);
    (void)wl_display_roundtrip(display);
    return dispatched;
}

int main(int argc, char **argv)
{
    (void)argv;
    if (argc != 1)
        return 2;
    const pid_t parent = getppid();
    const struct rlimit core_limit = {0, 0};
    if (parent == 1 || prctl(PR_SET_PDEATHSIG, SIGTERM) < 0 || getppid() != parent ||
        setrlimit(RLIMIT_CORE, &core_limit) < 0)
        return 2;
    alarm(4);

    char literal[MAX_BYTES + 1] = {0};
    bool dispatched = false;
    if (read_literal(literal)) {
        struct wl_display *display = wl_display_connect(NULL);
        if (display) {
            struct seat seat = {0};
            struct wl_registry *registry = wl_display_get_registry(display);
            if (registry && wl_registry_add_listener(registry, &registry_listener, &seat) == 0 &&
                wl_display_roundtrip(display) >= 0 && live(&seat)) {
                dispatched = transfer(display, &seat, literal);
            }
            if (registry)
                wl_registry_destroy(registry);
            wl_display_disconnect(display);
        }
    }
    explicit_bzero(literal, sizeof(literal));
    return dispatched ? 0 : 1;
}
