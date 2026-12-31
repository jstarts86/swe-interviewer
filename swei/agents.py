"""Talks to the coding agent the user is already signed in to.

One contract for every agent: a request goes in on stdin, one reply comes out. Each request carries
the whole conversation, so nothing depends on an agent remembering a session. Tools are switched off,
the agent runs in an empty folder, and any reply that follows tool use is thrown away."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import store
from .runner import run_process


class AgentError(Exception):
    pass


@dataclass
class Reply:
    text: str
    tools: list[str] = field(default_factory=list)


# Set by the agent that launched us. Left in place, a nested agent thinks it is a sub-task.
NESTED = re.compile(r"^(CLAUDECODE|CLAUDE_CODE_(?!OAUTH|USE_)\w*|CODEX_(?!HOME)\w*|AGY_\w*|ANTIGRAVITY_(?!HOME)\w*)$")


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not NESTED.match(k)}


def _lines(out: str) -> list[dict[str, Any]]:
    found = []
    for line in out.split("\n"):  # other line separators can occur inside a string
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            found.append(d)
    return found


class Agent:
    key = ""
    label = ""
    binary = ""
    checked = True  # tools can be switched off, or their use is reported
    can_search = True
    long = True  # takes requests that hold a whole small codebase
    search_tools: tuple[str, ...] = ()

    def __init__(self, model: str | None = None) -> None:
        self.model = model

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def unavailable_reason(self) -> str:
        return f"The command `{self.binary}` was not found, so {self.label} cannot interview you."

    def set_session(self, sid: str) -> None:
        pass

    def command(self, system: str, prompt: str, search: bool, effort: str, aside: Path) -> tuple[list[str], str]:
        """(arguments, stdin). `aside` is a folder for files the agent reads at startup."""
        raise NotImplementedError

    def parse(self, out: str) -> Reply:
        raise NotImplementedError

    def ask(
        self,
        system: str,
        prompt: str,
        *,
        search: bool = False,
        effort: str = "low",
        timeout: float = 120,
        cancel: threading.Event | None = None,
    ) -> Reply:
        if search and not self.can_search:
            raise AgentError(f"{self.label} cannot be limited to web search.")
        with tempfile.TemporaryDirectory(prefix="swei-", ignore_cleanup_errors=True) as tmp:
            empty, aside = Path(tmp, "empty"), Path(tmp, "aside")
            empty.mkdir()
            aside.mkdir()
            exe = shutil.which(self.binary)
            if not exe:
                raise AgentError(f"{self.label} is not installed.")
            argv, stdin = self.command(system, prompt, search, effort, aside)
            code, out, err = run_process([exe, *argv[1:]], cwd=empty, timeout=timeout, env=_env(), stdin=stdin, cancel=cancel)
        if cancel is not None and cancel.is_set():
            raise AgentError("Cancelled.")
        if code is None:
            raise AgentError(f"{self.label} did not answer within {timeout:.0f} seconds.")
        reply = self.parse(out.replace("\r\n", "\n"))  # Windows programs end lines with both
        if not reply.text.strip():
            last = (err.strip() or out.strip() or "no output").splitlines()[-1][:300]
            raise AgentError(f"{self.label} gave no reply: {last}")
        extra = [t for t in reply.tools if not (search and t in self.search_tools)]
        if extra:
            raise AgentError(f"{self.label} used a tool ({extra[0]}), so its reply was thrown away.")
        reply.text = reply.text.strip()
        return reply


class Claude(Agent):
    key, label, binary = "claude", "Claude Code", "claude"
    search_tools = ("WebSearch",)

    def command(self, system, prompt, search, effort, aside):
        f = aside / "system.txt"
        f.write_text(system, encoding="utf-8", errors="replace")
        argv = [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--strict-mcp-config",
            "--setting-sources=",
            "--no-session-persistence",
        ]
        argv += ["--disable-slash-commands", "--effort", effort, "--system-prompt-file", str(f)]
        argv += ["--tools", "WebSearch", "--allowedTools", "WebSearch"] if search else ["--tools="]
        return argv + (["--model", self.model] if self.model else []), prompt

    def parse(self, out):
        r = Reply("")
        for d in _lines(out):
            if d.get("type") == "assistant":
                r.tools += [c.get("name", "tool") for c in d["message"].get("content", []) if c.get("type") == "tool_use"]
            elif d.get("type") == "result":
                if d.get("is_error"):
                    raise AgentError(f"Claude Code: {str(d.get('result') or d.get('subtype'))[:300]}")
                r.text = d.get("result") or ""
        return r


class Codex(Agent):
    key, label, binary = "codex", "Codex", "codex"
    search_tools = ("web_search",)
    OFF = (
        "shell_tool",
        "unified_exec",
        "apps",
        "plugins",
        "hooks",
        "multi_agent",
        "browser_use",
        "computer_use",
        "image_generation",
        "view_image",
        "code_mode_host",
    )
    _known: set[str] | None = None

    def _features(self) -> list[str]:
        """Only name features this version has: an unknown one stops the run."""
        if Codex._known is None:
            exe = shutil.which("codex") or "codex"
            code, out, _ = run_process([exe, "features", "list"], cwd=Path(tempfile.gettempdir()), timeout=20, env=_env())
            known = {x.split()[0] for x in out.splitlines() if x.split() and "removed" not in x}
            if code != 0 or "shell_tool" not in known:
                raise AgentError("Codex did not list its tools, so they cannot be switched off. Update Codex and try again.")
            Codex._known = known
        return [f for f in self.OFF if f in Codex._known]

    def command(self, system, prompt, search, effort, aside):
        argv = [
            "codex",
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "--ignore-user-config",
            "--ignore-rules",
        ]
        argv += ["-c", f"model_reasoning_effort={effort}", "-c", f"web_search={'live' if search else 'disabled'}"]
        for f in self._features():
            argv += ["--disable", f]
        return argv + (["-m", self.model] if self.model else []) + ["-"], f"{system}\n\n{prompt}"

    def parse(self, out):
        r = Reply("")
        for d in _lines(out):
            item = d.get("item") or {}
            kind = item.get("type")
            if d.get("type") in ("error", "turn.failed"):
                raise AgentError(f"Codex: {str(d.get('message') or d.get('error'))[:300]}")
            if kind == "agent_message" and d["type"] == "item.completed" and item.get("phase") != "commentary":
                r.text = item.get("text", "")
            elif kind and kind not in ("agent_message", "reasoning", "error", "todo_list"):
                r.tools.append(kind)
        return r


class Antigravity(Agent):
    key, label, binary = "agy", "Antigravity", "agy"
    search_tools = ("search_web",)
    long = False
    LIMIT = 110_000  # above this it hands the text over as a file, which the rules below then block
    RULES = {
        "toolPermission": "strict",
        "permissions": {
            "deny": [f"{x}(*)" for x in ("command", "read_file", "write_file", "read_url", "execute_url", "download_url", "mcp")]
        },
    }

    def command(self, system, prompt, search, effort, aside):
        text = f"{system}\n\n{prompt}"
        if len(text.encode()) > self.LIMIT:
            raise AgentError("This request is too long for Antigravity.")
        f = aside / "settings.json"
        f.write_text(json.dumps(self.RULES), encoding="utf-8")
        argv = [
            "agy",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--effort",
            effort,
            "--settings",
            str(f),
        ]
        return argv + (["--model", self.model] if self.model else []), json.dumps({"event": "user", "message": {"content": text}}) + "\n"

    def parse(self, out):
        r = Reply("")
        for d in _lines(out):
            step = d.get("step_update") or {}
            if step.get("step_type") == "tool":
                r.tools.append(step.get("tool_name", "tool"))
            elif d.get("event") == "result":
                res = d["result"]
                if res.get("status") != "SUCCESS":
                    raise AgentError(f"Antigravity: {str(res.get('error') or res.get('status'))[:300]}")
                r.text = res.get("response") or ""
                r.tools += ["search_web"] if res.get("webSearches") else []
        return r


class Custom(Agent):
    """Any other agent: a command that reads the request on stdin and prints the reply."""

    key, checked, can_search = "custom", False, False

    def __init__(self, command: str, model: str | None = None) -> None:
        super().__init__(model)
        self.argv = shlex.split(command, posix=os.name != "nt")
        self.binary = self.argv[0]
        self.label = Path(self.binary).stem

    def command(self, system, prompt, search, effort, aside):
        return self.argv, f"{system}\n\n{prompt}"

    def parse(self, out):
        return Reply(out)


class OpenCodeGo(Agent):
    """Talks directly to the OpenCode Go subscription API over HTTPS (no tools, no CLI needed)."""

    key, label, binary = "opencode-go", "OpenCode Go", ""
    checked, can_search, long = True, False, True
    DEFAULT_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
    _model_cache: dict[tuple[str, str], list[str]] = {}

    def __init__(self, model: str | None = None) -> None:
        super().__init__(model)
        self.session_id = f"ses_{secrets.token_hex(12)}"

    def set_session(self, sid: str) -> None:
        clean = re.sub(r"[^A-Za-z0-9_-]", "_", sid)
        self.session_id = clean if clean.startswith("ses_") else f"ses_{clean}"

    @staticmethod
    def _auth_json_key() -> str:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else Path.home() / ".local" / "share"
        data = store.read(base / "opencode" / "auth.json", {})
        if not isinstance(data, dict):
            return ""
        for provider in ("opencode-go", "opencode"):
            entry = data.get(provider)
            if isinstance(entry, str) and entry.strip():
                return entry.strip()
            if isinstance(entry, dict):
                for field_ in ("key", "apiKey", "access", "token"):
                    val = entry.get(field_)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        return ""

    @classmethod
    def key_info(cls) -> tuple[str, str]:
        for env_name in ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
            val = (os.environ.get(env_name) or "").strip()
            if val:
                return val, "env"
        saved = store.opencode_go_config().get("api_key", "")
        if saved:
            return saved, "saved"
        local = cls._auth_json_key()
        if local:
            return local, "opencode"
        return "", ""

    @classmethod
    def base_url(cls) -> str:
        raw = (os.environ.get("OPENCODE_GO_BASE_URL") or store.opencode_go_config().get("base_url") or cls.DEFAULT_BASE_URL).strip()
        return raw.rstrip("/")

    @classmethod
    def models_url(cls) -> str:
        override = (os.environ.get("OPENCODE_GO_MODELS_URL") or "").strip()
        if override:
            return override.rstrip("/")
        base = cls.base_url()
        if base.endswith("/openai/v1"):
            return base[: -len("/openai/v1")] + "/v1/models"
        return f"{base}/models"

    @staticmethod
    def _normalize_model(model: str) -> str:
        m = model.strip()
        return m[len("opencode-go/") :] if m.startswith("opencode-go/") else m

    def configured_model(self) -> str:
        raw = (self.model or os.environ.get("OPENCODE_GO_MODEL") or store.opencode_go_config().get("model") or "").strip()
        return self._normalize_model(raw) if raw else ""

    @classmethod
    def status(cls, active_model: str | None = None) -> dict[str, Any]:
        key, source = cls.key_info()
        model = cls._normalize_model(active_model or os.environ.get("OPENCODE_GO_MODEL") or store.opencode_go_config().get("model") or "")
        return {"configured": bool(key), "source": source, "model": model, "has_saved_key": bool(store.opencode_go_config().get("api_key"))}

    def available(self) -> bool:
        return bool(self.key_info()[0])

    def unavailable_reason(self) -> str:
        return f"{self.label} is not configured (set OPENCODE_API_KEY or add your key in the page), so {self.label} cannot interview you."

    @staticmethod
    def _http_error(e: urllib.error.HTTPError, api_key: str) -> str:
        detail = ""
        try:
            raw = e.read().decode("utf-8", "replace")
            parsed = json.loads(raw)
            err = parsed.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("code") or "")
            elif isinstance(err, str):
                detail = err
            elif isinstance(parsed.get("message"), str):
                detail = parsed["message"]
        except Exception:
            pass
        if api_key:
            detail = detail.replace(api_key, "[redacted]")
        detail = detail.strip()[:260]
        if e.code in (401, 403):
            return f"OpenCode Go rejected the API key or subscription (HTTP {e.code})" + (f": {detail}" if detail else ".")
        if e.code == 429:
            return "OpenCode Go rate limit reached (HTTP 429)" + (f": {detail}" if detail else ".")
        return f"OpenCode Go returned HTTP {e.code}" + (f": {detail}" if detail else ".")

    @classmethod
    def list_models(cls, api_key: str | None = None, timeout: float = 20) -> list[str]:
        key = (api_key or cls.key_info()[0]).strip()
        if not key:
            raise AgentError("OpenCode Go is not configured. Set OPENCODE_API_KEY or add your key in the page.")
        url = cls.models_url()
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {key}", "User-Agent": "swe-interviewer"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise AgentError(cls._http_error(e, key)) from None
        except urllib.error.URLError as e:
            raise AgentError(f"Could not reach OpenCode Go: {e.reason}") from None
        except (OSError, ValueError) as e:
            raise AgentError(f"OpenCode Go returned an unreadable model list: {e}") from None
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise AgentError("OpenCode Go returned an unexpected model list.")
        models = [m["id"].strip() for m in items if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()]
        cache_key = (url, hashlib.sha256(key.encode()).hexdigest()[:16])
        if models:
            cls._model_cache[cache_key] = models
        return models

    def _resolve_model(self, api_key: str, timeout: float) -> str:
        chosen = self.configured_model()
        if chosen:
            return chosen
        cache_key = (self.models_url(), hashlib.sha256(api_key.encode()).hexdigest()[:16])
        models = self._model_cache.get(cache_key) or self.list_models(api_key, timeout=min(timeout, 20))
        if not models:
            raise AgentError("OpenCode Go returned no models. Choose a model with --model or in OpenCode Go settings.")
        return models[0]

    @staticmethod
    def _extract_text(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(msg, dict):
            return ""
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in (None, "text") and isinstance(p.get("text"), str)]
            return "".join(parts)
        return ""

    def ask(
        self,
        system: str,
        prompt: str,
        *,
        search: bool = False,
        effort: str = "low",
        timeout: float = 120,
        cancel: threading.Event | None = None,
    ) -> Reply:
        if search:
            raise AgentError(f"{self.label} cannot be limited to web search.")
        if cancel is not None and cancel.is_set():
            raise AgentError("Cancelled.")
        api_key, _ = self.key_info()
        if not api_key:
            raise AgentError("OpenCode Go is not configured. Set OPENCODE_API_KEY or add your key in the page.")
        model = self._resolve_model(api_key, timeout)
        if cancel is not None and cancel.is_set():
            raise AgentError("Cancelled.")
        payload = json.dumps(
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url()}/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "x-opencode-session": self.session_id,
                "User-Agent": "swe-interviewer",
            },
            method="POST",
        )
        result: dict[str, Any] = {}
        done = threading.Event()
        holder: dict[str, Any] = {"resp": None}

        def fetch() -> None:
            try:
                resp = urllib.request.urlopen(req, timeout=timeout)
                holder["resp"] = resp
                with resp:
                    result["body"] = resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                result["error"] = AgentError(self._http_error(e, api_key))
            except urllib.error.URLError as e:
                result["error"] = AgentError(f"Could not reach OpenCode Go: {e.reason}")
            except TimeoutError:
                result["error"] = AgentError(f"{self.label} did not answer within {timeout:.0f} seconds.")
            except OSError as e:
                result["error"] = AgentError(f"OpenCode Go request failed: {e}")
            finally:
                done.set()

        t = threading.Thread(target=fetch, daemon=True)
        t.start()
        end = time.monotonic() + timeout
        while not done.wait(0.05):
            if cancel is not None and cancel.is_set():
                resp = holder.get("resp")
                if resp is not None:
                    try:
                        resp.close()
                    except OSError:
                        pass
                raise AgentError("Cancelled.")
            if time.monotonic() >= end:
                resp = holder.get("resp")
                if resp is not None:
                    try:
                        resp.close()
                    except OSError:
                        pass
                raise AgentError(f"{self.label} did not answer within {timeout:.0f} seconds.")
        if cancel is not None and cancel.is_set():
            raise AgentError("Cancelled.")
        if "error" in result:
            raise result["error"]
        try:
            data = json.loads(result.get("body", ""))
        except ValueError:
            raise AgentError("OpenCode Go returned invalid JSON.") from None
        text = self._extract_text(data).strip()
        if not text:
            raise AgentError("OpenCode Go gave no reply.")
        return Reply(text)


KNOWN: dict[str, type[Agent]] = {a.key: a for a in (Claude, Codex, Antigravity, OpenCodeGo)}


def installed() -> list[Agent]:
    return [a for a in (k() for k in KNOWN.values()) if a.available()]


def pick(name: str | None, command: str | None = None, model: str | None = None) -> Agent | None:
    if command:
        return Custom(command, model)
    if name in KNOWN:
        return KNOWN[name](model)
    found = installed()
    if found:
        found[0].model = model
    return found[0] if found else None


def ask_json(agent: Agent, system: str, prompt: str, **kw: Any) -> dict[str, Any]:
    """Ask for one JSON object. Retries once, because agents sometimes add words around it."""
    for attempt in range(2):
        text = agent.ask(system, prompt, **kw).text
        a, b = text.find("{"), text.rfind("}")
        try:
            d = json.loads(text[a : b + 1])
            if isinstance(d, dict):
                return d
        except ValueError:
            pass
        if attempt == 0:
            prompt += "\n\nYour last reply was not valid JSON. Reply with the JSON object only."
    raise AgentError(f"{agent.label} did not return a usable answer.")


def timed(agent: Agent) -> float:
    """Seconds for a one-line reply. Used by the setup check."""
    t = time.monotonic()
    agent.ask("Reply with one word.", "Say ready.", timeout=90)
    return time.monotonic() - t
