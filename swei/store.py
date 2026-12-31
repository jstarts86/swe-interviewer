"""Everything saved on this computer: sessions, past misses, and the private question library."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_misses = threading.Lock()


def home() -> Path:
    p = Path(os.environ.get("SWEI_HOME") or Path.home() / ".swe-interviewer")
    p.mkdir(parents=True, exist_ok=True)
    return p


def folder(name: str) -> Path:
    p = home() / name
    p.mkdir(exist_ok=True)
    return p


def write(path: Path, data: Any) -> None:
    """Never leaves a half-written file behind."""
    text = json.dumps(data, ensure_ascii=False, indent=1)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:  # half an emoji must not stop every later save
        f.write(text)
    for wait in (0.05, 0.2, 0.5, 0):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows, while something else has the file open
            if not wait:
                raise
            time.sleep(wait)


def read(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)


def save_session(data: dict[str, Any]) -> None:
    write(folder("sessions") / f"{data['id']}.json", data)


def sessions() -> list[dict[str, Any]]:
    """Newest first."""
    found = (read(f) for f in sorted(folder("sessions").glob("*.json"), reverse=True))
    return [s for s in found if s]


def session(sid: str) -> dict[str, Any] | None:
    return next((s for s in sessions() if s["id"] == sid), None)


def misses() -> list[dict[str, Any]]:
    return read(home() / "misses.json", [])


def due(round_: str | None = None) -> list[dict[str, Any]]:
    """Open misses, oldest first. They come back until a later session shows they are fixed."""
    return [m for m in misses() if not m.get("fixed") and (round_ is None or m["round"] == round_)]


def record_misses(sid: str, round_: str, topics: list[str], new: list[str], fixed: list[str]) -> None:
    with _misses:
        all_ = [m for m in misses() if m["session"] != sid]
        for m in all_:
            if m["id"] in fixed:
                m["fixed"] = time.time()
        again = {t.casefold() for t in new}  # the newest entry stands for the older ones
        all_ = [m for m in all_ if m.get("fixed") or m["round"] != round_ or m["topic"].casefold() not in again]
        all_ += [
            {"id": f"{sid}-{i}", "session": sid, "round": round_, "topics": topics, "topic": t, "at": time.time()}
            for i, t in enumerate(new)
        ]
        write(home() / "misses.json", all_)


def seen() -> dict[str, float]:
    """Problem id to when it was last started."""
    out: dict[str, float] = {}
    for s in reversed(sessions()):
        out.update({p: s["started"] for p in s["problems"]})
    return out


def opencode_go_path() -> Path:
    return home() / "opencode_go.json"


def opencode_go_config() -> dict[str, str]:
    raw = read(opencode_go_path(), {})
    if not isinstance(raw, dict):
        return {}
    return {k: v.strip() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}


def save_opencode_go_config(data: dict[str, str]) -> None:
    path = opencode_go_path()
    clean = {k: v.strip() for k, v in data.items() if k in ("api_key", "model", "base_url") and isinstance(v, str) and v.strip()}
    if not clean:
        path.unlink(missing_ok=True)
        return
    write(path, clean)
    if os.name != "nt":
        os.chmod(path, 0o600)


def local_endpoint_path() -> Path:
    return home() / "local_endpoint.json"


def local_endpoint_config() -> dict[str, str]:
    raw = read(local_endpoint_path(), {})
    if not isinstance(raw, dict):
        return {}
    return {k: v.strip() for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}


def save_local_endpoint_config(data: dict[str, str]) -> None:
    path = local_endpoint_path()
    clean = {k: v.strip() for k, v in data.items() if k in ("base_url", "model", "api_key") and isinstance(v, str) and v.strip()}
    if not clean:
        path.unlink(missing_ok=True)
        return
    write(path, clean)
    if os.name != "nt":
        os.chmod(path, 0o600)
