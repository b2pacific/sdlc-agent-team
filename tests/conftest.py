"""Root test configuration — makes the suite hermetic.

`config.py` calls `load_dotenv()` unconditionally at import, so without this
file the test process inherits the developer's `.env`. In particular `.env`
sets CONTEXT_SCOUT_ENABLED=true / DECOMPOSITION_ENABLED=true even though the
documented config defaults are "false", which silently changes pipeline shape
(prepending `context_scout`, registering `decompose`) under the tests and makes
them pass or fail depending on whose machine they run on.

We pin the opt-in autonomy flags to "false" in `os.environ` *before* any test
module imports `config`. Because `load_dotenv()` uses `override=False`, a value
already present in the environment is never clobbered by `.env` — so this wins
on the initial import and on every `importlib.reload(config)` a test performs.

Tests that need a flag ON set it explicitly (via monkeypatch) and reload
config/router themselves; they are responsible for restoring it to "false".
"""
import os
import sys
import tempfile

# Pin autonomy opt-in flags to their documented defaults for the whole session.
# Must run at import time (before test modules import config), not in a fixture.
os.environ["CONTEXT_SCOUT_ENABLED"] = "false"
os.environ["DECOMPOSITION_ENABLED"] = "false"
# Escalations must not reach the real tech-lead decider (an LLM call) from the
# suite. Tests of autonomous behaviour set the level explicitly and mock it.
os.environ["AUTONOMY_LEVEL"] = "supervised"
# Never deliver real notifications from the suite. Escalation tests used to pop
# real macOS notifications (tasks "t1", "rz", "esc", ...) on every run.
os.environ["NOTIFY_DESKTOP"] = "false"

# No sandbox backend on Linux yet: the product refuses agent commands there by
# default, but the suite's own fixed commands must still run.
if sys.platform not in ("darwin", "win32"):
    os.environ["SANDBOX_REQUIRED"] = "false"

# Sandbox install state (pip --user etc.) for commands the tests run must not
# accumulate under the real workspace/ directory.
os.environ.setdefault("SANDBOX_STATE_DIR", tempfile.mkdtemp(prefix="sbx-state-test-"))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_usage_pause():
    """A test that trips the LLM usage-limit pause must not leak it."""
    from utils import usage_pause
    usage_pause.reset_for_tests()
    yield
    usage_pause.reset_for_tests()
