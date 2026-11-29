#!/usr/bin/env python3
"""Claude.ai logins of this Mac: when each one expires, and a one-click browser renewal.

Each Claude Code account of the accounts config (accounts_config.py) keeps its OAuth
login in its own Keychain item. The login lasts about 30 days (`refreshTokenExpiresAt`, the
`loginExpiresAt` that `claude auth status` reports); after that Claude Code asks for /login.

  status [--json]        every account: login expiry, state, the login's email, the warm-up
  login TAG [TAG...]     renew those logins in their Chrome profile, in parallel
  login --expired        only the expired, missing or wrong ones
  login --soon           expired ones plus those within soon_days
  login --all            every account

Status reads the Keychain item with `security` and keeps two timestamps and the plan: tokens
never leave this process and are never printed. No Claude Code process is started for it.

A login runs `claude auth login --claudeai --email <email>` under the account's config dir
(CLAUDE_CONFIG_DIR unset for the default account) with BROWSER pointing to a small script
that opens the sign-in page in the account's Chrome profile. Claude.ai is already signed in
there, so it takes one click on "Authorize"; the page returns to Claude Code's localhost
callback and Claude Code writes the new login to the Keychain itself. Afterwards the login's
email is checked against the account's: a mismatch (someone authorised with another user)
is reported loudly, exit 2.

Cursor's two logins (L-292) ride along under `cursor` in the status: `cursor-cli` (the
`cursor-agent` token in the Keychain) and `cursor-ide` (the editor's token in its
state.vscdb). Only the `exp` of each token is read. `login cursor-cli` runs `cursor-agent
login` with NO_OPEN_BROWSER=1, takes the cursor.com sign-in link it prints and opens it in
the Chrome profile of the optional config entry `cursor` ({"chrome_profile", "email"}).
The editor's login cannot be driven from outside: `login cursor-ide` brings that Chrome
profile to the front (links from other apps open in the last active profile) and opens
Cursor, where its "Log in" finishes the renewal. `--expired`, `--soon` and `--all` include
`cursor-cli`, never `cursor-ide`.

Exit codes: 0 fine, 1 a login failed or timed out, 2 a login landed on the wrong user,
3 config error, 4 a login for that account is already running.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import fcntl
import json
import base64
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home()
TOOL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOL_DIR))
import accounts_config  # noqa: E402  (sibling module: where the accounts config lives)
# The shared accounts config: tag, label, email, config_dir, keychain, chrome_profile per
# account, and `settings` (soon_days, notify_days, login_timeout_seconds).
CONFIG = Path(os.environ.get("CLAUDE_ACCOUNTS_CONFIG") or accounts_config.config_path())
STATE_DIR = Path(os.environ.get("CLAUDE_ACCOUNTS_STATE") or HOME / ".local/state/claude-accounts")
LOG = Path(os.environ.get("CLAUDE_ACCOUNTS_LOG") or HOME / "Library/Logs/claude-accounts.log")
CLAUDE_BIN = os.environ.get("CLAUDE_ACCOUNTS_CLAUDE_BIN") or str(HOME / ".local/bin/claude")
SECURITY_BIN = os.environ.get("CLAUDE_ACCOUNTS_SECURITY_BIN") or "/usr/bin/security"
DEFAULT_JSON = Path(os.environ.get("CLAUDE_ACCOUNTS_DEFAULT_JSON") or HOME / ".claude.json")
WARMUP_STATE = Path(os.environ.get("CLAUDE_ACCOUNTS_WARMUP_STATE") or HOME / ".local/state/claude-quota-warmup/state.json")
KEYCHAIN_TIMEOUT = 10
CURSOR_AGENT_BIN = os.environ.get("CLAUDE_ACCOUNTS_CURSOR_AGENT_BIN") or str(HOME / ".local/bin/cursor-agent")
CURSOR_CLI_CONFIG = Path(os.environ.get("CLAUDE_ACCOUNTS_CURSOR_CLI_CONFIG") or HOME / ".cursor/cli-config.json")
CURSOR_STATE_DB = Path(os.environ.get("CLAUDE_ACCOUNTS_CURSOR_STATE_DB")
                       or HOME / "Library/Application Support/Cursor/User/globalStorage/state.vscdb")
CURSOR_APP = os.environ.get("CLAUDE_ACCOUNTS_CURSOR_APP") or "Cursor"
OPEN_BIN = os.environ.get("CLAUDE_ACCOUNTS_OPEN_BIN") or "/usr/bin/open"
CURSOR_TAGS = ("cursor-cli", "cursor-ide")
# The only links `login cursor-cli` opens: Cursor's own sign-in page.
CURSOR_LOGIN_URL = re.compile(r"https://cursor\.com/loginDeepControl\?[A-Za-z0-9_\-=&%.]+")

BROWSER_SCRIPT = """#!/bin/sh
# Written by claude_accounts.py: open the Claude sign-in page in one Chrome profile.
# The profile comes from the environment, never from a command line.
if [ -n "$CLAUDE_ACCOUNTS_CHROME_PROFILE" ]; then
  exec "${CLAUDE_ACCOUNTS_OPEN_BIN:-/usr/bin/open}" -na "Google Chrome" --args --profile-directory="$CLAUDE_ACCOUNTS_CHROME_PROFILE" "$1"
fi
exec "${CLAUDE_ACCOUNTS_OPEN_BIN:-/usr/bin/open}" "$1"
"""


class ConfigError(Exception):
    pass


@dataclass
class Account:
    tag: str
    label: str
    email: str
    config_dir: str  # absolute, "" = CLAUDE_CONFIG_DIR unset
    keychain: str
    chrome_profile: str = ""
    # claude.ai organisation of the subscription, for a user in several (L-296).
    org_id: str = ""
    org_name: str = ""

    def expected(self) -> str:
        org = self.org_name or self.org_id
        return f"{self.email} ({org})" if org and self.email else self.email


def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, file=sys.stderr, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_config() -> tuple[dict, list[Account]]:
    try:
        raw = json.loads(CONFIG.read_text())
        if not isinstance(raw, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"config {CONFIG}: {exc}") from exc
    settings = {"soon_days": 3, "notify_days": 2, "login_timeout_seconds": 300, **(raw.get("settings") or {})}
    accounts, seen = [], set()
    for a in raw.get("accounts") or []:
        if not isinstance(a, dict):
            raise ConfigError("config: an account entry is not an object")
        tag = a.get("tag")
        # Same rule as accounts_config.py (audits of 82 and 83: a string, no trimming).
        if (not isinstance(tag, str) or not tag or set(tag) - accounts_config._TAG_OK or tag in seen
                or tag in CURSOR_TAGS):
            raise ConfigError(f"config: bad, repeated or reserved (cursor-cli, cursor-ide) tag {tag!r}")
        seen.add(tag)
        cdir = str(a.get("config_dir", "")).strip()
        cdir = str(Path(cdir).expanduser()) if cdir else ""
        profile = str(a.get("chrome_profile", "")).strip()
        if profile and not all(c.isalnum() or c in " -_" for c in profile):
            raise ConfigError(f"config: chrome_profile {profile!r} of {tag} has unexpected characters")
        accounts.append(Account(tag=tag, label=str(a.get("label") or tag), email=str(a.get("email", "")).strip(),
                                config_dir=cdir, keychain=str(a.get("keychain", "")).strip(), chrome_profile=profile,
                                org_id=str(a.get("org_id") or "").strip().lower(),
                                org_name=str(a.get("org_name") or "").strip()))
    if not accounts:
        raise ConfigError("config: no accounts")
    cur = raw.get("cursor") or {}
    if not isinstance(cur, dict):
        raise ConfigError("config: cursor is not an object")
    profile = str(cur.get("chrome_profile", "")).strip()
    if profile and not all(c.isalnum() or c in " -_" for c in profile):
        raise ConfigError(f"config: chrome_profile {profile!r} of cursor has unexpected characters")
    settings["_cursor"] = {"chrome_profile": profile, "email": str(cur.get("email", "")).strip()}
    return settings, accounts


def read_keychain(service: str) -> dict | None:
    """The login's timestamps and plan, or None when there is no item. Tokens are dropped here."""
    try:
        proc = subprocess.run([SECURITY_BIN, "find-generic-password", "-a", os.environ.get("USER", ""), "-s", service, "-w"],
                              capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise RuntimeError("el Llavero no contestó")
    if proc.returncode == 44:  # item not found
        return None
    if proc.returncode != 0:
        raise RuntimeError(f"Llavero: código {proc.returncode}")
    try:
        oauth = json.loads(proc.stdout).get("claudeAiOauth") or {}
    except (ValueError, AttributeError):
        raise RuntimeError("Llavero: contenido ilegible")
    return {
        "has_refresh": bool(oauth.get("refreshToken")),
        "refresh_expires_ms": oauth.get("refreshTokenExpiresAt")
        if isinstance(oauth.get("refreshTokenExpiresAt"), int) and 0 < oauth["refreshTokenExpiresAt"] < 1e14 else None,
        "access_expires_ms": oauth.get("expiresAt") if isinstance(oauth.get("expiresAt"), int) else None,
        "plan": str(oauth.get("subscriptionType") or ""),
    }


def login_identity(acct: Account) -> tuple[str | None, str | None, str | None]:
    """(email, organisation id, organisation name) of the login, from its .claude.json."""
    path = Path(acct.config_dir) / ".claude.json" if acct.config_dir else DEFAULT_JSON
    try:
        oa = json.loads(path.read_text()).get("oauthAccount") or {}
    except (OSError, ValueError, AttributeError):
        return None, None, None
    if not isinstance(oa, dict):
        return None, None, None
    pick = lambda k: oa.get(k) if isinstance(oa.get(k), str) and oa.get(k) else None
    return pick("emailAddress"), pick("organizationUuid"), pick("organizationName")


def login_email(acct: Account) -> str | None:
    return login_identity(acct)[0]


def identity_problem(acct: Account, email: str | None, org_id: str | None, org_name: str | None) -> str | None:
    """Why a login is not this account's (another user, or the same user in another
    organisation), or None. Unknown parts (no .claude.json yet) are not a problem."""
    if email and acct.email and email.lower() != acct.email.lower():
        return f"login de {email}"
    if email and acct.org_id and org_id and org_id.lower() != acct.org_id:
        return f"login en la organización {org_name or org_id}, no en {acct.org_name or acct.org_id}"
    return None


def iso_ms(ms: int | None) -> str | None:
    return dt.datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds") if ms else None


def lock_path(acct: Account | str) -> Path:
    return STATE_DIR / f"login-{acct if isinstance(acct, str) else acct.tag}.lock"


def login_running(acct: Account) -> bool:
    return login_running_tag(acct.tag)


def login_running_tag(tag: str) -> bool:
    path = lock_path(tag)
    if not path.exists():
        return False
    with path.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


def warmup_of(tag: str) -> dict | None:
    try:
        rec = (json.loads(WARMUP_STATE.read_text()).get("accounts") or {}).get(tag)
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(rec, dict):
        return None
    return {k: rec.get(k) for k in ("last_success_at", "last_attempt_at", "outcome", "error")}


def account_status(acct: Account, settings: dict, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    out = {"tag": acct.tag, "label": acct.label, "email": acct.email, "org": acct.org_name or acct.org_id,
           "org_id": acct.org_id, "login_email": None, "login_org": None, "login_org_id": None, "state": "unknown",
           "expires_at": None, "days_left": None, "plan": "", "detail": "", "renewing": login_running(acct),
           "warmup": warmup_of(acct.tag)}
    try:
        kc = read_keychain(acct.keychain)
    except RuntimeError as exc:
        out["detail"] = str(exc)
        return out
    if kc is None or not kc["has_refresh"]:
        out["state"], out["detail"] = "missing", "sin login en el Llavero"
        return out
    out["plan"] = kc["plan"]
    email, org_id, org_name = login_identity(acct)
    out["login_email"], out["login_org"], out["login_org_id"] = email, org_name or org_id, org_id
    exp = kc["refresh_expires_ms"]
    if exp:
        out["expires_at"] = iso_ms(exp)
        out["days_left"] = round((exp / 1000 - now) / 86400, 1)
    problem = identity_problem(acct, email, org_id, org_name)
    if problem:
        out["state"], out["detail"] = "wrong", problem
    elif exp and exp / 1000 <= now:
        out["state"], out["detail"] = "expired", "caducada"
    elif exp and exp / 1000 - now <= float(settings["soon_days"]) * 86400:
        out["state"] = "soon"
    elif exp:
        out["state"] = "ok"
    else:
        out["state"], out["detail"] = "ok", "sin fecha de caducidad en el Llavero"
    return out


def jwt_exp(token: str | None) -> int | None:
    """The `exp` of a JWT, or None. Nothing else of the token is kept."""
    if not token:
        return None
    try:
        exp = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==")).get("exp")
    except (ValueError, IndexError, AttributeError):
        return None
    if not isinstance(exp, (int, float)) or exp <= 0:
        return None
    # seconds only: a millisecond or absurd value would break the date maths downstream
    if exp >= 1e11:
        raise ValueError("fecha de caducidad ilegible")
    return int(exp)


def cursor_cli_login() -> tuple[bool, int | None]:
    """(installed, expiry in epoch seconds) of cursor-agent's login: the refresh token's exp,
    else the access token's. Tokens stay in this function."""
    if not Path(CURSOR_AGENT_BIN).exists():
        return False, None
    exps = []
    for svc in ("cursor-refresh-token", "cursor-access-token"):
        try:
            proc = subprocess.run([SECURITY_BIN, "find-generic-password", "-a", "cursor-user", "-s", svc, "-w"],
                                  capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise RuntimeError("el Llavero no contestó")
        if proc.returncode == 44:
            exps.append(None)
            continue
        if proc.returncode != 0:
            raise RuntimeError(f"Llavero: código {proc.returncode}")
        exps.append(jwt_exp(proc.stdout.strip()))
    return True, exps[0] or exps[1]


def cursor_cli_email() -> str | None:
    try:
        return (json.loads(CURSOR_CLI_CONFIG.read_text()).get("authInfo") or {}).get("email")
    except (OSError, ValueError, AttributeError):
        return None


def cursor_ide_login() -> tuple[bool, int | None, str | None]:
    """(installed, expiry, email) of the Cursor editor's login, read-only from state.vscdb."""
    if not CURSOR_STATE_DB.exists():
        return False, None, None
    try:
        con = sqlite3.connect(f"file:{CURSOR_STATE_DB}?mode=ro", uri=True, timeout=5)
        try:
            vals = dict(con.execute("SELECT key, value FROM ItemTable WHERE key IN "
                                    "('cursorAuth/refreshToken', 'cursorAuth/accessToken', 'cursorAuth/cachedEmail')"))
        finally:
            con.close()
    except sqlite3.Error:
        raise RuntimeError("no se pudo leer el estado de Cursor")
    vals = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in vals.items()}
    exp = jwt_exp(vals.get("cursorAuth/refreshToken")) or jwt_exp(vals.get("cursorAuth/accessToken"))
    email = vals.get("cursorAuth/cachedEmail")
    return True, exp, email if isinstance(email, str) and email else None


def cursor_rows(settings: dict, now: float | None = None) -> list[dict]:
    """One row per installed Cursor login, same shape as an account row."""
    now = time.time() if now is None else now
    want = (settings.get("_cursor") or {}).get("email", "")
    rows = []
    for tag, label in (("cursor-cli", "Cursor CLI"), ("cursor-ide", "Cursor IDE")):
        row = {"tag": tag, "label": label, "email": want, "login_email": None, "state": "unknown", "expires_at": None,
               "days_left": None, "detail": "", "renewing": tag == "cursor-cli" and login_running_tag(tag),
               "renewable": tag == "cursor-cli"}
        try:
            if tag == "cursor-cli":
                installed, exp = cursor_cli_login()
                email = cursor_cli_email() if installed else None
            else:
                installed, exp, email = cursor_ide_login()
        except RuntimeError as exc:
            row["detail"] = str(exc)
            rows.append(row)
            continue
        except Exception as exc:  # an odd Cursor state never hides the Claude rows
            row["detail"] = str(exc) if isinstance(exc, ValueError) and str(exc) else f"no se pudo leer ({exc.__class__.__name__})"
            rows.append(row)
            continue
        if not installed:
            continue
        row["login_email"] = email
        if exp:
            row["expires_at"] = dt.datetime.fromtimestamp(exp).astimezone().isoformat(timespec="seconds")
            row["days_left"] = round((exp - now) / 86400, 1)
        if not exp:
            row["state"], row["detail"] = "missing", "sin login"
        elif email and want and email.lower() != want.lower():
            row["state"], row["detail"] = "wrong", f"login de {email}"
        elif exp <= now:
            row["state"], row["detail"] = "expired", "caducada"
        elif exp - now <= float(settings["soon_days"]) * 86400:
            row["state"] = "soon"
        else:
            row["state"] = "ok"
        rows.append(row)
    return rows


def cmd_status(as_json: bool) -> int:
    settings, accounts = load_config()
    with cf.ThreadPoolExecutor(len(accounts) + 1) as pool:
        cursor_future = pool.submit(cursor_rows, settings)
        rows = list(pool.map(lambda a: account_status(a, settings), accounts))
        cursor = cursor_future.result()
    if as_json:
        print(json.dumps({"checked_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                          "settings": {k: settings[k] for k in ("soon_days", "notify_days")}, "accounts": rows,
                          "cursor": cursor}))
        return 0
    for r in rows + cursor:
        when = r["expires_at"][:16].replace("T", " ") if r["expires_at"] else "-"
        days = f"{r['days_left']:.1f} d" if r["days_left"] is not None else ""
        extra = f" ({r['detail']})" if r["detail"] else ""
        print(f"{r['tag']:<3} {r['label']:<9} {r['state']:<8} caduca {when} {days}{extra}{'  [renovando]' if r['renewing'] else ''}")
    return 0


def browser_script() -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = STATE_DIR / "open-in-profile.sh"
    if not p.is_file() or p.read_text() != BROWSER_SCRIPT:
        p.write_text(BROWSER_SCRIPT)
    p.chmod(0o700)
    return p


def login_env(acct: Account) -> dict:
    # The account's own login only: no inherited config dir, API keys or Claude Code session vars.
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("ANTHROPIC_") or k.startswith("CLAUDE_CODE_") or k in ("CLAUDECODE", "CLAUDE_CONFIG_DIR"))}
    if acct.config_dir:
        env["CLAUDE_CONFIG_DIR"] = acct.config_dir
    env["BROWSER"] = str(browser_script())
    if acct.chrome_profile:
        env["CLAUDE_ACCOUNTS_CHROME_PROFILE"] = acct.chrome_profile
    else:
        env.pop("CLAUDE_ACCOUNTS_CHROME_PROFILE", None)
    env.setdefault("USER", os.environ.get("LOGNAME", ""))
    return env


def _stop_group(proc: subprocess.Popen) -> None:
    """SIGTERM, then SIGKILL, to the process group this tool started (never one already reaped)."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def login_one(acct: Account, settings: dict) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with lock_path(acct).open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"{acct.tag}: a login is already running")
            return 4
        before = None
        try:
            kc = read_keychain(acct.keychain)
            before = kc and kc["refresh_expires_ms"]
        except RuntimeError:
            pass
        log(f"{acct.tag}: login as {acct.expected()} in {acct.chrome_profile or 'the default browser'}")
        if acct.org_id:
            # The authorise page takes claude.ai's active organisation in that browser
            # without asking: it must be this account's before the login (L-296).
            log(f"{acct.tag}: the organisation active on claude.ai in that browser must be "
                f"{acct.org_name or acct.org_id} (avatar menu), or the login lands in another one")
        cmd = [CLAUDE_BIN, "auth", "login", "--claudeai"] + (["--email", acct.email] if acct.email else [])
        workdir = STATE_DIR / "cwd"
        workdir.mkdir(exist_ok=True)
        try:
            proc = subprocess.Popen(cmd, env=login_env(acct), cwd=workdir, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
        except OSError as exc:
            log(f"{acct.tag}: cannot start claude: {exc}")
            return 1
        try:
            _, err = proc.communicate(timeout=float(settings["login_timeout_seconds"]))
        except subprocess.TimeoutExpired:
            _stop_group(proc)
            log(f"{acct.tag}: nobody completed the login in {settings['login_timeout_seconds']} s, stopped")
            return 1
        except BaseException:
            _stop_group(proc)
            raise
        if proc.returncode != 0:
            first = next((l for l in (err or "").splitlines() if l.strip()), "")
            log(f"{acct.tag}: login failed (exit {proc.returncode}) {first[:200]}")
            return 1
        got, got_org, got_org_name = login_identity(acct)
        problem = identity_problem(acct, got, got_org, got_org_name)
        if problem:
            log(f"{acct.tag}: WRONG USER: {problem}, where {acct.expected()} belongs; switch claude.ai to "
                f"{acct.org_name or acct.org_id or 'that user'} in {acct.chrome_profile or 'the browser'} and sign in again")
            return 2
        try:
            kc = read_keychain(acct.keychain)
        except RuntimeError as exc:
            log(f"{acct.tag}: login ended but the Keychain could not be read: {exc}")
            return 1
        after = kc and kc["refresh_expires_ms"]
        if not kc or not kc["has_refresh"]:
            log(f"{acct.tag}: login ended but no login is stored")
            return 1
        log(f"{acct.tag}: renewed, expires {iso_ms(after) or '?'} (was {iso_ms(before) or '?'})")
        return 0


def open_in_profile(url: str | None, profile: str) -> None:
    """Open a URL in one Chrome profile (the same script as Claude's logins), or with no URL
    just bring that profile's window to the front. No profile and no URL: nothing to do."""
    if url:
        env = dict(os.environ)
        if profile:
            env["CLAUDE_ACCOUNTS_CHROME_PROFILE"] = profile
        else:
            env.pop("CLAUDE_ACCOUNTS_CHROME_PROFILE", None)
        cmd = [str(browser_script()), url]
    elif profile:
        env, cmd = None, [OPEN_BIN, "-na", "Google Chrome", "--args", f"--profile-directory={profile}"]
    else:
        return
    subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=30, check=True)


def cursor_cli_login_one(settings: dict) -> int:
    """`cursor-agent login` with its sign-in link opened in the configured Chrome profile."""
    cfg = settings.get("_cursor") or {}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with lock_path("cursor-cli").open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("cursor-cli: a login is already running")
            return 4
        if not Path(CURSOR_AGENT_BIN).exists():
            log(f"cursor-cli: {CURSOR_AGENT_BIN} not found")
            return 1
        log(f"cursor-cli: login in {cfg.get('chrome_profile') or 'the default browser'}")
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_ACCOUNTS_CHROME_PROFILE"}
        env["NO_OPEN_BROWSER"] = "1"
        workdir = STATE_DIR / "cwd"
        workdir.mkdir(exist_ok=True)
        try:
            proc = subprocess.Popen([CURSOR_AGENT_BIN, "login"], env=env, cwd=workdir, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        except OSError as exc:
            log(f"cursor-cli: cannot start cursor-agent: {exc}")
            return 1
        group = _CursorGroup(proc)
        timer = threading.Timer(float(settings["login_timeout_seconds"]), group.kill, (True,))
        timer.daemon = True
        timer.start()
        threading.Thread(target=group.reap_children_after_exit, daemon=True).start()
        opened, tail = False, []
        try:
            for line in proc.stdout:
                tail = (tail + [line.strip()])[-5:]
                m = CURSOR_LOGIN_URL.search(line)
                if m and not opened:
                    try:
                        open_in_profile(m.group(0), cfg.get("chrome_profile", ""))
                    except (OSError, subprocess.SubprocessError) as exc:
                        log(f"cursor-cli: could not open the sign-in link: {exc}")
                        group.finish(settle=0)
                        return 1
                    opened = True
        except BaseException:
            group.finish(settle=0)
            raise
        finally:
            timer.cancel()
        group.finish()
        if group.timed_out and not group.leader_exited:
            log(f"cursor-cli: nobody completed the login in {settings['login_timeout_seconds']} s, stopped")
            return 1
        if proc.returncode != 0 or not opened:
            why = "no sign-in link" if not opened else f"exit {proc.returncode}"
            log(f"cursor-cli: login failed ({why}) {' | '.join(t for t in tail if t)[:200]}")
            return 1
        got, want = cursor_cli_email(), cfg.get("email", "")
        if got and want and got.lower() != want.lower():
            log(f"cursor-cli: WRONG USER: {got} signed in where {want} belongs; sign in again with {want}")
            return 2
        try:
            _, exp = cursor_cli_login()
        except (RuntimeError, ValueError) as exc:
            log(f"cursor-cli: login ended but the Keychain could not be read: {exc}")
            return 1
        if not exp:
            log("cursor-cli: login ended but no login is stored")
            return 1
        log(f"cursor-cli: renewed, expires {dt.datetime.fromtimestamp(exp).astimezone().isoformat(timespec='seconds') if exp else '?'}")
        return 0


class _CursorGroup:
    """The process group of one `cursor-agent login`. It is killed only while its leader is
    not reaped (so the pid still names our group): at the timeout, two seconds after the
    leader exits (a child left holding stdout would block the read), and on every way out."""
    GRACE = 2

    def __init__(self, proc: subprocess.Popen):
        self.proc, self.lock = proc, threading.Lock()
        self.reaped = self.timed_out = self.leader_exited = False

    def kill(self, timeout: bool = False) -> None:
        with self.lock:
            if self.reaped:
                return
            self.timed_out = self.timed_out or timeout
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def reap_children_after_exit(self) -> None:
        try:  # waits for the leader's exit without reaping it
            os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOWAIT)
        except (ChildProcessError, OSError):
            return
        with self.lock:  # exited by itself, not by the timeout's kill
            self.leader_exited = not self.timed_out
        time.sleep(self.GRACE)
        self.kill()

    def finish(self, settle: float = 5) -> None:
        """Give the leader a moment to exit by itself, kill what is left of the group, reap it."""
        end = time.time() + settle
        while time.time() < end:
            try:
                if os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                    break
            except (ChildProcessError, OSError):
                break
            time.sleep(0.05)
        self.kill()
        with self.lock:
            self.reaped = True
        self.proc.wait()


def cursor_ide_open(settings: dict) -> int:
    """Bring the configured Chrome profile to the front and open Cursor: its Log in link then
    opens in that profile. The editor's own token is only ever written by Cursor."""
    profile = (settings.get("_cursor") or {}).get("chrome_profile", "")
    try:
        open_in_profile(None, profile)
        subprocess.run([OPEN_BIN, "-a", CURSOR_APP], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"cursor-ide: could not open Chrome or Cursor: {exc}")
        return 1
    log(f"cursor-ide: {profile or 'default'} Chrome profile in front, Cursor opened for its Log in")
    return 0


def cmd_login(tags: list[str], expired: bool, soon: bool, every: bool) -> int:
    settings, accounts = load_config()
    by_tag = {a.tag: a for a in accounts}
    unknown = [t for t in tags if t not in by_tag and t not in CURSOR_TAGS]
    if unknown:
        raise ConfigError(f"unknown account(s): {', '.join(unknown)} (known: {', '.join([*by_tag, *CURSOR_TAGS])})")
    cursor: list[str] = []
    if every:
        chosen = accounts
        cursor = [r["tag"] for r in cursor_rows(settings) if r["renewable"]]
    elif expired or soon:
        wanted = {"expired", "missing", "wrong"} | ({"soon"} if soon else set())
        chosen = [a for a in accounts if account_status(a, settings)["state"] in wanted]
        cursor = [r["tag"] for r in cursor_rows(settings) if r["renewable"] and r["state"] in wanted]
        if not chosen and not cursor:
            print("nada que renovar")
            return 0
    else:
        chosen = [by_tag[t] for t in dict.fromkeys(tags) if t in by_tag]
        cursor = [t for t in dict.fromkeys(tags) if t in CURSOR_TAGS]
    if not chosen and not cursor:
        raise ConfigError("name an account, or pass --expired, --soon or --all")
    jobs = [(a.tag, (lambda a=a: login_one(a, settings))) for a in chosen]
    jobs += [(t, (lambda: cursor_cli_login_one(settings)) if t == "cursor-cli" else (lambda: cursor_ide_open(settings)))
             for t in cursor]
    with cf.ThreadPoolExecutor(len(jobs)) as pool:
        codes = dict(zip([t for t, _ in jobs], pool.map(lambda j: j[1](), jobs)))
    want_cursor = (settings.get("_cursor") or {}).get("email", "")
    for tag, code in codes.items():
        if tag == "cursor-ide":
            print("Cursor IDE: " + ("pulsa Log in en Cursor, se abre en el Chrome correcto" if code == 0
                                    else "no se pudo abrir Chrome o Cursor"))
            continue
        label, email = ("Cursor CLI", want_cursor) if tag == "cursor-cli" else (by_tag[tag].label, by_tag[tag].expected())
        print(f"{label}: {({0: 'renovada', 1: 'no completada', 2: 'usuario equivocado, repite con ' + email, 4: 'ya había un login abierto'})[code]}")
    for worst in (2, 1, 4):
        if worst in codes.values():
            return worst
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("login")
    p.add_argument("tags", nargs="*")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--expired", action="store_true")
    g.add_argument("--soon", action="store_true")
    g.add_argument("--all", action="store_true")
    args = parser.parse_args()
    try:
        if args.cmd == "status":
            return cmd_status(args.json)
        if args.tags and (args.expired or args.soon or args.all):
            raise ConfigError("name accounts or use --expired / --soon / --all, not both")
        return cmd_login(args.tags, args.expired, args.soon, args.all)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
