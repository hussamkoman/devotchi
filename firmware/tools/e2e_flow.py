#!/usr/bin/env python3
"""End-to-end test of the permission flow and the pet on a real board against mock_server.py.

The mock only delivers frames and logs what the board sends; this script plays
the server's part of protocol v2 with the phase-2 card fields of section 14.2
(it sends permission, dismiss, error, status, notify, mood and identify and
checks every frame the board sends back, with the holding timing taken from the
mock's log). The button grammar (arming, holds, the decision menu) is driven
through the console `btn` command in real time.

The board's pairing and server URL are backed up first (`pair-backup`, which
keeps an existing backup) and put back at the end (`pair-restore`), also when
a step fails. WiFi credentials are never touched.

Run with the ESP-IDF Python:
  ~/.espressif/tools/python/v6.0/venv/bin/python -I firmware/tools/e2e_flow.py
"""

import argparse
import json
import os
import secrets
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from devotchi_serial import DEFAULT_PORT, ConsoleError, ConsoleTimeout, save_png  # noqa: E402
from e2e_link import (FORBIDDEN_PORTS, Board, Mock, StepFailed, check, host_address_for,  # noqa: E402
                      is_registered)

CLAIM_CODE = "K7M2QX"
MOCK_OPTIONS = ("--ping", "10", "--code", CLAIM_CODE, "--caps", "decide,ask,plan")
SERVER_CAPS = "decide,ask,plan"
REQUEST_SCREENS = ("approval", "question", "plan")
MIDDOT = "\u00b7"
TEST_BRIGHTNESS = 25
# Without a battery the USB supply sags when the motor starts while WiFi transmits: the board was seen to
# power-cycle at a request buzz and to stall its USB console during the attention pattern. Feedback is
# still checked by pattern name; only the motor output is off during the run.
TEST_HAPTIC = 0
# Protocol 4.7 as the brief measures it: first holding 80..600 ms after the permission, then every 4 +/- 1 s.
FIRST_ACK_MIN_S = 0.08
FIRST_ACK_MAX_S = 0.6
HEARTBEAT_S = 4.0
HEARTBEAT_TOL_S = 1.0
CONFIRM_WINDOW_S = 1.5
ARM_S = 0.5
ARM_NEXT_S = 1.0
ELLIPSIS = "\u2026"


def tab(screen, name):
    """The text of a button tab, "" when the tab is not shown."""
    return ((screen.get("tabs") or {}).get(name) or {}).get("text") or ""


def frame_of(event, kind):
    frame = event.get("frame")
    return frame if event.get("ev") == "rx" and isinstance(frame, dict) and frame.get("type") == kind else None


class Run:
    def __init__(self, args):
        self.args = args
        self.board = Board(args.port)
        self.mock = Mock(args.mock_port, os.path.join(args.out, "mock.log"))
        self.results = []
        self.measurements = {"holding": {}, "screenshots": {}}
        # Certificate and key for a wss mock; the firmware must be built to trust the CA that signed them.
        self.tls = getattr(args, "tls", None)
        self.original = None
        self.brightness = None
        self.haptic = None
        self.device_id = None
        self.url = None
        self.prefix = secrets.token_hex(12)
        self.counter = 0
        # id -> mock-log time after which the board must never answer it (dismissed or expired).
        self.closed = {}
        self.sent_ids = []

    # ---- helpers ----

    def mock_options(self):
        return MOCK_OPTIONS + (("--tls", *self.tls) if self.tls else ())

    def cmd(self, line, timeout=10.0):
        return self.board.command(line, timeout)

    def screen(self):
        return self.board.json_command("screen")

    def wait_screen(self, predicate, timeout, what):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.screen()
            if predicate(last):
                return last
            time.sleep(0.2)
        raise StepFailed(f"{what}: not reached within {timeout:g} s; screen={json.dumps(last)[:400]}")

    def new_id(self):
        self.counter += 1
        return f"{self.prefix}{self.counter:08x}"

    def send(self, frame):
        reply = self.mock.ctl("send " + json.dumps(frame, separators=(",", ":")))
        check(reply.get("sent") == 1, f"mock sent the frame to {reply.get('sent')} sockets, expected 1")

    def last_ctl_time(self, mark):
        # The mock's log is read by a thread, so its line may arrive after the control reply.
        event = self.mock.wait_for(lambda e: e.get("ev") == "ctl" and e.get("command") == "send", 2, "send log", mark)
        return event["t"]

    def permission(self, rid=None, risk="low", timeout=30000, summary=None, details=None, cmd=None, desc=None,
                   reason=None, grant=None, cut=False, tool="Bash"):
        """A phase-2 permission (cmd, desc, reason, grant, cut); details= sends the phase-1 field instead of cmd."""
        rid = rid or self.new_id()
        frame = {"type": "permission", "id": rid, "tool": tool, "summary": summary or f"echo {rid[-4:]}",
                 "risk": risk, "sid": "3fa9c1", "project": "devotchi", "timeout": timeout}
        if details is not None:
            frame["details"] = details
        else:
            frame["cmd"] = cmd if cmd is not None else f"echo {rid[-4:]}"
            frame["desc"] = desc if desc is not None else "Run a harmless command"
        if reason:
            frame["reason"] = reason
        if grant:
            frame["grant"] = grant
        if cut:
            frame["cut"] = True
        mark = self.mock.mark()
        self.send(frame)
        self.sent_ids.append(rid)
        return rid, self.last_ctl_time(mark)

    def dismiss(self, rid, reason, by=None, outcome="allow", choice=None):
        frame = {"type": "dismiss", "id": rid, "reason": reason}
        if reason == "answered":
            frame["outcome"] = outcome
            frame["by"] = by or self.device_id
        if choice:
            frame["choice"] = choice
        mark = self.mock.mark()
        self.send(frame)
        self.closed[rid] = self.last_ctl_time(mark)

    def holdings(self, mark):
        return [(e["t"], frame_of(e, "holding")["ids"]) for e in self.mock.snapshot()[mark:] if frame_of(e, "holding")]

    def wait_mock_frame(self, kind, predicate, timeout, mark, what):
        event = self.mock.wait_for(lambda e: frame_of(e, kind) is not None and predicate(frame_of(e, kind)),
                                   timeout, what, mark)
        return event["t"], frame_of(event, kind)

    def no_mock_frame(self, kinds, rid, seconds, mark):
        time.sleep(seconds)
        for event in self.mock.snapshot()[mark:]:
            for kind in kinds:
                frame = frame_of(event, kind)
                check(frame is None or frame.get("id") != rid, f"the board sent {kind} for {rid} unexpectedly")

    def wait_board(self, predicate, timeout, mark, what):
        try:
            return self.board.wait_event(predicate, timeout, mark)[1]
        except ConsoleTimeout:
            raise StepFailed(f"board: {what} not seen within {timeout:g} s")

    def wait_toast(self, text, mark, timeout=5):
        return self.wait_board(lambda e: e.get("evt") == "toast" and e.get("text") == text, timeout, mark,
                               f"toast '{text}'")

    def toasts(self, mark):
        self.board.drain()
        return [e["text"] for _, e in self.board.events(mark) if e.get("evt") == "toast"]

    def receipts(self, mark):
        self.board.drain()
        return [e["text"] for _, e in self.board.events(mark) if e.get("evt") == "receipt"]

    def wait_receipt(self, text, mark, timeout=5):
        return self.wait_board(lambda e: e.get("evt") == "receipt" and e.get("text") == text, timeout, mark,
                               f"receipt '{text}'")

    def wait_armed(self, timeout=3):
        return self.wait_screen(lambda s: (s.get("request") or {}).get("armed") is True, timeout, "card armed")

    def frames(self, mark, kinds, rid):
        return [frame_of(e, k) for e in self.mock.snapshot()[mark:] for k in kinds
                if frame_of(e, k) is not None and frame_of(e, k).get("id") == rid]

    def wait_approval(self, rid, timeout=5):
        return self.wait_screen(lambda s: s["id"] == "approval" and (s.get("request") or {}).get("id") == rid,
                                timeout, f"approval card for {rid}")

    def wait_pet(self, timeout=5):
        return self.wait_screen(lambda s: s["id"] == "pet", timeout, "pet screen")

    def press(self, button, kind="press", armed=True):
        """armed: on a request card, wait for the arming delay first (every press during it is swallowed)."""
        if armed:
            screen = self.screen()
            if screen["id"] in REQUEST_SCREENS and screen.get("request") and not screen["request"].get("armed"):
                self.wait_armed()
        self.cmd(f"btn {button} {kind}", timeout=15.0)

    def open_menu(self):
        self.press("action", "long")
        return self.wait_screen(lambda s: (s.get("request") or {}).get("view") == "menu", 3, "decision menu")

    def menu_to(self, row):
        screen = self.wait_armed()
        for _ in range(4):
            req = screen["request"]
            if req["rows"][req["cursor"]] == row:
                return screen
            self.press("action")
            screen = self.screen()
        raise StepFailed(f"row {row} not in the menu: {screen['request']}")

    def screenshot(self, name):
        width, height, raw = self.board.screenshot()
        path = os.path.join(self.args.out, f"{name}.png")
        save_png(path, width, height, raw)
        self.measurements["screenshots"][name] = path
        return path

    def answer_and_confirm(self, rid, button, kind, granted):
        mark = self.mock.mark()
        self.press(button, kind)
        _, frame = self.wait_mock_frame("permission_response", lambda f: f.get("id") == rid, 5, mark,
                                        f"permission_response for {rid}")
        check(frame.get("granted") is granted, f"granted is {frame.get('granted')!r}, expected {granted}")
        screen = self.screen()
        check((screen.get("request") or {}).get("sent") is True and "Sent\u2026" in screen["texts"],
              f"card does not show Sent\u2026: {screen.get('texts')}")
        bmark = self.board.mark()
        self.dismiss(rid, "answered", outcome="allow" if granted else "deny")
        self.wait_board(lambda e: e.get("evt") == "request" and e.get("op") == "remove" and e.get("id") == rid, 5,
                        bmark, "request removed")
        time.sleep(0.3)
        receipts = self.receipts(bmark)
        expected = "Allowed" if granted else "Denied"
        check(receipts and receipts[0].startswith(expected), f"receipts {receipts}, expected {expected}")
        check(not any(t in ("Not delivered",) for t in self.toasts(bmark)),
              f"own answer produced toasts {self.toasts(bmark)}")

    # ---- steps ----

    def step_record(self):
        state = self.board.wait_state(lambda s: s["link"]["wifi"] == "connected", 30, "board on WiFi")
        self.original = {key: state[key] for key in ("server", "serverSource", "paired", "wifiConfigured")}
        self.original["ssid"] = state["link"]["ssid"]
        self.brightness = state["settings"]["brightness"]
        self.haptic = state["settings"]["haptic"]
        self.device_id = state["deviceId"]
        host = self.args.host or host_address_for(state["link"]["ip"])
        self.url = f"{'wss' if self.tls else 'ws'}://{host}:{self.args.mock_port}"
        self.measurements["original"] = self.original
        if self.original["paired"]:
            self.cmd("pair-backup")
            check(self.board.state()["hasBackup"], "pair-backup left no backup")
        else:
            # Unpairing at the end backs up the test pairing when no backup exists yet.
            check(state["hasBackup"], "the board is not paired and has no pairing backup; pair it once and run again")
        self.cmd(f"set brightness {TEST_BRIGHTNESS}")
        self.cmd(f"set haptic {TEST_HAPTIC}")
        return f"server={self.original['server']} source={self.original['serverSource']} paired={self.original['paired']}"

    def step_claim(self):
        self.mock.start(*self.mock_options())
        self.cmd(f"server {self.url}")
        self.cmd(f"pair {CLAIM_CODE}", timeout=30)
        self.board.wait_state(is_registered, 20, "registration after claim")
        self.wait_pet(10)
        return f"registered on {self.url}; pet screen up"

    def step_allow(self):
        bmark = self.board.mark()
        mark = self.mock.mark()
        rid, t0 = self.permission(risk="low", summary="pnpm test --filter server", cmd="pnpm test --filter server",
                                  desc="Run the unit tests")
        self.wait_board(lambda e: e.get("evt") == "screen" and e.get("id") == "approval", 5, bmark, "approval EVT")
        screen = self.wait_approval(rid)
        req = screen["request"]
        check(req["count"] == 1 and req["position"] == 1 and req["risk"] == "low", f"request: {req}")
        check("1/1" not in screen["texts"], "position 1/1 is shown")
        check(screen["statusBar"]["visible"] and screen["statusBar"]["link"] == "registered",
              f"statusBar: {screen['statusBar']}")
        self.screenshot("approval-low")
        # A visible card holds the active stage, even against a forced stage (ux-flows 7).
        self.cmd("power stage off")
        time.sleep(0.3)
        power = self.board.json_command("power")
        check(power["cardVisible"] is True and power["stage"] == "active", f"power with a card: {power}")
        deadline = time.monotonic() + 3 * HEARTBEAT_S + 2
        while time.monotonic() < deadline and len([h for h in self.holdings(mark) if rid in h[1]]) < 3:
            time.sleep(0.2)
        held = [t for t, ids in self.holdings(mark) if rid in ids]
        check(len(held) >= 3, f"{len(held)} holding frames naming the request, expected 3")
        first = held[0] - t0
        gaps = [round(b - a, 3) for a, b in zip(held, held[1:])]
        self.measurements["holding"]["allow"] = {"firstMs": round(first * 1000), "gapsS": gaps}
        check(FIRST_ACK_MIN_S <= first <= FIRST_ACK_MAX_S, f"first holding after {first * 1000:.0f} ms")
        for gap in gaps:
            check(abs(gap - HEARTBEAT_S) <= HEARTBEAT_TOL_S, f"heartbeat gap {gap} s")
        self.answer_and_confirm(rid, "approve", "press", True)
        self.wait_pet()
        power = self.board.json_command("power")
        check(power["cardVisible"] is False and power["stage"] == "active", f"power after the card: {power}")
        return f"card held the stage active; first holding {first * 1000:.0f} ms, heartbeats {gaps} s, approve -> granted true -> pet"

    def step_deny(self):
        rid, _ = self.permission(risk="med")
        self.wait_approval(rid)
        self.answer_and_confirm(rid, "reject", "press", False)
        self.wait_pet()
        return "reject -> granted false -> dismiss -> pet"

    def step_high_risk(self):
        # Five lines that fit the well's 34 columns: two pages of three lines.
        cmd = "\n".join(f"line {i:02d} " + "x" * 20 for i in range(5))
        rid, _ = self.permission(risk="high", summary="rm -rf dist build node_modules/.cache", cmd=cmd,
                                 reason="Deletes files recursively", desc="Clean the build output")
        screen = self.wait_approval(rid)
        check(screen["request"]["pages"] == 2 and screen["request"]["page"] == 1, f"paging: {screen['request']}")
        screen = self.wait_armed()
        approve_tab = (screen.get("tabs") or {}).get("approve") or {}
        check(approve_tab == {"state": "inactive", "text": "Allow"}, f"approve tab before page 2: {screen.get('tabs')}")
        self.press("action")
        screen = self.wait_screen(lambda s: (s.get("request") or {}).get("page") == 2, 3, "details page 2")
        approve_tab = (screen.get("tabs") or {}).get("approve") or {}
        check(approve_tab.get("text") == "Hold: Allow", f"approve tab after page 2: {screen.get('tabs')}")
        self.press("action")
        self.wait_screen(lambda s: (s.get("request") or {}).get("page") == 1, 3, "details page wraps to 1")
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.press("approve")
        self.wait_board(lambda e: e.get("evt") == "nudge" and e.get("text") == "Hold to allow", 5, bmark,
                        "nudge 'Hold to allow'")
        self.screenshot("approval-high")
        self.no_mock_frame(["permission_response"], rid, CONFIRM_WINDOW_S, mark)
        check("Deletes files recursively" in screen["texts"], f"reason not shown: {screen['texts']}")
        self.answer_and_confirm(rid, "approve", "long", True)
        self.wait_pet()
        return "click -> nudge 'Hold to allow' and nothing sent; hold -> granted true; pages 1 -> 2 -> 1"

    def step_defer(self):
        rid, _ = self.permission(risk="med")
        self.wait_approval(rid)
        screen = self.open_menu()
        req = screen["request"]
        check(req["rows"] == ["terminal", "deny_ask_why", "deny_stop"] and req["cursor"] == 0,
              f"menu without a grant: {req}")
        mark = self.mock.mark()
        self.press("approve")
        self.wait_mock_frame("permission_defer", lambda f: f.get("id") == rid, 5, mark, "permission_defer")
        bmark = self.board.mark()
        self.dismiss(rid, "released")
        self.wait_receipt("Moved to terminal", bmark)
        self.wait_pet()
        return "action hold -> menu on 'Send to terminal' -> approve -> permission_defer -> 'Moved to terminal'"

    def step_burst(self):
        mark = self.mock.mark()
        ids = []
        times = []
        for _ in range(3):
            rid, t = self.permission(risk="low")
            ids.append(rid)
            times.append(t)
        spread = times[-1] - times[0]
        check(spread <= 0.05, f"the three permissions took {spread * 1000:.0f} ms to send")
        screen = self.wait_screen(lambda s: (s.get("request") or {}).get("count") == 3, 5, "queue of 3")
        check(screen["request"]["id"] == ids[0] and "1/3" in screen["texts"], f"head/position: {screen['texts']}")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not self.holdings(mark):
            time.sleep(0.1)
        time.sleep(max(0.0, times[0] + 1.0 - time.time()))
        held = self.holdings(mark)
        check(held, "no holding frame")
        check(sorted(held[0][1]) == sorted(ids), f"first holding names {held[0][1]}")
        in_first_second = [h for h in held if h[0] - times[0] <= 1.0]
        check(len(in_first_second) <= 2, f"{len(in_first_second)} holding frames in the first second")
        self.measurements["holding"]["burst"] = {"spreadMs": round(spread * 1000),
                                                 "firstMs": round((held[0][0] - times[0]) * 1000),
                                                 "framesInFirstSecond": len(in_first_second)}
        for rid, (button, granted) in zip(ids, [("approve", True), ("reject", False), ("approve", True)]):
            self.wait_approval(rid)
            self.answer_and_confirm(rid, button, "press", granted)
        self.wait_pet()
        return (f"sent within {spread * 1000:.0f} ms, first holding after {(held[0][0] - times[0]) * 1000:.0f} ms "
                f"named all 3, {len(in_first_second)} frame(s) in the first second, answered FIFO")

    def step_overflow(self):
        ids = [self.permission()[0] for _ in range(4)]
        self.wait_screen(lambda s: (s.get("request") or {}).get("count") == 4, 5, "queue of 4")
        time.sleep(0.7)
        bmark = self.board.mark()
        mark = self.mock.mark()
        fifth, _ = self.permission()
        self.wait_board(lambda e: e.get("evt") == "request" and e.get("id") == fifth and e.get("reason") == "full",
                        3, bmark, "fifth refused as full")
        deadline = time.monotonic() + HEARTBEAT_S + 2
        while time.monotonic() < deadline and not self.holdings(mark):
            time.sleep(0.2)
        held = self.holdings(mark)
        check(held, "no heartbeat after the fifth request")
        check(fifth not in held[0][1] and sorted(held[0][1]) == sorted(ids), f"heartbeat names {held[0][1]}")
        bmark = self.board.mark()
        for rid in ids:
            self.dismiss(rid, "cancelled")
        self.dismiss(fifth, "cancelled")
        self.wait_pet()
        check("Answered in terminal" in self.receipts(bmark), f"receipts {self.receipts(bmark)}")
        return "fifth request refused (full) and not named; the heartbeat lists the four queued ids"

    def step_dismiss_reasons(self):
        expected = {"answered": "Answered on dashboard", "cancelled": "Answered in terminal",
                    "timeout": "Time ran out \u00b7 Sent to terminal", "released": "Moved to terminal"}
        seen = []
        for reason, toast in expected.items():
            rid, _ = self.permission()
            self.wait_approval(rid)
            time.sleep(0.3)
            bmark = self.board.mark()
            mark = self.mock.mark()
            self.dismiss(rid, reason, by="dashboard")
            self.wait_pet()
            time.sleep(0.4)
            toasts = self.receipts(bmark)
            check(toast in toasts, f"{reason}: receipts {toasts}")
            if reason == "answered":
                self.wait_board(lambda e: e.get("evt") == "fb" and e.get("pattern") == "tick", 2, bmark, "tick")
            self.no_mock_frame(["permission_response", "permission_defer"], rid, 0.2, mark)
            seen.append(f"{reason}: {toasts or 'no toast'}")
        return "; ".join(seen)

    def step_error_with_id(self):
        rid, _ = self.permission()
        self.wait_approval(rid)
        bmark = self.board.mark()
        self.send({"type": "error", "code": "UNKNOWN_REQUEST", "message": "not pending", "id": rid})
        self.closed[rid] = time.time()
        self.wait_toast("No longer pending", bmark)
        self.wait_pet()
        rid2, _ = self.permission()
        self.wait_approval(rid2)
        mark = self.mock.mark()
        self.press("approve")
        self.wait_mock_frame("permission_response", lambda f: f.get("id") == rid2, 5, mark, "response")
        bmark = self.board.mark()
        self.send({"type": "error", "code": "INVALID_MESSAGE", "message": "granted must be a boolean", "id": rid2})
        self.wait_toast("Not delivered", bmark)
        screen = self.wait_approval(rid2)
        check(screen["request"]["sent"] is False and ((screen.get("tabs") or {}).get("approve") or {}).get("text") == "Allow",
              f"buttons not re-enabled: {screen.get('tabs')}")
        mark = self.mock.mark()
        self.press("approve")
        sent_at, _ = self.wait_mock_frame("permission_response", lambda f: f.get("id") == rid2, 5, mark, "resend")
        bmark = self.board.mark()
        self.wait_toast("Not delivered", bmark, timeout=5)
        waited = time.time() - sent_at
        check(2.5 <= waited <= 4.5, f"'Not delivered' after {waited:.1f} s without a dismiss, expected about 3 s")
        screen = self.wait_approval(rid2)
        check(screen["request"]["sent"] is False, "buttons not re-enabled after the confirmation timeout")
        self.dismiss(rid2, "cancelled")
        self.wait_pet()
        return ("UNKNOWN_REQUEST removed the card with 'No longer pending'; INVALID_MESSAGE and a missing dismiss "
                f"({waited:.1f} s) re-enabled the buttons with 'Not delivered'")

    def step_local_expiry(self):
        bmark = self.board.mark()
        mark = self.mock.mark()
        rid, t0 = self.permission(timeout=5000)
        self.wait_approval(rid)
        event = self.wait_board(lambda e: e.get("evt") == "request" and e.get("id") == rid and
                                e.get("reason") == "expired", 8, bmark, "local expiry")
        self.closed[rid] = time.time()
        check(event["count"] == 0, f"queue count {event['count']} after expiry")
        self.wait_receipt("Time ran out \u00b7 Sent to terminal", bmark)
        self.wait_pet()
        self.no_mock_frame(["permission_response", "permission_defer", "decide"], rid, 1.0, mark)
        late = [t for t, ids in self.holdings(mark) if rid in ids and t > self.closed[rid] + 0.5]
        check(not late, "holding names the expired id")
        return "card removed after 5 s with 'Time ran out \u00b7 Sent to terminal'; nothing sent for it"

    def step_link_loss(self):
        """MOCK-ONLY: the real server resolves a request whose sole holder vanished as holder_lost and never replays it."""
        mark = self.mock.mark()
        rid, _ = self.permission(timeout=30000)
        self.wait_approval(rid)
        self.mock.wait_for(lambda e: frame_of(e, "holding") is not None and rid in frame_of(e, "holding")["ids"],
                           3, "holding", mark)
        bmark = self.board.mark()
        self.mock.stop()
        self.wait_toast("Connection lost - answer in terminal", bmark, timeout=15)
        self.wait_board(lambda e: e.get("evt") == "request" and e.get("reason") == "link_lost", 2, bmark,
                        "link_lost removal")
        screen = self.wait_screen(lambda s: s["id"] == "pet" and (s.get("banner") or "").startswith("Server offline"),
                                  10, "pet with the offline banner")
        check(screen["statusBar"]["link"] in ("offline", "connecting"), f"link dot {screen['statusBar']['link']}")
        self.screenshot("banner")
        self.mock.start(*self.mock_options())
        self.board.wait_state(is_registered, 30, "re-registration")
        self.wait_screen(lambda s: s["id"] == "pet" and s.get("banner") is None, 5, "banner cleared")
        self.permission(rid=rid, timeout=12000)
        screen = self.wait_approval(rid)
        left = screen["request"]["remainingMs"]
        check(left <= 12000, f"replayed request shows {left} ms")
        self.dismiss(rid, "cancelled")
        self.wait_pet()
        return f"queue cleared with the toast, offline banner shown; replay shown again with {left} ms left (mock-only)"

    def step_status_mood(self):
        self.send({"type": "mood", "mood": "happy", "reason": "tests green"})
        self.wait_screen(lambda s: s["mood"] == "happy", 3, "mood happy")
        self.send({"type": "status", "msg": "Edit src/app.c", "project": "devotchi"})
        screen = self.wait_screen(lambda s: "Edit src/app.c" in s["texts"], 3, "status text")
        check(screen["mood"] == "happy", f"status without mood changed the mood to {screen['mood']}")
        # The project label is in the caps style: upper case on screen.
        check("DEVOTCHI" in screen["texts"], f"project header: {screen['texts']}")
        self.screenshot("pet")
        self.send({"type": "status", "msg": "Run tests", "mood": "sad"})
        self.wait_screen(lambda s: s["mood"] == "sad" and "Run tests" in s["texts"], 3, "status with mood")
        return "status without mood kept happy; status with mood sad changed it"

    def step_notify(self):
        notes = []
        bmark = self.board.mark()
        self.send({"type": "notify", "event": "tests_passed", "mood": "proud", "urgency": 0})
        self.wait_screen(lambda s: s["mood"] == "proud", 3, "urgency 0 mood")
        time.sleep(0.5)
        check(not self.toasts(bmark), f"urgency 0 made toasts {self.toasts(bmark)}")
        notes.append("u0 mood only")

        bmark = self.board.mark()
        self.send({"type": "notify", "event": "task_paused", "mood": "idle", "detail": "waiting", "urgency": 1})
        self.wait_toast("task paused: waiting", bmark)
        time.sleep(0.4)
        check(not [e for _, e in self.board.events(bmark) if e.get("evt") == "fb" and e.get("step") is not None
                   and e.get("pattern") not in ("pending",)], "urgency 1 played feedback")
        notes.append("u1 toast")

        bmark = self.board.mark()
        self.send({"type": "notify", "event": "build_failed", "mood": "sad", "detail": "2 errors", "urgency": 2,
                   "source": "ci"})
        self.wait_toast("ci: build failed: 2 errors", bmark)
        self.wait_board(lambda e: e.get("evt") == "fb" and e.get("pattern") == "negative", 2, bmark, "negative")
        bmark = self.board.mark()
        self.send({"type": "notify", "event": "deploy_complete", "mood": "happy", "urgency": 2})
        self.wait_board(lambda e: e.get("evt") == "fb" and e.get("pattern") == "positive", 2, bmark, "positive")
        notes.append("u2 toast + negative/positive")

        bmark = self.board.mark()
        mark = self.mock.mark()
        self.send({"type": "notify", "event": "needs_input", "mood": "anxious", "detail": "Pick a branch",
                   "urgency": 3})
        self.wait_screen(lambda s: s.get("banner") == "Pick a branch", 3, "urgency 3 banner")
        self.wait_board(lambda e: e.get("evt") == "fb" and e.get("pattern") == "attention", 2, bmark, "attention")
        time.sleep(2.5)
        screen = self.screen()
        check(screen.get("banner") == "Pick a branch", "the banner did not stay")
        self.screenshot("toast-banner")
        self.press("reject", "long")
        self.wait_screen(lambda s: s.get("banner") is None, 3, "banner cleared by a button")
        time.sleep(0.5)
        check(not [e for e in self.mock.snapshot()[mark:] if frame_of(e, "set_mode")],
              "the press that cleared the banner also toggled the mode")
        notes.append("u3 banner until a button, press consumed")
        return "; ".join(notes)

    def step_mode(self):
        self.wait_pet()
        # Desk mode is a row of the quick menu (16b): ACTION hold, Next twice, APPROVE toggles it.
        self.press("action", "long")
        self.wait_screen(lambda s: (s.get("settings") or {}).get("list") == "quick", 3, "quick menu")
        self.press("action")
        self.press("action")
        for target, toast in (("desk", "At desk: on"), ("ask", "At desk: off")):
            bmark = self.board.mark()
            mark = self.mock.mark()
            self.press("approve")
            self.wait_mock_frame("set_mode", lambda f: f.get("mode") == target, 3, mark, f"set_mode {target}")
            self.wait_toast(toast, bmark)
            self.wait_screen(lambda s: s["statusBar"]["mode"] == target, 3, f"chip {target}")
        self.press("reject")
        self.wait_pet()
        return "the quick menu's Desk mode row toggled desk on and off through the mock's mode broadcast"

    def step_identify(self):
        bmark = self.board.mark()
        self.send({"type": "identify", "durationMs": 3000})
        screen = self.wait_screen(lambda s: s["id"] == "identify", 3, "identify screen")
        check(not screen["statusBar"]["visible"], "status bar visible on identify")
        check(any(t for t in screen["texts"]), "identify shows no name")
        self.wait_board(lambda e: e.get("evt") == "fb" and e.get("pattern") == "identify", 2, bmark, "identify fb")
        started = time.monotonic()
        self.wait_pet(6)
        took = time.monotonic() - started
        return f"identify showed {screen['texts']} and returned to pet after about {took + 0.5:.1f} s"

    # ---- phase 2: buttons, decision menu, receipts ----

    def decide_frame(self, rid, choice, mark, what):
        _, frame = self.wait_mock_frame("decide", lambda f: f.get("id") == rid, 5, mark, what)
        check(frame.get("choice") == choice, f"decide choice {frame.get('choice')!r}, expected {choice}")
        return frame

    def step_menu_rows(self):
        cases = (("deny_ask_why", "Denied \u00b7 Claude will explain why"),
                 ("deny_stop", "Denied \u00b7 Claude stopped"))
        seen = []
        for row, receipt in cases:
            rid, _ = self.permission(risk="med", cmd="pnpm run build", desc="Build the packages")
            self.wait_approval(rid)
            self.open_menu()
            self.menu_to(row)
            mark = self.mock.mark()
            self.press("approve")
            self.decide_frame(rid, row, mark, f"decide {row}")
            screen = self.wait_screen(lambda s: (s.get("request") or {}).get("sent") is True, 3, "sent state")
            check(screen["request"]["view"] == "card", f"after a menu choice: {screen['request']}")
            bmark = self.board.mark()
            self.dismiss(rid, "answered", outcome="deny", choice=row)
            self.wait_receipt(receipt, bmark)
            self.wait_pet()
            seen.append(f"{row} -> decide -> '{receipt}'")
        return "; ".join(seen)

    def step_session_grant(self):
        grant = {"rule": "pnpm test", "match": "prefix"}
        rid, _ = self.permission(risk="low", cmd="pnpm test --filter server", desc="Run the server tests", grant=grant)
        self.wait_approval(rid)
        screen = self.open_menu()
        req = screen["request"]
        check(req["rows"] == ["terminal", "session", "deny_ask_why", "deny_stop"], f"rows {req['rows']}")
        check(req["cursor"] == 0 and req["session"] == "ready", f"menu opens on {req}")
        screen = self.menu_to("session")
        check(f"pnpm test {ELLIPSIS}" in screen["texts"] and "Starts like this, until Claude exits." in screen["texts"],
              f"session row texts {screen['texts']}")
        check(((screen.get("tabs") or {}).get("approve") or {}).get("text") == "Hold: Allow", f"tabs {screen['tabs']}")
        self.screenshot("menu-session")
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.press("approve")
        self.wait_board(lambda e: e.get("evt") == "nudge" and e.get("btn") == "approve", 3, bmark, "nudge")
        self.no_mock_frame(["decide", "permission_response"], rid, 0.8, mark)
        self.press("approve", "long")
        self.decide_frame(rid, "allow_session", mark, "decide allow_session")
        bmark = self.board.mark()
        self.dismiss(rid, "answered", outcome="allow", choice="allow_session")
        self.wait_receipt(f"Allowed \u00b7 pnpm test {ELLIPSIS} for this session", bmark)
        self.wait_pet()
        return "menu opens on terminal; session row amber with the rule; click nudges; hold -> decide allow_session"

    def step_session_locked(self):
        cmd = "\n".join(f"pnpm test step {i:02d}" for i in range(5))
        rid, _ = self.permission(risk="low", cmd=cmd, grant={"rule": "pnpm test", "match": "prefix"})
        self.wait_approval(rid)
        screen = self.wait_armed()
        check(screen["request"]["allow"] == "inactive" and screen["request"]["pages"] == 2, f"card {screen['request']}")
        mark = self.mock.mark()
        self.press("approve")
        self.no_mock_frame(["permission_response"], rid, 0.8, mark)
        self.open_menu()
        screen = self.menu_to("session")
        check(screen["request"]["session"] == "locked" and "Read the whole command first" in screen["texts"],
              f"locked row: {screen['request']} {screen['texts']}")
        self.press("approve", "long")
        self.no_mock_frame(["decide", "permission_response"], rid, 1.0, mark)
        self.press("reject")
        self.wait_screen(lambda s: (s.get("request") or {}).get("view") == "card", 3, "back to the card")
        self.press("action")
        self.wait_screen(lambda s: (s.get("request") or {}).get("page") == 2, 3, "page 2")
        self.open_menu()
        screen = self.menu_to("session")
        check(screen["request"]["session"] == "ready", f"after every page: {screen['request']}")
        self.press("approve", "long")
        self.decide_frame(rid, "allow_session", mark, "decide after reading")
        self.dismiss(rid, "answered", choice="allow_session")
        self.wait_pet()
        return "allow inactive and session row locked until page 2 was shown; then the hold granted the session"

    def step_read_before_yes(self):
        cmd = "\n".join(f"echo part {i:02d}" for i in range(7))
        rid, _ = self.permission(risk="low", cmd=cmd)
        self.wait_approval(rid)
        self.wait_armed()
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.press("approve")
        self.wait_board(lambda e: e.get("evt") == "card" and e.get("op") == "shake", 3, bmark, "shake")
        self.press("action")
        self.press("approve")
        self.no_mock_frame(["permission_response"], rid, 0.8, mark)
        self.press("action")
        screen = self.wait_screen(lambda s: (s.get("request") or {}).get("allow") == "click", 3, "allow active")
        check(screen["request"]["seen"] == 3, f"seen {screen['request']}")
        self.answer_and_confirm(rid, "approve", "press", True)
        self.wait_pet()
        return "three pages: allow shakes until page 3 was shown, then allows"

    def step_cut(self):
        rid, _ = self.permission(risk="low", cmd="x" * 600, cut=True, grant={"rule": "x", "match": "exact"})
        screen = self.wait_approval(rid)
        screen = self.wait_armed()
        req = screen["request"]
        check(req["cut"] and req["allow"] == "none", f"cut card {req}")
        check(not ((screen.get("tabs") or {}).get("approve") or {}).get("text"), f"tabs {screen.get('tabs')}")
        mark = self.mock.mark()
        self.press("approve")
        self.press("approve", "long")
        self.no_mock_frame(["permission_response", "decide"], rid, 0.5, mark)
        screen = self.open_menu()
        check(screen["request"]["rows"] == ["terminal", "deny_ask_why", "deny_stop"], f"rows {screen['request']}")
        self.press("reject")
        self.answer_and_confirm(rid, "reject", "press", False)
        self.wait_pet()
        return "cut request: no Allow tab, approve sends nothing, no session row; deny works"

    def step_not_allowed(self):
        rid, _ = self.permission(risk="low", cmd="pnpm lint")
        self.wait_approval(rid)
        mark = self.mock.mark()
        self.press("approve")
        self.wait_mock_frame("permission_response", lambda f: f.get("id") == rid, 5, mark, "response")
        bmark = self.board.mark()
        self.send({"type": "error", "code": "NOT_ALLOWED", "message": "cut", "id": rid})
        self.wait_toast("Not allowed from this device", bmark)
        screen = self.wait_screen(lambda s: (s.get("request") or {}).get("sent") is False, 3, "unsent card")
        check(((screen.get("tabs") or {}).get("approve") or {}).get("text") == "Allow", f"tabs {screen.get('tabs')}")
        self.answer_and_confirm(rid, "reject", "press", False)
        self.wait_pet()
        return "error NOT_ALLOWED -> toast, card back to unsent with its tabs"

    def step_hold_cancel(self):
        rid, _ = self.permission(risk="high", cmd="git push --force origin master", reason="Force push")
        self.wait_approval(rid)
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.press("approve", "hold 1100")
        self.wait_board(lambda e: e.get("evt") == "btn" and e.get("kind") == "cancelled", 3, bmark, "cancelled")
        self.wait_board(lambda e: e.get("evt") == "nudge", 3, bmark, "nudge after the cancel")
        self.no_mock_frame(["permission_response"], rid, 0.8, mark)
        self.press("approve", "hold 1300")
        _, frame = self.wait_mock_frame("permission_response", lambda f: f.get("id") == rid, 5, mark, "response")
        check(frame.get("granted") is True, f"frame {frame}")
        self.dismiss(rid, "answered")
        self.wait_pet()
        return "release at 1100 ms cancelled (nudge, nothing sent); 1300 ms allowed"

    def step_arming(self):
        mark = self.mock.mark()
        bmark = self.board.mark()
        rid, _ = self.permission(risk="low", cmd="pnpm format")
        self.wait_board(lambda e: e.get("evt") == "screen" and e.get("id") == "approval", 3, bmark, "card shown")
        self.press("approve", armed=False)
        self.no_mock_frame(["permission_response"], rid, 0.8, mark)
        clicks = [e for _, e in self.board.events(bmark) if e.get("evt") == "btn"]
        check(clicks and all(e.get("swallowed") for e in clicks), f"press during the arming delay: {clicks}")
        self.dismiss(rid, "cancelled")
        self.wait_pet()

        # A press that began on home before the card appeared is swallowed to its end.
        rid2 = self.new_id()
        bmark = self.board.mark()
        timer = threading.Timer(0.3, lambda: self.permission(rid=rid2, risk="low", cmd="pnpm lint"))
        timer.start()
        self.press("approve", "hold 2000", armed=False)
        timer.join()
        self.no_mock_frame(["permission_response"], rid2, 0.8, mark)
        outs = [e for _, e in self.board.events(bmark) if e.get("evt") == "btn"]
        check(outs and all(e.get("swallowed") for e in outs), f"press that began before the card: {outs}")
        self.dismiss(rid2, "cancelled")
        self.wait_pet()

        # A commit hold whose card closes under the finger never counts for the next card.
        first, _ = self.permission(risk="high", cmd="git push -f origin a")
        second, _ = self.permission(risk="high", cmd="git push -f origin b")
        self.wait_approval(first)
        self.wait_armed()
        bmark = self.board.mark()
        timer = threading.Timer(0.6, lambda: self.dismiss(first, "cancelled"))
        timer.start()
        self.press("approve", "hold 2500")
        timer.join()
        self.no_mock_frame(["permission_response"], second, 0.8, mark)
        commits = [e for _, e in self.board.events(bmark) if e.get("evt") == "btn" and e.get("kind") == "commit"]
        check(commits and all(e.get("swallowed") for e in commits), f"commit after the card closed: {commits}")
        self.dismiss(second, "cancelled")
        self.wait_pet()
        return ("a click during the arming delay, a hold that began on home and a hold whose card closed under "
                "the finger were all swallowed; nothing sent")

    def step_timeout_during_hold(self):
        rid, _ = self.permission(risk="high", cmd="git reset --hard", timeout=3000)
        self.wait_approval(rid)
        self.wait_armed()
        # The hold starts with less time left than it needs to commit.
        self.wait_screen(lambda s: (s.get("request") or {}).get("remainingMs", 9999) < 900, 3, "under 0.9 s left")
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.press("approve", "hold 2000")
        self.wait_receipt("Time ran out \u00b7 Sent to terminal", bmark, timeout=3)
        self.closed[rid] = time.time()
        self.no_mock_frame(["permission_response"], rid, 0.5, mark)
        self.wait_pet()
        return "the card ran out during a hold: no allow, receipt shown"

    def step_queue_next(self):
        ids = [self.permission(cmd=f"echo next {i}")[0] for i in range(2)]
        self.wait_approval(ids[0])
        self.wait_armed()
        mark = self.mock.mark()
        self.press("reject")
        self.wait_mock_frame("permission_response", lambda f: f.get("id") == ids[0], 5, mark, "deny")
        bmark = self.board.mark()
        self.dismiss(ids[0], "answered", outcome="deny")
        self.wait_board(lambda e: e.get("evt") == "receipt" and e.get("strip") is True, 3, bmark, "receipt strip")
        screen = self.wait_approval(ids[1])
        check(screen.get("strip") == "Denied \u00b7 next request" and not screen["request"]["armed"],
              f"strip {screen.get('strip')} armed {screen['request']['armed']}")
        self.screenshot("queue-next")
        self.wait_board(lambda e: e.get("evt") == "fb" and e.get("pattern") == "next", 2, bmark, "next haptic")
        started = time.monotonic()
        self.wait_armed()
        armed_after = time.monotonic() - started
        check(armed_after >= 0.4, f"armed after {armed_after:.2f} s")
        self.dismiss(ids[1], "cancelled")
        self.wait_pet()
        return f"strip 'Denied \u00b7 next request', next haptic, card armed after ~{armed_after + 0.3:.1f} s"

    def step_phase1_server(self):
        self.mock.ctl("caps none")
        self.mock.ctl("drop")
        try:
            self.board.wait_state(lambda s: not is_registered(s), 10, "link dropped")
            self.board.wait_state(is_registered, 30, "re-registration without caps")
            rid, _ = self.permission(details="Run a harmless command\n$ echo ok", summary="echo ok")
            self.wait_approval(rid)
            screen = self.open_menu()
            check(screen["request"]["rows"] == ["terminal"] and not screen["request"]["decide"],
                  f"phase-1 menu {screen['request']}")
            mark = self.mock.mark()
            self.press("approve")
            self.wait_mock_frame("permission_defer", lambda f: f.get("id") == rid, 5, mark, "defer")
            self.dismiss(rid, "released")
            self.wait_pet()
        finally:
            self.mock.ctl(f"caps {SERVER_CAPS}")
            self.mock.ctl("drop")
            self.board.wait_state(lambda s: not is_registered(s), 10, "link dropped again")
            self.board.wait_state(is_registered, 30, "re-registration with decide")
            deadline = time.monotonic() + 5
            while self.mock.ctl("status").get("registered") != 1 and time.monotonic() < deadline:
                time.sleep(0.2)
        return "without decide in register_ack: phase-1 fields shown, menu has only 'Send to terminal'"

    def step_never_answered_closed(self):
        late = []
        for event in self.mock.snapshot():
            for kind in ("permission_response", "permission_defer", "decide", "question_response"):
                frame = frame_of(event, kind)
                if frame and frame.get("id") in self.closed and event["t"] > self.closed[frame["id"]]:
                    late.append((kind, frame["id"]))
        check(not late, f"responses for closed ids: {late}")
        return f"no response for any of {len(self.closed)} dismissed or expired ids"

    def step_restore(self):
        self.mock.stop()
        if self.original is None:
            return "nothing was changed"
        if self.original["paired"]:
            self.cmd("pair-restore")
        else:
            self.cmd("reset-pairing")
            if self.board.state()["server"] != self.original["server"]:
                self.cmd(f"server {self.original['server']}")
        if self.brightness is not None:
            self.cmd(f"set brightness {self.brightness}")
        if self.haptic is not None:
            self.cmd(f"set haptic {self.haptic}")
        state = self.board.state()
        for key in ("server", "serverSource", "paired", "wifiConfigured"):
            check(state[key] == self.original[key], f"{key} is {state[key]!r}, was {self.original[key]!r}")
        check(state["settings"]["brightness"] == self.brightness and state["settings"]["haptic"] == self.haptic,
              f"settings not restored: {state['settings']}")
        check(state["link"]["ssid"] == self.original["ssid"], "the WiFi network changed")
        return f"server={state['server']} source={state['serverSource']} paired={state['paired']}"

    # ---- questions and plans (protocol 14.4-14.6) ----

    def ask(self, questions, rid=None, timeout=30000, frames=None):
        """questions: dicts with text, options [(label, desc)], header (None: no header), multi. Sent back to back."""
        rid = rid or self.new_id()
        burst = []
        for index, q in enumerate(questions):
            frame = {"type": "question", "id": rid, "index": index, "count": len(questions), "text": q["text"],
                     "multi": q.get("multi", False),
                     "options": [{"label": label, "desc": desc} if desc else {"label": label}
                                 for label, desc in q["options"]],
                     "sid": "3fa9c1", "project": "devotchi", "timeout": timeout}
            if q.get("header") is not None:
                frame["header"] = q["header"]
            burst.append(frame)
        if frames is not None:
            burst = [burst[i] for i in frames]
        reply = self.mock.ctl("send-burst " + json.dumps(burst, separators=(",", ":")))
        check(reply.get("sent") == 1, f"mock sent the burst to {reply.get('sent')} sockets, expected 1")
        if rid not in self.sent_ids:
            self.sent_ids.append(rid)
        return rid

    def plan(self, steps, title="Add question cards to the device", more=0, cut=False, timeout=30000):
        rid = self.new_id()
        frame = {"type": "plan", "id": rid, "title": title, "steps": steps, "more": more, "sid": "3fa9c1",
                 "project": "devotchi", "timeout": timeout}
        if cut:
            frame["cut"] = True
        self.send(frame)
        self.sent_ids.append(rid)
        return rid

    @staticmethod
    def simple(text, labels, header="Pick", multi=False, descs=None):
        descs = descs or [None] * len(labels)
        return {"text": text, "header": header, "multi": multi, "options": list(zip(labels, descs))}

    def wait_request(self, screen_id, rid, timeout=5, **expect):
        def ok(s):
            req = s.get("request") or {}
            return s["id"] == screen_id and req.get("id") == rid and all(req.get(k) == v for k, v in expect.items())
        return self.wait_screen(ok, timeout, f"{screen_id} {rid} {expect}")

    def response(self, rid, mark, what="question_response"):
        return self.wait_mock_frame("question_response", lambda f: f.get("id") == rid, 5, mark, what)[1]

    def close_ask(self, rid, receipt, choice="answered", outcome="allow"):
        bmark = self.board.mark()
        self.dismiss(rid, "answered", outcome=outcome, choice=choice)
        self.wait_receipt(receipt, bmark)
        self.wait_pet()

    def choose(self, opt):
        """On a question card: move the cursor to row opt (it wraps), then APPROVE."""
        screen = self.wait_armed()
        for _ in range(6):
            req = screen["request"]
            if req["opt"] == opt:
                break
            self.press("action")
            screen = self.screen()
        check(screen["request"]["opt"] == opt, f"cursor stuck: {screen['request']}")
        self.press("approve")

    def step_q_single(self):
        q = self.simple("Which framework should the dashboard use?", ["React", "Vue", "Svelte"], header="Framework",
                        descs=["Component library", "Progressive framework", None])
        rid = self.ask([q])
        screen = self.wait_request("question", rid, view="card", questions=1, options=3)
        check("FRAMEWORK" in screen["texts"] and "Which framework should the dashboard use?" in screen["texts"],
              f"texts {screen['texts']}")
        check(tab(screen, "reject") == "Terminal", f"tabs {screen['tabs']}")
        mark = self.mock.mark()
        # A press during the arming delay is swallowed: nothing goes out.
        if not screen["request"]["armed"]:
            self.press("approve", armed=False)
        self.no_mock_frame(["question_response"], rid, 0.6, mark)
        self.choose(1)
        frame = self.response(rid, mark)
        check(frame["answers"] == [[1]], f"answers {frame['answers']}")
        self.wait_screen(lambda s: (s.get("request") or {}).get("sent") is True, 3, "sent state")
        self.close_ask(rid, f"Answers sent {MIDDOT} Framework: Vue")
        return "one question: APPROVE on option 2 sent [[1]] at once; receipt names header and label"

    def step_q_no_header(self):
        q = self.simple("Ship it now?", ["Yes", "Not yet"], header=None)
        rid = self.ask([q])
        screen = self.wait_request("question", rid)
        check("Ship it now?" in screen["texts"] and not [t for t in screen["texts"] if t.isupper()],
              f"a caps header is shown: {screen['texts']}")
        mark = self.mock.mark()
        self.choose(0)
        check(self.response(rid, mark)["answers"] == [[0]], "answers")
        self.close_ask(rid, f"Answers sent {MIDDOT} Yes")
        return "question without header: chip alone, answer [[0]], receipt 'Answers sent \u00b7 Yes'"

    def step_q_review_back(self):
        qs = [self.simple("Where should paired devices be stored?", ["SQLite", "Postgres"], header="Storage"),
              self.simple("How should the dashboard authenticate?", ["Bearer token", "Session cookie", "OAuth"],
                          header="Auth method")]
        rid = self.ask(qs)
        self.wait_request("question", rid, question=1, questions=2)
        mark = self.mock.mark()
        self.choose(1)
        self.wait_request("question", rid, question=2)
        self.choose(2)
        screen = self.wait_request("question", rid, view="review")
        check("Postgres" in screen["texts"] and "OAuth" in screen["texts"] and "SEND 2 ANSWERS?" in screen["texts"],
              f"review texts {screen['texts']}")
        self.no_mock_frame(["question_response"], rid, 0.5, mark)
        self.press("reject")
        screen = self.wait_request("question", rid, view="card", question=2)
        check(screen["request"]["opt"] == 2 and screen["request"]["done"] == 3, f"back keeps: {screen['request']}")
        self.press("reject")
        screen = self.wait_request("question", rid, view="card", question=1)
        check(screen["request"]["opt"] == 1 and tab(screen, "reject") == "Terminal",
              f"first question again: {screen['request']} {screen['tabs']}")
        self.choose(0)
        self.wait_request("question", rid, question=2)
        self.choose(2)
        self.wait_request("question", rid, view="review")
        self.no_mock_frame(["question_response"], rid, 0.3, mark)
        self.press("approve")
        frame = self.response(rid, mark)
        check(frame["answers"] == [[0], [2]], f"answers {frame['answers']}")
        self.close_ask(rid, f"Answers sent {MIDDOT} Storage: SQLite {MIDDOT} Auth method: OAuth")
        return "two questions: review, Back twice keeps answers and focus, changed answer; [[0],[2]] only after Send"

    def step_q_four(self):
        long_desc = "d" * 190
        qs = [{"text": f"Question number {i} of four, with long options?" + " pad" * 60, "header": f"Part {i}",
               "options": [(f"Option {i}.{o} " + "l" * 60, long_desc) for o in range(4)]} for i in range(4)]
        before = self.board.state()
        rid = self.ask(qs)
        self.wait_request("question", rid, questions=4, timeout=6)
        after = self.board.state()
        check(after["link"]["rxDropped"] == before["link"]["rxDropped"], "frames dropped on the WebSocket")
        check(after.get("eventsDropped") == before.get("eventsDropped"), "app events dropped")
        mark = self.mock.mark()
        for i in range(4):
            screen = self.wait_request("question", rid, question=i + 1)
            if screen["request"]["view"] == "read":
                while self.screen()["request"]["view"] == "read":
                    self.press("action")
            self.choose(3 - i)
        self.wait_request("question", rid, view="review")
        self.press("reject")
        self.wait_request("question", rid, question=4, view="card")
        self.press("approve")
        self.wait_request("question", rid, view="review")
        self.press("approve")
        frame = self.response(rid, mark)
        check(frame["answers"] == [[3], [2], [1], [0]], f"answers {frame['answers']}")
        bmark = self.board.mark()
        self.dismiss(rid, "answered", choice="answered")
        receipt = self.wait_board(lambda e: e.get("evt") == "receipt", 5, bmark, "receipt")
        check(receipt["text"].startswith(f"Answers sent {MIDDOT} Part 0: Option 0.3"), f"receipt {receipt['text']}")
        self.wait_pet()
        return "four ~2 kB frames back to back: none dropped; read pages; answers [[3],[2],[1],[0]] in order"

    def step_q_multi(self):
        q = self.simple("What should this change include?", ["Unit tests", "End-to-end tests", "Docs"],
                        header="Deliver", multi=True)
        rid = self.ask([q])
        screen = self.wait_request("question", rid, multi=True)
        check("None of these" in screen["texts"], f"send row {screen['texts']}")
        mark = self.mock.mark()
        self.choose(0)
        self.wait_screen(lambda s: (s.get("request") or {}).get("mask") == 1, 3, "first tick")
        self.choose(2)
        screen = self.wait_screen(lambda s: (s.get("request") or {}).get("mask") == 5, 3, "second tick")
        check("Send 2 selected" in screen["texts"], f"send row {screen['texts']}")
        self.no_mock_frame(["question_response"], rid, 0.3, mark)
        self.choose(3)
        check(self.response(rid, mark)["answers"] == [[0, 2]], "answers")
        self.close_ask(rid, f"Answers sent {MIDDOT} Deliver: Unit tests, Docs")
        rid = self.ask([q])
        self.wait_request("question", rid, multi=True)
        mark = self.mock.mark()
        self.choose(3)
        check(self.response(rid, mark)["answers"] == [[]], "none of these")
        self.close_ask(rid, f"Answers sent {MIDDOT} Deliver: None of these")
        return "multi-select: ticks [[0,2]] on 'Send 2 selected'; nothing ticked sends [[]] ('None of these')"

    def step_q_read(self):
        text = ("The devices table gained a room_id column, so the schema changed. How should existing rooms and "
                "their paired devices be migrated when the server starts? Think about backups and about the "
                "people who run the server on a small board with little storage, and about rollbacks.")
        rid = self.ask([self.simple(text, ["Copy", "In place", "Fresh"], header="Migration")])
        screen = self.wait_request("question", rid, view="read")
        check(not tab(screen, "approve"), f"tabs {screen['tabs']}")
        check("3 options follow" in " ".join(screen["texts"]) and screen["request"]["pages"] >= 2,
              f"read page {screen['texts']} {screen['request']}")
        mark = self.mock.mark()
        self.press("approve", armed=False)
        pages = screen["request"]["pages"]
        for page in range(2, pages + 1):
            self.press("action")
            self.wait_request("question", rid, page=page)
        check(tab(self.screen(), "action").startswith("Options"), "last page tab")
        self.press("action")
        self.wait_request("question", rid, view="card")
        self.no_mock_frame(["question_response"], rid, 0.2, mark)
        self.open_ask_menu()
        self.menu_row("read_again")
        self.press("approve")
        self.wait_request("question", rid, view="read", page=1)
        self.press("reject")
        self.wait_mock_frame("permission_defer", lambda f: f.get("id") == rid, 5, mark, "defer from the read page")
        bmark = self.board.mark()
        self.dismiss(rid, "released")
        self.wait_receipt("Moved to terminal", bmark)
        self.wait_pet()
        return f"long question opens on a read page ({pages} pages, no APPROVE), Options, read again, Terminal"

    def open_ask_menu(self):
        self.press("action", "long")
        return self.wait_screen(lambda s: (s.get("request") or {}).get("view") == "menu", 3, "menu")

    def menu_row(self, row):
        screen = self.wait_armed()
        for _ in range(4):
            req = screen["request"]
            if req["rows"][req["cursor"]] == row:
                return screen
            self.press("action")
            screen = self.screen()
        raise StepFailed(f"row {row} not reached: {screen['request']}")

    def step_q_menu(self):
        qs = [self.simple("First?", ["A", "B"], header="One"), self.simple("Second?", ["C", "D"], header="Two"),
              self.simple("Third?", ["E", "F"], header="Three")]
        rid = self.ask(qs)
        self.wait_request("question", rid)
        mark = self.mock.mark()
        self.choose(1)
        self.wait_request("question", rid, question=2)
        screen = self.open_ask_menu()
        check(screen["request"]["rows"] == ["terminal", "read_again", "let_claude", "decline"] and
              screen["request"]["cursor"] == 0, f"question menu {screen['request']}")
        check("Answer in terminal" in screen["texts"], f"texts {screen['texts']}")
        self.press("reject")
        self.wait_request("question", rid, view="card", question=2)
        self.open_ask_menu()
        self.menu_row("let_claude")
        self.press("approve")
        frame = self.response(rid, mark)
        check(frame["answers"] == [[1], None, None], f"let Claude decide: {frame['answers']}")
        self.close_ask(rid, f"Answers sent {MIDDOT} One: B {MIDDOT} Two: No preference {MIDDOT} Three: No preference")
        rid = self.ask(qs[:1])
        self.wait_request("question", rid)
        mark = self.mock.mark()
        self.open_ask_menu()
        self.menu_row("decline")
        self.press("approve")
        self.decide_frame(rid, "decline", mark, "decide decline")
        self.close_ask(rid, "Declined", choice="decline", outcome="deny")
        return "menu rows; Back; Let Claude decide -> [[1],null,null]; Decline -> decide decline"

    def step_plan_approve(self):
        rid = self.plan(["Widen the hook reply type", "Send questions one at a time", "New question screen"])
        screen = self.wait_request("plan", rid, allow="click", steps=3)
        check("Add question cards to the device" in screen["texts"] and tab(screen, "reject") == "Revise",
              f"plan card {screen['texts']} {screen['tabs']}")
        mark = self.mock.mark()
        self.press("approve")
        self.decide_frame(rid, "approve", mark, "decide approve")
        self.close_ask(rid, f"Plan approved {MIDDOT} you approve edits", choice="approve")
        rid = self.plan(["One step"])
        self.wait_request("plan", rid)
        mark = self.mock.mark()
        self.press("reject")
        self.decide_frame(rid, "revise", mark, "decide revise")
        self.close_ask(rid, "Sent back for changes", choice="revise", outcome="deny")
        return "complete plan: Approve -> decide approve; Revise -> decide revise; receipts"

    def step_plan_accept_edits(self):
        rid = self.plan([f"Step {i}" for i in range(6)])
        screen = self.wait_request("plan", rid, allow="inactive", pages=2)
        screen = self.open_ask_menu()
        check(screen["request"]["rows"] == ["terminal", "accept_edits", "deny_stop"], f"rows {screen['request']}")
        self.menu_row("accept_edits")
        check(self.screen()["request"]["session"] == "locked", "edits row locked before page 2")
        mark = self.mock.mark()
        self.press("approve", "long")
        self.no_mock_frame(["decide"], rid, 0.5, mark)
        self.press("reject")
        self.wait_request("plan", rid, view="card")
        self.press("action")
        self.wait_request("plan", rid, page=2, allow="click")
        self.open_ask_menu()
        screen = self.menu_row("accept_edits")
        check(screen["request"]["session"] == "ready" and tab(screen, "approve") == "Hold: Approve",
              f"ready row {screen['request']} {screen['tabs']}")
        bmark = self.board.mark()
        self.press("approve")
        self.wait_board(lambda e: e.get("evt") == "nudge" and e.get("text") == "Hold to approve", 3, bmark, "nudge")
        self.no_mock_frame(["decide"], rid, 0.5, mark)
        self.press("approve", "long")
        self.decide_frame(rid, "approve_accept_edits", mark, "decide approve_accept_edits")
        self.close_ask(rid, f"Plan approved {MIDDOT} edits accepted", choice="approve_accept_edits")
        return "accept-edits row locked until every page was read; click nudges; hold -> approve_accept_edits"

    def step_plan_cut(self):
        rid = self.plan([f"Step {i}" for i in range(6)], cut=True)
        screen = self.wait_request("plan", rid, cut=True)
        check(f"Shortened {MIDDOT} full plan in the terminal" in screen["texts"], f"notice {screen['texts']}")
        screen = self.open_ask_menu()
        check(screen["request"]["rows"] == ["terminal", "deny_stop"], f"cut plan rows {screen['request']['rows']}")
        self.press("reject")
        self.wait_request("plan", rid, view="card")
        self.press("action")
        screen = self.wait_request("plan", rid, page=2, allow="click")
        check(f"Shortened {MIDDOT} full plan in the terminal" in screen["texts"], "notice on page 2")
        mark = self.mock.mark()
        self.press("approve")
        self.decide_frame(rid, "approve", mark, "approve on a cut plan")
        self.close_ask(rid, f"Plan approved {MIDDOT} you approve edits", choice="approve")
        return "cut plan: notice on every page, no accept-edits row, Approve works"

    def step_plan_more(self):
        rid = self.plan([f"Step {i}" for i in range(12)], more=3, cut=True)
        screen = self.wait_request("plan", rid, allow="none", more=3)
        check(f"+3 more steps {MIDDOT} read it in the terminal" in screen["texts"], f"notice {screen['texts']}")
        check(not tab(screen, "approve"), f"approve tab {screen['tabs']}")
        mark = self.mock.mark()
        for _ in range(2):
            self.press("action")
        self.press("approve", armed=False)
        self.no_mock_frame(["decide"], rid, 0.5, mark)
        screen = self.open_ask_menu()
        check(screen["request"]["rows"] == ["terminal", "deny_stop"], f"rows {screen['request']['rows']}")
        self.menu_row("deny_stop")
        self.press("approve")
        self.decide_frame(rid, "deny_stop", mark, "deny_stop")
        self.close_ask(rid, f"Denied {MIDDOT} Claude stopped", choice="deny_stop", outcome="deny")
        return "more > 0: notice, no Approve tab, approve sends nothing; Deny and stop works"

    def step_plan_not_allowed(self):
        rid = self.plan(["One", "Two"])
        self.wait_request("plan", rid)
        mark = self.mock.mark()
        self.press("approve")
        self.decide_frame(rid, "approve", mark, "approve")
        bmark = self.board.mark()
        self.send({"type": "error", "code": "NOT_ALLOWED", "message": "cut", "id": rid})
        self.wait_toast("Not allowed from this device", bmark)
        screen = self.wait_screen(lambda s: (s.get("request") or {}).get("sent") is False, 3, "unsent plan")
        check(tab(screen, "approve") == "Approve", f"tabs {screen['tabs']}")
        mark = self.mock.mark()
        self.press("reject")
        self.decide_frame(rid, "revise", mark, "revise after NOT_ALLOWED")
        self.close_ask(rid, "Sent back for changes", choice="revise", outcome="deny")
        return "error NOT_ALLOWED -> toast, plan card back with its tabs, revise works"

    def step_ask_extend(self):
        rid = self.ask([self.simple("Keep it alive?", ["Yes", "No"])], timeout=20000)
        self.wait_request("question", rid)
        self.wait_armed()
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.press("action")
        self.wait_mock_frame("extend", lambda f: f.get("id") == rid, 3, mark, "extend")
        self.wait_board(lambda e: e.get("evt") == "deadline" and e.get("id") == rid, 3, bmark, "deadline applied")
        left = self.screen()["request"]["remainingMs"]
        check(left > 55000, f"remaining after the deadline {left} ms")
        self.press("action")
        time.sleep(0.5)
        check(len(self.frames(mark, ["extend"], rid)) == 1, "a second extend within 5 s / above 55 s")
        first = time.monotonic()
        self.send({"type": "deadline", "id": rid, "timeout": 9000})
        self.wait_screen(lambda s: (s.get("request") or {}).get("remainingMs", 99999) < 10000, 3, "shorter deadline")
        self.send({"type": "deadline", "id": "f" * 32, "timeout": 8000})
        time.sleep(max(0.0, first + 5.2 - time.monotonic()))
        mark2 = self.mock.mark()
        self.press("action")
        self.wait_mock_frame("extend", lambda f: f.get("id") == rid, 3, mark2, "extend after 5 s")
        self.wait_screen(lambda s: (s.get("request") or {}).get("remainingMs", 0) > 55000, 3, "extended again")
        self.dismiss(rid, "cancelled")
        self.wait_pet()
        return "press -> extend -> deadline 60 s applied; no second extend at once; shorter deadline applied"

    def step_ask_timeout(self):
        rid = self.ask([self.simple("Too slow?", ["Yes", "No"])], timeout=3000)
        self.wait_request("question", rid)
        mark = self.mock.mark()
        bmark = self.board.mark()
        self.wait_receipt(f"Time ran out {MIDDOT} Sent to terminal", bmark, timeout=6)
        self.closed[rid] = time.time()
        self.wait_pet()
        self.no_mock_frame(["question_response", "decide", "permission_defer"], rid, 0.3, mark)
        return "untouched question timed out locally: receipt, nothing sent"

    def step_ask_dismiss_midway(self):
        qs = [self.simple("First?", ["A", "B"], header="One"), self.simple("Second?", ["C", "D"], header="Two")]
        rid = self.ask(qs)
        self.wait_request("question", rid)
        mark = self.mock.mark()
        self.choose(0)
        self.wait_request("question", rid, question=2)
        bmark = self.board.mark()
        self.dismiss(rid, "cancelled")
        self.wait_receipt("Answered in terminal", bmark)
        self.wait_pet()
        self.no_mock_frame(["question_response"], rid, 0.3, mark)
        return "dismiss after the first answer: receipt 'Answered in terminal', nothing sent"

    def step_ask_replay(self):
        qs = [self.simple("First?", ["A", "B"], header="One"), self.simple("Second?", ["C", "D"], header="Two")]
        rid = self.ask(qs)
        self.wait_request("question", rid)
        bmark = self.board.mark()
        self.ask(qs, rid=rid)
        self.wait_board(lambda e: e.get("evt") == "request" and e.get("id") == rid and e.get("reason") == "duplicate",
                        3, bmark, "replayed frames are duplicates")
        self.mock.ctl("drop")
        self.board.wait_state(lambda s: not is_registered(s), 10, "link dropped")
        self.board.wait_state(is_registered, 30, "re-registration")
        self.wait_pet(5)
        mark = self.mock.mark()
        self.ask(qs, rid=rid)
        self.wait_request("question", rid)
        self.choose(1)
        self.wait_request("question", rid, question=2)
        self.choose(0)
        self.wait_request("question", rid, view="review")
        self.press("approve")
        check(self.response(rid, mark)["answers"] == [[1], [0]], "answers after replay")
        self.close_ask(rid, f"Answers sent {MIDDOT} One: B {MIDDOT} Two: C")
        return "replayed frames are duplicates; after a reconnect the replay shows the question again and it answers"

    def step_ask_third(self):
        q = self.simple("Stored?", ["Yes", "No"])
        ids = [self.ask([q, q]), self.plan(["One"])]
        self.wait_screen(lambda s: (s.get("request") or {}).get("count") == 2, 5, "two stored")
        # COMMON budgets with two stored requests: internal heap low-water mark and task stacks.
        heap = self.board.state()["heap"]
        tasks = self.board.json_command("tasks")["tasks"]
        self.measurements["askBudgets"] = {"internalMin": heap["internalMin"],
                                           "stackFree": {t["name"]: t["free"] for t in tasks}}
        check(heap["internalMin"] > 40 * 1024, f"internal heap low-water mark {heap['internalMin']}")
        check(all(t["free"] >= 512 for t in tasks), f"a task stack under 512 bytes free: {tasks}")
        bmark = self.board.mark()
        mark = self.mock.mark()
        third = self.ask([q])
        self.wait_board(lambda e: e.get("evt") == "request" and e.get("id") == third and e.get("reason") == "full",
                        3, bmark, "third refused")
        partial = self.new_id()
        self.dismiss(ids[1], "cancelled")
        self.wait_screen(lambda s: (s.get("request") or {}).get("count") == 1, 5, "one stored")
        self.ask([q, q], rid=partial, frames=[0])
        self.wait_board(lambda e: e.get("evt") == "request" and e.get("id") == partial and e.get("op") == "remove"
                        and e.get("reason") == "incomplete", 4, bmark, "incomplete call dropped")
        self.closed[third] = time.time()
        self.closed[partial] = time.time()
        time.sleep(HEARTBEAT_S + 0.5)
        named = {i for _, held in self.holdings(mark) for i in held}
        check(third not in named and partial not in named and ids[0] in named, f"holding named {named}")
        self.dismiss(ids[0], "cancelled")
        self.wait_pet()
        return "third request with two stored: refused, never in holding; an incomplete call dropped after 2 s"

    # ---- driver ----

    def close_leftovers(self):
        """After a failed step: cancel what it left queued, so the next step starts on home."""
        try:
            for rid in [r for r in self.sent_ids if r not in self.closed]:
                self.dismiss(rid, "cancelled")
            self.wait_pet(8)
        except (StepFailed, ConsoleError, ConsoleTimeout):
            pass

    def run_step(self, name, function):
        started = time.monotonic()
        try:
            detail = function()
            ok = True
        except (StepFailed, ConsoleError, ConsoleTimeout) as e:
            detail = f"{type(e).__name__}: {e}"
            ok = False
            self.close_leftovers()
        self.results.append({"step": name, "ok": ok, "seconds": round(time.monotonic() - started, 1), "detail": detail})
        print(f"{'PASS' if ok else 'FAIL'} {name} ({time.monotonic() - started:.1f} s): {detail}", flush=True)
        return ok

    def run(self):
        steps = [
            ("allow", self.step_allow),
            ("deny", self.step_deny),
            ("high-risk", self.step_high_risk),
            ("defer", self.step_defer),
            ("menu-rows", self.step_menu_rows),
            ("session-grant", self.step_session_grant),
            ("session-locked", self.step_session_locked),
            ("read-before-yes", self.step_read_before_yes),
            ("cut", self.step_cut),
            ("not-allowed", self.step_not_allowed),
            ("hold-cancel", self.step_hold_cancel),
            ("arming", self.step_arming),
            ("timeout-during-hold", self.step_timeout_during_hold),
            ("queue-next", self.step_queue_next),
            ("burst", self.step_burst),
            ("overflow", self.step_overflow),
            ("dismiss-reasons", self.step_dismiss_reasons),
            ("error-with-id", self.step_error_with_id),
            ("local-expiry", self.step_local_expiry),
            ("link-loss-mock-only", self.step_link_loss),
            ("status-mood", self.step_status_mood),
            ("notify", self.step_notify),
            ("mode", self.step_mode),
            ("identify", self.step_identify),
            ("phase1-server", self.step_phase1_server),
            ("q-single", self.step_q_single),
            ("q-no-header", self.step_q_no_header),
            ("q-review-back", self.step_q_review_back),
            ("q-four", self.step_q_four),
            ("q-multi", self.step_q_multi),
            ("q-read", self.step_q_read),
            ("q-menu", self.step_q_menu),
            ("plan-approve", self.step_plan_approve),
            ("plan-accept-edits", self.step_plan_accept_edits),
            ("plan-cut", self.step_plan_cut),
            ("plan-more", self.step_plan_more),
            ("plan-not-allowed", self.step_plan_not_allowed),
            ("ask-extend", self.step_ask_extend),
            ("ask-timeout", self.step_ask_timeout),
            ("ask-dismiss-midway", self.step_ask_dismiss_midway),
            ("ask-replay", self.step_ask_replay),
            ("ask-third", self.step_ask_third),
        ]
        selected = self.args.steps.split(",") if self.args.steps else None
        ok = True
        try:
            self.board.open()
            self.board.wait_ready()
            ok = self.run_step("record", self.step_record) and self.run_step("claim", self.step_claim)
            for name, function in steps if ok else []:
                if selected is not None and name not in selected:
                    continue
                ok = self.run_step(name, function) and ok
            ok = self.run_step("never-answered-closed", self.step_never_answered_closed) and ok
        finally:
            ok = self.run_step("restore", self.step_restore) and ok
            self.mock.stop()
            self.board.drain()
            with open(os.path.join(self.args.out, "board.log"), "w", encoding="utf-8") as f:
                f.write("\n".join(text for _, text in self.board.lines) + "\n")
            self.board.close()
        with open(os.path.join(self.args.out, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"ok": ok, "steps": self.results, "measurements": self.measurements}, f, indent=2)
        print(f"{'OK' if ok else 'FAILED'}: results in {self.args.out}", flush=True)
        return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", default=DEFAULT_PORT, help="serial console of the board")
    parser.add_argument("--mock-port", type=int, default=18092, help="TCP port for mock_server.py (18090..18099)")
    parser.add_argument("--host", help="address of this machine as the board sees it (default: derived)")
    parser.add_argument("--out", default="/tmp/devotchi-e2e-flow", help="directory for logs, screenshots, result.json")
    parser.add_argument("--steps", help="comma-separated subset of steps (record, claim and restore always run)")
    parser.add_argument("--tls", nargs=2, metavar=("CERT", "KEY"), help="serve wss/https; needs a firmware build "
                        "with CONFIG_DEVOTCHI_TLS_EXTRA_CA trusting the certificate's CA")
    args = parser.parse_args(argv)
    if args.mock_port in FORBIDDEN_PORTS:
        parser.error(f"port {args.mock_port} belongs to the real server and dashboard")
    os.makedirs(args.out, exist_ok=True)
    return Run(args).run()


if __name__ == "__main__":
    sys.exit(main())
