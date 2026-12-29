"""The Claude Code accounts of this machine, read from the user config.

Every tool in this folder takes its accounts from one file, so nothing personal lives in
the code: `claude-accounts.json` in the Latidos config dir (`LATIDOS_CONFIG_DIR`, else
`$XDG_CONFIG_HOME/latidos`, else `~/.config/latidos`), or the file named by
`LATIDOS_CLAUDE_ACCOUNTS`. `claude-accounts.example.json` in `config/` shows every key.

    {
      "accounts": [
        {"tag": "work", "label": "Work", "email": "me@example.com", "config_dir": "",
         "keychain": "Claude Code-credentials", "chrome_profile": "Profile 1"},
        {"tag": "home", "label": "Home", "email": "me@example.org", "config_dir": "~/.claude.home"}
      ],
      "order": ["work", "home"],
      "notify": ["~/bin/notify.sh", "--quiet"]
    }

`config_dir` "" is the default account: Claude Code runs it with CLAUDE_CONFIG_DIR unset
(on macOS its Keychain login depends on that), its folder is ~/.claude. Exactly one
account should be the default; when none is, the first account is treated as the default
for the "unknown account" fallback only.

No file, a broken file or no accounts: the tools run with an empty list and do nothing
harmful (the auto switch says so and exits, the fallback runs the plain CLI).

`notify` is the argv prefix of a notifier, a path or a command in PATH; it is called as
`<notify...> <level> <title> <body>` with level info, ok, warn or crit.

Standard library only (Python 3.9+).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
_TAG_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.")


def config_path() -> Path:
    if os.environ.get("LATIDOS_CLAUDE_ACCOUNTS"):
        return Path(os.path.expanduser(os.environ["LATIDOS_CLAUDE_ACCOUNTS"]))
    base = os.environ.get("LATIDOS_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or str(HOME / ".config"), "latidos")
    return Path(os.path.expanduser(base)) / "claude-accounts.json"


def order_file_path() -> Path:
    """The priority the Latidos cards save (`claude-order.json`): CLAUDE_ACCOUNTS_ORDER_FILE,
    else next to the accounts config's default place (same rules as Latidos' config dir)."""
    if os.environ.get("CLAUDE_ACCOUNTS_ORDER_FILE"):
        return Path(os.path.expanduser(os.environ["CLAUDE_ACCOUNTS_ORDER_FILE"]))
    base = os.environ.get("LATIDOS_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or str(HOME / ".config"), "latidos")
    return Path(os.path.expanduser(base)) / "claude-order.json"


def read_order_file(path: Path) -> str | None:
    """The saved priority (`{"order": ["work", "home"]}`) as "work,home", or None."""
    try:
        order = json.loads(path.read_text()).get("order")
    except (OSError, ValueError, AttributeError):
        return None
    return ",".join(str(t) for t in order) if isinstance(order, list) and order else None


def paused_file_path() -> Path:
    """The accounts paused from the Latidos cards (`claude-paused.json`, L-280):
    CLAUDE_ACCOUNTS_PAUSED_FILE, else next to the order file."""
    if os.environ.get("CLAUDE_ACCOUNTS_PAUSED_FILE"):
        return Path(os.path.expanduser(os.environ["CLAUDE_ACCOUNTS_PAUSED_FILE"]))
    return order_file_path().with_name("claude-paused.json")


def read_paused(path: Path | None = None) -> dict[str, str]:
    """Paused accounts, {tag: paused_at ISO}. A paused account is never chosen by the
    automatic switch, the headless fallback, the quota wake-up or the warm-up, and its
    Cursor tabs are moved off it, busy ones too, until it is resumed. A missing or broken
    file pauses nothing."""
    try:
        data = json.loads((path or paused_file_path()).read_text())
    except (OSError, ValueError):
        return {}
    paused = data.get("paused") if isinstance(data, dict) else None
    if not isinstance(paused, dict):
        return {}
    return {str(t): str(v or "") for t, v in paused.items() if isinstance(t, str) and t}


def write_paused(paused: dict[str, str], path: Path | None = None) -> None:
    """Replace the paused set atomically."""
    import datetime as _dt
    path = path or paused_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"paused": dict(sorted(paused.items())),
                               "updated_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}) + "\n")
    os.replace(tmp, path)


def update_paused(mutate, path: Path | None = None):
    """Run `mutate(paused)` on the paused set as it is now and save it, under an exclusive
    lock next to the file, so two writers never lose each other's change (audit of 112).
    Returns what `mutate` returns; it may raise to abort without writing."""
    import fcntl
    path = path or paused_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            paused = read_paused(path)
            before = dict(paused)
            result = mutate(paused)
            if paused != before:
                write_paused(paused, path)
            return result
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


# ---- Caps (L-322) ----------------------------------------------------------------------
#
# A cap is the most of a window (the 5-hour one or the week) an account may spend, set from
# the Latidos cards (or a page relaying their control) in steps of CAP_STEP. 100 is no cap. An account whose
# window has reached its cap is "capped" until that window resets: the automatic switch
# leaves it at once, moves its Cursor tabs and stops its other chats, the headless fallback
# never runs on it (and ends a run that reaches it), the wake-up and the warm-up skip it,
# and `activate` refuses it. Whoever spent it (our agents or anything else) does not matter:
# the numbers come from the quota source, which reads the account's own usage.

CAP_WINDOWS = ("five_hour", "weekly")
CAP_REPORT_KEY = {"five_hour": "session", "weekly": "weekly"}  # the quota source's names
CAP_STEP = 5
CAP_MIN = 5


def caps_file_path() -> Path:
    """`claude-caps.json` next to the paused file (CLAUDE_ACCOUNTS_CAPS_FILE overrides it)."""
    if os.environ.get("CLAUDE_ACCOUNTS_CAPS_FILE"):
        return Path(os.path.expanduser(os.environ["CLAUDE_ACCOUNTS_CAPS_FILE"]))
    return paused_file_path().with_name("claude-caps.json")


def valid_cap(value) -> int | None:
    """A cap as an int between CAP_MIN and 100 on a CAP_STEP step, else None."""
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if num != num or num < CAP_MIN or num > 100 or num != int(num) or int(num) % CAP_STEP:
        return None
    return int(num)


def read_caps(path: Path | None = None) -> dict[str, dict[str, int]]:
    """{tag: {"five_hour": n, "weekly": n}} with only the caps below 100. A missing or
    broken file, or a bad value, caps nothing (that value only)."""
    try:
        data = json.loads((path or caps_file_path()).read_text())
    except (OSError, ValueError):
        return {}
    caps = data.get("caps") if isinstance(data, dict) else None
    if not isinstance(caps, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for tag, entry in caps.items():
        if not isinstance(tag, str) or not tag or not isinstance(entry, dict):
            continue
        kept = {w: valid_cap(entry.get(w)) for w in CAP_WINDOWS}
        kept = {w: v for w, v in kept.items() if v is not None and v < 100}
        if kept:
            out[tag] = kept
    return out


def caps_of(tag: str, caps: dict | None = None) -> dict[str, int]:
    """Both caps of one account, 100 where none is set."""
    mine = (read_caps() if caps is None else caps).get(tag) or {}
    return {w: int(mine.get(w, 100)) for w in CAP_WINDOWS}


def update_caps(mutate, path: Path | None = None):
    """Run `mutate(caps)` on the caps as they are now and save them under a lock, like
    update_paused. Caps of 100 are dropped from the file."""
    import fcntl
    import datetime as _dt
    path = path or caps_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            caps = read_caps(path)
            result = mutate(caps)
            clean = {t: {w: v for w, v in e.items() if v < 100} for t, e in caps.items()}
            clean = {t: e for t, e in sorted(clean.items()) if e}
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"caps": clean, "updated_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}) + "\n")
            os.replace(tmp, path)
            return result
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _when(value):
    import datetime as _dt
    if not isinstance(value, str) or not value:
        return None
    try:
        t = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)


def window_used(win, at) -> float | None:
    """Percent used of one quota window: 0 once past its reset, 100 when full or locked."""
    if not isinstance(win, dict):
        return None
    reset = _when(win.get("resets_at"))
    if reset and reset <= at:
        return 0.0
    if win.get("full") or win.get("locked"):
        return 100.0
    try:
        return float(win.get("percent"))
    except (TypeError, ValueError):
        return None


def cap_hits(report, caps: dict[str, int], at) -> list[dict]:
    """The windows of one account at or over their cap: [{window, used, cap, until}].
    The numbers may be of any age: a window seen at its cap stays capped until its reset
    (`until`, None when the source gave no reset time), whatever happened since."""
    hits = []
    if not isinstance(report, dict):
        return hits
    for window in CAP_WINDOWS:
        cap = int(caps.get(window, 100))
        if cap >= 100:
            continue
        win = report.get(CAP_REPORT_KEY[window])
        used = window_used(win, at)
        if used is None or used < cap:
            continue
        hits.append({"window": window, "used": round(used, 1), "cap": cap,
                     "until": (win or {}).get("resets_at") if isinstance(win, dict) else None})
    return hits


def read_quota_cache(path: Path | None = None) -> dict:
    """{tag: report} from the quota source's cache file (CONFIG.quota_cache)."""
    try:
        data = json.loads((path or CONFIG.quota_cache).read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        return {a["tag"]: a for a in data["accounts"] if isinstance(a, dict) and isinstance(a.get("tag"), str)}
    return {t: r for t, r in data.items() if isinstance(t, str) and isinstance(r, dict)} if isinstance(data, dict) else {}


def capped(quota: dict | None = None, at=None, caps: dict | None = None) -> dict[str, list[dict]]:
    """{tag: hits} of every account at one of its caps now (quota: {tag: report}, the cache
    file when not given)."""
    import datetime as _dt
    at = at or _dt.datetime.now(_dt.timezone.utc)
    caps = read_caps() if caps is None else caps
    if not caps:
        return {}
    quota = read_quota_cache() if quota is None else quota
    out = {}
    for tag, mine in caps.items():
        hits = cap_hits(quota.get(tag), mine, at)
        if hits:
            out[tag] = hits
    return out


def runs_dir() -> Path:
    """Where the headless fallback marks its running `claude -p` runs, one file per run
    (CLAUDE_ACCOUNTS_RUNS_DIR overrides it): the cap watch counts their accounts as in use
    (audit of 154: a run on another account than the default left no session record)."""
    if os.environ.get("CLAUDE_ACCOUNTS_RUNS_DIR"):
        return Path(os.path.expanduser(os.environ["CLAUDE_ACCOUNTS_RUNS_DIR"]))
    return HOME / ".local/state/claude-auto-switch/runs"


def mark_run(pid: int, account: str) -> Path | None:
    """Record a running headless run; returns the marker to remove when it ends."""
    import datetime as _dt
    try:
        d = runs_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{int(pid)}.json"
        path.write_text(json.dumps({"pid": int(pid), "account": account, "lstart": _lstart(int(pid)),
                                    "started": _dt.datetime.now(_dt.timezone.utc).isoformat()}))
        return path
    except OSError:
        return None


def _lstart(pid: int) -> str:
    """The process's start time as `ps -o lstart` in UTC, "" when unknown."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=6, env={**os.environ, "TZ": "UTC"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(out.split())


def accounts_running() -> set[str]:
    """Accounts with a live headless run: a marker whose process is alive and started when
    the marker says (a reused PID does not count, audit of 155); stale markers go."""
    out = set()
    try:
        files = list(runs_dir().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            data = json.loads(f.read_text())
            pid, account = int(data["pid"]), str(data["account"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        alive = True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            pass
        if alive and data.get("lstart") and _lstart(pid) != data.get("lstart"):
            alive = False  # the PID now belongs to another process
        if not alive:
            try:
                f.unlink()
            except OSError:
                pass
            continue
        out.add(account)
    return out


def cap_text(hits: list[dict]) -> str:
    """"5 h al 80 %" / "semana al 90 %" for messages (Spanish, like the other notices: L-154)."""
    return ", ".join(("5 h" if h["window"] == "five_hour" else "semana") + f" al {h['cap']} %" for h in hits)


class Account:
    """One Claude login: `dir` is its config folder, `env` the CLAUDE_CONFIG_DIR value to run
    it with (None for the default account, which runs with the variable unset)."""

    def __init__(self, raw: dict):
        self.tag = str(raw["tag"])
        self.label = str(raw.get("label") or self.tag)
        self.email = str(raw.get("email") or "")
        # One user can sit in several claude.ai organisations, each its own subscription
        # with its own quota: then the e-mail alone does not tell two accounts apart and
        # `org_id` (oauthAccount.organizationUuid) does. Empty: any organisation (L-296).
        self.org_id = str(raw.get("org_id") or "").strip().lower()
        self.org_name = str(raw.get("org_name") or "").strip()
        cfg = str(raw.get("config_dir") or "")
        self.default = cfg == ""
        self.dir = HOME / ".claude" if self.default else Path(os.path.expanduser(cfg))
        self.env = None if self.default else str(self.dir)
        # The CLAUDE_CONFIG_DIR as written in shells and settings ("~/.claude.x").
        self.home_form = None if self.default else (cfg if cfg.startswith("~") else str(self.dir))
        self.keychain = str(raw.get("keychain") or "")
        self.chrome_profile = str(raw.get("chrome_profile") or "")
        self.raw = raw

    def __repr__(self) -> str:
        return f"Account({self.tag!r})"

    def expected(self) -> str:
        """Who this account must be logged in as, for messages: the e-mail plus the
        organisation when the account names one."""
        org = self.org_name or self.org_id
        return f"{self.email} ({org})" if org and self.email else self.email

    def login_matches(self, email, org_id) -> bool:
        """True when a login (e-mail, organisation id) is this account's: the same e-mail
        (any case) and, when the account names an organisation and the login reports one,
        that one. An unknown organisation (an older CLI) is not a mismatch, as in
        claude_accounts.identity_problem (audit of 127)."""
        if not isinstance(email, str) or not email:
            return False
        if self.email and email.lower() != self.email.lower():
            return False
        if not self.org_id or not isinstance(org_id, str) or not org_id.strip():
            return True
        return org_id.strip().lower() == self.org_id


class Config:
    def __init__(self, raw: dict, path: Path):
        self.path = path
        self.raw = raw
        accounts, seen = [], set()
        for a in raw.get("accounts") or []:
            tag = a.get("tag") if isinstance(a, dict) else None
            if not isinstance(tag, str) or not tag or set(tag) - _TAG_OK or tag in seen:
                _say(f"accounts: {path}: skipping a bad or repeated account {tag!r}")
                continue
            seen.add(tag)
            accounts.append(Account(a))
        self.accounts = accounts
        self.by_tag = {a.tag: a for a in accounts}
        self.tags = [a.tag for a in accounts]
        order = [t for t in (raw.get("order") or []) if t in self.by_tag]
        self.order = list(dict.fromkeys(order + self.tags))
        defaults = [a.tag for a in accounts if a.default]
        self.default_tag = defaults[0] if defaults else (self.tags[0] if self.tags else "")
        self.pool = Path(os.path.expanduser(str(raw.get("pool") or "~/.claude-shared")))
        self.active_file = Path(os.path.expanduser(str(raw.get("active_file") or "~/.claude-active")))
        notify = raw.get("notify") or []
        if isinstance(notify, str):
            notify = [notify]
        self.notify_argv = [os.path.expanduser(str(x)) for x in notify] if isinstance(notify, list) else []
        self.quota_api = str(raw.get("quota_api") or "")
        # Extra headers the quota source wants on a forced read (a CSRF marker, say).
        qh = raw.get("quota_headers")
        self.quota_headers = {str(k): str(v) for k, v in qh.items()} if isinstance(qh, dict) else {}
        self.quota_cache = Path(os.path.expanduser(str(raw.get("quota_cache") or "~/.local/state/claude-quota/claude-quota.json")))
        self.timezone = str(raw.get("timezone") or "")
        self.companion_id = str(raw.get("companion_id") or "latidos.claude-relaunch")
        self.settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}

    def tag_for_dir(self, value: str | None) -> str:
        """Account tag of a CLAUDE_CONFIG_DIR value: empty is the default account; an
        unknown dir is returned as is."""
        if not value:
            return self.default_tag
        p = os.path.realpath(os.path.expanduser(value.rstrip("/")))
        for a in self.accounts:
            if os.path.realpath(str(a.dir)) == p:
                return a.tag
        return value

    def notify(self, level: str, title: str, body: str, timeout: int = 60) -> bool:
        """Run the configured notifier as `<notify...> <level> <title> <body>` (levels: info,
        ok, warn, crit). No notifier: nothing is sent, False."""
        # A path or a command found in PATH (terminal-notifier, say).
        if not self.notify_argv or not (Path(self.notify_argv[0]).exists() or shutil.which(self.notify_argv[0])):
            return False
        try:
            subprocess.run(self.notify_argv + [level, title, body], capture_output=True, timeout=timeout)
            return True
        except (OSError, subprocess.SubprocessError):
            return False


def zone(name: str = ""):
    """A tzinfo: the named IANA zone when it exists, else this machine's zone (from
    /etc/localtime, so it follows summer time), else a fixed offset as a last resort. A typo
    in the config never stops a tool (audit of 82)."""
    from zoneinfo import ZoneInfo
    for candidate in (name, _tz_env_name(), _localtime_name()):
        if candidate:
            try:
                return ZoneInfo(candidate)
            except (ValueError, OSError, KeyError) as exc:  # ZoneInfoNotFoundError is a KeyError
                if candidate == name:
                    _say(f"accounts: unknown timezone {name!r} ({type(exc).__name__}), using the local one")
    import datetime as _dt
    return _dt.datetime.now().astimezone().tzinfo


def _say(msg: str) -> None:
    """A warning for a person only: under launchd stderr is the log and these tools run
    every minute (audits of 83 and 84)."""
    if sys.stderr.isatty():
        print(msg, file=sys.stderr)


def _tz_env_name() -> str:
    """$TZ as a zone name: "Europe/Madrid", "UTC", or a path into a zoneinfo folder. A name
    that does not exist falls through to /etc/localtime (audit of 84)."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if "zoneinfo/" in tz:
        tz = tz.split("zoneinfo/", 1)[1]
    return "" if tz.startswith("/") else tz


def _localtime_name() -> str:
    """The zone /etc/localtime links to."""
    try:
        target = os.path.realpath("/etc/localtime")
    except OSError:
        return ""
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    try:
        raw = json.loads(path.read_text())
        if not isinstance(raw, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        _say(f"accounts: ignoring {path}: {exc}")
        raw = {}
    return Config(raw, path)


CONFIG = load()
