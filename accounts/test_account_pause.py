"""Tests for L-280, pausing a Claude account: the paused set, the control's pause / resume /
drain, the auto switch leaving and emptying a paused account, the Cursor move limited to
one account, and the fallback, wake-up and warm-up skipping it. Nothing real is switched,
moved, woken or called: every side effect is mocked or pointed at a temp dir.

Run from the repository root:
    python3 -m unittest accounts/test_account_pause.py -v
"""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent))
import testsupport  # noqa: F401,E402  (synthetic accounts config, before any tool loads)

import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import accounts_config  # noqa: E402
ctl = load("cac_pause_t", "claude-account-control.py")
cas = ctl.cas
REAL_CURSOR_TABS_ON = cas.cursor_tabs_on
cca = load("cca_pause_t", "cursor-claude-account.py")
cwf = load("cwf_pause_t", "claude-with-fallback.py")

AT = dt.datetime(2026, 11, 24, 14, 0, tzinfo=dt.timezone.utc)
REAL_STATE = cas.STATE


def iso(h: float) -> str:
    return (AT + dt.timedelta(hours=h)).isoformat()


def rep(session: float, weekly: float) -> dict:
    return {"source": "live", "fetched_at": iso(-1 / 60),
            "session": {"percent": session, "resets_at": iso(2), "full": session >= 100, "locked": False},
            "weekly": {"percent": weekly, "resets_at": iso(100), "full": weekly >= 100, "locked": False}}


ROOMY = {"lt": rep(10, 20), "mt": rep(10, 30), "na": rep(10, 40)}


def summary(*outcomes) -> str:
    return "lines\nMOVE-SUMMARY " + json.dumps([{"name": f"t{i}", "session": f"s{i}", "outcome": o, "cut": False}
                                                for i, o in enumerate(outcomes)])


class PausedFile(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp(prefix="paused-")) / "cfg" / "claude-paused.json"

    def test_round_trip_and_missing_file(self):
        self.assertEqual(accounts_config.read_paused(self.path), {})
        accounts_config.write_paused({"mt": "2026-11-24T14:00:00+00:00"}, self.path)
        self.assertEqual(accounts_config.read_paused(self.path), {"mt": "2026-11-24T14:00:00+00:00"})

    def test_broken_file_pauses_nothing(self):
        self.path.parent.mkdir(parents=True)
        for text in ("not json", "[]", '{"paused": ["mt"]}', '{"paused": 3}'):
            self.path.write_text(text)
            self.assertEqual(accounts_config.read_paused(self.path), {}, text)

    def test_env_names_the_file(self):
        with mock.patch.dict(os.environ, {"CLAUDE_ACCOUNTS_PAUSED_FILE": str(self.path)}):
            self.assertEqual(accounts_config.paused_file_path(), self.path)

    def test_tests_never_read_the_real_file(self):
        self.assertNotIn(str(Path.home() / ".config"), str(accounts_config.paused_file_path()))


def run_ctl(*argv) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = ctl.main(list(argv))
    lines = buf.getvalue().strip().splitlines()
    return code, json.loads(lines[-1]) if lines else {}


class ControlBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pause-ctl-"))
        self.switched, self.runs = [], []
        self.current = "lt"
        self.quota = dict(ROOMY)
        self.fresh = {}
        self.move_out = summary("continued", "continued", "left")
        patches = [
            mock.patch.dict(os.environ, {"CLAUDE_ACCOUNTS_PAUSED_FILE": str(self.tmp / "paused.json")}),
            mock.patch.object(cas, "STATE_DIR", self.tmp),
            mock.patch.object(cas, "STATE", self.tmp / "state.json"),
            mock.patch.object(cas, "LOCK", self.tmp / "lock"),
            mock.patch.object(cas, "OFF", self.tmp / "off"),
            mock.patch.object(cas, "ORDER", ["lt", "mt", "na"]),
            mock.patch.object(cas, "ORDER_FILE", self.tmp / "order.json"),
            mock.patch.object(ctl, "ACTIVATION", self.tmp / "activation.json"),
            mock.patch.object(ctl, "RUN_LOCK", self.tmp / "activation.lock"),
            mock.patch.object(cas, "log"),
            mock.patch.object(cas, "now", return_value=AT),
            mock.patch.object(cas, "read_cache", side_effect=lambda: self.quota),
            mock.patch.object(cas, "read_fresh", side_effect=lambda: self.fresh),
            mock.patch.object(cas, "cursor_pids", side_effect=lambda pids: set(pids)),
            mock.patch.object(cas, "current_account", side_effect=lambda: self.current),
            mock.patch.object(cas, "switch_to", side_effect=self.fake_switch),
            mock.patch.object(cas, "run", side_effect=self.fake_run),
            mock.patch.object(cas, "fresh_limit_errors", return_value=[]),
            mock.patch.object(cas, "recent_limit_error", return_value=False),
            mock.patch.object(cas, "live_sessions", side_effect=lambda tag: [
                {"pid": 1, "session": "a", "entrypoint": "claude-vscode"},
                {"pid": 2, "session": "b", "entrypoint": "cli"}] if tag == "mt" else []),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # Every state path points at the temp dir, so nothing here can write the real state.
        # (A modification-time guard on the real file raced the real LaunchAgent, which
        # writes it every minute.)
        for path in (cas.STATE, cas.LOCK, cas.OFF, ctl.ACTIVATION, ctl.RUN_LOCK):
            self.assertTrue(str(path).startswith(str(self.tmp)), path)
        self.assertNotEqual(cas.STATE, REAL_STATE)

    def fake_switch(self, tag):
        self.switched.append(tag)
        self.current = tag
        return True, ""

    def fake_run(self, cmd, timeout=300):
        self.runs.append(cmd)
        return 0, self.move_out

    def paused(self):
        return accounts_config.read_paused()


class ControlPause(ControlBase):
    def test_pause_and_resume(self):
        code, out = run_ctl("pause", "mt")
        self.assertEqual(code, 0)
        self.assertEqual(out["paused"], ["mt"])
        self.assertFalse(out["active"])
        self.assertEqual((out["cursor_tabs"], out["other_sessions"]), (1, 1))
        self.assertIn("mt", self.paused())
        code, out = run_ctl("resume", "mt")
        self.assertEqual((code, out["paused"]), (0, []))
        self.assertEqual(self.paused(), {})
        self.assertEqual(self.runs, [], "pause alone moves nothing; the drain does")

    def test_the_last_unpaused_account_cannot_be_paused(self):
        run_ctl("pause", "mt")
        run_ctl("pause", "na")
        code, out = run_ctl("pause", "lt")
        self.assertEqual((code, out["error"]), (1, "last_account"))
        self.assertNotIn("lt", self.paused())
        self.assertEqual(run_ctl("pause", "mt")[0], 0, "pausing a paused one again is fine")

    def test_unknown_tag(self):
        for verb in ("pause", "resume", "drain"):
            self.assertEqual(run_ctl(verb, "zz")[0], 2, verb)

    def test_state_marks_paused_and_never_names_it_best(self):
        self.quota = {"lt": rep(90, 90), "mt": rep(1, 1), "na": rep(50, 60)}
        code, out = run_ctl("state")
        self.assertEqual(out["best"], "mt")
        run_ctl("pause", "mt")
        code, out = run_ctl("state")
        by = {a["tag"]: a for a in out["accounts"]}
        self.assertTrue(by["mt"]["paused"])
        self.assertFalse(by["na"]["paused"])
        self.assertEqual(by["mt"]["cursor_tabs"], 1)
        self.assertNotEqual(out["best"], "mt")

    def test_activating_a_paused_account_resumes_it(self):
        run_ctl("pause", "mt")
        code, out = run_ctl("activate", "mt")
        self.assertEqual(code, 0)
        self.assertNotIn("mt", self.paused())
        self.assertEqual(self.switched, ["mt"])

    def test_a_refused_or_failed_activation_keeps_the_pause(self):
        # Audit of 112: the pause was lifted before the activation was known to run.
        import fcntl
        run_ctl("pause", "mt")
        with mock.patch.object(ctl, "LOCK_WAIT", 0.2), cas.LOCK.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            code, out = run_ctl("activate", "mt")
        self.assertEqual((code, out["error"]), (1, "busy"))
        self.assertIn("mt", self.paused())
        with mock.patch.object(cas, "switch_to", return_value=(False, "login check failed")):
            code, out = run_ctl("activate", "mt")
        self.assertEqual((code, out["error"]), (1, "switch_failed"))
        self.assertIn("mt", self.paused())

    def test_a_pause_made_during_the_activation_stays(self):
        # Audit of 113: the activation lifted any pause it found at its end.
        def switch_and_pause(t):
            self.switched.append(t)
            self.current = t
            run_ctl("pause", "mt")  # clicked while the switch runs
            return True, ""
        with mock.patch.object(cas, "switch_to", side_effect=switch_and_pause):
            code, out = run_ctl("activate", "mt")
        self.assertEqual(code, 0)
        self.assertIn("mt", self.paused())

    def test_concurrent_writers_never_lose_a_change(self):
        # Audit of 112: read-check-write without a lock could lose a pause.
        path = self.tmp / "race.json"
        code = ("import sys;sys.path.insert(0,%r);import accounts_config as a;from pathlib import Path;"
                "[a.update_paused(lambda p,i=i: p.__setitem__('w%%d_%%d'%%(%d,i),'x'),Path(%r)) for i in range(15)]")
        procs = [subprocess.Popen([sys.executable, "-c", code % (str(HERE), n, str(path))]) for n in range(4)]
        for proc in procs:
            proc.wait(timeout=60)
        self.assertEqual(len(accounts_config.read_paused(path)), 60)

    def test_only_cursor_tabs_are_counted(self):
        # Audit of 112: a VS Code tab has the same entrypoint but --move-open cannot move it.
        with mock.patch.object(cas, "cursor_pids", return_value=set()):
            code, out = run_ctl("pause", "mt")
        self.assertEqual((out["cursor_tabs"], out["other_sessions"]), (0, 2))


class ControlDrain(ControlBase):
    def test_drain_moves_every_tab_of_that_account(self):
        code, out = run_ctl("drain", "mt")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.switched, [], "another account: no switch")
        self.assertEqual(len(self.runs), 1)
        cmd = self.runs[0]
        self.assertEqual(cmd[cmd.index("--from") + 1], "mt")
        self.assertEqual(cmd[cmd.index("--scope") + 1], "all", "busy tabs too")
        self.assertEqual((out["kind"], out["to"], out["tabs"]), ("drain", "lt", {"continued": 2, "left": 1}))
        act = json.loads(ctl.ACTIVATION.read_text())
        self.assertEqual((act["kind"], act["phase"], act["ok"]), ("drain", "done", True))

    def test_drain_of_the_active_account_needs_the_pause(self):
        code, out = run_ctl("drain", "lt")
        self.assertEqual((code, out["error"]), (1, "active_not_paused"))
        self.assertEqual((self.switched, self.runs), ([], []))

    def test_paused_active_account_switches_to_the_best_then_drains(self):
        self.quota = {"lt": rep(10, 10), "mt": rep(10, 80), "na": rep(10, 20)}
        run_ctl("pause", "lt")
        code, out = run_ctl("drain", "lt")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.switched, ["na"])
        cmd = self.runs[0]
        self.assertEqual(cmd[cmd.index("--from") + 1], "lt")
        st = json.loads(cas.STATE.read_text())
        self.assertEqual((st["last_from"], st["last_to"], st["last_kind"], st["seen"]), ("lt", "na", "down", "na"))
        self.assertNotIn("manual_at", st, "recorded as automatic: the rebalance keeps working")

    def test_paused_target_is_never_picked(self):
        self.quota = {"lt": rep(10, 10), "mt": rep(1, 1), "na": rep(10, 20)}
        run_ctl("pause", "mt")
        run_ctl("pause", "lt")
        run_ctl("drain", "lt")
        self.assertEqual(self.switched, ["na"])

    def test_a_fresh_read_decides_the_target(self):
        # Audit of 112: stale cached numbers said "no room" when there was.
        self.quota = {"lt": rep(10, 10), "mt": rep(100, 100), "na": rep(100, 100)}
        self.fresh = {"na": rep(10, 20)}
        run_ctl("pause", "lt")
        code, out = run_ctl("drain", "lt")
        self.assertEqual((code, self.switched), (0, ["na"]))

    def test_a_paused_default_never_goes_to_paid_usage(self):
        # Audit of 113: pick() fell back to an account billing extra usage.
        paid = rep(100, 100)
        paid["extra_usage"] = {"enabled": True}
        self.quota = {"lt": rep(10, 10), "mt": paid, "na": rep(100, 100)}
        with mock.patch.object(cas, "usable", side_effect=lambda r, at: r is paid):
            run_ctl("pause", "lt")
            code, out = run_ctl("drain", "lt")
        self.assertEqual((code, out["error"], self.switched), (1, "no_target", []))

    def test_no_drain_into_a_spent_default(self):
        # Audit of 113: the control's drain had no such check.
        self.quota = {"lt": rep(100, 50), "mt": rep(10, 10), "na": rep(10, 10)}
        code, out = run_ctl("drain", "mt")
        self.assertEqual((code, out["error"]), (1, "default_spent"))
        self.assertEqual(self.runs, [])

    def test_state_counts_with_one_ps_call_and_unknown_on_failure(self):
        calls = []
        with mock.patch.object(cas, "cursor_pids", side_effect=lambda pids: calls.append(pids) or set(pids)):
            code, out = run_ctl("state")
        self.assertEqual(len(calls), 1, "one ps for every account (audit of 113)")
        with mock.patch.object(cas, "cursor_pids", return_value=None):
            code, out = run_ctl("state")
        by = {a["tag"]: a for a in out["accounts"]}
        self.assertEqual((by["mt"]["cursor_tabs"], by["mt"]["other_sessions"]), (None, None), "unknown, never 0")
        self.assertEqual(by["lt"]["cursor_tabs"], 0, "no sessions at all: known")

    def test_a_resume_during_the_read_keeps_the_account(self):
        # Audit of 116.
        run_ctl("pause", "lt")
        def read():
            run_ctl("resume", "lt")
            return {}
        with mock.patch.object(cas, "read_fresh", side_effect=read):
            code, out = run_ctl("drain", "lt")
        self.assertEqual((code, out["error"], self.switched), (1, "resumed", []))

    def test_leaving_a_paused_default_on_its_limit_records_it_spent(self):
        # Audit of 116: the tick did it since 116, the control did not.
        self.quota = {"lt": rep(10, 10), "mt": rep(10, 80), "na": rep(10, 20)}
        run_ctl("pause", "lt")
        with mock.patch.object(cas, "fresh_limit_errors", return_value=[
                {"session": "s", "reset": AT + dt.timedelta(hours=2), "text": "limit", "when": AT}]):
            code, out = run_ctl("drain", "lt")
        self.assertEqual(code, 0, out)
        self.assertIn("lt", json.loads(cas.STATE.read_text())["spent"])

    def test_no_drain_into_a_default_with_live_limit_errors(self):
        # Audit of 116: old numbers did not show the limit the chats were hitting.
        with mock.patch.object(cas, "fresh_limit_errors", side_effect=lambda t, at: [{"when": AT}] if t == "lt" else []):
            code, out = run_ctl("drain", "mt")
        self.assertEqual((code, out["error"], self.runs), (1, "default_spent", []))

    def test_no_drain_into_a_paused_default(self):
        # Audit of 115.
        run_ctl("pause", "lt")
        code, out = run_ctl("drain", "mt")
        self.assertEqual((code, out["error"], self.runs), (1, "default_paused", []))

    def test_a_switch_by_hand_during_the_read_wins(self):
        # Audit of 115, as the tick since release 38.
        run_ctl("pause", "lt")
        def read():
            self.current = "na"  # claude-na typed in a terminal meanwhile
            return {}
        with mock.patch.object(cas, "read_fresh", side_effect=read):
            code, out = run_ctl("drain", "lt")
        self.assertEqual((code, out["error"], self.switched), (1, "changed_by_hand", []))

    def test_an_unfinished_move_is_reported(self):
        self.move_out = "crashed"
        code, out = run_ctl("drain", "mt")
        self.assertFalse(out["move_finished"])

    def test_stuck_tabs_are_named(self):
        self.move_out = "x\nMOVE-SUMMARY " + json.dumps([
            {"name": "deploy", "session": "s1", "outcome": "not_reopened", "cut": True},
            {"name": "docs", "session": "s2", "outcome": "continued", "cut": True}])
        code, out = run_ctl("drain", "mt")
        self.assertEqual(out["stuck"], ["deploy"])

    def test_no_target_leaves_it_active(self):
        self.quota = {"lt": rep(10, 10), "mt": rep(100, 100), "na": rep(100, 100)}
        run_ctl("pause", "lt")
        code, out = run_ctl("drain", "lt")
        self.assertEqual((code, out["error"]), (1, "no_target"))
        self.assertEqual((self.switched, self.runs), ([], []))

    def test_drain_while_another_run_holds_the_lock_is_refused(self):
        import fcntl
        with ctl.RUN_LOCK.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            code, out = run_ctl("drain", "mt")
        self.assertEqual((code, out["error"]), (1, "busy"))


class TickBase(unittest.TestCase):
    def setUp(self):
        self.state, self.switched, self.moves, self.drains, self.notified = {}, [], [], [], []
        self.current = "lt"
        self.paused = set()
        self.tabs = {}
        patches = [
            mock.patch.object(cas, "ORDER", ["lt", "mt", "na"]),
            mock.patch.object(cas, "REBALANCE_RATIO", 1e9),
            mock.patch.object(cas, "now", return_value=AT),
            mock.patch.object(cas, "current_account", side_effect=lambda: self.current),
            mock.patch.object(cas, "load_state", side_effect=lambda: json.loads(json.dumps(self.state))),
            mock.patch.object(cas, "save_state", side_effect=self.save),
            mock.patch.object(cas, "switch_to", side_effect=lambda t: self.switched.append(t) or (True, "")),
            mock.patch.object(cas, "move_safe_tabs", side_effect=lambda scope="safe": self.moves.append(scope) or summary("continued")),
            mock.patch.object(cas, "drain_tabs", side_effect=lambda t: self.drains.append(t) or summary("continued")),
            mock.patch.object(cas, "cursor_tabs_on", side_effect=lambda t: self.tabs.get(t, 0)),
            mock.patch.object(cas.accounts_config, "read_paused", side_effect=lambda *a: {t: "p" for t in self.paused}),
            mock.patch.object(cas, "paused_tags", side_effect=lambda: set(self.paused)),
            mock.patch.object(cas, "tabs_elsewhere", return_value=0),
            # Never the owner's real "off" file (audit of 116).
            mock.patch.object(cas, "OFF", Path(tempfile.mkdtemp(prefix="pause-tick-")) / "off"),
            # Never the real quota cache (tick() patches its own numbers on top).
            mock.patch.object(cas, "read_cache", return_value=dict(ROOMY)),
            mock.patch.object(cas, "CUT_MOVES", Path(tempfile.mkdtemp(prefix="pause-cm-")) / "cut-moves.json"),
            mock.patch.object(cas, "cca_record_cut"),
            mock.patch.object(cas, "notify", side_effect=lambda *a: self.notified.append(a)),
            mock.patch.object(cas, "log"),
            mock.patch.object(cas, "fresh_limit_errors", return_value=[]),
            mock.patch.object(cas, "recent_limit_error", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def save(self, s):
        self.state.clear()
        self.state.update(json.loads(json.dumps(s)))

    def tick(self, quota=None):
        quota = quota or dict(ROOMY)
        with mock.patch.object(cas, "read_cache", return_value=quota), \
             mock.patch.object(cas, "read_fresh", return_value=quota):
            with redirect_stdout(io.StringIO()):
                return cas.tick(False, False)


class TickPause(TickBase):
    def test_pick_never_takes_a_paused_account(self):
        self.paused = {"mt"}
        quota = {"lt": rep(100, 100), "mt": rep(1, 1), "na": rep(50, 50)}
        self.assertEqual(cas.pick(quota, "lt", AT), "na")
        self.paused = {"mt", "na"}
        self.assertIsNone(cas.pick(quota, "lt", AT))

    def test_rebalance_never_goes_to_a_paused_account(self):
        quota = {"lt": rep(10, 95), "mt": rep(1, 1), "na": rep(90, 99)}
        with mock.patch.object(cas, "REBALANCE_RATIO", 1.5):
            self.assertEqual(cas.upgrade_target(quota, "lt", AT, {}), "mt")
            self.paused = {"mt"}
            self.assertIsNone(cas.upgrade_target(quota, "lt", AT, {}))

    def test_a_paused_default_is_left_at_once_and_emptied(self):
        self.paused = {"lt"}
        # A manual switch to it a minute ago does not hold it (no grace, no confirmation).
        self.state = {"seen": "lt", "seen_at": iso(-1 / 60), "manual_at": iso(-1 / 60), "manual_from": "na",
                      "last_attempt_at": iso(-1 / 60)}
        self.tick()
        self.assertEqual(len(self.switched), 1)
        self.assertNotEqual(self.switched[0], "lt")
        self.assertEqual(self.drains, ["lt"], "every tab out, busy ones too")
        self.assertEqual(self.moves, [])
        self.assertNotIn("lt", self.state.get("spent", {}), "paused is not spent: no reset to wait for")
        self.assertEqual(self.state["last_reason"], "cuenta en pausa")
        self.assertIn("en pausa", self.notified[-1][1])

    def test_a_paused_default_with_nowhere_to_go_stays(self):
        self.paused = {"lt"}
        self.tick({"lt": rep(10, 10), "mt": rep(100, 100), "na": rep(100, 100)})
        self.assertEqual(self.switched, [])
        self.assertIn("está en pausa", self.notified[-1][1])
        self.assertNotIn("sin cuota", self.notified[-1][1], "audit of 112: paused is not out of quota")

    def test_the_notice_never_lists_another_paused_account(self):
        self.paused = {"lt", "mt"}
        self.tick({"lt": rep(10, 10), "mt": rep(1, 1), "na": rep(100, 100)})
        self.assertEqual(self.switched, [])
        self.assertNotIn("mt ", self.notified[-1][1])

    def test_tabs_of_another_paused_account_are_moved_every_tick(self):
        self.paused = {"mt"}
        self.tabs = {"mt": 2}
        self.state = {"seen": "lt", "seen_at": iso(-1 / 60)}
        self.tick()
        self.assertEqual(self.drains, ["mt"])
        self.assertEqual(self.switched, [], "the default has room: no switch")
        self.tabs = {"mt": 0}
        self.tick()
        self.assertEqual(self.drains, ["mt"], "nothing left: no move")

    def test_not_paused_nothing_changes(self):
        self.tabs = {"mt": 2}
        self.state = {"seen": "lt", "seen_at": iso(-1 / 60)}
        self.tick()
        self.assertEqual((self.drains, self.switched), ([], []))

    def test_a_cut_tab_that_did_not_carry_on_is_told_once(self):
        # Audit of 112: the drain paths only logged it.
        self.paused = {"mt"}
        self.tabs = {"mt": 1}
        out = "x\nMOVE-SUMMARY " + json.dumps([{"name": "deploy", "session": "s1", "outcome": "not_taken", "cut": True}])
        with mock.patch.object(cas, "drain_tabs", side_effect=lambda t: self.drains.append(t) or out):
            self.tick()
            self.tick()
        told = [n for n in self.notified if "deploy" in n[1]]
        self.assertEqual(len(told), 1)
        self.assertIn("continúa", told[0][1])

    def test_no_follow_up_move_into_a_paused_default(self):
        # Audit of 112: tabs were moved into the paused default and given continúa first.
        self.paused = {"lt"}
        self.state = {"seen": "lt", "seen_at": iso(-1 / 60), "last_switch_at": iso(-2), "last_to": "lt",
                      "last_kind": "down"}
        with mock.patch.object(cas, "tabs_elsewhere", return_value=2):
            self.tick()
        self.assertEqual(self.moves, [], "no follow-up move into lt")
        self.assertEqual(self.drains, ["lt"])

    def test_no_drain_into_a_spent_default(self):
        # Audit of 112, as for the follow-up move since release 9.
        self.paused = {"mt"}
        self.tabs = {"mt": 2}
        self.state = {"seen": "lt", "seen_at": iso(-1 / 60), "spent_confirmed": {"tag": "lt", "until": iso(2)}}
        self.tick({"lt": rep(100, 50), "mt": rep(10, 10), "na": rep(100, 100)})
        self.assertNotIn("mt", self.drains)

    def test_cursor_tabs_on_counts_cursor_processes_only(self):
        live = [{"pid": 1, "entrypoint": "claude-vscode"}, {"pid": 2, "entrypoint": "claude-vscode"},
                {"pid": 3, "entrypoint": "cli"}]
        calls = []

        def fake_ps(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout=f"    1 /x/.cursor/extensions/anthropic.claude-code-2/claude\n    2 /x/.vscode/extensions/anthropic.claude-code-2/claude\n")
        with mock.patch.object(cas, "live_sessions", return_value=live), \
             mock.patch.object(cas, "CURSOR_EXTENSIONS", "/x/.cursor/extensions/"), \
             mock.patch.object(cas.subprocess, "run", fake_ps):
            self.assertEqual(REAL_CURSOR_TABS_ON("mt"), 1)
        self.assertEqual(len(calls), 1, "one ps call for every pid")
        self.assertEqual(calls[0][-1], "1,2")

    def test_a_paused_default_never_goes_to_paid_usage_in_the_tick(self):
        self.paused = {"lt"}
        paid = rep(100, 100)
        with mock.patch.object(cas, "usable", side_effect=lambda r, at: r is paid):
            self.tick({"lt": rep(10, 10), "mt": paid, "na": rep(100, 100)})
        self.assertEqual(self.switched, [])

    def test_the_unfinished_move_notice_is_sent_once(self):
        # Audit of 113: it repeated every tick.
        self.paused = {"mt"}
        self.tabs = {"mt": 1}
        with mock.patch.object(cas, "drain_tabs", side_effect=lambda t: "crashed before the summary"):
            self.tick()
            self.tick()
        self.assertEqual(len([n for n in self.notified if "no terminó" in n[1]]), 1)

    def test_tick_never_drains_into_a_default_hitting_its_limit(self):
        # Audit of 116: the drain ran before the tick read the limit errors.
        self.paused = {"mt"}
        self.tabs = {"mt": 1}
        with mock.patch.object(cas, "fresh_limit_errors", side_effect=lambda t, at: [
                {"session": "s", "reset": None, "text": "limit", "when": AT}] if t == "lt" else []):
            self.tick()
        self.assertNotIn("mt", self.drains)

    def test_unknown_tab_count_still_drains(self):
        self.paused = {"mt"}
        self.tabs = {"mt": None}
        self.tick()
        self.assertEqual(self.drains, ["mt"])

    def test_disabled_path_never_drains_into_a_spent_default(self):
        self.paused = {"mt"}
        self.tabs = {"mt": 1}
        self.state = {"spent_confirmed": {"tag": "lt", "until": iso(2)}}
        with mock.patch.object(cas, "read_cache", return_value=dict(ROOMY)):
            cas.drain_paused_only()
        self.assertEqual(self.drains, [])

    def test_disabled_auto_switch_still_empties_paused_accounts(self):
        self.paused = {"mt"}
        self.tabs = {"mt": 1, "lt": 3}
        cas.drain_paused_only()
        self.assertEqual(self.drains, ["mt"])
        self.assertEqual(self.switched, [])

    def test_disabled_path_never_drains_into_a_paused_default(self):
        # Audit of 115: mt's busy tabs were cut and reopened on lt, paused too.
        self.paused = {"mt", "lt"}
        self.tabs = {"mt": 1, "lt": 3}
        cas.drain_paused_only()
        self.assertEqual(self.drains, [])

    def test_a_leftover_no_target_does_not_block_the_disabled_path(self):
        # Audit of 115: only enabled ticks keep no_target current.
        self.paused = {"mt"}
        self.tabs = {"mt": 1}
        self.state = {"no_target": True}
        off = Path(tempfile.mkdtemp(prefix="pause-off-")) / "off"
        off.touch()
        with mock.patch.object(cas, "OFF", off):
            cas.drain_paused_only()
        self.assertEqual(self.drains, ["mt"])

    def test_stuck_notice_again_in_a_later_pause(self):
        # Audit of 115: the key was not tied to the pause, so a later pause stayed silent.
        self.tabs = {"mt": 1}
        out = "x\nMOVE-SUMMARY " + json.dumps([{"name": "deploy", "session": "s1", "outcome": "not_taken", "cut": True}])
        with mock.patch.object(cas, "drain_tabs", side_effect=lambda t: out):
            for when in ("first", "second"):
                self.paused = {"mt"}
                with mock.patch.object(cas.accounts_config, "read_paused", return_value={"mt": when}):
                    self.tick()
                    self.tick()
        self.assertEqual(len([n for n in self.notified if "deploy" in n[1]]), 2)

    def test_leaving_a_paused_default_on_its_limit_still_skips_it(self):
        # Audit of 115: no spent entry, so a resume could bounce straight back.
        self.paused = {"lt"}
        with mock.patch.object(cas, "fresh_limit_errors", return_value=[
                {"session": "s", "reset": AT + dt.timedelta(hours=2), "text": "limit", "when": AT}]):
            self.tick()
        self.assertEqual(len(self.switched), 1)
        self.assertIn("lt", self.state.get("spent", {}))


class CursorMoveFrom(unittest.TestCase):
    """--move-open --from <tag>: only that account's tabs."""

    def setUp(self):
        self.killed = []
        sessions = [{"pid": 11, "tag": "mt", "status": "busy", "name": "a", "session": "s1", "command": "c",
                     "host": 1, "started_ms": 0, "status_ms": 0},
                    {"pid": 12, "tag": "na", "status": "idle", "name": "b", "session": "s2", "command": "c",
                     "host": 1, "started_ms": 0, "status_ms": 0}]
        patches = [
            mock.patch.object(cca, "load_settings", return_value={}),
            mock.patch.object(cca, "configured_tag", return_value="lt"),
            mock.patch.object(cca, "warn_stale_companions"),
            mock.patch.object(cca, "live_sessions", return_value=sessions),
            mock.patch.object(cca, "_end_targets", side_effect=lambda targets, ended, *a: self.killed.extend(
                t["pid"] for t in targets)),
            mock.patch.object(cca, "note_cut_moves"),
            mock.patch.object(cca, "wait_gone"),
            mock.patch.object(cca, "continue_moved"),
            mock.patch.object(cca, "unsafe_to_move", return_value=[]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def move(self, *a, **k):
        with redirect_stdout(io.StringIO()) as buf:
            code = cca.move_open(*a, **k)
        return code, buf.getvalue()

    def test_only_the_named_account_busy_ones_too(self):
        code, _ = self.move("all", "cut", "mt")
        self.assertEqual((code, self.killed), (0, [11]))

    def test_without_from_every_other_account(self):
        self.move("all", "cut")
        self.assertEqual(sorted(self.killed), [11, 12])

    def test_from_the_current_account_is_refused(self):
        code, out = self.move("all", "cut", "lt")
        self.assertEqual((code, self.killed), (1, []))
        self.assertIn("switch the default account first", out)

    def test_from_an_account_without_tabs(self):
        with mock.patch.object(cca, "live_sessions", return_value=[]):
            code, out = self.move("all", "cut", "mt")
        self.assertEqual(code, 0)
        self.assertIn("No open Cursor conversation on mt", out)


class FallbackPause(unittest.TestCase):
    def test_paused_accounts_are_never_tried(self):
        self.assertEqual(cwf.without_paused(["mt", "lt", "na"], {"mt"}), ["lt", "na"])

    def test_every_account_paused_still_runs(self):
        with mock.patch.object(cwf, "log") as log:
            self.assertEqual(cwf.without_paused(["mt", "lt"], {"mt", "lt"}), ["mt", "lt"])
        self.assertIn("paused", log.call_args[0][0])

    def test_nothing_paused(self):
        self.assertEqual(cwf.without_paused(["lt", "mt"], set()), ["lt", "mt"])


class WarmupPause(unittest.TestCase):
    """The scheduled warm-up skips a paused account; -a still warms it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pause-warm-"))
        self.bin = self.tmp / "claude"
        self.bin.write_text("#!/bin/sh\ntag=lt\ncase \"$CLAUDE_CONFIG_DIR\" in *.mt) tag=mt;; *.na) tag=na;; esac\n"
                            "echo \"$tag\" >> \"$FAKE_LOG\"\necho '{\"is_error\":false,\"result\":\"hola\"}'\n")
        self.bin.chmod(0o755)
        self.log = self.tmp / "calls.log"
        self.home = self.tmp / "home"
        (self.home / ".local/bin").mkdir(parents=True)
        self.paused = self.tmp / "paused.json"
        accounts_config.write_paused({"mt": iso(0)}, self.paused)

    def run_warmup(self, *args):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "CLAUDE_REAL_BIN": str(self.bin),
               "WARMUP_STATE_DIR": str(self.tmp / "state"), "WARMUP_RETRY_SECONDS": "0", "FAKE_LOG": str(self.log),
               "WARMUP_SKIP_AFTER": "23:59:59", "WARMUP_WEEKDAYS": "1,2,3,4,5,6,7",
               "LATIDOS_CLAUDE_ACCOUNTS": os.environ["LATIDOS_CLAUDE_ACCOUNTS"],
               "CLAUDE_ACCOUNTS_PAUSED_FILE": str(self.paused)}
        r = subprocess.run([sys.executable, str(HERE / "claude-quota-warmup.py"), *args], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return sorted(self.log.read_text().split()) if self.log.exists() else []

    def test_paused_is_skipped(self):
        self.assertEqual(self.run_warmup(), ["lt", "na"])

    def test_named_account_is_warmed_anyway(self):
        self.assertEqual(self.run_warmup("--force", "-a", "mt"), ["mt"])


class QuotaResumePause(unittest.TestCase):
    """A chat whose open tab runs on a paused account is not woken."""

    def test_paused_account_not_woken(self):
        cqr = load("cqr_pause_t", "claude-quota-resume.py")
        tmp = Path(tempfile.mkdtemp(prefix="pause-cqr-"))
        paused = tmp / "paused.json"
        accounts_config.write_paused({"mt": iso(0)}, paused)
        past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
        chat = {"limit_uuid": "u1", "session": "s1", "reset_at": past, "limit_at": past}
        live = {"s1": {"pid": 5, "account": "mt", "socket": "/tmp/x.sock", "name": "tab"}}
        with mock.patch.dict(os.environ, {"CLAUDE_ACCOUNTS_PAUSED_FILE": str(paused)}), \
             mock.patch.object(cqr, "load_state", return_value={}), \
             mock.patch.object(cqr, "save_state"), \
             mock.patch.object(cqr, "stopped_chats", return_value=[chat]), \
             mock.patch.object(cqr, "live_processes", return_value=live), \
             mock.patch.object(cqr, "terminal_hints", return_value=[]), \
             mock.patch.object(cqr, "quota_open") as probe, \
             mock.patch.object(cqr, "wake_sockets") as wake, \
             mock.patch.object(cqr, "notify"), mock.patch.object(cqr, "log"):
            self.assertEqual(cqr.tick(False, False, False), 0)
        probe.assert_not_called()
        wake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
