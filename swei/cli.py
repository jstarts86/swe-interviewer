"""Commands: start (the default), stop, doctor, check."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import __version__, agents, macapp, prepare, runner, store
from .problems import NAMES


def _state() -> Path:
    return store.home() / "server.json"


def _build() -> str:
    """Changes with every update and with the folder, so that a running copy that is out of date is replaced."""
    here = Path(__file__).resolve().parent  # an agent opens us through a link
    h = hashlib.sha256(f"{__version__} {here}".encode())
    for f in sorted(here.rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts:
            h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _read_question(source: str) -> str:
    raw = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):  # how some Windows tools save text
        return raw.decode("utf-16", "replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def _call(info: dict[str, Any], path: str, body: dict[str, Any] | None = None, timeout: float = 3) -> Any:
    req = urllib.request.Request(
        f"http://127.0.0.1:{info['port']}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Swei-Key": info["key"], "Content-Type": "application/json"},
    )
    # Never through a proxy: this is our own computer.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        return json.loads(r.read())


def _running() -> dict[str, Any] | None:
    info = store.read(_state())
    try:
        return info if info and _call(info, "/api/ping").get("ok") else None
    except (OSError, ValueError):
        return None


def _address(info: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{info['port']}/#{info['key']}"


@contextlib.contextmanager
def _starting() -> Iterator[None]:
    """Two starts at once must not make two servers."""
    lock = store.home() / "start.lock"
    for _ in range(700):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except (FileExistsError, PermissionError):  # Windows says the second while it is being deleted
            try:
                if time.time() - lock.stat().st_mtime > 130:  # left behind by a start that was cut off
                    lock.unlink()
            except OSError:
                pass
            time.sleep(0.2)
    else:
        sys.exit("Another start has not finished. Try again in a minute.")
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _serve(a: argparse.Namespace) -> int:
    """The long-lived process behind `start`."""
    from . import server

    app = server.App(agents.pick(a.agent, a.agent_command, a.model))
    try:
        s = server.serve(app, a.port or 0)
    except (OSError, OverflowError) as e:
        sys.exit(f"Port {a.port} cannot be used: {e}")
    info = {"port": s.server_address[1], "key": app.key, "pid": os.getpid(), "build": _build()}
    store.write(_state(), info)
    if os.name != "nt":
        os.chmod(_state(), 0o600)
    try:
        while time.time() - app.last_seen < server.IDLE_EXIT and not app.stopping.wait(5):
            pass
    except KeyboardInterrupt:
        pass
    for j in app.jobs.values():
        j.cancel.set()
    if app.session:
        app.session.save()
    runner.stop_all()
    if (store.read(_state()) or {}).get("pid") == os.getpid():
        _state().unlink(missing_ok=True)
    return 0


def cmd_start(a: argparse.Namespace) -> int:
    question = ""
    if a.question:
        try:
            question = _read_question(a.question).strip()
        except OSError as e:
            print(f"The question could not be read: {e}", file=sys.stderr)
            return 1
        if not question:
            print("The question is empty. Save its text in the file first.", file=sys.stderr)
            return 1
        if len(question) > prepare.LONGEST:
            print(f"The question is very long, so only its first {prepare.LONGEST:,} characters were used.")
            question = question[: prepare.LONGEST]
    if a.foreground:
        return _serve(a)
    with _starting():
        info = _up(a)
    if not info:
        return 1
    if question:
        if _call(info, "/api/question", {"text": question})["live"]:
            print("An interview is running, so the question will be waiting when it ends.")
    url = _address(info)
    opened = False
    if not a.no_open:
        opened = not a.browser and macapp.open_it()
    if not a.no_open and not opened:
        # Other people on this computer may be able to read the browser's command line, so that address works once.
        once = _call(info, "/api/once", {})["once"]
        try:
            opened = webbrowser.open(f"http://127.0.0.1:{info['port']}/#{once}")
        except webbrowser.Error:
            pass
    print(f"{'Opened' if opened else 'Open this in your browser:'} {url}")
    return 0


def _up(a: argparse.Namespace) -> dict[str, Any] | None:
    """The running server, started if need be. Says why when there is none."""
    info, missing = _running(), False
    if info and info.get("build") != _build():
        _quit(info)
        info = None
    if a.agent and not agents.KNOWN[a.agent]().available():
        x = agents.KNOWN[a.agent]()
        print(x.unavailable_reason())
        other = agents.pick(None)
        a.agent, missing = other.key if other else None, True
    if info and (a.agent_command or a.model or a.port):
        print("The page was already running, so --agent-command, --model and --port were ignored. Run `stop` first to change them.")
    if info and a.agent:
        try:
            _call(info, "/api/agent", {"key": a.agent})
        except OSError:
            print("An interview is running, so its agent was kept.")
    if not info:
        argv = [sys.executable, "-m", "swei", "start", "--foreground", "--no-open"]
        for flag, value in (("--agent", a.agent), ("--agent-command", a.agent_command), ("--model", a.model), ("--port", a.port)):
            argv += [flag, str(value)] if value else []
        log = open(store.home() / "server.log", "w", encoding="utf-8")  # noqa: SIM115 - the child keeps it
        kw: dict[str, Any] = {"start_new_session": True}
        if os.name == "nt":
            kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}  # type: ignore[attr-defined]
        p = subprocess.Popen(argv, cwd=Path(__file__).parent.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kw)
        end = time.monotonic() + 100  # it looks for compilers first, which can be slow on a busy computer
        while time.monotonic() < end:
            time.sleep(0.15)
            info = _running()
            if info or p.poll() is not None:
                break
        if not info:
            if p.poll() is None:
                p.kill()
                p.wait()
            print(
                "The interview page did not start. Details:\n" + (store.home() / "server.log").read_text(encoding="utf-8")[-1500:],
                file=sys.stderr,
            )
    if info and missing:
        now = _call(info, "/api/home", timeout=30)["agent"]
        print(f"Using {now['label']}." if now else "Continuing without an AI.")
    return info


def _quit(info: dict[str, Any]) -> None:
    _call(info, "/api/quit", {})
    for _ in range(40):  # so that a start right after this gets a fresh one
        time.sleep(0.25)
        if not _running():
            break


def cmd_stop() -> int:
    info = _running()
    if info:
        _quit(info)
    print("Stopped." if info else "Nothing is running.")
    return 0


def cmd_doctor(quick: bool) -> int:
    ok = True

    def line(good: bool | None, text: str) -> None:
        print(f"{'ok  ' if good else '--  ' if good is None else 'FIX '} {text}")

    good = sys.version_info >= (3, 11)
    ok &= good
    line(good, f"Python {sys.version.split()[0]}" + ("" if good else ": install Python 3.11 or newer"))
    v = runner.java_version()
    hint = ", such as sudo apt install default-jdk" if sys.platform == "linux" else ""
    if v and v >= runner.MIN_JAVA:
        line(True, f"Java {v}")
    else:
        line(
            None,
            f"Java {'is too old (' + str(v) + ')' if v else 'was not found'}: install a JDK, version {runner.MIN_JAVA} or newer, to practise in Java{hint}",
        )
    cpp = runner.find_cpp()
    how = {"darwin": "run xcode-select --install", "win32": "run winget install BrechtSanders.WinLibs.POSIX.UCRT, then open a new terminal"}
    line(
        True if cpp else None,
        f"C++: {cpp[1]}"
        if cpp
        else f"A C++20 compiler was not found. To practise in C++, {how.get(sys.platform, 'install g++ or clang++, such as sudo apt install g++')}",
    )
    sample = {"python": "add", "java_class": "Add", "java_method": "add"}
    code = {
        "python": "def add(a, b):\n    return a + b\n",
        "java": "class Add { static int add(int a, int b) { return a + b; } }",
        "cpp": "int add(int a, int b) { return a + b; }",
    }
    for lang in ["python", *(["java"] if v and v >= runner.MIN_JAVA else []), *(["cpp"] if cpp else [])]:
        j = runner.judge(lang, code[lang], sample, [{"args": [2, 3], "expected": 5}])
        ok &= j.ok
        line(j.ok, f"Running {NAMES[lang]} code" + ("" if j.ok else f": {j.fatal or j.cases}"))
    found = agents.installed()
    if not found:
        line(
            None,
            "No agent was found: install and sign in to Claude Code, Codex or Antigravity, set OPENCODE_API_KEY for OpenCode Go, or set SWEI_LOCAL_URL for a local/Tailscale model. Without one you can practise, but you review yourself",
        )
    for x in found:
        if quick:
            how = "installed. Whether it is signed in" if x.binary else "configured. Whether the key works"
            line(True, f"{x.label} is {how} was not checked")
            continue
        try:
            line(True, f"{x.label} replied in {agents.timed(x):.0f} seconds")
        except agents.AgentError as e:
            how = "installed" if x.binary else "configured"
            line(None, f"{x.label} is {how} but did not reply: {e}")
    if os.environ.get("ANTHROPIC_API_KEY") and any(x.key == "claude" for x in found):
        line(None, "ANTHROPIC_API_KEY is set, so Claude Code may bill that key instead of your subscription")
    print(f"\nSaved sessions and questions: {store.home()}")
    return 0 if ok else 1


def cmd_check(paths: list[str], shard: str = "1/1") -> int:
    from .check import check
    from .problems import SHIPPED, Problem, ProblemError

    folders = [Path(p).resolve() for p in paths] or sorted(f.parent for f in SHIPPED.glob("*/problem.json"))
    part, parts = (int(x) for x in shard.split("/"))
    bad = 0
    for f in folders[part - 1 :: parts]:
        try:
            p = Problem(f)
            if p.id != f.name:
                raise ProblemError("The id does not match the folder name.")
            check(p)
            print(f"ok    {f.name}", flush=True)
        except (ProblemError, OSError, ValueError, KeyError) as e:
            bad += 1
            print(f"FAIL  {f.name}: {e} {getattr(e, 'detail', '')}".rstrip(), flush=True)
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles
    ap = argparse.ArgumentParser(prog="swei", description="A mock coding interviewer that runs in your browser.")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("start", help="open the interview page")
    s.add_argument("--agent", choices=sorted(agents.KNOWN), help="who interviews you (default: the first one installed)")
    s.add_argument("--agent-command", help="any other agent: a command that reads a request on stdin and prints a reply")
    s.add_argument("--model", help="passed to the agent; leave out for its default")
    s.add_argument("--port", type=int, choices=range(1024, 65536), metavar="1024-65535")
    s.add_argument("--question", metavar="FILE", help="open the page with this question filled in, or - to read it from stdin")
    s.add_argument("--no-open", action="store_true", help="print the address without opening a browser")
    s.add_argument("--browser", action="store_true", help="open the browser even if the Mac app is installed")
    s.add_argument("--foreground", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("stop", help="stop the program behind the page")
    d = sub.add_parser("doctor", help="check that this computer is ready")
    d.add_argument("--quick", action="store_true", help="do not ask the agents for a test reply")
    c = sub.add_parser("check", help="prove that problems are sound")
    c.add_argument("paths", nargs="*")
    c.add_argument("--shard", default="1/1", help=argparse.SUPPRESS)
    a = ap.parse_args(argv or (sys.argv[1:] if argv is None else argv) or ["start"])
    if a.cmd == "check":
        return cmd_check(a.paths, a.shard)
    if a.cmd == "doctor":
        return cmd_doctor(a.quick)
    if a.cmd == "stop":
        return cmd_stop()
    return cmd_start(a)
