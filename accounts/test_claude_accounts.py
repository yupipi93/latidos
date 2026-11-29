"""Offline tests for claude_accounts.py: fake `security` and fake `claude`, temp config and state.

python3 -m unittest accounts/test_claude_accounts.py
"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent))
import testsupport  # noqa: F401,E402  (synthetic accounts config, before any tool loads)

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent / "claude_accounts.py"
DAY_MS = 86_400_000

# Keychain: one JSON file per service in $FAKE_KC (missing file = exit 44). Never prints the token
# in tests, but returns one so the tool has to drop it.
FAKE_SECURITY = textwrap.dedent("""\
    #!/bin/sh
    while [ $# -gt 0 ]; do [ "$1" = "-s" ] && svc="$2"; shift; done
    f="$FAKE_KC/$svc.json"
    [ -f "$f" ] || exit 44
    cat "$f"
""")

# claude auth login: records its env, then acts per $FAKE_LOGIN_<tag>: ok | wrong | fail | hang.
FAKE_CLAUDE = textwrap.dedent("""\
    #!/bin/sh
    tag=lt; svc="Claude Code-credentials"; json="$FAKE_DEFAULT_JSON"
    case "$CLAUDE_CONFIG_DIR" in *.mt) tag=mt; svc="Claude Code-credentials-mt"; json="$CLAUDE_CONFIG_DIR/.claude.json";; esac
    echo "$tag cfg=${CLAUDE_CONFIG_DIR:-unset} profile=$CLAUDE_ACCOUNTS_CHROME_PROFILE browser=$BROWSER args=$*" >> "$FAKE_LOG"
    eval mode=\\${FAKE_LOGIN_$tag:-ok}
    case "$mode" in
      hang) exec sleep 60;;
      fail) echo "OAuth error: denied" >&2; exit 1;;
    esac
    email="$(echo "$*" | sed -n 's/.*--email \\([^ ]*\\).*/\\1/p')"
    [ "$mode" = wrong ] && email="someone@example.net"
    printf '{"oauthAccount":{"emailAddress":"%s","organizationUuid":"%s","organizationName":"%s"}}' "$email" "$FAKE_ORG" "$FAKE_ORG" > "$json"
    printf '{"claudeAiOauth":{"accessToken":"sk-ant-oat-SECRET","refreshToken":"sk-ant-ort-SECRET","expiresAt":1,"refreshTokenExpiresAt":%s,"subscriptionType":"team"}}' "$FAKE_NEW_EXP" > "$FAKE_KC/$svc.json"
""")


class ClaudeAccountsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.kc = self.tmp / "kc"
        self.kc.mkdir()
        self.mtdir = self.tmp / ".claude.mt"
        self.mtdir.mkdir()
        for name, body in (("security", FAKE_SECURITY), ("claude", FAKE_CLAUDE)):
            p = self.tmp / name
            p.write_text(body)
            p.chmod(0o755)
        self.config = self.tmp / "claude-accounts.json"
        self.config.write_text(json.dumps({
            "settings": {"soon_days": 3, "login_timeout_seconds": 2},
            "accounts": [
                {"tag": "lt", "label": "Work", "email": "lt@example.com", "config_dir": "",
                 "keychain": "Claude Code-credentials", "chrome_profile": "Profile 1"},
                {"tag": "mt", "label": "Home", "email": "mt@example.com", "config_dir": str(self.mtdir),
                 "keychain": "Claude Code-credentials-mt", "chrome_profile": "Profile 2"},
            ]}))
        self.now_ms = int(time.time() * 1000)
        self.new_exp = self.now_ms + 30 * DAY_MS
        self.default_json = self.tmp / "default.json"
        self.log = self.tmp / "calls.log"

    def keychain(self, svc, refresh_exp, refresh=True):
        (self.kc / f"{svc}.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-ant-oat-SECRET", "refreshToken": "sk-ant-ort-SECRET" if refresh else "",
            "expiresAt": self.now_ms, "refreshTokenExpiresAt": refresh_exp, "subscriptionType": "team"}}))

    def emails(self, lt="lt@example.com", mt="mt@example.com"):
        self.default_json.write_text(json.dumps({"oauthAccount": {"emailAddress": lt}}))
        (self.mtdir / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": mt}}))

    def run_tool(self, *args, **env):
        e = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "USER": "tester",
             "LATIDOS_CLAUDE_ACCOUNTS": os.environ["LATIDOS_CLAUDE_ACCOUNTS"],
             "CLAUDE_ACCOUNTS_CONFIG": str(self.config), "CLAUDE_ACCOUNTS_STATE": str(self.tmp / "state"),
             "CLAUDE_ACCOUNTS_LOG": str(self.tmp / "tool.log"), "CLAUDE_ACCOUNTS_CLAUDE_BIN": str(self.tmp / "claude"),
             "CLAUDE_ACCOUNTS_SECURITY_BIN": str(self.tmp / "security"), "CLAUDE_ACCOUNTS_DEFAULT_JSON": str(self.default_json),
             "CLAUDE_ACCOUNTS_WARMUP_STATE": str(self.tmp / "warmup.json"),
             "FAKE_KC": str(self.kc), "FAKE_LOG": str(self.log), "FAKE_DEFAULT_JSON": str(self.default_json),
             "FAKE_NEW_EXP": str(self.new_exp), "CLAUDE_CONFIG_DIR": "/should/be/removed", "ANTHROPIC_API_KEY": "nope"}
        e.update(env)
        return subprocess.run([sys.executable, str(TOOL), *args], env=e, capture_output=True, text=True, timeout=60)

    def status(self):
        r = self.run_tool("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("SECRET", r.stdout)
        return {a["tag"]: a for a in json.loads(r.stdout)["accounts"]}

    def test_status_states_and_no_tokens(self):
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 10 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 1 * DAY_MS)
        (self.tmp / "warmup.json").write_text(json.dumps({"accounts": {"lt": {"last_success_at": "2026-11-12T05:00:01", "outcome": "ok"}}}))
        s = self.status()
        self.assertEqual(s["lt"]["state"], "ok")
        self.assertAlmostEqual(s["lt"]["days_left"], 10, delta=0.2)
        self.assertEqual(s["lt"]["warmup"]["outcome"], "ok")
        self.assertEqual(s["mt"]["state"], "soon")
        self.keychain("Claude Code-credentials-mt", self.now_ms - DAY_MS)
        self.assertEqual(self.status()["mt"]["state"], "expired")
        (self.kc / "Claude Code-credentials-mt.json").unlink()
        self.assertEqual(self.status()["mt"]["state"], "missing")
        self.keychain("Claude Code-credentials-mt", self.now_ms + 20 * DAY_MS, refresh=False)
        self.assertEqual(self.status()["mt"]["state"], "missing")

    def test_wrong_user_in_config(self):
        self.emails(mt="lt@example.com")
        self.keychain("Claude Code-credentials", self.now_ms + 10 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 10 * DAY_MS)
        mt = self.status()["mt"]
        self.assertEqual(mt["state"], "wrong")
        self.assertIn("lt@example.com", mt["detail"])

    def with_org(self, org_id="org-max", org_name="Max"):
        cfg = json.loads(self.config.read_text())
        cfg["accounts"][1].update(org_id=org_id, org_name=org_name)
        self.config.write_text(json.dumps(cfg))

    def test_wrong_organisation_in_config(self):
        # L-296: one user in two organisations; the login of the other one is "wrong".
        self.with_org()
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 10 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 10 * DAY_MS)
        self.assertEqual(self.status()["mt"]["state"], "ok")  # no organisation recorded yet
        (self.mtdir / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "emailAddress": "MT@example.com", "organizationUuid": "org-std", "organizationName": "Std"}}))
        mt = self.status()["mt"]
        self.assertEqual(mt["state"], "wrong")
        self.assertIn("Std", mt["detail"])
        self.assertIn("Max", mt["detail"])
        self.assertEqual((mt["org"], mt["login_org"]), ("Max", "Std"))
        (self.mtdir / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "emailAddress": "mt@example.com", "organizationUuid": "ORG-MAX"}}))
        self.assertEqual(self.status()["mt"]["state"], "ok")

    def test_login_wrong_organisation_is_reported(self):
        self.with_org()
        self.emails()
        self.keychain("Claude Code-credentials-mt", self.now_ms - DAY_MS)
        r = self.run_tool("login", "mt", FAKE_ORG="org-std")
        self.assertEqual(r.returncode, 2)
        log = (self.tmp / "tool.log").read_text()
        self.assertIn("must be Max", log)  # told before the browser opens
        self.assertIn("WRONG USER", log)
        self.assertEqual(self.run_tool("login", "mt", FAKE_ORG="org-max").returncode, 0)

    def test_login_one_account_env_and_profile(self):
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 10 * DAY_MS)
        r = self.run_tool("login", "lt")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.log.read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertIn("cfg=unset", calls[0])  # lt runs with CLAUDE_CONFIG_DIR unset
        self.assertIn("profile=Profile 1", calls[0])
        self.assertIn("auth login --claudeai --email lt@example.com", calls[0])
        self.assertIn("open-in-profile.sh", calls[0])
        self.assertAlmostEqual(self.status()["lt"]["days_left"], 30, delta=0.2)
        self.assertNotIn("SECRET", (self.tmp / "tool.log").read_text())

    def test_login_expired_only_in_parallel(self):
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 20 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms - DAY_MS)
        r = self.run_tool("login", "--expired")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.log.read_text().splitlines()
        self.assertEqual([c.split()[0] for c in calls], ["mt"])
        self.assertIn(f"cfg={self.mtdir}", calls[0])
        self.assertEqual(self.status()["mt"]["state"], "ok")

    def test_login_all(self):
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 20 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 20 * DAY_MS)
        r = self.run_tool("login", "--all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(c.split()[0] for c in self.log.read_text().splitlines()), ["lt", "mt"])

    def test_login_wrong_user_is_reported(self):
        self.emails()
        self.keychain("Claude Code-credentials-mt", self.now_ms - DAY_MS)
        r = self.run_tool("login", "mt", FAKE_LOGIN_mt="wrong")
        self.assertEqual(r.returncode, 2)
        self.assertIn("WRONG USER", (self.tmp / "tool.log").read_text())

    def test_login_failure_and_timeout(self):
        self.emails()
        self.assertEqual(self.run_tool("login", "mt", FAKE_LOGIN_mt="fail").returncode, 1)
        self.assertIn("OAuth error", (self.tmp / "tool.log").read_text())
        started = time.time()
        r = self.run_tool("login", "mt", FAKE_LOGIN_mt="hang")
        self.assertEqual(r.returncode, 1)
        self.assertLess(time.time() - started, 20)
        self.assertIn("nobody completed", (self.tmp / "tool.log").read_text())

    def test_bad_input(self):
        self.assertEqual(self.run_tool("login", "zz").returncode, 3)
        self.assertEqual(self.run_tool("login").returncode, 3)
        self.assertEqual(self.run_tool("login", "lt", "--all").returncode, 3)

    # --- Cursor (L-292) ---

    def jwt(self, exp):
        import base64
        body = base64.urlsafe_b64encode(json.dumps({"exp": exp, "sub": "SECRET"}).encode()).decode().rstrip("=")
        return "h." + body + ".SECRETSIG"

    def cursor_env(self, ide_exp=None, ide_email="lt@example.com", mode="ok"):
        # fake cursor-agent: prints the sign-in link, waits for the fake open, then stores a token
        agent = self.tmp / "cursor-agent"
        agent.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            echo "agent args=$* nob=$NO_OPEN_BROWSER" >> "$FAKE_LOG"
            case "$FAKE_CURSOR" in
              nolink) echo "Error: something"; exit 1;;
              hang) echo "https://cursor.com/loginDeepControl?challenge=abc&uuid=1&mode=login"; exec sleep 60;;
              orphan) echo "https://cursor.com/loginDeepControl?challenge=abc&uuid=1&mode=login"; sleep 60 & exit 1;;
            esac
            echo "If your browser didn't open, use this link:"
            echo "https://cursor.com/loginDeepControl?challenge=abc-_x&uuid=37e6&mode=login&redirectTarget=cli"
            echo '{{"refreshToken":"x"}}' > /dev/null
            printf '%s' "$FAKE_CURSOR_TOKEN" > "$FAKE_KC/cursor-refresh-token.json"
            email=lt@example.com; [ "$FAKE_CURSOR" = wrong ] && email=other@example.net
            printf '{{"authInfo":{{"email":"%s"}}}}' "$email" > "$FAKE_CURSOR_CFG"
            echo "Logged in"
        """))
        agent.chmod(0o755)
        opener = self.tmp / "open"
        opener.write_text('#!/bin/sh\necho "open $*" >> "$FAKE_LOG"\n')
        opener.chmod(0o755)
        db = self.tmp / "state.vscdb"
        if ide_exp is not None:
            import sqlite3
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value BLOB)")
            con.execute("INSERT OR REPLACE INTO ItemTable VALUES ('cursorAuth/refreshToken', ?)", (self.jwt(ide_exp),))
            con.execute("INSERT OR REPLACE INTO ItemTable VALUES ('cursorAuth/cachedEmail', ?)", (ide_email,))
            con.commit()
            con.close()
        cfg = json.loads(self.config.read_text())
        cfg["cursor"] = {"chrome_profile": "Profile 1", "email": "lt@example.com"}
        self.config.write_text(json.dumps(cfg))
        return {"CLAUDE_ACCOUNTS_CURSOR_AGENT_BIN": str(agent), "CLAUDE_ACCOUNTS_OPEN_BIN": str(opener),
                "CLAUDE_ACCOUNTS_CURSOR_STATE_DB": str(db), "CLAUDE_ACCOUNTS_CURSOR_CLI_CONFIG": str(self.tmp / "cli.json"),
                "FAKE_CURSOR_CFG": str(self.tmp / "cli.json"), "FAKE_CURSOR": mode,
                "FAKE_CURSOR_TOKEN": self.jwt(int(time.time()) + 60 * 86400), "CLAUDE_ACCOUNTS_CURSOR_APP": "FakeCursor"}

    def cursor_status(self, env):
        r = self.run_tool("status", "--json", **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("SECRET", r.stdout)
        return {a["tag"]: a for a in json.loads(r.stdout)["cursor"]}

    def test_cursor_status_rows(self):
        self.emails()
        env = self.cursor_env(ide_exp=int(time.time()) + 2 * 86400)
        s = self.cursor_status(env)
        self.assertEqual(s["cursor-ide"]["state"], "soon")
        self.assertFalse(s["cursor-ide"]["renewable"])
        self.assertEqual(s["cursor-cli"]["state"], "missing")  # installed, no token yet
        self.keychain_raw("cursor-refresh-token", self.jwt(int(time.time()) - 60))
        self.assertEqual(self.cursor_status(env)["cursor-cli"]["state"], "expired")
        env2 = self.cursor_env(ide_exp=int(time.time()) + 30 * 86400, ide_email="other@example.net")
        self.assertEqual(self.cursor_status(env2)["cursor-ide"]["state"], "wrong")
        # neither installed: no rows, Claude rows untouched
        r = self.run_tool("status", "--json")
        self.assertEqual(json.loads(r.stdout)["cursor"], [])

    def keychain_raw(self, svc, body):
        (self.kc / f"{svc}.json").write_text(body)

    def test_cursor_cli_login_opens_link_in_profile(self):
        self.emails()
        env = self.cursor_env()
        r = self.run_tool("login", "cursor-cli", **env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("Cursor CLI: renovada", r.stdout)
        calls = self.log.read_text()
        self.assertIn("agent args=login nob=1", calls)
        self.assertIn('open -na Google Chrome --args --profile-directory=Profile 1 '
                      'https://cursor.com/loginDeepControl?challenge=abc-_x&uuid=37e6&mode=login&redirectTarget=cli', calls)
        self.assertEqual(self.cursor_status(env)["cursor-cli"]["state"], "ok")
        self.assertNotIn("SECRET", (self.tmp / "tool.log").read_text())

    def test_cursor_cli_login_failures(self):
        self.emails()
        env = self.cursor_env()
        self.assertEqual(self.run_tool("login", "cursor-cli", **{**env, "FAKE_CURSOR": "wrong"}).returncode, 2)
        self.assertIn("WRONG USER", (self.tmp / "tool.log").read_text())
        self.assertEqual(self.run_tool("login", "cursor-cli", **{**env, "FAKE_CURSOR": "nolink"}).returncode, 1)
        started = time.time()
        self.assertEqual(self.run_tool("login", "cursor-cli", **{**env, "FAKE_CURSOR": "hang"}).returncode, 1)
        self.assertLess(time.time() - started, 20)
        self.assertIn("nobody completed", (self.tmp / "tool.log").read_text())
        # audit of 123: a child left holding stdout after the agent exits is killed at the timeout
        started = time.time()
        self.assertEqual(self.run_tool("login", "cursor-cli", **{**env, "FAKE_CURSOR": "orphan"}).returncode, 1)
        self.assertLess(time.time() - started, 20)
        # audit of 124: an agent that exits leaves no wait for the timeout and keeps its exit code
        cfg = json.loads(self.config.read_text())
        cfg["settings"]["login_timeout_seconds"] = 30
        self.config.write_text(json.dumps(cfg))
        started = time.time()
        self.assertEqual(self.run_tool("login", "cursor-cli", **{**env, "FAKE_CURSOR": "orphan"}).returncode, 1)
        self.assertLess(time.time() - started, 15)
        self.assertIn("login failed (exit 1)", (self.tmp / "tool.log").read_text())
        # audit of 124: exit 0 with no token stored is not "renovada"
        self.assertEqual(self.run_tool("login", "cursor-cli", **{**env, "FAKE_CURSOR_TOKEN": ""}).returncode, 1)
        self.assertIn("no login is stored", (self.tmp / "tool.log").read_text())

    def test_cursor_odd_token_keeps_claude_rows(self):
        # audit of 123: a millisecond exp used to crash the whole status
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 10 * DAY_MS)
        env = self.cursor_env(ide_exp=int(time.time() * 1000) * 1000)
        r = self.run_tool("status", "--json", **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["accounts"][0]["state"], "ok")
        ide = {a["tag"]: a for a in data["cursor"]}["cursor-ide"]
        self.assertEqual(ide["state"], "unknown")  # grey, not red: a login would not fix it
        self.assertIn("ilegible", ide["detail"])

    def test_cursor_tags_reserved(self):
        cfg = json.loads(self.config.read_text())
        cfg["accounts"][1]["tag"] = "cursor-cli"
        self.config.write_text(json.dumps(cfg))
        self.assertEqual(self.run_tool("status").returncode, 3)

    def test_cursor_ide_click_and_batches(self):
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 20 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 20 * DAY_MS)
        env = self.cursor_env(ide_exp=int(time.time()) - 60)
        r = self.run_tool("login", "cursor-ide", **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.log.read_text()
        self.assertIn("open -na Google Chrome --args --profile-directory=Profile 1\n", calls)
        self.assertIn("open -a FakeCursor", calls)
        self.assertNotIn("agent args", calls)
        # --expired takes the CLI (missing) but never the editor (expired)
        self.log.unlink()
        r = self.run_tool("login", "--expired", **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.log.read_text()
        self.assertIn("agent args=login", calls)
        self.assertNotIn("open -a FakeCursor", calls)

    def test_nothing_to_renew(self):
        self.emails()
        self.keychain("Claude Code-credentials", self.now_ms + 20 * DAY_MS)
        self.keychain("Claude Code-credentials-mt", self.now_ms + 20 * DAY_MS)
        r = self.run_tool("login", "--soon")
        self.assertEqual(r.returncode, 0)
        self.assertIn("nada que renovar", r.stdout)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
