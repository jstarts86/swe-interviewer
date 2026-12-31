"""The commands, in a process of their own as a user runs them."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from swei import agents, cli, store

ROOT = Path(__file__).parent.parent


def swei(*args, **kw):
    env = os.environ | {"PATH": os.path.dirname(sys.executable)} if kw.pop("bare", False) else os.environ
    return subprocess.run(
        [sys.executable, str(ROOT / "run.py"), *args], capture_output=True, text=True, encoding="utf-8", timeout=120, env=env, **kw
    )


@pytest.fixture
def stopped():
    yield
    swei("stop")


@pytest.mark.parametrize("raw", ["Café?".encode(), "\ufeffCafé?".encode(), "Café?".encode("utf-16"), "Café?".encode("cp1252")])
def test_question_files_from_any_system_are_read(tmp_path, raw):
    (tmp_path / "q.txt").write_bytes(raw)
    assert cli._read_question(str(tmp_path / "q.txt")) == "Café?"


def test_bad_options_are_explained_and_start_nothing(tmp_path):
    (tmp_path / "q.txt").write_text("  \n")
    assert "empty" in swei("start", "--no-open", "--question", str(tmp_path / "q.txt")).stderr
    assert "could not be read" in swei("start", "--no-open", "--question", str(tmp_path / "none.txt")).stderr
    assert swei("start", "--no-open", "--port", "80").returncode == 2
    assert "Nothing is running" in swei("stop").stdout


def test_start_reuses_a_current_server_and_replaces_an_outdated_one(stopped, tmp_path):
    first = swei("start", "--no-open").stdout
    assert "http://127.0.0.1:" in first and swei("start", "--no-open").stdout == first
    (tmp_path / "q.txt").write_text("Find the highest price of the last minute.")
    swei("start", "--no-open", "--question", str(tmp_path / "q.txt"))
    info = store.read(cli._state())
    assert cli._call(info, "/api/home")["question"].startswith("Find the highest")
    store.write(cli._state(), {**info, "build": "older"})
    assert swei("start", "--no-open").stdout != first
    assert store.read(cli._state())["pid"] != info["pid"]


def test_an_agent_that_is_not_there_is_named(stopped):
    done = swei("start", "--no-open", "--agent", "codex", bare=True)
    out = done.stdout
    assert "`codex` was not found" in out and "http://" in out, done.stderr
    assert json.dumps(cli._call(store.read(cli._state()), "/api/home")["agent"]) == "null"


def test_a_missing_command_is_an_agent_error(monkeypatch):
    monkeypatch.setattr(agents.shutil, "which", lambda *a, **k: None)
    for a in agents.KNOWN.values():
        if a.binary:
            with pytest.raises(agents.AgentError, match="not installed"):
                a().ask("x", "y")
        else:
            with pytest.raises(agents.AgentError, match="not configured"):
                a().ask("x", "y")


def test_the_same_program_opened_through_a_link_is_the_same(tmp_path):
    try:
        (tmp_path / "skill").symlink_to(ROOT, target_is_directory=True)
    except OSError:
        pytest.skip("links need a permission here")
    code = "import sys; sys.path.insert(0, sys.argv[1]); from swei import cli; print(cli._build())"
    out = {subprocess.run([sys.executable, "-c", code, str(r)], capture_output=True, text=True).stdout for r in (ROOT, tmp_path / "skill")}
    assert out == {cli._build() + "\n"}


def test_the_same_port_can_be_used_again_at_once(stopped):
    swei("start", "--no-open")
    info = store.read(cli._state())
    cli._call(info, "/api/home")
    swei("stop")
    out = swei("start", "--no-open", "--port", str(info["port"]))
    assert f"127.0.0.1:{info['port']}/" in out.stdout, out.stderr
    assert store.read(cli._state())["pid"] != info["pid"]


def test_a_very_long_question_is_cut_as_announced(stopped, tmp_path):
    (tmp_path / "q.txt").write_text("word " * 500_000)
    out = swei("start", "--no-open", "--question", str(tmp_path / "q.txt"))
    assert "only its first 20,000" in out.stdout and out.returncode == 0
    assert len(cli._call(store.read(cli._state()), "/api/home")["question"]) <= 20_000
