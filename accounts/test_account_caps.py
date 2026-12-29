"""Tests for L-322, caps per account: the most of the 5-hour and weekly windows an account
may spend. The caps file, the cap check, the auto switch leaving a capped account and
stopping what still runs on it, the control's `cap`, `state` and `activate`, the headless
fallback, the wake-up and the warm-up. Nothing real is switched, moved, signalled or called.

Run from the repository root:
    python3 -m unittest accounts/test_account_caps.py -v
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
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import accounts_config  # noqa: E402
ctl = load("cac_caps_t", "claude-account-control.py")
cas = ctl.cas
cwf = load("cwf_caps_t", "claude-with-fallback.py")

AT = dt.datetime(2026, 11, 24, 14, 0, tzinfo=dt.timezone.utc)


def iso(h: float) -> str:
    return (AT + dt.timedelta(hours=h)).isoformat()


def rep(session: float, weekly: float, fetched: float = -1 / 60) -> dict:
    return {"source": "live", "fetched_at": iso(fetched),
            "session": {"percent": session, "resets_at": iso(2), "full": session >= 100, "locked": False},
            "weekly": {"percent": weekly, "resets_at": iso(100), "full": weekly >= 100, "locked": False}}


def summary(*outcomes) -> str:
    return "lines\nMOVE-SUMMARY " + json.dumps([{"name": f"t{i}", "session": f"s{i}", "outcome": o, "cut": False}
                                                for i, o in enumerate(outcomes)])


class CapsFile(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp(prefix="caps-")) / "cfg" / "claude-caps.json"

    def test_tests_never_read_the_real_file(self):
        self.assertIn("caps-test-", str(accounts_config.caps_file_path()))

    def test_round_trip_and_100_is_no_cap(self):
        self.assertEqual(accounts_config.read_caps(self.path), {})
        accounts_config.update_caps(lambda c: c.update(lt={"five_hour": 80, "weekly": 100}), self.path)
        self.assertEqual(accounts_config.read_caps(self.path), {"lt": {"five_hour": 80}})
        self.assertEqual(accounts_config.caps_of("lt", accounts_config.read_caps(self.path)),
                         {"five_hour": 80, "weekly": 100})
        accounts_config.update_caps(lambda c: c.update(lt={"five_hour": 100, "weekly": 100}), self.path)
        self.assertEqual(accounts_config.read_caps(self.path), {})
        self.assertEqual(json.loads(self.path.read_text())["caps"], {})

    def test_bad_values_cap_nothing(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"caps": {"lt": {"five_hour": 83, "weekly": "x"},
                                                  "mt": {"five_hour": 0, "weekly": 70}, "na": "80"}}))
        self.assertEqual(accounts_config.read_caps(self.path), {"mt": {"weekly": 70}})
        for text in ("not json", "[]", '{"caps": 3}'):
            self.path.write_text(text)
            self.assertEqual(accounts_config.read_caps(self.path), {})

    def test_valid_cap(self):
        for good in (5, 80, 100, "75", 95.0):
            self.assertIsNotNone(accounts_config.valid_cap(good), good)
        for bad in (0, 3, 81, 101, -5, "x", None, True, float("nan"), 80.5):
            self.assertIsNone(accounts_config.valid_cap(bad), bad)


class CapHits(unittest.TestCase):
    def test_at_or_over_the_cap(self):
        caps = {"five_hour": 80, "weekly": 90}
        self.assertEqual(accounts_config.cap_hits(rep(79, 89), caps, AT), [])
        hits = accounts_config.cap_hits(rep(80, 95), caps, AT)
        self.assertEqual([h["window"] for h in hits], ["five_hour", "weekly"])
        self.assertEqual(hits[0]["until"], iso(2))

    def test_old_numbers_still_count_until_the_reset(self):
        old = rep(85, 10, fetched=-3)
        self.assertEqual(len(accounts_config.cap_hits(old, {"five_hour": 80}, AT)), 1)
        later = AT + dt.timedelta(hours=2, minutes=1)
        self.assertEqual(accounts_config.cap_hits(old, {"five_hour": 80}, later), [], "window reset: free again")

    def test_full_or_locked_is_100(self):
        r = rep(10, 10)
        r["weekly"]["locked"] = True
        self.assertEqual(len(accounts_config.cap_hits(r, {"weekly": 95}, AT)), 1)

    def test_no_cap_no_hit(self):
        self.assertEqual(accounts_config.cap_hits(rep(100, 100), {}, AT), [])
        self.assertEqual(accounts_config.capped({"lt": rep(100, 100)}, AT, {}), {})

    def test_text(self):
        hits = [{"window": "five_hour", "cap": 80}, {"window": "weekly", "cap": 90}]
        self.assertEqual(accounts_config.cap_text(hits), "5 h al 80 %, semana al 90 %")


class TickBase(unittest.TestCase):
    def setUp(self):
        self.state, self.switched, self.moves, self.drains, self.notified = {}, [], [], [], []
        self.current = "lt"
        self.caps = {}
        self.quota = {"lt": rep(10, 20), "mt": rep(10, 30), "na": rep(10, 40)}
        self.fresh_reads = 0
        tmp = Path(tempfile.mkdtemp(prefix="caps-tick-"))
        patches = [
            mock.patch.object(cas, "ORDER", ["lt", "mt", "na"]),
            mock.patch.object(cas, "REBALANCE_RATIO", 1e9),
            mock.patch.object(cas, "now", return_value=AT),
            mock.patch.object(cas, "current_account", side_effect=lambda: self.current),
            mock.patch.object(cas, "load_state", side_effect=lambda: json.loads(json.dumps(self.state))),
            mock.patch.object(cas, "save_state", side_effect=self.save),
            mock.patch.object(cas, "switch_to", side_effect=self.fake_switch),
            mock.patch.object(cas, "move_safe_tabs", side_effect=lambda scope="safe": self.moves.append(scope) or summary("continued")),
            mock.patch.object(cas, "drain_tabs", side_effect=lambda t: self.drains.append(t) or summary("continued")),
            mock.patch.object(cas, "cursor_tabs_on", return_value=1),
            mock.patch.object(cas.accounts_config, "read_paused", side_effect=lambda *a: {}),
            mock.patch.object(cas, "tabs_elsewhere", return_value=0),
            mock.patch.object(cas, "OFF", tmp / "off"),
            mock.patch.object(cas, "CAP_STATE", tmp / "caps-state.json"),
            mock.patch.object(cas, "CAP_LOCK", tmp / "caps.lock"),
            mock.patch.object(cas.accounts_config, "accounts_running", return_value=set()),
            mock.patch.object(cas, "read_cache", side_effect=lambda: {t: dict(r, tag=t) for t, r in self.quota.items()}),
            mock.patch.object(cas, "read_fresh", side_effect=self.fake_fresh),
            mock.patch.object(cas, "LAST_FRESH", {}),
            mock.patch.object(cas, "CUT_MOVES", tmp / "cut-moves.json"),
            mock.patch.object(cas, "cca_record_cut"),
            mock.patch.object(cas, "notify", side_effect=lambda *a: self.notified.append(a)),
            mock.patch.object(cas, "log"),
            mock.patch.object(cas, "fresh_limit_errors", return_value=[]),
            mock.patch.object(cas, "recent_limit_error", return_value=False),
            mock.patch.object(cas, "live_sessions", return_value=[]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        caps_patch = mock.patch.object(cas, "CAPS", self.caps)
        caps_patch.start()
        self.addCleanup(caps_patch.stop)

    def fake_switch(self, tag):
        self.switched.append(tag)
        self.current = tag
        return True, ""

    def fake_fresh(self):
        self.fresh_reads += 1
        return {t: dict(r, tag=t) for t, r in self.quota.items()}

    def save(self, s):
        self.state.clear()
        self.state.update(json.loads(json.dumps(s)))

    def tick(self):
        with redirect_stdout(io.StringIO()):
            return cas.tick(False, False)


class TickCaps(TickBase):
    def test_rooms_stop_at_the_cap(self):
        self.caps["mt"] = {"five_hour": 80, "weekly": 50}
        s, w = cas.rooms(dict(rep(60, 20), tag="mt"), AT)
        self.assertEqual((s, w), (20.0, 30.0))
        self.assertEqual(cas.rooms(dict(rep(60, 20), tag="na"), AT), (40.0, 80.0))

    def test_a_capped_account_is_never_picked_and_counts_as_paused(self):
        self.caps["na"] = {"weekly": 40}
        quota = cas.read_cache()
        self.assertEqual(cas.paused_tags(), {"na"})
        self.assertEqual(cas.pick(quota, "lt", AT), "mt")

    def test_a_capped_default_is_left_at_once_and_emptied(self):
        self.caps["lt"] = {"five_hour": 10}
        self.state = {"seen": "lt", "seen_at": iso(-1 / 60), "manual_at": iso(-1 / 60), "manual_from": "na",
                      "last_attempt_at": iso(-1 / 60)}
        self.tick()
        self.assertEqual(len(self.switched), 1)
        self.assertNotEqual(self.switched[0], "lt")
        self.assertEqual(self.drains, ["lt"], "every Cursor tab out, busy ones too")
        self.assertIn("5 h al 10 %", self.state["last_reason"])
        self.assertIn("en su límite", self.notified[-1][1])

    def test_a_cap_under_the_use_counts_from_old_numbers(self):
        self.quota["lt"] = rep(85, 20, fetched=-2)
        self.caps["lt"] = {"five_hour": 80}
        self.tick()
        self.assertEqual(len(self.switched), 1)

    def test_tabs_of_another_capped_account_move_every_tick(self):
        self.caps["mt"] = {"weekly": 30}
        self.tick()
        self.assertEqual(self.switched, [])
        self.assertEqual(self.drains, ["mt"])

    def test_near_a_cap_reads_by_the_minute(self):
        self.caps["lt"] = {"five_hour": 20}
        self.state = {"last_fresh_at": iso(-1 / 60)}
        self.tick()
        self.assertEqual(self.fresh_reads, 1, "one read: the cap watch counts as the tick's own")
        self.assertEqual(cas.load_cap_state().get("last_cap_read_at"), AT.isoformat())
        self.assertEqual(self.state.get("last_fresh_at"), AT.isoformat())
        self.tick()  # same minute: no second read
        self.assertEqual(self.fresh_reads, 1)

    def test_far_from_any_cap_no_extra_read(self):
        self.caps["lt"] = {"weekly": 90}
        self.state = {"last_fresh_at": iso(-1 / 60)}
        self.tick()
        self.assertNotIn("last_cap_read_at", cas.load_cap_state())

    def test_read_pace_follows_the_gap_and_use(self):
        m = dt.timedelta(minutes=1)
        self.assertIsNone(cas.cap_read_every(AT))
        self.caps["lt"] = {"five_hour": 18}            # in use (default), 8 points left
        self.assertEqual(cas.cap_read_every(AT), m)
        self.caps["lt"] = {"five_hour": 30}            # 20 left
        self.assertEqual(cas.cap_read_every(AT), 2 * m)
        self.caps["lt"] = {"five_hour": 60}            # 50 left: the routine pace
        self.assertEqual(cas.cap_read_every(AT), cas.FRESH_EVERY)
        self.caps["lt"] = {"weekly": 25}               # a week moves slower: 5 left
        self.assertEqual(cas.cap_read_every(AT), 3 * m)
        self.caps.clear()
        self.caps["mt"] = {"five_hour": 15}            # not in use: never faster than routine
        self.assertEqual(cas.cap_read_every(AT), cas.FRESH_EVERY)
        with mock.patch.object(cas, "live_sessions", side_effect=lambda t: [{"pid": 1}] if t == "mt" else []):
            self.assertEqual(cas.cap_read_every(AT), m, "live sessions make it in use")
        with mock.patch.object(cas.accounts_config, "accounts_running", return_value={"mt"}):
            self.assertEqual(cas.cap_read_every(AT), m, "a headless fallback run makes it in use (audit of 154)")
        self.quota["mt"] = {"fetched_at": iso(0)}      # no numbers: routine pace, no storm
        with mock.patch.object(cas, "live_sessions", side_effect=lambda t: [{"pid": 1}] if t == "mt" else []):
            self.assertEqual(cas.cap_read_every(AT), cas.FRESH_EVERY)

    def test_a_cap_seen_in_a_forced_read_counts_before_the_cache_has_it(self):
        self.caps["lt"] = {"five_hour": 50}
        with mock.patch.object(cas, "LAST_FRESH", {"lt": dict(rep(55, 20), tag="lt")}):
            self.assertIn("lt", cas.capped_now(AT))

    def test_nowhere_to_go_stays_but_says_so(self):
        self.caps.update(lt={"five_hour": 10}, mt={"five_hour": 10}, na={"five_hour": 10})
        self.tick()
        self.assertEqual(self.switched, [])
        self.assertIn("en su límite", self.notified[-1][1])


class StopSessions(TickBase):
    def setUp(self):
        super().setUp()
        self.killed = []
        self.ps = {}
        self.lstart = {}
        self.sessions = {}
        for p in (mock.patch.object(cas, "live_sessions", side_effect=lambda tag: self.sessions.get(tag, [])),
                  mock.patch.object(cas.subprocess, "run", side_effect=self.fake_ps),
                  mock.patch.object(cas.os, "kill", side_effect=lambda pid, sig: self.killed.append(pid))):
            p.start()
            self.addCleanup(p.stop)

    START = "Wed Dec  2 06:36:04 2026"

    def fake_ps(self, cmd, **kw):
        pid = int(cmd[-1])
        if cmd[2] == "ppid=":
            out = "1" if pid == os.getpid() else ""
        elif cmd[2] == "lstart=":
            out = self.lstart.get(pid, self.START) + "\n"
        else:
            out = self.ps.get(pid, "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def test_only_claude_processes_of_this_user_on_the_capped_account(self):
        uid = os.getuid()
        self.sessions = {"mt": [{"pid": 11, "session": "a", "entrypoint": "t3-code", "proc_start": "Wed Dec 2 06:36:04 2026"},
                                {"pid": 12, "session": "b", "entrypoint": "cli", "proc_start": "Wed Dec  2 06:36:04 2026"},
                                {"pid": 13, "session": "c", "entrypoint": "cli", "proc_start": "Wed Dec  2 06:36:04 2026"},
                                {"pid": os.getpid(), "session": "self", "entrypoint": "cli", "proc_start": "Wed Dec  2 06:36:04 2026"}],
                         "na": [{"pid": 21, "session": "d", "entrypoint": "cli", "proc_start": "Wed Dec  2 06:36:04 2026"}]}
        self.ps = {11: f"{uid} /opt/x/.local/bin/claude --output-format stream-json",
                   12: f"{uid} /usr/bin/python3 something-else",
                   13: f"{uid + 1} /opt/x/.local/bin/claude",
                   21: f"{uid} /opt/x/.local/bin/claude",
                   os.getpid(): f"{uid} /opt/x/.local/bin/claude"}
        stopped = cas.stop_capped_sessions({"mt": [{"window": "weekly"}]}, False)
        self.assertEqual(self.killed, [11], "another binary, another user, this process and another account: never")
        self.assertEqual([s["session"] for s in stopped], ["a"])

    def test_dry_run_signals_nothing(self):
        self.sessions = {"mt": [{"pid": 11, "session": "a", "entrypoint": "cli", "proc_start": "Wed Dec  2 06:36:04 2026"}]}
        self.ps = {11: f"{os.getuid()} /opt/x/.local/bin/claude"}
        with redirect_stdout(io.StringIO()):
            stopped = cas.stop_capped_sessions({"mt": []}, True)
        self.assertEqual((self.killed, len(stopped)), ([], 1))

    def test_a_reused_pid_or_a_record_without_start_is_never_signalled(self):
        uid = os.getuid()
        self.sessions = {"mt": [{"pid": 11, "session": "a", "entrypoint": "cli", "proc_start": "Wed Dec  2 06:36:04 2026"},
                                {"pid": 12, "session": "b", "entrypoint": "cli"}]}
        self.ps = {11: f"{uid} /opt/x/.local/bin/claude", 12: f"{uid} /opt/x/.local/bin/claude"}
        self.lstart = {11: "Thu Dec  3 09:00:00 2026"}  # another process got the crashed session's PID
        self.assertEqual(cas.stop_capped_sessions({"mt": []}, False), [])
        self.assertEqual(self.killed, [])

    def test_cursor_extension_binary_counts(self):
        self.assertTrue(cas.is_claude_command("/opt/x/.cursor/extensions/anthropic.claude-code-2/resources/native-binary/claude --x"))
        self.assertTrue(cas.is_claude_command("node /opt/lib/node_modules/@anthropic-ai/claude-code/cli.js"))
        self.assertFalse(cas.is_claude_command("/bin/zsh -c claudex"))
        self.assertTrue(cas.is_claude_command("/opt/x/My Apps/claude --resume s"), "a path with a space")

    def test_enforce_tells_once_per_episode_and_again_when_it_stops_more(self):
        self.caps["mt"] = {"weekly": 30}
        with mock.patch.object(cas, "stop_capped_sessions", return_value=[]):
            cas.enforce_caps(False)
            cas.enforce_caps(False)
        self.assertEqual(len(self.notified), 1)
        self.assertIn("mt llegó a su límite (semana al 30 %)", self.notified[0][1])
        self.assertEqual(self.notified[0][2], "info", "nothing for the owner to do")
        with mock.patch.object(cas, "stop_capped_sessions",
                               return_value=[{"tag": "mt", "pid": 5, "session": "s", "entrypoint": "cli"}]):
            cas.enforce_caps(False)
        self.assertEqual(len(self.notified), 2)
        self.assertIn("Detenidas 1 sesión(es) (cli)", self.notified[1][1])
        self.assertEqual(self.notified[1][2], "warn", "the owner has to continue them")

    def test_a_reset_time_that_jitters_between_reads_is_one_episode(self):
        # The same reset came back as 02:59:59.98 and 03:00:00.41: a notice every minute.
        reads = [{"mt": [{"window": "weekly", "used": 80, "cap": 80, "until": u}]}
                 for u in ("2026-12-14T01:59:59.980000+00:00", "2026-12-14T02:00:00.410000+00:00",
                           "2026-12-14T01:59:59.120000+00:00")]
        with mock.patch.object(cas, "stop_capped_sessions", return_value=[]), \
             mock.patch.object(cas, "capped_now", side_effect=reads):
            for _ in reads:
                cas.enforce_caps(False)
        self.assertEqual(len(self.notified), 1)

    def test_nothing_capped_nothing_done(self):
        with mock.patch.object(cas, "stop_capped_sessions") as stop:
            cas.enforce_caps(False)
        stop.assert_not_called()


class CapPassWhileBusy(TickBase):
    """Audit of 154: a long tick holds the tick lock; the next minutes still watch and
    enforce the caps, without touching the tick's state."""

    def test_busy_lock_runs_the_cap_pass(self):
        import fcntl
        tmp = Path(tempfile.mkdtemp(prefix="caps-busy-"))
        calls = []
        with (tmp / "lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with mock.patch.object(cas, "LOCK", tmp / "lock"), mock.patch.object(cas, "STATE_DIR", tmp), \
                 mock.patch.object(cas, "OFF", tmp / "off"), mock.patch.object(sys, "argv", ["x"]), \
                 mock.patch.object(cas, "cap_pass", side_effect=lambda *a: calls.append("cap_pass")), \
                 mock.patch.object(cas, "tick", side_effect=AssertionError("no tick under a busy lock")), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(cas.main(), 0)
                (tmp / "off").touch()
                self.assertEqual(cas.main(), 0)
        self.assertEqual(calls, ["cap_pass", "cap_pass"])

    def test_the_tick_cap_work_and_a_cap_pass_never_overlap(self):
        self.caps["lt"] = {"five_hour": 10}
        with cas.cap_locked(), mock.patch.object(cas, "enforce_caps") as enforce:
            cas.cap_pass()  # the tick holds the cap lock: this minute's pass gives way
        enforce.assert_not_called()

    def test_cap_pass_reads_and_enforces_without_the_tick_state(self):
        self.caps["lt"] = {"five_hour": 10}
        with mock.patch.object(cas, "save_state", side_effect=AssertionError("tick state untouched")), \
             mock.patch.object(cas, "stop_capped_sessions", return_value=[]):
            cas.cap_pass()
        self.assertEqual(len(self.notified), 1)
        self.assertEqual(self.fresh_reads, 0, "already capped: nothing to watch")


class DisabledSwitch(TickBase):
    """Audit of 153: with the switch off, caps are still watched, a capped default is left
    and what runs on a capped account is stopped."""

    def run_main(self):
        off = Path(tempfile.mkdtemp(prefix="caps-off-"))
        (off / "off").touch()
        calls = []
        with mock.patch.object(cas, "OFF", off / "off"), mock.patch.object(cas, "LOCK", off / "lock"), \
             mock.patch.object(cas, "STATE_DIR", off), mock.patch.object(sys, "argv", ["x"]), \
             mock.patch.object(cas, "tick", side_effect=lambda *a: calls.append("tick") or 0), \
             mock.patch.object(cas, "drain_paused_only", side_effect=lambda: calls.append("drain") or 0), \
             mock.patch.object(cas, "enforce_caps", side_effect=lambda d: calls.append("enforce")):
            self.assertEqual(cas.main(), 0)
        return calls

    def test_a_capped_default_is_left(self):
        self.caps["lt"] = {"five_hour": 10}
        self.assertEqual(self.run_main(), ["tick", "enforce"])

    def test_otherwise_only_the_pause_part_and_the_caps(self):
        self.caps["lt"] = {"five_hour": 18}
        self.state = {"last_fresh_at": iso(-1)}
        self.assertEqual(self.run_main(), ["drain", "enforce"])
        self.assertEqual(self.fresh_reads, 1, "near its cap: watched with the switch off too")


class SessionRecords(unittest.TestCase):
    def test_proc_start_is_compared_in_utc_whatever_the_local_zone(self):
        utc = subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True, text=True,
                             env={**os.environ, "TZ": "UTC"}).stdout.strip()
        with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
            self.assertTrue(cas.same_process({"proc_start": utc}, os.getpid()))
            self.assertFalse(cas.same_process({"proc_start": "Mon Jan  1 00:00:00 2001"}, os.getpid()))
            self.assertFalse(cas.same_process({}, os.getpid()))

    def test_run_markers(self):
        d = Path(os.environ["CLAUDE_ACCOUNTS_RUNS_DIR"])
        for f in d.glob("*.json"):
            f.unlink()
        mine = accounts_config.mark_run(os.getpid(), "mt")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        gone = accounts_config.mark_run(dead.pid, "na")
        self.assertEqual(accounts_config.accounts_running(), {"mt"})
        self.assertFalse(gone.exists(), "a dead run's marker is removed")
        mine.unlink()
        self.assertEqual(accounts_config.accounts_running(), set())

    def test_fallback_marks_its_run_while_it_lasts(self):
        d = Path(os.environ["CLAUDE_ACCOUNTS_RUNS_DIR"])
        seen = []
        script = "import time; time.sleep(0.6)"
        t = __import__("threading").Timer(0.3, lambda: seen.append(accounts_config.accounts_running()))
        t.start()
        with mock.patch.object(cwf, "capped_accounts", return_value={}), \
             mock.patch.object(cwf, "LOG", Path(tempfile.mkdtemp()) / "fb.log"):
            cwf.run_child([sys.executable, "-c", script], b"", dict(os.environ), False, "na")
        t.join()
        self.assertEqual(seen, [{"na"}])
        self.assertEqual(list(d.glob("*.json")), [])

    def test_a_marker_whose_pid_was_reused_does_not_count(self):
        d = Path(os.environ["CLAUDE_ACCOUNTS_RUNS_DIR"])
        for f in d.glob("*.json"):
            f.unlink()
        f = d / f"{os.getpid()}.json"
        f.write_text(json.dumps({"pid": os.getpid(), "account": "mt", "lstart": "Mon Jan  1 00:00:00 2001"}))
        self.assertEqual(accounts_config.accounts_running(), set())
        self.assertFalse(f.exists())

    def test_huge_caps_are_refused_not_a_crash(self):
        self.assertIsNone(accounts_config.valid_cap(10 ** 400))

    def test_a_malformed_record_is_skipped(self):
        tmp = Path(tempfile.mkdtemp(prefix="caps-sess-"))
        (tmp / "sessions").mkdir()
        (tmp / "sessions" / "1.json").write_text(json.dumps({"kind": "interactive", "pid": "abc", "sessionId": "x"}))
        (tmp / "sessions" / "2.json").write_text(json.dumps({"kind": "interactive", "pid": 7, "sessionId": "y",
                                                             "startedAt": "soon", "procStart": "z"}))
        (tmp / "sessions" / "3.json").write_text(json.dumps({"kind": "interactive", "pid": 7, "sessionId": "w",
                                                             "startedAt": 1, "procStart": "z"}))
        with mock.patch.dict(cas.ACCOUNTS, {"mt": tmp}), mock.patch.object(cas.cqr, "pid_alive", return_value=True):
            rows = cas.live_sessions("mt")
        self.assertEqual([r["session"] for r in rows], ["w"])
        self.assertEqual(rows[0]["proc_start"], "z")


class ControlCaps(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="caps-ctl-"))
        self.quota = {"lt": rep(10, 20), "mt": rep(50, 30), "na": rep(10, 40)}
        patches = [
            mock.patch.dict(os.environ, {"CLAUDE_ACCOUNTS_CAPS_FILE": str(self.tmp / "caps.json"),
                                         "CLAUDE_ACCOUNTS_PAUSED_FILE": str(self.tmp / "paused.json")}),
            mock.patch.object(cas, "STATE_DIR", self.tmp),
            mock.patch.object(cas, "STATE", self.tmp / "state.json"),
            mock.patch.object(cas, "LOCK", self.tmp / "lock"),
            mock.patch.object(cas, "ORDER", ["lt", "mt", "na"]),
            mock.patch.object(cas, "ORDER_FILE", self.tmp / "order.json"),
            mock.patch.object(ctl, "ACTIVATION", self.tmp / "activation.json"),
            mock.patch.object(ctl, "RUN_LOCK", self.tmp / "activation.lock"),
            mock.patch.object(cas, "log"),
            mock.patch.object(cas, "now", return_value=AT),
            mock.patch.object(cas, "read_cache", side_effect=lambda: {t: dict(r, tag=t) for t, r in self.quota.items()}),
            mock.patch.object(cas, "LAST_FRESH", {}),
            mock.patch.object(cas, "CAPS", {}),
            mock.patch.object(cas, "current_account", return_value="lt"),
            mock.patch.object(ctl, "live_counts_all", side_effect=lambda tags: {
                t: {"cursor_tabs": 0, "other_sessions": 0} for t in tags}),
            mock.patch.object(cas, "switch_to", side_effect=AssertionError("never switched")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def call(self, *argv):
        with redirect_stdout(io.StringIO()) as buf:
            code = ctl.main(list(argv))
        return code, json.loads(buf.getvalue().strip().splitlines()[-1])

    def test_cap_saves_and_state_reports(self):
        code, res = self.call("cap", "mt", "50", "100")
        self.assertEqual(code, 0)
        self.assertEqual(res["caps"], {"five_hour": 50, "weekly": 100})
        self.assertEqual(res["capped"][0]["window"], "five_hour")
        self.assertEqual(accounts_config.read_caps(), {"mt": {"five_hour": 50}})
        _, st = self.call("state")
        by = {a["tag"]: a for a in st["accounts"]}
        self.assertEqual(by["mt"]["caps"], {"five_hour": 50, "weekly": 100})
        self.assertEqual(by["mt"]["capped"][0]["cap"], 50)
        self.assertIsNone(by["lt"]["capped"])
        self.assertEqual(by["lt"]["caps"], {"five_hour": 100, "weekly": 100})
        self.assertNotEqual(st["best"], "mt")

    def test_bad_input(self):
        self.assertEqual(self.call("cap", "zz", "50", "50")[0], 2)
        for bad in (("51", "100"), ("0", "100"), ("100", "x"), ("100", "105")):
            code, res = self.call("cap", "mt", *bad)
            self.assertEqual((code, res["error"]), (2, "bad_cap"), bad)
        self.assertEqual(accounts_config.read_caps(), {})

    def test_activate_refuses_a_capped_account_and_leaves_the_status_alone(self):
        self.call("cap", "mt", "50", "100")
        ctl.write_activation({"tag": "na", "phase": "moving", "started_at": iso(0)})
        code, res = self.call("activate", "mt")
        self.assertEqual((code, res["error"]), (1, "capped"))
        self.assertEqual(ctl.read_activation()["tag"], "na")

    def test_lifting_the_cap_frees_it(self):
        self.call("cap", "mt", "50", "100")
        code, res = self.call("cap", "mt", "100", "100")
        self.assertIsNone(res["capped"])
        self.assertEqual(accounts_config.read_caps(), {})


class FallbackCaps(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="caps-fb-"))
        self.capped = {}
        self.runs = []

    def main(self, argv, results):
        def fake_run(cmd, stdin, env, stream, account=None):
            self.runs.append((account, cmd))
            got = results.pop(0)
            return got() if callable(got) else got
        out, err = io.BytesIO(), io.StringIO()
        err.buffer = io.BytesIO()
        fake_stdout = mock.Mock(buffer=out)
        with mock.patch.object(cwf, "capped_accounts", side_effect=lambda: dict(self.capped)), \
             mock.patch.object(cwf, "effective_order", lambda: ["lt", "mt", "na"]), \
             mock.patch.object(cwf, "active_account", lambda: None), \
             mock.patch.object(cwf, "STATE", self.tmp / "state.json"), \
             mock.patch.object(cwf, "LOG", self.tmp / "fb.log"), mock.patch.object(cwf, "notify"), \
             mock.patch.object(cwf, "notify_resumed_failed"), \
             mock.patch.object(cwf, "run_child", fake_run), mock.patch.object(cwf, "REAL", "/nonexistent/claude"), \
             mock.patch.object(cwf, "install_signal_handlers"), mock.patch.object(sys, "argv", ["x", *argv]), \
             mock.patch.object(cwf, "same_pool", return_value=True), \
             mock.patch.object(cwf.accounts_config, "read_paused", return_value={}), \
             mock.patch.object(sys, "stdin", None), mock.patch.object(sys, "stdout", fake_stdout), \
             redirect_stderr(err):
            code = cwf.main()
        return code, out.getvalue().decode(), err.getvalue() + err.buffer.getvalue().decode()

    def test_capped_accounts_are_never_tried(self):
        self.capped = {"lt": [{"window": "weekly", "cap": 80, "until": iso(5)}]}
        code, out, _ = self.main(["-p", "hi"], [cwf.Attempt(0, b"ok", b"")])
        self.assertEqual((code, out, [a for a, _ in self.runs]), (0, "ok", ["mt"]))

    def test_every_account_capped_answers_a_limit_without_running(self):
        hit = [{"window": "five_hour", "cap": 50, "until": iso(1)}]
        self.capped = {"lt": hit, "mt": hit, "na": hit}
        code, out, err = self.main(["-p", "hi", "--output-format", "stream-json"], [])
        self.assertEqual((code, self.runs), (1, []))
        result = json.loads(out.strip())
        self.assertTrue(result["is_error"])
        self.assertRegex(result["result"], cwf.LIMIT_RE)
        self.assertIn("hit your limit", err)

    def test_a_run_ended_at_its_cap_continues_its_session_on_the_next_account(self):
        first = cwf.Attempt(-15, b'{"type":"system","session_id":"S1"}\n', b"", progressed=True, session="S1",
                            capped=[{"window": "five_hour", "cap": 80, "until": iso(1)}])
        second = cwf.Attempt(0, b'{"type":"result","is_error":false,"session_id":"S1"}\n', b"", progressed=True)
        code, _, _ = self.main(["-p", "do it", "--output-format", "stream-json"], [first, second])
        self.assertEqual(code, 0)
        self.assertEqual([a for a, _ in self.runs], ["lt", "mt"])
        self.assertIn("--resume", self.runs[1][1])
        self.assertIn("S1", self.runs[1][1])

    def test_ended_at_its_cap_with_no_account_left_is_a_limit(self):
        first = cwf.Attempt(-15, b"", b"", progressed=False,
                            capped=[{"window": "weekly", "cap": 80, "until": iso(1)}])
        self.capped = {}

        def after_first(*a):
            self.capped = {"mt": [{"window": "weekly", "cap": 80, "until": iso(1)}],
                           "na": [{"window": "weekly", "cap": 80, "until": iso(1)}]}
            return first
        code, out, err = self.main(["-p", "hi", "--output-format", "json"], [after_first])
        self.assertEqual(code, 1)
        self.assertEqual([a for a, _ in self.runs], ["lt"])
        self.assertTrue(json.loads(out.strip())["is_error"])
        self.assertIn("hit your limit", err)

    def test_the_watcher_ends_its_own_child_when_the_account_reaches_its_cap(self):
        hits = [{"window": "five_hour", "cap": 80, "until": iso(1)}]
        with mock.patch.object(cwf, "CAP_CHECK_SECONDS", 0.2), \
             mock.patch.object(cwf, "capped_accounts", return_value={"mt": hits}), \
             mock.patch.object(cwf, "LOG", self.tmp / "fb.log"):
            run = cwf.run_child([sys.executable, "-c", "import time; time.sleep(30)"], b"", dict(os.environ), False, "mt")
        self.assertEqual(run.capped, hits)
        self.assertNotEqual(run.returncode, 0)

    def test_a_finished_run_seen_capped_late_stays_a_success(self):
        hits = [{"window": "five_hour", "cap": 80, "until": iso(1)}]
        script = ("import json, sys, time; print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', "
                  "'num_turns': 3})); sys.stdout.flush(); time.sleep(30)")
        with mock.patch.object(cwf, "CAP_CHECK_SECONDS", 0.3), \
             mock.patch.object(cwf, "capped_accounts", return_value={"mt": hits}), \
             mock.patch.object(cwf, "LOG", self.tmp / "fb.log"):
            run = cwf.run_child([sys.executable, "-c", script], b"", dict(os.environ), False, "mt")
        self.assertIsNone(run.capped)
        self.assertEqual(run.returncode, 0)

    def test_another_account_capped_does_not_end_the_run(self):
        with mock.patch.object(cwf, "CAP_CHECK_SECONDS", 0.1), \
             mock.patch.object(cwf, "capped_accounts", return_value={"na": [{"window": "weekly"}]}), \
             mock.patch.object(cwf, "LOG", self.tmp / "fb.log"):
            run = cwf.run_child([sys.executable, "-c", "import time; time.sleep(0.5); print('done')"], b"",
                                dict(os.environ), False, "mt")
        self.assertIsNone(run.capped)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, b"done"))


class WarmupCaps(unittest.TestCase):
    """The warm-up never warms an account at its cap, not even with -a."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="caps-warm-"))
        self.bin = self.tmp / "claude"
        self.bin.write_text("#!/bin/sh\ntag=lt\ncase \"$CLAUDE_CONFIG_DIR\" in *.mt) tag=mt;; *.na) tag=na;; esac\n"
                            "echo \"$tag\" >> \"$FAKE_LOG\"\necho '{\"is_error\":false,\"result\":\"hola\"}'\n")
        self.bin.chmod(0o755)
        self.log = self.tmp / "calls.log"
        self.home = self.tmp / "home"
        (self.home / ".local/bin").mkdir(parents=True)
        cfg = json.loads((HERE / "testdata" / "claude-accounts.json").read_text())
        cfg["quota_cache"] = str(self.tmp / "quota.json")
        self.cfg = self.tmp / "claude-accounts.json"
        self.cfg.write_text(json.dumps(cfg))
        now = dt.datetime.now(dt.timezone.utc)
        (self.tmp / "quota.json").write_text(json.dumps({"mt": {
            "fetched_at": now.isoformat(), "session": {"percent": 1, "resets_at": None},
            "weekly": {"percent": 92, "resets_at": (now + dt.timedelta(days=2)).isoformat()}}}))
        (self.tmp / "caps.json").write_text(json.dumps({"caps": {"mt": {"weekly": 90}}}))

    def run_warmup(self, *args):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "CLAUDE_REAL_BIN": str(self.bin),
               "WARMUP_STATE_DIR": str(self.tmp / "state"), "WARMUP_RETRY_SECONDS": "0", "FAKE_LOG": str(self.log),
               "WARMUP_SKIP_AFTER": "23:59:59", "WARMUP_WEEKDAYS": "1,2,3,4,5,6,7",
               "LATIDOS_CLAUDE_ACCOUNTS": str(self.cfg),
               "CLAUDE_ACCOUNTS_PAUSED_FILE": str(self.tmp / "paused.json"),
               "CLAUDE_ACCOUNTS_CAPS_FILE": str(self.tmp / "caps.json")}
        r = subprocess.run([sys.executable, str(HERE / "claude-quota-warmup.py"), *args], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return sorted(self.log.read_text().split()) if self.log.exists() else []

    def test_capped_is_skipped(self):
        self.assertEqual(self.run_warmup(), ["lt", "na"])

    def test_capped_is_skipped_even_when_named(self):
        self.assertEqual(self.run_warmup("--force", "-a", "mt"), [])


class QuotaResumeCaps(unittest.TestCase):
    def test_capped_account_not_woken(self):
        cqr = load("cqr_caps_t", "claude-quota-resume.py")
        past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
        chat = {"limit_uuid": "u1", "session": "s1", "reset_at": past, "limit_at": past}
        live = {"s1": {"pid": 5, "account": "mt", "socket": "/tmp/x.sock", "name": "tab"}}
        with mock.patch.object(cqr.accounts_config, "capped", return_value={"mt": [{"window": "weekly"}]}), \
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
