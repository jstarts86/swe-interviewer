"""Talks to the coding agent the user is already signed in to.

One contract for every agent: a request goes in on stdin, one reply comes out. Each request carries
the whole conversation, so nothing depends on an agent remembering a session. Tools are switched off,
the agent runs in an empty folder, and any reply that follows tool use is thrown away."""

from __future__ import annotations

import email.utils
import hashlib
import ipaddress
import json
import os
import random
import re
import secrets
import shlex
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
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


_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def _normalize_base_url(url: str) -> str:
    raw = url.strip().rstrip("/")
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AgentError("Endpoint URL must start with http:// or https:// and include a host.")
    if raw.endswith("/chat/completions"):
        raw = raw[: -len("/chat/completions")].rstrip("/")
    return raw


def _is_direct_host(url: str) -> bool:
    """True for localhost, LAN, and Tailscale hosts so system proxies never intercept them."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith((".local", ".ts.net", ".tailscale.net")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local or (isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_NET)
    except ValueError:
        return False


def _parse_retry_after(header: str | None) -> float | None:
    if not header:
        return None
    val = header.strip()
    try:
        return max(0.0, float(val))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val)
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return None


class _RetryableError(Exception):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class OpenAICompatible(Agent):
    """Direct OpenAI-compatible HTTP client with fast bounded retries, cancellation, and no tools."""

    binary = ""
    checked, can_search, long = True, False, True
    RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
    RETRY_DELAYS: tuple[float, ...] = (0.15, 0.4, 0.9)
    _model_cache: dict[tuple[str, str], list[str]] = {}

    def _extra_headers(self) -> dict[str, str]:
        return {}

    @classmethod
    def _http_error(cls, e: urllib.error.HTTPError, api_key: str) -> str:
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
            return f"{cls.label} rejected the API key or access (HTTP {e.code})" + (f": {detail}" if detail else ".")
        if e.code == 429:
            return f"{cls.label} rate limit reached (HTTP 429)" + (f": {detail}" if detail else ".")
        return f"{cls.label} returned HTTP {e.code}" + (f": {detail}" if detail else ".")

    @classmethod
    def _request_once(
        cls,
        url: str,
        *,
        method: str,
        headers: dict[str, str],
        payload: bytes | None,
        api_key: str,
        timeout: float,
        cancel: threading.Event | None,
    ) -> str:
        if cancel is not None and cancel.is_set():
            raise AgentError("Cancelled.")
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if _is_direct_host(url) else urllib.request.build_opener()
        result: dict[str, Any] = {}
        done = threading.Event()
        holder: dict[str, Any] = {"resp": None}

        def fetch() -> None:
            try:
                resp = opener.open(req, timeout=max(0.5, timeout))
                holder["resp"] = resp
                with resp:
                    result["body"] = resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                msg = cls._http_error(e, api_key)
                if e.code in cls.RETRY_STATUSES:
                    result["error"] = _RetryableError(msg, _parse_retry_after(e.headers.get("Retry-After") if e.headers else None))
                else:
                    result["error"] = AgentError(msg)
            except urllib.error.URLError as e:
                result["error"] = _RetryableError(f"Could not reach {cls.label}: {e.reason}")
            except TimeoutError:
                result["error"] = _RetryableError(f"{cls.label} did not answer within {timeout:.0f} seconds.")
            except OSError as e:
                result["error"] = _RetryableError(f"{cls.label} request failed: {e}")
            finally:
                done.set()

        threading.Thread(target=fetch, daemon=True).start()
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
                raise _RetryableError(f"{cls.label} did not answer within {timeout:.0f} seconds.")
        if cancel is not None and cancel.is_set():
            raise AgentError("Cancelled.")
        if "error" in result:
            raise result["error"]
        return result.get("body", "")

    @classmethod
    def _request_with_retry(
        cls,
        url: str,
        *,
        method: str,
        headers: dict[str, str],
        payload: bytes | None,
        api_key: str,
        timeout: float,
        cancel: threading.Event | None,
    ) -> str:
        deadline = time.monotonic() + timeout
        delays = cls.RETRY_DELAYS
        last_err = f"{cls.label} request failed."
        for attempt in range(len(delays) + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                raise AgentError(last_err)
            try:
                return cls._request_once(
                    url,
                    method=method,
                    headers=headers,
                    payload=payload,
                    api_key=api_key,
                    timeout=remaining,
                    cancel=cancel,
                )
            except _RetryableError as e:
                last_err = str(e)
                if attempt >= len(delays):
                    raise AgentError(last_err) from None
                remaining = deadline - time.monotonic()
                if e.retry_after is not None:
                    if e.retry_after >= remaining:
                        raise AgentError(last_err) from None
                    wait = e.retry_after
                else:
                    wait = min(delays[attempt] * random.uniform(0.75, 1.25), max(0.0, remaining - 0.1))
                if wait <= 0:
                    continue
                if cancel is not None:
                    if cancel.wait(wait):
                        raise AgentError("Cancelled.") from None
                else:
                    time.sleep(wait)
        raise AgentError(last_err)

    @classmethod
    def _fetch_models(
        cls,
        url: str,
        api_key: str = "",
        timeout: float = 20,
        cancel: threading.Event | None = None,
    ) -> list[str]:
        headers = {"User-Agent": "swe-interviewer"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        raw = cls._request_with_retry(
            url,
            method="GET",
            headers=headers,
            payload=None,
            api_key=api_key,
            timeout=timeout,
            cancel=cancel,
        )
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise AgentError(f"{cls.label} returned an unreadable model list: {e}") from None
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise AgentError(f"{cls.label} returned an unexpected model list.")
        models = [m["id"].strip() for m in items if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()]
        cache_key = (url, hashlib.sha256(api_key.encode()).hexdigest()[:16])
        if models:
            cls._model_cache[cache_key] = models
        return models

    @classmethod
    def _extract_text(cls, data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(msg, dict):
            return ""
        if msg.get("tool_calls"):
            raise AgentError(f"{cls.label} tried to use a tool, so its reply was thrown away.")
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                p.get("text", "")
                for p in content
                if isinstance(p, dict) and p.get("type") in (None, "text") and isinstance(p.get("text"), str)
            ]
            return "".join(parts)
        return ""

    def _chat_config(self) -> tuple[str, str, str]:
        """Returns (base_url, models_url, api_key) or raises AgentError if unconfigured."""
        raise NotImplementedError

    def configured_model(self) -> str:
        raise NotImplementedError

    def _resolve_model(self, models_url: str, api_key: str, timeout: float, cancel: threading.Event | None) -> str:
        chosen = self.configured_model()
        if chosen:
            return chosen
        cache_key = (models_url, hashlib.sha256(api_key.encode()).hexdigest()[:16])
        models = self._model_cache.get(cache_key) or self._fetch_models(models_url, api_key, timeout=min(timeout, 20), cancel=cancel)
        if not models:
            raise AgentError(f"{self.label} returned no models. Choose a model with --model or in settings.")
        return models[0]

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
        base_url, models_url, api_key = self._chat_config()
        start = time.monotonic()
        model = self._resolve_model(models_url, api_key, timeout, cancel)
        remaining = max(1.0, timeout - (time.monotonic() - start))
        payload = json.dumps(
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "swe-interviewer",
            **self._extra_headers(),
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        raw = self._request_with_retry(
            f"{base_url}/chat/completions",
            method="POST",
            headers=headers,
            payload=payload,
            api_key=api_key,
            timeout=remaining,
            cancel=cancel,
        )
        try:
            data = json.loads(raw)
        except ValueError:
            raise AgentError(f"{self.label} returned invalid JSON.") from None
        text = self._extract_text(data).strip()
        if not text:
            raise AgentError(f"{self.label} gave no reply.")
        return Reply(text)


class OpenCodeGo(OpenAICompatible):
    """Talks directly to the OpenCode Go subscription API over HTTPS (no tools, no CLI needed)."""

    key, label = "opencode-go", "OpenCode Go"
    DEFAULT_BASE_URL = "https://opencode.ai/inference/go/openai/v1"

    def __init__(self, model: str | None = None) -> None:
        super().__init__(model)
        self.session_id = f"ses_{secrets.token_hex(12)}"

    def set_session(self, sid: str) -> None:
        clean = re.sub(r"[^A-Za-z0-9_-]", "_", sid)
        self.session_id = clean if clean.startswith("ses_") else f"ses_{clean}"

    def _extra_headers(self) -> dict[str, str]:
        return {"x-opencode-session": self.session_id}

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
        return _normalize_base_url(raw)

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

    def _chat_config(self) -> tuple[str, str, str]:
        api_key, _ = self.key_info()
        if not api_key:
            raise AgentError("OpenCode Go is not configured. Set OPENCODE_API_KEY or add your key in the page.")
        return self.base_url(), self.models_url(), api_key

    @classmethod
    def list_models(cls, api_key: str | None = None, timeout: float = 20, cancel: threading.Event | None = None) -> list[str]:
        key = (api_key or cls.key_info()[0]).strip()
        if not key:
            raise AgentError("OpenCode Go is not configured. Set OPENCODE_API_KEY or add your key in the page.")
        return cls._fetch_models(cls.models_url(), key, timeout=timeout, cancel=cancel)


class LocalEndpoint(OpenAICompatible):
    """Any local or Tailscale OpenAI-compatible server (Ollama, LM Studio, llama.cpp, vLLM, etc.)."""

    key, label = "local", "Local / Tailscale"

    @classmethod
    def url_info(cls) -> tuple[str, str]:
        env_url = (os.environ.get("SWEI_LOCAL_URL") or "").strip()
        if env_url:
            return env_url, "env"
        saved = store.local_endpoint_config().get("base_url", "")
        if saved:
            return saved, "saved"
        return "", ""

    @classmethod
    def base_url(cls) -> str:
        raw, _ = cls.url_info()
        return _normalize_base_url(raw) if raw else ""

    @classmethod
    def models_url(cls, base_url: str | None = None) -> str:
        override = (os.environ.get("SWEI_LOCAL_MODELS_URL") or "").strip()
        if override and not base_url:
            return override.rstrip("/")
        base = _normalize_base_url(base_url) if base_url else cls.base_url()
        if not base:
            raise AgentError("Local / Tailscale endpoint is not configured. Set SWEI_LOCAL_URL or add it in the page.")
        return f"{base}/models"

    @classmethod
    def key_info(cls) -> tuple[str, str]:
        env_key = (os.environ.get("SWEI_LOCAL_API_KEY") or "").strip()
        if env_key:
            return env_key, "env"
        saved = store.local_endpoint_config().get("api_key", "")
        if saved:
            return saved, "saved"
        return "", ""

    def configured_model(self) -> str:
        return (self.model or os.environ.get("SWEI_LOCAL_MODEL") or store.local_endpoint_config().get("model") or "").strip()

    @classmethod
    def status(cls, active_model: str | None = None) -> dict[str, Any]:
        raw_url, source = cls.url_info()
        saved = store.local_endpoint_config()
        key, _ = cls.key_info()
        model = (active_model or os.environ.get("SWEI_LOCAL_MODEL") or saved.get("model") or "").strip()
        return {
            "configured": bool(raw_url),
            "source": source,
            "base_url": raw_url,
            "model": model,
            "has_api_key": bool(key),
            "has_saved_key": bool(saved.get("api_key")),
            "has_saved": bool(saved),
        }

    def available(self) -> bool:
        raw, _ = self.url_info()
        if not raw:
            return False
        try:
            return bool(_normalize_base_url(raw))
        except AgentError:
            return False

    def unavailable_reason(self) -> str:
        return f"{self.label} is not configured (set SWEI_LOCAL_URL or add an endpoint in the page), so {self.label} cannot interview you."

    def _chat_config(self) -> tuple[str, str, str]:
        base = self.base_url()
        if not base:
            raise AgentError("Local / Tailscale endpoint is not configured. Set SWEI_LOCAL_URL or add it in the page.")
        api_key, _ = self.key_info()
        return base, self.models_url(base), api_key

    @classmethod
    def list_models(
        cls,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 20,
        cancel: threading.Event | None = None,
    ) -> list[str]:
        url = cls.models_url(base_url)
        key = (api_key if api_key is not None else cls.key_info()[0]).strip()
        return cls._fetch_models(url, key, timeout=timeout, cancel=cancel)


KNOWN: dict[str, type[Agent]] = {a.key: a for a in (Claude, Codex, Antigravity, OpenCodeGo, LocalEndpoint)}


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
