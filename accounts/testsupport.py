"""Imported first by every test here: the tools read a synthetic accounts config
(testdata/claude-accounts.json, three invented accounts), never the user's."""
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["LATIDOS_CLAUDE_ACCOUNTS"] = str(HERE / "testdata" / "claude-accounts.json")
os.environ.pop("CLAUDE_AUTO_SWITCH_ORDER", None)
os.environ.pop("CLAUDE_FALLBACK_ORDER", None)
os.environ.pop("CLAUDE_FALLBACK_ACCOUNT", None)
# Never the owner's saved priority either (audit of 113: popping the variable let the tools
# read ~/.config/latidos/claude-order.json): a file that does not exist.
import tempfile as _tempfile0
os.environ["CLAUDE_ACCOUNTS_ORDER_FILE"] = os.path.join(_tempfile0.mkdtemp(prefix="order-test-"), "claude-order.json")
# Never the owner's paused set (L-280): a file that does not exist pauses nothing.
import tempfile as _tempfile
os.environ["CLAUDE_ACCOUNTS_PAUSED_FILE"] = os.path.join(_tempfile.mkdtemp(prefix="paused-test-"), "claude-paused.json")
# Never the owner's caps (L-322): a file that does not exist caps nothing.
os.environ["CLAUDE_ACCOUNTS_CAPS_FILE"] = os.path.join(_tempfile.mkdtemp(prefix="caps-test-"), "claude-caps.json")
# Never the real run markers of the fallback (audit of 154).
os.environ["CLAUDE_ACCOUNTS_RUNS_DIR"] = _tempfile.mkdtemp(prefix="runs-test-")
