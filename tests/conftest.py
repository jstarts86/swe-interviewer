import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWEI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for k in (
        "FAKE_LOG",
        "FAKE_DELAY",
        "FAKE_SAYS",
        "OPENCODE_API_KEY",
        "OPENCODE_GO_API_KEY",
        "OPENCODE_GO_MODEL",
        "OPENCODE_GO_BASE_URL",
        "OPENCODE_GO_MODELS_URL",
        "SWEI_LOCAL_URL",
        "SWEI_LOCAL_MODELS_URL",
        "SWEI_LOCAL_MODEL",
        "SWEI_LOCAL_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)


class FakeAgent:
    """Answers at once, from the test's own process."""

    key, label, checked, can_search, long = "fake", "Fake", True, False, True

    def __init__(self):
        self.says, self.asked, self.delay = "What does that cost when nothing is stale?", [], 0.0

    def ask(self, system, prompt, *, search=False, effort="low", timeout=120, cancel=None):
        from swei.agents import AgentError, Reply

        self.asked.append((system, prompt))
        if self.delay and cancel is not None and cancel.wait(self.delay):
            raise AgentError("Cancelled.")
        out = self.says(system, prompt) if callable(self.says) else self.says
        if isinstance(out, Exception):
            raise out
        return Reply(out)


@pytest.fixture
def agent():
    return FakeAgent()


def until(fn, timeout=25.0):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError("It did not happen in time.")


@pytest.fixture
def fake_command():
    return f'"{Path(sys.executable).as_posix()}" "{(HERE / "fake_agent.py").as_posix()}"'
