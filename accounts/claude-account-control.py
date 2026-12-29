#!/usr/bin/env python3
"""Control the default Claude account from a page (Latidos): state, activate, order.

  claude-account-control.py state                # JSON: active, priority, score per account, auto switch
  claude-account-control.py activate <tag>       # switch the default like claude-<tag>, then move idle Cursor tabs
  claude-account-control.py order lt,mt,na       # save the priority the auto switch weighs
  claude-account-control.py open-web [tag]       # claude.ai in the account's Chrome profile (default: active)
  claude-account-control.py pause <tag>          # never choose it again until resumed (L-280)
  claude-account-control.py resume <tag>         # make it eligible again
  claude-account-control.py cap <tag> <5h> <wk>  # most of each window it may spend, 5..100 in steps
                                                 # of 5 (100: no cap; L-322)
  claude-account-control.py drain <tag>          # move its Cursor tabs off it now, busy ones too
                                                 # (refused into a paused, spent or paying default,
                                                 # or when resumed or switched by hand meanwhile)

`pause` writes the paused set (claude-paused.json next to the order file, see
accounts_config.read_paused): the auto switch, the headless fallback, the quota wake-up
and the warm-up skip a paused account, and every auto switch tick moves its Cursor tabs
to the default account, busy or waiting ones too. At least one account stays unpaused.
`drain` does that move at once, under the same run lock and status file as `activate`
(kind "drain"); on the default account it first switches to the best unpaused one, and
then only when that account is paused. Terminal chats cannot be moved: `state` counts
them per account. `activate` on a paused account resumes it (a click on it is a choice).

`cap` writes claude-caps.json (accounts_config.read_caps): an account whose 5-hour or
weekly window reaches its cap is treated as paused until that window resets, and every
auto switch tick also stops what still runs on it (claude-auto-switch.py enforce_caps).
`activate` refuses a capped account (`capped`); `state` gives each account its `caps` and,
when it is at one, `capped` (the windows, their use and reset).

`activate` does the steps of a shell switch command without a terminal (login
check, Cursor's setting, shared pool, T3 Code, ~/.claude-active last), under the auto
switch's lock so it never races a tick, then moves the idle Cursor tabs (scope `idle`, the
same as claude-cursor-move without a terminal; the cut ones get "continúa"). The auto
switch sees the change as manual. Progress goes to a status file that `state` returns, so
a page can start it in the background and poll.

`order` writes ~/.config/latidos/claude-order.json (CLAUDE_ACCOUNTS_ORDER_FILE), read by
claude-auto-switch.py on its next tick. Every known account is kept: a list that misses
one gets it appended.

`open-web` (L-199) runs `open -na "Google Chrome" --args --profile-directory=<profile>
https://claude.ai` with the account's `chrome_profile` from the accounts config, the active
account (~/.claude-active) when no tag is given. It changes no account and no login.

Stdlib only. Prints JSON on stdout; exit 0 on success, 1 on failure, 2 on bad input.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("claude_auto_switch", HERE / "claude-auto-switch.py")
cas = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cas)

ACTIVATION = cas.STATE_DIR / "activation.json"
LOCK_WAIT = 90  # seconds to wait for a running tick before giving up


def out(data: dict, code: int = 0) -> int:
    print(json.dumps(data, ensure_ascii=False))
    return code


def read_activation() -> dict:
    try:
        data = json.loads(ACTIVATION.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_activation(data: dict) -> None:
    cas.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ACTIVATION.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, ACTIVATION)


# Worst case of a live run: 90 s lock wait, about 8 min of switch steps, a 20-min tab move.
STALE_ACTIVATION = dt.timedelta(minutes=35)
RUN_LOCK = cas.STATE_DIR / "activation.lock"  # computed at import; tests patch it (and ACTIVATION) directly


def run_lock_free() -> bool:
    """No activation holds the run lock (a killed run releases it at once). Accepted: the
    probe holds the lock for an instant, so an activation starting in that same instant is
    refused as busy (Latidos serialises its own state and activate calls)."""
    try:
        with RUN_LOCK.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
    except BlockingIOError:
        return False
    except OSError:
        return True


def activation_view(at: dt.datetime) -> dict:
    """The status file, with a run that never finished (killed, crashed) shown as failed:
    at once when the run lock is free, else after STALE_ACTIVATION (audit of 47)."""
    act = read_activation()
    if act.get("phase") in (None, "done"):
        return act
    begun = cas.parse_time(act.get("started_at"))
    if not begun or at - begun > STALE_ACTIVATION or run_lock_free():
        return dict(act, phase="done", ok=False, error="stale")
    return act


def state() -> int:
    at = cas.now()
    quota = cas.read_cache()
    current = cas.current_account()
    st = cas.load_state()
    skip = cas.upgrade_skip(st)
    paused = {t: v for t, v in cas.accounts_config.read_paused().items() if t in cas.ACCOUNTS}
    capped = cas.capped_now(at)
    counts = live_counts_all(cas.ORDER)  # one ps call for every account (audit of 113)
    accounts = []
    for tag in cas.ORDER:
        rep = quota.get(tag)
        s, w = cas.rooms(rep, at)
        # The account in use shows the score the rebalance compares (audit of 45).
        sc = cas.current_score(tag, rep, at) if tag == current else cas.score(tag, rep, at)
        weekly = (rep or {}).get("weekly") if isinstance(rep, dict) else None
        accounts.append({
            "tag": tag,
            "rank": cas.ORDER.index(tag) + 1,
            "weight": round(cas.priority_weight(tag), 3),
            "score": None if sc is None else round(sc, 2),
            "session_room": None if s is None else round(s, 1),
            "weekly_room": None if w is None else round(w, 1),
            "weekly_resets_at": weekly.get("resets_at") if isinstance(weekly, dict) else None,
            "fresh": cas.is_fresh(rep, at),
            "usable": cas.has_room(rep, at),
            "spent": bool(cas.spent_windows(rep, at)),
            "paying": cas.paying(rep, at),
            "skipped_until": skip.get(tag) if (cas.parse_time(skip.get(tag)) or at) > at else None,
            "paused": tag in paused,
            "paused_at": paused.get(tag),
            "caps": cas.accounts_config.caps_of(tag, cas.CAPS),
            "capped": capped.get(tag) or None,
            **counts.get(tag, {"cursor_tabs": None, "other_sessions": None}),
        })
    best = cas.ranked(quota, at, [a["tag"] for a in accounts if a["usable"] and not a["paused"] and not a["capped"]])
    return out({
        "active": current,
        "order": list(cas.ORDER),
        "order_source": ("env" if os.environ.get("CLAUDE_AUTO_SWITCH_ORDER")
                         else "file" if cas.read_order_file(cas.ORDER_FILE) else "default"),
        "accounts": accounts,
        "best": best[0] if best else None,
        "auto": {
            "enabled": not cas.OFF.exists(),
            "priority_bias": cas.PRIORITY_BIAS,
            "rebalance_ratio": cas.REBALANCE_RATIO,
            "last_switch_at": st.get("last_switch_at"),
            "last_from": st.get("last_from"),
            "last_to": st.get("last_to"),
            "last_reason": st.get("last_reason"),
        },
        "activation": activation_view(at),
        "at": at.isoformat(),
    })


def live_counts_all(tags) -> dict:
    """Live sessions per account: Cursor tabs (movable) and the others (terminal, VS Code,
    which only their owner can close). One ps call for all of them; both counts None for an
    account whose sessions could not be read or when ps failed (unknown, never 0: audit of
    113)."""
    unknown = {"cursor_tabs": None, "other_sessions": None}
    live: dict[str, list] = {}
    for tag in tags:
        try:
            live[tag] = cas.live_sessions(tag)
        except OSError:
            live[tag] = None
    vscode = [x["pid"] for rows in live.values() if rows for x in rows if x.get("entrypoint") == "claude-vscode"]
    cursor = cas.cursor_pids(vscode)
    res = {}
    for tag, rows in live.items():
        if rows is None or (cursor is None and any(x.get("entrypoint") == "claude-vscode" for x in rows)):
            res[tag] = dict(unknown)
            continue
        tabs = sum(1 for x in rows if x.get("entrypoint") == "claude-vscode" and x["pid"] in (cursor or set()))
        res[tag] = {"cursor_tabs": tabs, "other_sessions": len(rows) - tabs}
    return res


def live_counts(tag: str) -> dict:
    return live_counts_all([tag])[tag]


class LastAccount(Exception):
    pass


def set_paused(tag: str, on: bool) -> dict:
    """Pause or resume under the paused file's lock; pausing the last unpaused account
    raises LastAccount, decided under the same lock (audit of 112)."""
    def mutate(paused: dict) -> dict:
        if on and tag not in paused and not [t for t in cas.ACCOUNTS if t != tag and t not in paused]:
            raise LastAccount(tag)
        if on:
            paused.setdefault(tag, cas.now().isoformat())
        else:
            paused.pop(tag, None)
        return dict(paused)
    return cas.accounts_config.update_paused(mutate)


def pause(tag: str) -> int:
    if tag not in cas.ACCOUNTS:
        return out({"ok": False, "error": "unknown_account", "tag": tag}, 2)
    try:
        paused = set_paused(tag, True)
    except LastAccount:
        return out({"ok": False, "error": "last_account", "tag": tag}, 1)
    cas.log(f"{tag} paused from the control")
    return out({"ok": True, "tag": tag, "paused": sorted(t for t in paused if t in cas.ACCOUNTS),
                "active": cas.current_account() == tag, **live_counts(tag)})


def resume(tag: str) -> int:
    if tag not in cas.ACCOUNTS:
        return out({"ok": False, "error": "unknown_account", "tag": tag}, 2)
    paused = set_paused(tag, False)
    cas.log(f"{tag} resumed from the control")
    return out({"ok": True, "tag": tag, "paused": sorted(t for t in paused if t in cas.ACCOUNTS)})


def cap(tag: str, five_hour: str, weekly: str) -> int:
    """Save both caps of one account (L-322). 100 lifts a cap."""
    if tag not in cas.ACCOUNTS:
        return out({"ok": False, "error": "unknown_account", "tag": tag}, 2)
    values = {"five_hour": cas.accounts_config.valid_cap(five_hour), "weekly": cas.accounts_config.valid_cap(weekly)}
    if None in values.values():
        return out({"ok": False, "error": "bad_cap", "tag": tag}, 2)

    def mutate(caps: dict) -> None:
        caps[tag] = dict(values)
    cas.accounts_config.update_caps(mutate)
    cas.CAPS = cas.accounts_config.read_caps()
    cas.log(f"{tag} caps set from the control: 5 h {values['five_hour']} %, week {values['weekly']} %")
    hits = cas.capped_now().get(tag)
    return out({"ok": True, "tag": tag, "caps": values, "capped": hits or None,
                "active": cas.current_account() == tag})


def drain(tag: str) -> int:
    if tag not in cas.ACCOUNTS:
        return out({"ok": False, "error": "unknown_account", "tag": tag}, 2)
    cas.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with RUN_LOCK.open("a") as run_fh:
        try:
            fcntl.flock(run_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return out({"ok": False, "error": "busy", "tag": tag}, 1)
        started = cas.now().isoformat()
        write_activation({"tag": tag, "kind": "drain", "phase": "waiting", "started_at": started})
        try:
            return _drain(tag, started)
        except Exception as exc:
            res = {"tag": tag, "kind": "drain", "phase": "done", "ok": False, "error": "crashed",
                   "detail": repr(exc)[-300:], "started_at": started, "finished_at": cas.now().isoformat()}
            write_activation(res)
            return out(res, 1)


def _drain(tag: str, started: str) -> int:
    def done(res: dict, code: int) -> int:
        res = dict({"tag": tag, "kind": "drain", "phase": "done", "started_at": started,
                    "finished_at": cas.now().isoformat()}, **res)
        write_activation(res)
        return out(res, code)

    with cas.LOCK.open("a") as fh:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    return done({"ok": False, "error": "busy"}, 1)
                time.sleep(1)
        current = cas.current_account()
        target = current
        detail = ""
        if current == tag:
            # Leaving the default is what pausing it means; a drain alone never moves the
            # default (the menu offers it only on another account).
            if tag not in cas.paused_tags():
                return done({"ok": False, "error": "active_not_paused"}, 1)
            at = cas.now()
            st = cas.load_state()
            # A forced read first: cached numbers can say "no room" when there is (audit of 112).
            quota = {**cas.read_cache(), **cas.read_fresh()}
            if cas.current_account() != current:
                # Switched by hand during the read (up to 40 s): never overwrite that choice,
                # as the tick does (release 38, audit of 115).
                return done({"ok": False, "error": "changed_by_hand"}, 1)
            if tag not in cas.paused_tags():
                # Resumed during the read: stay on it (audit of 116).
                return done({"ok": False, "error": "resumed"}, 1)
            target = cas.pick(quota, current, at, {**(st.get("failed") or {}), **(st.get("spent") or {})},
                              free_only=True)
            if not target:
                return done({"ok": False, "error": "no_target"}, 1)
            write_activation({"tag": tag, "kind": "drain", "phase": "switching", "to": target, "started_at": started})
            ok, detail = cas.switch_to(target)
            if not ok:
                cas.log(f"pause: switch {current} -> {target} FAILED: {detail}")
                return done({"ok": False, "error": "switch_failed", "to": target, "detail": detail[-300:]}, 1)
            # Recorded as an automatic switch: the rebalance keeps working afterwards, as
            # after a switch on a spent account.
            st = cas.load_state()
            errors = cas.fresh_limit_errors(current, at)
            if errors:
                # Left on its limit too: skipped until the reset, so a resume does not bounce
                # straight back onto it (as the tick, audit of 116).
                named = [e["reset"] for e in errors if e.get("reset")]
                until = max(named) if named else (cas.usable_again_at(quota.get(current), at) or at + cas.SPENT_FALLBACK)
                st["spent"] = {**(st.get("spent") or {}), current: until.isoformat()}
            st.update(last_switch_at=at.isoformat(), last_attempt_at=at.isoformat(), last_from=current,
                      last_to=target, last_reason=cas.pause_word(current).replace("en ", "cuenta en ", 1),
                      last_kind="down", seen=target,
                      seen_at=cas.now().isoformat())
            for k in ("manual_at", "manual_left_spent", "manual_from", "no_target"):
                st.pop(k, None)
            cas.save_state(st)
            cas.log(f"pause: switched {current} -> {target} from the control; {detail}")
        elif current in cas.paused_tags():
            # Never into a paused default (audit of 115): it stays only because nothing else
            # had room or the switch is off.
            return done({"ok": False, "error": "default_paused", "to": current}, 1)
        elif cas.default_spent(cas.load_state(), current, cas.now()):
            # Never into a default that is spent or billing extra usage: the moved chats would
            # stop on its limit (audit of 113). A paused account is emptied by the tick once
            # the default has room again.
            return done({"ok": False, "error": "default_spent", "to": current}, 1)
        write_activation({"tag": tag, "kind": "drain", "phase": "moving", "to": target, "started_at": started})
        moved = cas.drain_tabs(tag)
        st = cas.load_state()
        st["seen_at"] = cas.now().isoformat()
        cas.save_state(st)
        cas.log(f"drain {tag} -> {target} from the control: {' | '.join(moved.splitlines())[:8000]}")
    summary = cas.move_summary(moved)
    counts: dict[str, int] = {}
    for e in summary or []:
        counts[e.get("outcome") or "?"] = counts.get(e.get("outcome") or "?", 0) + 1
    # Cut tabs that did not carry on by themselves: the page says to type continúa in them.
    stuck = [str(e.get("name") or "")[:40] for e in summary or [] if e.get("cut") and e.get("outcome") in cas.STUCK]
    return done({"ok": True, "to": target, "from": current, "detail": detail[-300:], "tabs": counts, "stuck": stuck,
                 "move_finished": summary is not None, **live_counts(tag)}, 0)


def activate(tag: str) -> int:
    if tag not in cas.ACCOUNTS:
        return out({"ok": False, "error": "unknown_account", "tag": tag}, 2)
    hits = cas.capped_now().get(tag)
    if hits:
        # A cap is never lifted by a click on the account: raise the cap first (L-322). The
        # status file is left alone: another run may own it (the page refuses this earlier).
        return out({"ok": False, "error": "capped", "tag": tag, "capped": hits}, 1)
    # The pause the click meant to lift: one made while this run goes on is kept (audit of 113).
    clicked_pause = cas.accounts_config.read_paused().get(tag)
    cas.STATE_DIR.mkdir(parents=True, exist_ok=True)
    # One activation at a time, decided atomically: the run lock is held for the whole run,
    # so a second one is refused at once and never overwrites the first one's progress
    # (audit of 46: check-then-write let two clicks both start).
    with RUN_LOCK.open("a") as run_fh:
        try:
            fcntl.flock(run_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return out({"ok": False, "error": "busy", "tag": tag}, 1)
        started = cas.now().isoformat()
        write_activation({"tag": tag, "phase": "waiting", "started_at": started})
        try:
            return _activate(tag, started, clicked_pause)
        except Exception as exc:  # the status file must never stay "switching" for ever
            res = {"tag": tag, "phase": "done", "ok": False, "error": "crashed", "detail": repr(exc)[-300:],
                   "started_at": started, "finished_at": cas.now().isoformat()}
            write_activation(res)
            return out(res, 1)


def _activate(tag: str, started: str, clicked_pause: str | None = None) -> int:
    cas.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with cas.LOCK.open("a") as fh:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    res = {"tag": tag, "phase": "done", "ok": False, "error": "busy", "started_at": started,
                           "finished_at": cas.now().isoformat()}
                    write_activation(res)
                    return out(res, 1)
                time.sleep(1)
        previous = cas.current_account()
        if previous == tag:
            write_activation({"tag": tag, "phase": "moving", "started_at": started})
            ok, detail = True, ""
        else:
            write_activation({"tag": tag, "phase": "switching", "started_at": started})
            ok, detail = cas.switch_to(tag)
        if not ok:
            res = {"tag": tag, "phase": "done", "ok": False, "error": "switch_failed", "detail": detail[-300:],
                   "from": previous, "started_at": started, "finished_at": cas.now().isoformat()}
            write_activation(res)
            cas.log(f"manual switch {previous} -> {tag} from the control FAILED: {detail}")
            return out(res, 1)
        if clicked_pause is not None:
            # Activating a paused account is a choice to use it: resumed once the switch
            # worked, still under the auto switch lock, so the next tick does not leave it
            # again and a refused or failed activation leaves the pause as it was (audit
            # of 112). Only the pause the click saw: a new one made meanwhile stays (113).
            def lift(paused: dict) -> bool:
                if paused.get(tag) == clicked_pause:
                    paused.pop(tag)
                    return True
                return False
            if cas.accounts_config.update_paused(lift):
                cas.log(f"{tag} resumed by activating it from the control")
        st = cas.load_state()
        left = st.get("seen") or previous
        # Also when the account clicked is already the default: a click on it is a choice
        # to stay, so no rebalance takes it away until the next automatic switch (audit of
        # 48), the same rule as a claude-<tag> typed in a terminal.
        # Recorded now, before the tab move that may take minutes (audit of 45), also when
        # the default was already changed in a terminal and no tick saw it yet (audit of
        # 46): the account left is the one the tick last saw.
        cas.record_manual(st, left, tag, cas.now())
        # A "no account with room" left by the previous default does not hold for this one
        # (audit of 117: a drain into it was refused as spent until the next tick).
        st.pop("no_target", None)
        cas.save_state(st)
        cas.log(f"manual switch {previous} -> {tag} from the control; {detail}")
        write_activation({"tag": tag, "phase": "moving", "from": previous, "started_at": started})
        moved = cas.run([sys.executable, str(cas.CURSOR_TOOL), "--move-open", "--scope", "idle", "--summary"],
                        timeout=1200)[1]
        # The move held the lock for minutes, so no tick saved seen_at meanwhile: renew it
        # while the default is still the one seen, as the tick does after its own follow-up
        # move (A-24); a switch made by hand meanwhile is then judged as fresh (audit of 46).
        # Always, as the tick does after its own move (A-24): a terminal switch made during
        # the move is then judged on fresh numbers by the next tick (audit of 47).
        st = cas.load_state()
        st["seen_at"] = cas.now().isoformat()
        cas.save_state(st)
    summary = cas.move_summary(moved)
    counts: dict[str, int] = {}
    for e in summary or []:
        counts[e.get("outcome") or "?"] = counts.get(e.get("outcome") or "?", 0) + 1
    res = {"tag": tag, "phase": "done", "ok": True, "from": previous, "detail": detail[-300:],
           "tabs": counts, "move_finished": summary is not None,
           "started_at": started, "finished_at": cas.now().isoformat()}
    write_activation(res)
    return out(res)


def order(raw: str) -> int:
    tags = [t.strip() for t in raw.split(",") if t.strip()]
    unknown = [t for t in tags if t not in cas.ACCOUNTS]
    if unknown or not tags or len(set(tags)) != len(tags):
        return out({"ok": False, "error": "bad_order", "unknown": unknown}, 2)
    full = tags + [t for t in cas.ACCOUNTS if t not in tags]
    cas.ORDER_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = cas.ORDER_FILE.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"order": full, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}) + "\n")
    os.replace(tmp, cas.ORDER_FILE)
    cas.log(f"priority set to {' > '.join(full)} from the control")
    return out({"ok": True, "order": full, "env_overrides": bool(os.environ.get("CLAUDE_AUTO_SWITCH_ORDER"))})


CLAUDE_WEB = "https://claude.ai"


def open_web(tag: str | None = None) -> int:
    """Open claude.ai in the Chrome profile of `tag` (default: the active account)."""
    tag = tag or cas.current_account()
    acc = cas.CFG.by_tag.get(tag)
    if acc is None:
        return out({"ok": False, "error": "unknown_account", "tag": tag}, 2)
    if not acc.chrome_profile:
        return out({"ok": False, "error": "no_chrome_profile", "tag": tag}, 1)
    cmd = ["open", "-na", "Google Chrome", "--args", f"--profile-directory={acc.chrome_profile}", CLAUDE_WEB]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return out({"ok": False, "error": "open_failed", "tag": tag, "detail": str(exc)[:200]}, 1)
    if res.returncode != 0:
        return out({"ok": False, "error": "open_failed", "tag": tag, "detail": (res.stderr or res.stdout)[-200:]}, 1)
    return out({"ok": True, "tag": tag, "profile": acc.chrome_profile, "url": CLAUDE_WEB})


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] == "state":
        return state()
    if len(argv) == 2 and argv[0] == "activate":
        return activate(argv[1])
    if len(argv) == 2 and argv[0] == "order":
        return order(argv[1])
    if len(argv) == 4 and argv[0] == "cap":
        return cap(argv[1], argv[2], argv[3])
    if len(argv) == 2 and argv[0] in ("pause", "resume", "drain"):
        return {"pause": pause, "resume": resume, "drain": drain}[argv[0]](argv[1])
    if 1 <= len(argv) <= 2 and argv[0] == "open-web":
        return open_web(argv[1] if len(argv) == 2 else None)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
