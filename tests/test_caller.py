#!/usr/bin/env python3
"""Source-tied caller/app simulation for locked U-Boot 921485f6.

This does not run U-Boot, bootefi, firmware, or any device command.
Caller policy and application result vary independently.
"""
from __future__ import print_function

import sys

COMMIT = "921485f6d9998d36ac9d5dba15f1fb69eba50487"

POLICIES = ("stop_on_return", "pause_wait", "enter_menu")
APP_RESULTS = ("load_fail", "app_ok", "app_error", "console_fail", "app_hang")


class Trace(object):
    def __init__(self):
        self.calls = []
        self.marker_attempts = 0
        self.marker_ok = 0
        self.efi_status = "not_started"
        self.bootefi_status = "not_run"
        self.final_control = "unstarted"
        self.android = "not_confirmed"
        self.writes = []
        self.notes = []

    def call(self, name):
        self.calls.append(name)

    def key(self):
        return (
            tuple(self.calls),
            self.bootefi_status,
            self.marker_attempts,
            self.marker_ok,
            self.efi_status,
            self.final_control,
            self.android,
        )


def simulate(policy, app_result, pause_key=False, bootmenu_delay=2):
    """Model the verified reference call chain. Not a firmware run."""
    t = Trace()
    t.call("main_loop")
    t.call("autoboot_command")
    t.call("run_command_list")
    t.call("hush_old_parser")
    t.call("do_bootefi")
    t.call("efi_bootmgr_run")
    t.call("efi_init_obj_list")
    t.writes.append("PlatformLang_or_other_init_variables_possible")
    t.call("efi_bootmgr_load")

    if app_result == "load_fail":
        t.call("try_load_entry")
        t.call("try_next_bootorder")
        t.efi_status = "EFI_NOT_FOUND"
        t.bootefi_status = "CMD_RET_FAILURE"
        t.notes.append("bootmgr tries the next BootOrder entry before giving up")
    else:
        t.call("try_load_entry")
        t.call("efi_load_image")
        t.call("efi_load_pe")
        t.writes.append("BootCurrent")
        t.call("do_bootefi_exec")
        t.call("efi_set_watchdog_300")
        t.call("efi_start_image")
        t.call("app_entry")
        if app_result == "app_hang":
            t.efi_status = "no_return"
            t.bootefi_status = "not_returned"
            t.final_control = "watchdog_or_app"
            t.notes.append("watchdog timeout calls do_reset; not executed here")
            t.android = "not_confirmed"
            return t
        t.call("con_out.output_string")
        t.marker_attempts += 1
        if app_result == "console_fail":
            t.notes.append("OutputString can fail; puts() itself does not report a display result")
        else:
            t.marker_ok += 1
        if app_result == "app_error":
            t.call("efi_exit")
            t.efi_status = "EFI_LOAD_ERROR"
            t.bootefi_status = "CMD_RET_FAILURE"
        else:
            t.call("efi_exit")
            t.efi_status = "EFI_SUCCESS"
            t.bootefi_status = "CMD_RET_SUCCESS"
        t.call("efi_set_watchdog_0")
        t.call("return_to_do_bootefi")

    # hush ';' is PIPE_SEQ: later commands still run after bootefi failure
    t.call("hush_semicolon_continue")

    if policy == "stop_on_return":
        t.final_control = "caller_after_bootefi"
        t.notes.append("hypothetical policy; env bootcmd does not stop here")
        return t

    t.call("do_pause")
    if not pause_key:
        t.final_control = "pause_wait"
        t.notes.append("pause waits in getchar(); menu is not reached")
        return t

    t.call("pause_got_key")
    if policy == "pause_wait":
        t.final_control = "caller_after_pause"
        return t

    t.call("do_bootmenu")
    if bootmenu_delay == 0:
        t.call("bootmenu_run_first_entry")
        t.final_control = "bootmenu_first_entry"
        t.notes.append("delay 0 runs bootmenu_0=boot; not Android recovery")
    else:
        t.final_control = "bootmenu_wait"
        t.notes.append("CONFIG_BOOTDELAY default 2; env has no bootmenu_delay")
    return t


def main():
    failures = []

    traces = {}
    unique = {}
    print("reference", COMMIT)
    print("policy\tapp_result\tpause_key\tbootefi\tefi\tmarker_attempts\tmarker_ok\tfinal_control\tandroid\tcalls")

    cases = []
    for policy in POLICIES:
        for app in APP_RESULTS:
            pause_key = policy != "stop_on_return"
            cases.append((policy, app, pause_key, 2))
    # Extra: pause/menu without a key must collapse to the same pause wait.
    cases.append(("pause_wait", "app_ok", False, 2))
    cases.append(("enter_menu", "app_ok", False, 2))
    # Extra: delay 0 is a different menu outcome, not the default env.
    cases.append(("enter_menu", "app_ok", True, 0))

    for policy, app, pause_key, delay in cases:
        tr = simulate(policy, app, pause_key=pause_key, bootmenu_delay=delay)
        label = "%s|%s|key=%s|delay=%s" % (policy, app, pause_key, delay)
        traces[label] = tr
        unique.setdefault(tr.key(), []).append(label)
        print(
            "%s\t%s\t%s\t%s\t%s\t%d\t%d\t%s\t%s\t%s"
            % (
                policy,
                app,
                pause_key,
                tr.bootefi_status,
                tr.efi_status,
                tr.marker_attempts,
                tr.marker_ok,
                tr.final_control,
                tr.android,
                ",".join(tr.calls),
            )
        )
        if tr.android != "not_confirmed":
            failures.append("%s claimed Android recovery" % label)
        if app == "load_fail" and "efi_start_image" in tr.calls:
            failures.append("%s started an image after load failure" % label)
        if app == "app_ok" and tr.efi_status != "EFI_SUCCESS":
            failures.append("%s lost EFI_SUCCESS" % label)
        if app != "load_fail" and app != "app_hang" and tr.marker_attempts != 1:
            failures.append("%s marker attempts %d" % (label, tr.marker_attempts))
        if app == "console_fail" and tr.marker_ok != 0:
            failures.append("%s counted a failed marker as success" % label)
        if app == "app_hang" and tr.final_control != "watchdog_or_app":
            failures.append("%s hang did not stay in app/watchdog" % label)

    # Three policies with a returning app_ok and a pause key must be distinct.
    stop = traces["stop_on_return|app_ok|key=False|delay=2"]
    pause = traces["pause_wait|app_ok|key=True|delay=2"]
    menu = traces["enter_menu|app_ok|key=True|delay=2"]
    if len({stop.key(), pause.key(), menu.key()}) != 3:
        failures.append("the three caller policies collapsed for app_ok")
    if stop.final_control != "caller_after_bootefi":
        failures.append("stop_on_return did not keep control at caller")
    if pause.final_control != "caller_after_pause":
        failures.append("pause_wait with key did not leave pause")
    if menu.final_control != "bootmenu_wait":
        failures.append("enter_menu did not stop in bootmenu")

    no_key_pause = traces["pause_wait|app_ok|key=False|delay=2"]
    no_key_menu = traces["enter_menu|app_ok|key=False|delay=2"]
    if no_key_pause.key() != no_key_menu.key():
        failures.append("pause and menu without a key should share one pause-wait trace")
    if no_key_pause.final_control != "pause_wait":
        failures.append("missing pause key did not stay in pause")

    # Last-round defect: a menu label must not reuse the stop/app_ok trace.
    if menu.key() == stop.key():
        failures.append("enter_menu reused stop_on_return/app_ok")

    print("unique_traces=%d labeled_cases=%d" % (len(unique), len(traces)))
    if len(unique) != 15 or len(traces) != 18:
        failures.append("unexpected simulation coverage")
    for key, labels in unique.items():
        if len(labels) > 1:
            print("deduped %s -> %s" % (labels[0], ",".join(labels)))

    if failures:
        print("FAIL")
        for item in failures:
            print(" - %s" % item)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
