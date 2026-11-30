"""Persistent Codex app-server client and binary discovery for CodexMCP."""

from __future__ import annotations

import atexit
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
import glob
import hashlib
from itertools import chain
import json
import math
import ntpath
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any
import uuid


_WINDOWS_APPX_RE = re.compile(
    r"([A-Za-z]:[\\/]+Program Files[\\/]+WindowsApps[\\/]+OpenAI\.Codex_[^\\/\"']+)",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)")
_CODEX_NOT_FOUND = "Unable to locate Codex. Set CODEX_BIN or install OpenAI Codex."
_ITEM_LABELS = {
    "commandExecution": "command execution",
    "fileChange": "file changes",
    "reasoning": "reasoning",
    "agentMessage": "agent message",
    "mcpToolCall": "MCP tool call",
    "dynamicToolCall": "dynamic tool call",
    "webSearch": "web search",
    "plan": "plan",
}


def _parse_version_tuple(text: str) -> tuple[int, ...]:
    match = _VERSION_RE.search(text)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def _query_appx_install_location() -> str | None:
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-AppxPackage OpenAI.Codex).InstallLocation",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    location = proc.stdout.strip()
    return location or None


def _extract_windowsapps_root_from_config(config_path: Path) -> str | None:
    if not config_path.is_file():
        return None
    try:
        raw = config_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = _WINDOWS_APPX_RE.search(raw)
    if not match:
        return None
    return ntpath.normpath(match.group(1))


def _iter_codex_exe_candidates(
    explicit_path: str | None = None,
    *,
    config_path: Path | None = None,
    appx_location_fn: Any = _query_appx_install_location,
) -> Iterator[str]:
    """Yield candidate paths in discovery order."""
    if explicit_path:
        yield explicit_path

    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin:
        yield env_bin

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            bin_dir = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
            bundles = []
            with suppress(OSError):
                for exe in bin_dir.glob("*/codex.exe"):
                    with suppress(OSError):
                        host = exe.with_name("codex-code-mode-host.exe")
                        bundles.append((host.is_file(), exe.stat().st_mtime_ns, str(exe)))
            yield from (path for _, _, path in sorted(bundles, reverse=True))

        cfg_file = config_path or (Path.home() / ".codex" / "config.toml")
        cfg_root = _extract_windowsapps_root_from_config(cfg_file)
        if cfg_root:
            yield str(Path(cfg_root) / "app" / "resources" / "codex.exe")

        appx_root = appx_location_fn()
        if appx_root:
            yield str(Path(appx_root) / "app" / "resources" / "codex.exe")

        glob_hits = glob.glob(r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe")
        yield from sorted(glob_hits, key=_parse_version_tuple, reverse=True)
        yield str(Path.home() / ".codex" / ".sandbox-bin" / "codex.exe")

    which_bin = shutil.which("codex")
    if which_bin:
        yield which_bin
    if sys.platform == "darwin":
        yield from (
            "/Applications/Codex.app/Contents/Resources/codex",
            "/opt/homebrew/bin/codex",
            "/usr/local/bin/codex",
        )
    elif sys.platform.startswith("linux"):
        yield str(Path.home() / ".local" / "bin" / "codex")
        yield "/usr/local/bin/codex"


def find_codex_exe(
    explicit_path: str | None = None,
    *,
    config_path: Path | None = None,
    appx_location_fn: Any = _query_appx_install_location,
) -> str:
    """Resolve the best available local Codex binary."""
    for candidate in _iter_codex_exe_candidates(
        explicit_path, config_path=config_path, appx_location_fn=appx_location_fn,
    ):
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)

    raise FileNotFoundError(_CODEX_NOT_FOUND)


def read_codex_defaults(codex_home: Path | None = None) -> dict[str, Any]:
    """Read default model, reasoning effort, and cached model metadata from ~/.codex."""
    base = codex_home or (Path.home() / ".codex")
    config_path = base / "config.toml"
    cache_path = base / "models_cache.json"

    defaults: dict[str, Any] = {
        "default_model": None,
        "default_reasoning_effort": None,
        "service_tier": None,
        "cached_models": {},
    }

    if config_path.is_file():
        try:
            parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
            defaults["default_model"] = parsed.get("model")
            defaults["default_reasoning_effort"] = parsed.get("model_reasoning_effort")
            defaults["service_tier"] = parsed.get("service_tier")
        except (OSError, tomllib.TOMLDecodeError):
            pass

    if cache_path.is_file():
        try:
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
            for item in cache_data.get("models", []):
                slug = item.get("slug")
                if not slug:
                    continue
                defaults["cached_models"][slug] = {
                    "slug": slug,
                    "display_name": item.get("display_name") or slug,
                    "description": item.get("description") or "",
                    "default_reasoning_level": item.get("default_reasoning_level"),
                    "supported_reasoning_levels": [
                        lvl.get("effort")
                        for lvl in (item.get("supported_reasoning_levels") or [])
                        if lvl.get("effort")
                    ],
                    "visibility": item.get("visibility", "list"),
                    "priority": item.get("priority", 999),
                }
        except (OSError, ValueError):
            pass

    return defaults


def _run_git(cwd: str, args: list[str], timeout_sec: float = 10.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", cwd, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


_MAX_HASH_BYTES = 2 * 1024 * 1024
_FileFingerprint = tuple[int, int, str | None]
_GitStatusMap = dict[str, tuple[str, _FileFingerprint | None]]


def _file_fingerprint(path: Path) -> _FileFingerprint | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(info.st_mode):
        return None

    digest = None
    if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_HASH_BYTES:
        try:
            with path.open("rb") as stream:
                content = stream.read(_MAX_HASH_BYTES + 1)
            if len(content) <= _MAX_HASH_BYTES:
                digest = hashlib.sha1(content, usedforsecurity=False).hexdigest()
        except OSError:
            pass
    return info.st_mtime_ns, info.st_size, digest


def _git_root(cwd: str) -> str | None:
    probe = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    return probe.stdout.rstrip("\n") if probe and probe.returncode == 0 else None


def _normalize_sandbox(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("type")
    if not isinstance(value, str) or not value:
        return None
    return {
        "readOnly": "read-only",
        "readonly": "read-only",
        "workspaceWrite": "workspace-write",
        "dangerFullAccess": "danger-full-access",
    }.get(value, value)


def _normalize_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _workspace_key(cwd: str) -> str:
    return _normalize_path(_git_root(cwd) or cwd)


def get_git_status_map(cwd: str) -> _GitStatusMap | None:
    """Snapshot repo-relative dirty paths with their status and file fingerprint."""
    root = _git_root(cwd)
    if root is None:
        return None
    status_proc = _run_git(root, ["status", "--porcelain", "-uall", "-z"])
    if status_proc is None or status_proc.returncode != 0:
        return None

    result: _GitStatusMap = {}
    entries = iter(status_proc.stdout.split("\0"))
    for line in entries:
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:]
        if "R" in code or "C" in code:
            next(entries, None)  # Porcelain -z puts the rename/copy source after the destination.
        result[path] = (code, _file_fingerprint(Path(root) / path))
    return result


def compute_git_delta(
    cwd: str,
    before_map: _GitStatusMap | dict[str, str] | None,
) -> dict[str, Any]:
    """Compare git status before and after a task to report changed files and diff stats."""
    if before_map is None:
        return {"is_git_repo": False, "changed_files": [], "diff_stat": ""}

    after_map = get_git_status_map(cwd)
    if after_map is None:
        return {"is_git_repo": False, "changed_files": [], "diff_stat": ""}

    changed_files: list[dict[str, str]] = []
    for path, after_status in sorted(after_map.items()):
        after_code, _ = after_status
        previous = before_map.get(path)
        if previous != (after_code if isinstance(previous, str) else after_status):
            changed_files.append({"path": path, "status": after_code.strip() or after_code})

    for path in sorted(before_map):
        if path not in after_map:
            changed_files.append({"path": path, "status": "reverted_or_committed"})

    changed_paths = [item["path"] for item in changed_files if item["status"] != "??"]
    root = _git_root(cwd) if changed_paths else None
    diff_proc = _run_git(root, ["--literal-pathspecs", "diff", "--stat", "--", *changed_paths]) if root else None
    diff_stat = diff_proc.stdout.strip() if diff_proc and diff_proc.returncode == 0 else ""

    return {
        "is_git_repo": True,
        "changed_files": changed_files,
        "diff_stat": diff_stat,
    }


def _normalize_token_usage(raw: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    input_tokens = int(raw.get("inputTokens") or raw.get("input_tokens") or 0)
    cached_tokens = int(raw.get("cachedInputTokens") or raw.get("cached_input_tokens") or 0)
    output_tokens = int(raw.get("outputTokens") or raw.get("output_tokens") or 0)
    reasoning_tokens = int(raw.get("reasoningOutputTokens") or raw.get("reasoning_output_tokens") or 0)
    total_tokens = int(raw.get("totalTokens") or raw.get("total_tokens") or (input_tokens + output_tokens))
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }


class TelemetryStore:
    """Thread-safe active call tracker and persistent JSONL call history store."""

    MAX_RECORDS = 500
    TRIM_THRESHOLD = 600

    def __init__(self, path: Path | None = None) -> None:
        env_path = os.environ.get("CODEX_TELEMETRY_FILE", "").strip()
        self.path = path or (Path(env_path) if env_path else (Path.home() / ".gemini" / "config" / "codex-mcp-telemetry.jsonl"))
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._enabled = os.getenv("CODEX_TELEMETRY_ENABLED", "").strip().lower() not in {"0", "false", "off"}
        self._redact = os.getenv("CODEX_TELEMETRY_REDACT", "").strip().lower() in {"1", "true", "on"}

    def _redact_fields(self, fields: dict[str, Any]) -> None:
        if self._redact:
            for key in ("prompt_preview", "summary_preview", "diff_stat", "error", "cwd", "progress_note"):
                if fields.get(key):
                    fields[key] = "[redacted]"
            if "changed_files" in fields:
                fields["changed_files"] = []

    def start_call(
        self,
        *,
        tool: str,
        model: str | None,
        reasoning_effort: str | None,
        sandbox: str,
        cwd: str,
        prompt: str,
        thread_id: str | None = None,
        job_id: str | None = None,
    ) -> str:
        call_id = uuid.uuid4().hex[:12]
        now_dt = datetime.now().astimezone()
        entry: dict[str, Any] = {
            "call_id": call_id,
            "job_id": job_id,
            "tool": tool,
            "status": "running",
            "timestamp": now_dt.isoformat(timespec="seconds"),
            "started_mono": time.monotonic(),
            "model": model,
            "reasoning_effort": reasoning_effort,
            "sandbox": sandbox,
            "cwd": cwd,
            "thread_id": thread_id,
            "prompt_preview": (prompt or "")[:240],
            "progress_note": "initializing",
            "steps": [],
        }
        with self._lock:
            self._redact_fields(entry)
            self._active[call_id] = entry
        return call_id

    def update_call(self, call_id: str, **fields: Any) -> None:
        with self._lock:
            entry = self._active.get(call_id)
            if not entry:
                return
            self._redact_fields(fields)
            for k, v in fields.items():
                if v is not None:
                    entry[k] = v

    def record_step(self, call_id: str, kind: str, label: str) -> None:
        with self._lock:
            entry = self._active.get(call_id)
            if entry is None:
                return
            steps: list[dict[str, str]] = entry["steps"]
            if self._redact and label:
                label = "[redacted]"
            steps.append({"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "kind": kind, "label": label})
            del steps[:-12]
            entry["progress_note"] = label

    def finish_call(
        self,
        call_id: str,
        *,
        status: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str | None = None,
        cwd: str | None = None,
        thread_id: str | None = None,
        duration_ms: int = 0,
        token_usage: dict[str, int] | None = None,
        summary_preview: str = "",
        changed_files: list[dict[str, str]] | None = None,
        diff_stat: str = "",
        error: str | None = None,
    ) -> dict[str, Any]:
        now_dt = datetime.now().astimezone()
        with self._lock:
            active = self._active.pop(call_id, None) or {}
            record: dict[str, Any] = {
                "call_id": call_id,
                "job_id": active.get("job_id"),
                "timestamp": active.get("timestamp") or now_dt.isoformat(timespec="seconds"),
                "date": now_dt.strftime("%Y-%m-%d"),
                "tool": active.get("tool") or "codex_ask",
                "status": status,
                "model": model or active.get("model") or "unknown",
                "reasoning_effort": reasoning_effort or active.get("reasoning_effort") or "unknown",
                "sandbox": sandbox or active.get("sandbox") or "unknown",
                "cwd": cwd or active.get("cwd") or "",
                "thread_id": thread_id or active.get("thread_id"),
                "duration_ms": int(duration_ms),
                "token_usage": token_usage,
                "prompt_preview": active.get("prompt_preview") or "",
                "summary_preview": (summary_preview or "")[:600],
                "changed_files": list(changed_files or []),
                "diff_stat": (diff_stat or "")[:1500],
                "error": error,
            }
            self._redact_fields(record)
            if self._enabled:
                self._append_record_locked(record)
        return record

    def _append_record_locked(self, record: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                if os.name != "nt":
                    with suppress(OSError):
                        os.fchmod(fd, 0o600)
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            lines = self.path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) > self.TRIM_THRESHOLD:
                trimmed = lines[-self.MAX_RECORDS :]
                tmp = tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", encoding="utf-8", delete=False)
                try:
                    with tmp:
                        tmp.write("\n".join(trimmed) + "\n")
                    os.replace(tmp.name, self.path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            pass

    def _read_records_locked(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        records: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        self._redact_fields(item)
                        records.append(item)
                except ValueError:
                    continue
        except OSError:
            return []
        return records

    def get_snapshot(self, *, limit: int = 50, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
        today = datetime.now().astimezone().date()
        today_str = today.isoformat()
        daily = {}
        for offset in range(6, -1, -1):
            day = today - timedelta(days=offset)
            day_str = day.isoformat()
            daily[day_str] = {"date": day_str, "label": day.strftime("%m-%d"), "calls": 0, "tokens": 0, "failed": 0}
        with self._lock:
            now_mono = time.monotonic()
            active_calls: list[dict[str, Any]] = []
            for entry in self._active.values():
                snap = dict(entry)
                snap["steps"] = [dict(step) for step in entry["steps"]]
                started = snap.pop("started_mono", now_mono)
                snap["elapsed_ms"] = max(0, int((now_mono - started) * 1000))
                active_calls.append(snap)
            records = self._read_records_locked()

        active_calls.sort(key=lambda x: x.get("elapsed_ms", 0), reverse=True)

        total_calls = len(records)
        success_count = 0
        failed_count = 0
        total_duration_ms = 0
        total_tokens = 0
        input_tokens = 0
        cached_input_tokens = 0
        output_tokens = 0
        reasoning_output_tokens = 0
        model_buckets: dict[str, dict[str, Any]] = {}
        durations: list[int] = []

        for rec in records:
            completed = rec.get("status") == "completed"
            if completed:
                success_count += 1
            else:
                failed_count += 1
            dur = int(rec.get("duration_ms") or 0)
            total_duration_ms += dur
            durations.append(dur)
            tu = rec.get("token_usage") or {}
            t_tok = int(tu.get("total_tokens") or 0)
            day_bucket = daily.get(rec.get("date"))
            if day_bucket is not None:
                day_bucket["calls"] += 1
                day_bucket["tokens"] += t_tok
                day_bucket["failed"] += int(not completed)
            i_tok = int(tu.get("input_tokens") or 0)
            c_tok = int(tu.get("cached_input_tokens") or 0)
            o_tok = int(tu.get("output_tokens") or 0)
            r_tok = int(tu.get("reasoning_output_tokens") or 0)
            total_tokens += t_tok
            input_tokens += i_tok
            cached_input_tokens += c_tok
            output_tokens += o_tok
            reasoning_output_tokens += r_tok

            m_name = rec.get("model") or "unknown"
            bucket = model_buckets.setdefault(
                m_name,
                {
                    "model": m_name,
                    "calls": 0,
                    "completed": 0,
                    "failed": 0,
                    "total_tokens": 0,
                    "total_duration_ms": 0,
                    "efforts": {},
                },
            )
            bucket["calls"] += 1
            if completed:
                bucket["completed"] += 1
            else:
                bucket["failed"] += 1
            bucket["total_tokens"] += t_tok
            bucket["total_duration_ms"] += dur
            eff = rec.get("reasoning_effort") or "unknown"
            bucket["efforts"][eff] = bucket["efforts"].get(eff, 0) + 1

        by_model = sorted(model_buckets.values(), key=lambda b: (b["calls"], b["total_tokens"]), reverse=True)
        for b in by_model:
            b["avg_duration_ms"] = int(b["total_duration_ms"] / b["calls"]) if b["calls"] else 0

        cache_hit_rate = round((cached_input_tokens / input_tokens) * 100, 1) if input_tokens > 0 else 0.0
        avg_duration_ms = int(total_duration_ms / total_calls) if total_calls else 0
        p95_duration_ms = sorted(durations)[math.ceil(0.95 * total_calls) - 1] if durations else 0
        history = list(reversed(records[-max(1, min(int(limit), 200)) :]))

        return {
            "active_calls": active_calls,
            "stats": {
                "today_calls": daily[today_str]["calls"],
                "total_calls": total_calls,
                "success_count": success_count,
                "failed_count": failed_count,
                "avg_duration_ms": avg_duration_ms,
                "p95_duration_ms": p95_duration_ms,
                "daily_7d": list(daily.values()),
                "total_tokens": total_tokens,
                "input_tokens": input_tokens,
                "cached_input_tokens": cached_input_tokens,
                "output_tokens": output_tokens,
                "reasoning_output_tokens": reasoning_output_tokens,
                "cache_hit_rate": cache_hit_rate,
                "by_model": by_model,
            },
            "history": history,
            "defaults": defaults or {},
        }

    def clear(self) -> dict[str, Any]:
        with self._lock:
            if self.path.is_file():
                try:
                    self.path.write_text("", encoding="utf-8")
                except OSError:
                    pass
        return {"cleared": True}


class _PendingRequest:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None


class TaskCancelledError(RuntimeError):
    """The caller cancelled the task."""


def _check_cancelled(event: threading.Event | None) -> None:
    if event is not None and event.is_set():
        raise TaskCancelledError("Task cancelled.")


class _UseThreadCwd(Exception):
    """Retry an implicit-cwd follow-up under the resumed workspace's lock."""


class _TurnLock:
    def __init__(self) -> None:
        self.readers = 0
        self.writer = False
        self.waiting_writers = 0


class CodexAppServerClient:
    """Thread-safe persistent wrapper around `codex app-server --stdio`."""

    def __init__(self, codex_exe: str | None = None) -> None:
        self._explicit_exe = codex_exe
        self._resolved_exe: str | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._lifecycle_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._lock_changed = threading.Condition(self._state_lock)
        self._discovery_lock = threading.Lock()
        self._stopping = False
        self._next_id = 1
        self._pending: dict[int, _PendingRequest] = {}
        self._thread_queues: dict[str, Queue[dict[str, Any] | None]] = {}
        self._threads: dict[str, dict[str, Any]] = {}
        self._thread_locks: dict[str, _TurnLock] = {}
        self._thread_lock_users: dict[str, int] = {}
        self._workspace_locks: dict[str, _TurnLock] = {}
        self._workspace_lock_users: dict[str, int] = {}
        self._cancel_queues: dict[threading.Event, Queue] = {}
        self._interrupting: set[threading.Event] = set()
        self._stderr_tail: deque[str] = deque(maxlen=60)
        self._stderr_thread: threading.Thread | None = None
        self._jobs: dict[str, dict[str, Any]] = {}
        self._workers: set[threading.Thread] = set()
        self._user_agent: str | None = None
        self._account: dict[str, Any] = {}
        self._ask_cwd: str | None = None
        self.telemetry = TelemetryStore()
        atexit.register(self.shutdown)

    @property
    def codex_exe(self) -> str:
        with self._discovery_lock:
            if not self._resolved_exe or not os.path.isfile(self._resolved_exe):
                self._resolved_exe = find_codex_exe(self._explicit_exe)
            return self._resolved_exe

    def _get_ask_cwd(self) -> str:
        with self._state_lock:
            if self._stopping:
                raise TaskCancelledError("Client is shutting down.")
            if not self._ask_cwd or not os.path.isdir(self._ask_cwd):
                self._ask_cwd = tempfile.mkdtemp(prefix="codex-mcp-ask-")
            return self._ask_cwd

    def _build_env(self) -> dict[str, str]:
        allow_api_key = os.environ.get("CODEX_ALLOW_API_KEY", "").strip() in {"1", "true", "TRUE"}
        if allow_api_key:
            return dict(os.environ)
        return {
            k: v
            for k, v in os.environ.items()
            if k.upper() not in {"OPENAI_API_KEY", "CODEX_API_KEY"}
        }

    def _send_json(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=True)
        with self._write_lock:
            with self._state_lock:
                proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise self._app_server_error("Codex app-server process is not running.")
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise self._app_server_error("Codex app-server connection closed while writing.") from exc

    def _app_server_error(self, message: str, stderr_tail: deque[str] | None = None) -> RuntimeError:
        with self._state_lock:
            tail = "\n".join(self._stderr_tail if stderr_tail is None else stderr_tail)
        if tail:
            message += f"\nCodex app-server stderr:\n{tail}"
        return RuntimeError(message)

    def _read_stderr(self, proc: subprocess.Popen[str], tail: deque[str]) -> None:
        assert proc.stderr is not None
        with proc.stderr:
            for line in proc.stderr:
                with self._state_lock:
                    tail.append(line.rstrip())

    def _reader_loop(self, proc: subprocess.Popen[str], stderr_thread: threading.Thread) -> None:
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                with self._state_lock:
                    if self._proc is not proc:
                        break
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    event = json.loads(raw_line)
                except ValueError:
                    continue

                if "method" in event and "id" in event:
                    try:
                        self._send_json(
                            {
                                "id": event["id"],
                                "error": {
                                    "code": -32601,
                                    "message": "Server requests are disabled.",
                                },
                            }
                        )
                    except RuntimeError:
                        break
                    continue

                if "id" in event and "method" not in event:
                    req_id = event["id"]
                    with self._state_lock:
                        pending = self._pending.get(req_id)
                    if pending is not None:
                        pending.response = event
                        pending.event.set()
                    continue

                params = event.get("params") or {}
                thread_id = params.get("threadId")
                if thread_id:
                    with self._state_lock:
                        queue = self._thread_queues.get(thread_id)
                    if queue is not None:
                        queue.put(event)
        finally:
            stderr_thread.join(timeout=0.5)
            with self._state_lock:
                if self._proc is proc:
                    self._notify_disconnected_locked()

    def _notify_disconnected_locked(self) -> None:
        for pending in self._pending.values():
            pending.event.set()
        for queue in self._thread_queues.values():
            queue.put(None)

    def _request(self, method: str, params: dict[str, Any], timeout_sec: float = 30.0) -> dict[str, Any]:
        with self._state_lock:
            if self._stopping:
                raise TaskCancelledError("Client is shutting down.")
            req_id = self._next_id
            self._next_id += 1
            pending = _PendingRequest()
            self._pending[req_id] = pending
            stderr_tail = self._stderr_tail

        try:
            self._send_json({"id": req_id, "method": method, "params": params})
            if not pending.event.wait(timeout=timeout_sec):
                raise RuntimeError(f"Codex {method} timed out after {timeout_sec:.0f}s.")
            if pending.response is None:
                raise self._app_server_error(f"Codex app-server closed while waiting for {method}.", stderr_tail)
            if "error" in pending.response:
                err = pending.response["error"]
                raise RuntimeError(f"Codex {method} failed: {err.get('message', err)}")
            return pending.response.get("result") or {}
        finally:
            with self._state_lock:
                self._pending.pop(req_id, None)

    def ensure_started(self) -> None:
        with self._lifecycle_lock:
            with self._state_lock:
                if self._stopping:
                    raise TaskCancelledError("Client is shutting down.")
                if self._proc is not None and self._proc.poll() is None:
                    return
            self._start_locked()

    def _start_locked(self) -> None:
        self._terminate_proc_locked()
        with self._state_lock:
            self._threads.clear()
            self._thread_queues.clear()
            self._stderr_tail = deque(maxlen=60)
        self._user_agent = None
        self._account = {}
        env = self._build_env()
        try:
            with self._discovery_lock:
                cached = (self._resolved_exe,) if self._resolved_exe else ()
                candidates = chain(cached, _iter_codex_exe_candidates(self._explicit_exe))
                attempted: set[str] = set()
                launch_error: OSError = FileNotFoundError(_CODEX_NOT_FOUND)
                for candidate in candidates:
                    exe = os.path.normpath(candidate)
                    path_key = _normalize_path(exe)
                    if path_key in attempted or not os.path.isfile(exe):
                        continue
                    attempted.add(path_key)
                    try:
                        proc = subprocess.Popen(
                            [exe, "app-server", "--stdio"],
                            cwd=str(Path.home()),
                            env=env,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                        )
                    except (PermissionError, FileNotFoundError) as exc:
                        if self._explicit_exe:
                            raise
                        self._resolved_exe = None
                        launch_error = exc
                        continue
                    self._resolved_exe = exe
                    break
                else:
                    self._resolved_exe = None
                    raise launch_error
        except OSError as exc:
            raise self._app_server_error(f"Could not start Codex app-server: {exc}") from exc
        with self._state_lock:
            self._proc = proc
        stderr_thread = threading.Thread(target=self._read_stderr, args=(proc, self._stderr_tail), daemon=True)
        self._stderr_thread = stderr_thread
        stderr_thread.start()
        threading.Thread(target=self._reader_loop, args=(proc, stderr_thread), daemon=True).start()

        try:
            init_res = self._request(
                "initialize",
                {"clientInfo": {"name": "codex_mcp", "version": "1.0.0"}},
                timeout_sec=20.0,
            )
            self._user_agent = init_res.get("userAgent")
            self._send_json({"method": "initialized"})

            acct_res = self._request("account/read", {"refreshToken": False}, timeout_sec=15.0)
            account = acct_res.get("account") or {}
            allow_api_key = os.environ.get("CODEX_ALLOW_API_KEY", "").strip() in {"1", "true", "TRUE"}
            if not allow_api_key and account.get("type") != "chatgpt":
                raise RuntimeError(
                    "Codex app-server did not report an active ChatGPT login. Run `codex login` first."
                )
            self._account = account
        except Exception as exc:
            self._terminate_proc_locked()
            message = str(exc).partition("\nCodex app-server stderr:\n")[0]
            raise self._app_server_error(message) from exc

    def _terminate_proc_locked(self) -> None:
        with self._state_lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        finally:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.5)
                self._stderr_thread = None
            with self._state_lock:
                self._notify_disconnected_locked()
            with self._write_lock:
                if proc.stdin is not None:
                    with suppress(OSError):
                        proc.stdin.close()
            if proc.stdout is not None:
                with suppress(OSError):
                    proc.stdout.close()

    def shutdown(self) -> None:
        with self._state_lock:
            self._stopping = True
            workers = list(self._workers)
            for pending in self._pending.values():
                pending.event.set()
            for job in self._jobs.values():
                if job["status"] == "running":
                    self._cancel_job_locked(job)
        with self._lifecycle_lock:
            self._terminate_proc_locked()
            with self._state_lock:
                self._threads.clear()
                ask_cwd, self._ask_cwd = self._ask_cwd, None
        if ask_cwd:
            shutil.rmtree(ask_cwd, ignore_errors=True)
        deadline = time.monotonic() + 2
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=max(0, deadline - time.monotonic()))

    def list_models(self) -> dict[str, Any]:
        self.ensure_started()
        defaults = read_codex_defaults()
        live = self._request("model/list", {}, timeout_sec=15.0)
        cached = defaults.get("cached_models") or {}

        models: list[dict[str, Any]] = []
        for entry in live.get("data") or []:
            model_id = entry.get("id") or entry.get("model")
            if not model_id:
                continue
            cache_meta = cached.get(model_id) or {}
            supported = cache_meta.get("supported_reasoning_levels") or [
                lvl.get("effort")
                for lvl in (entry.get("supportedReasoningEfforts") or [])
                if lvl.get("effort")
            ]
            models.append(
                {
                    "id": model_id,
                    "display_name": entry.get("displayName") or cache_meta.get("display_name") or model_id,
                    "description": entry.get("description") or cache_meta.get("description") or "",
                    "default_reasoning_effort": (
                        entry.get("defaultReasoningEffort")
                        or cache_meta.get("default_reasoning_level")
                    ),
                    "supported_reasoning_efforts": supported,
                    "is_cli_default": bool(entry.get("isDefault")),
                    "is_configured_default": model_id == defaults.get("default_model"),
                }
            )

        return {
            "codex_exe": self.codex_exe,
            "user_agent": self._user_agent,
            "account": {
                "type": self._account.get("type"),
                "plan_type": self._account.get("planType"),
            },
            "configured_default_model": defaults.get("default_model"),
            "configured_default_reasoning_effort": defaults.get("default_reasoning_effort"),
            "models": models,
        }

    def run_doctor(self) -> dict[str, Any]:
        defaults = read_codex_defaults()
        report: dict[str, Any] = {
            "ok": False,
            "python_version": sys.version.split()[0],
            "codex_exe": None,
            "user_agent": None,
            "account": {},
            "configured_default_model": defaults.get("default_model"),
            "configured_default_reasoning_effort": defaults.get("default_reasoning_effort"),
            "model_count": 0,
            "ui_bundles": {},
        }
        errors = []
        if sys.version_info < (3, 11):
            errors.append("Python 3.11 or newer is required.")

        for name in ("card", "dashboard"):
            path = Path(__file__).resolve().parent / "ui" / "dist" / f"{name}.html"
            exists = False
            size = 0
            try:
                info = path.stat()
                exists = stat.S_ISREG(info.st_mode)
                if exists:
                    size = info.st_size
            except OSError:
                pass
            report["ui_bundles"][name] = {"path": str(path), "exists": exists, "size_bytes": size}
            if not size:
                errors.append(f"UI bundle is missing or empty: {path}")

        try:
            report["codex_exe"] = self.codex_exe
            self.ensure_started()
            models = self.list_models()
            for key in ("user_agent", "account", "configured_default_model", "configured_default_reasoning_effort"):
                report[key] = models[key]
            report["model_count"] = len(models["models"])
        except (OSError, RuntimeError) as exc:
            errors.append(str(exc))

        report["ok"] = not errors
        if errors:
            report["errors"] = errors
        return report

    @contextmanager
    def _keyed_lock(self, locks: dict[str, _TurnLock], users: dict[str, int], key: str,
                    write: bool, cancel_event: threading.Event | None) -> Iterator[None]:
        with self._lock_changed:
            _check_cancelled(cancel_event)
            lock = locks.setdefault(key, _TurnLock())
            users[key] = users.get(key, 0) + 1
            if write:
                lock.waiting_writers += 1
        acquired = False
        try:
            with self._lock_changed:
                while lock.writer or (lock.readers if write else lock.waiting_writers):
                    _check_cancelled(cancel_event)
                    self._lock_changed.wait(0.25 if cancel_event is not None else None)
                _check_cancelled(cancel_event)
                if write:
                    lock.writer = True
                    lock.waiting_writers -= 1
                else:
                    lock.readers += 1
                acquired = True
            yield
        finally:
            with self._lock_changed:
                if write:
                    if acquired:
                        lock.writer = False
                    else:
                        lock.waiting_writers -= 1
                elif acquired:
                    lock.readers -= 1
                users[key] -= 1
                if not users[key]:
                    del users[key], locks[key]
                self._lock_changed.notify_all()

    @contextmanager
    def _workspace_lock(self, cwd: str, write: bool, cancel_event: threading.Event | None = None) -> Iterator[None]:
        _check_cancelled(cancel_event)
        with self._keyed_lock(self._workspace_locks, self._workspace_lock_users, _workspace_key(cwd),
                              write, cancel_event):
            yield

    @contextmanager
    def _thread_turn_lock(self, thread_id: str | None, cancel_event: threading.Event | None = None) -> Iterator[None]:
        _check_cancelled(cancel_event)
        if thread_id:
            with self._keyed_lock(self._thread_locks, self._thread_lock_users, thread_id, True, cancel_event):
                yield
        else:
            yield

    def _start_or_resume_thread(
        self,
        *,
        cwd: str,
        sandbox: str,
        model: str | None,
        reasoning_effort: str | None,
        thread_id: str | None,
        cwd_explicit: bool = True,
    ) -> tuple[str, dict[str, Any]]:
        sandbox = _normalize_sandbox(sandbox)
        if sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("Unsupported sandbox.")
        if thread_id:
            with self._state_lock:
                tracked = self._threads.get(thread_id)
                if tracked is not None:
                    if _normalize_sandbox(tracked.get("sandbox")) != sandbox:
                        raise ValueError("Tracked thread sandbox does not match the requested sandbox.")
                    if cwd_explicit and tracked.get("cwd") and _normalize_path(tracked["cwd"]) != _normalize_path(cwd):
                        raise ValueError("Tracked thread cwd does not match the requested cwd.")
                    return thread_id, dict(tracked)
            try:
                resumed = self._request("thread/resume", {"threadId": thread_id}, timeout_sec=15.0)
                if _normalize_sandbox(resumed.get("sandbox")) != sandbox:
                    raise ValueError("Resumed thread sandbox does not match the requested sandbox.")
                resumed_cwd = resumed.get("cwd")
                if resumed_cwd is not None and not isinstance(resumed_cwd, str):
                    raise ValueError("Invalid resumed thread cwd.")
                if cwd_explicit and (not resumed_cwd or _normalize_path(resumed_cwd) != _normalize_path(cwd)):
                    raise ValueError("Resumed thread cwd does not match the requested cwd.")
                meta = {
                    "thread_id": thread_id,
                    "model": resumed.get("model"),
                    "reasoning_effort": resumed.get("reasoningEffort"),
                    "model_provider": resumed.get("modelProvider"),
                    "sandbox": sandbox,
                    "cwd": resumed_cwd or cwd,
                    "created_at": time.time(),
                    "last_used": time.time(),
                    "turn_count": 0,
                }
                with self._state_lock:
                    self._threads[thread_id] = meta
                return thread_id, dict(meta)
            except RuntimeError as exc:
                raise RuntimeError(
                    f"Thread '{thread_id}' is not active or could not be resumed: {exc}"
                ) from exc

        params: dict[str, Any] = {
            "cwd": cwd,
            "sandbox": sandbox,
            "approvalPolicy": "never",
            "ephemeral": False,
        }
        if model:
            params["model"] = model
        if reasoning_effort:
            params["config"] = {"model_reasoning_effort": reasoning_effort}

        started = self._request("thread/start", params, timeout_sec=20.0)
        new_tid = (started.get("thread") or {}).get("id")
        if not new_tid:
            raise RuntimeError("Codex thread/start did not return a thread id.")
        if "sandbox" in started and _normalize_sandbox(started["sandbox"]) != sandbox:
            raise RuntimeError("Started thread sandbox does not match the requested sandbox.")
        if started.get("cwd") and _normalize_path(started["cwd"]) != _normalize_path(cwd):
            raise RuntimeError("Started thread cwd does not match the requested cwd.")

        meta = {
            "thread_id": new_tid,
            "model": started.get("model"),
            "reasoning_effort": started.get("reasoningEffort"),
            "model_provider": started.get("modelProvider"),
            "sandbox": sandbox,
            "cwd": started.get("cwd") or cwd,
            "created_at": time.time(),
            "last_used": time.time(),
            "turn_count": 0,
        }
        return new_tid, meta

    def _execute_turn(
        self,
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        thread_id: str | None = None,
        timeout_sec: float = 180.0,
        progress_cb: Any = None,
        milestone_cb: Any = None,
        cwd_explicit: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if not os.path.isdir(cwd):
            raise ValueError(f"Working directory does not exist: {cwd}")

        _check_cancelled(cancel_event)
        self.ensure_started()
        _check_cancelled(cancel_event)
        t0 = time.monotonic()
        tid, meta = self._start_or_resume_thread(
            cwd=cwd,
            sandbox=sandbox,
            model=model,
            reasoning_effort=reasoning_effort,
            thread_id=thread_id,
            cwd_explicit=cwd_explicit,
        )
        _check_cancelled(cancel_event)
        if not cwd_explicit and meta.get("cwd") and _normalize_path(meta["cwd"]) != _normalize_path(cwd):
            raise _UseThreadCwd(meta["cwd"])
        with self._thread_turn_lock(tid if not thread_id else None, cancel_event):
            if not thread_id:
                with self._state_lock:
                    self._threads[tid] = meta
            return self._run_turn(tid, meta, prompt, meta.get("cwd") or cwd, sandbox, model, reasoning_effort,
                                  timeout_sec, t0, progress_cb, milestone_cb, cancel_event)

    def _run_turn(
        self,
        tid: str,
        meta: dict[str, Any],
        prompt: str,
        cwd: str,
        sandbox: str,
        model: str | None,
        reasoning_effort: str | None,
        timeout_sec: float,
        t0: float,
        progress_cb: Any,
        milestone_cb: Any,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        effective_model = model or meta.get("model")
        effective_effort = reasoning_effort or meta.get("reasoning_effort")

        event_queue: Queue[dict[str, Any] | None] = Queue()
        with self._state_lock:
            self._thread_queues[tid] = event_queue
            if cancel_event is not None:
                self._cancel_queues[cancel_event] = event_queue
            stderr_tail = self._stderr_tail

        turn_id: str | None = None
        turn_completed = False
        token_usage: dict[str, int] | None = None
        try:
            if progress_cb:
                progress_cb(tid, None, effective_model, effective_effort, "inProgress", "thread ready")
            turn_params: dict[str, Any] = {
                "threadId": tid,
                "input": [{"type": "text", "text": prompt}],
            }
            if model:
                turn_params["model"] = model
            if reasoning_effort:
                turn_params["effort"] = reasoning_effort

            _check_cancelled(cancel_event)
            turn_res = self._request("turn/start", turn_params, timeout_sec=20.0)
            turn_id = (turn_res.get("turn") or {}).get("id")
            _check_cancelled(cancel_event)
            if progress_cb:
                progress_cb(tid, turn_id, effective_model, effective_effort, "inProgress", "running")

            final_messages: list[str] = []
            all_messages: list[str] = []
            deadline = time.monotonic() + max(10.0, float(timeout_sec))

            while True:
                _check_cancelled(cancel_event)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._interrupt_and_drain(tid, turn_id, event_queue, cancel_event)
                    raise RuntimeError(f"Codex turn timed out after {timeout_sec:.0f}s.")
                try:
                    event = event_queue.get(timeout=min(remaining, 0.25))
                except Empty:
                    continue

                if event is None:
                    raise self._app_server_error("Codex app-server connection closed during turn.", stderr_tail)

                method = event.get("method")
                params = event.get("params") or {}
                if turn_id and params.get("turnId", turn_id) != turn_id:
                    continue
                item = params.get("item") or {}

                if method == "thread/tokenUsage/updated":
                    tu = params.get("tokenUsage") or {}
                    normalized = _normalize_token_usage(tu.get("last") or tu.get("total"))
                    if normalized is not None:
                        token_usage = normalized
                elif method in {"item/started", "item/completed"}:
                    kind = item.get("type")
                    if not kind:
                        continue
                    completed = method == "item/completed"
                    item_label = _ITEM_LABELS.get(kind, kind)
                    label = f"{'Completed' if completed else 'Started'} {item_label}"
                    if completed and kind == "agentMessage":
                        text = item.get("text") or ""
                        if text:
                            all_messages.append(text)
                            if item.get("phase") == "final_answer":
                                final_messages.append(text)
                            label = text[:200]
                    if progress_cb:
                        progress_cb(tid, turn_id, effective_model, effective_effort, "inProgress", label)
                    if milestone_cb:
                        milestone_cb(kind, label)
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    if turn_id and turn.get("id") and turn.get("id") != turn_id:
                        continue
                    # Completion has already been drained, including an interrupted turn.
                    turn_completed = True
                    _check_cancelled(cancel_event)
                    status = turn.get("status")
                    if status != "completed":
                        err = turn.get("error") or status
                        raise RuntimeError(f"Codex turn did not complete cleanly: {err}")

                    output_text = "\n\n".join(final_messages or all_messages).strip()
                    if not output_text:
                        raise RuntimeError("Codex completed the turn without returning any text.")

                    with self._state_lock:
                        if tid in self._threads:
                            self._threads[tid]["model"] = effective_model
                            self._threads[tid]["reasoning_effort"] = effective_effort
                            self._threads[tid]["last_used"] = time.time()
                            self._threads[tid]["turn_count"] = self._threads[tid].get("turn_count", 0) + 1

                    return {
                        "status": "completed",
                        "thread_id": tid,
                        "turn_id": turn.get("id") or turn_id,
                        "model": effective_model,
                        "reasoning_effort": effective_effort,
                        "sandbox": meta.get("sandbox") or sandbox,
                        "cwd": cwd,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "token_usage": token_usage,
                        "text": output_text,
                    }
        except TaskCancelledError:
            if turn_id and not turn_completed:
                self._interrupt_and_drain(tid, turn_id, event_queue, cancel_event)
            raise
        finally:
            with self._state_lock:
                if cancel_event is not None:
                    self._cancel_queues.pop(cancel_event, None)
                    self._interrupting.discard(cancel_event)
                if self._thread_queues.get(tid) is event_queue:
                    self._thread_queues.pop(tid)

    def _interrupt_and_drain(self, tid: str, turn_id: str | None, events: Queue,
                             cancel_event: threading.Event | None) -> None:
        if not turn_id:
            return
        with self._state_lock:
            send = cancel_event not in self._interrupting
            if cancel_event is not None:
                self._interrupting.add(cancel_event)
        if send:
            self._try_interrupt(tid, turn_id)
        deadline = time.monotonic() + 2
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                event = events.get(timeout=remaining)
            except Empty:
                break
            if event is None:
                break
            params = event.get("params") or {}
            if event.get("method") == "turn/completed":
                completed_id = (params.get("turn") or {}).get("id") or params.get("turnId")
                if completed_id in (None, turn_id):
                    break

    def _wake_cancelled_locked(self, event: threading.Event) -> None:
        event.set()
        queue = self._cancel_queues.get(event)
        if queue is not None:
            queue.put({"method": "__internal__/cancel_wakeup"})
        self._lock_changed.notify_all()

    def cancel_active_turn(self, cancel_event: threading.Event) -> None:
        with self._state_lock:
            self._wake_cancelled_locked(cancel_event)

    def _try_interrupt(self, thread_id: str, turn_id: str | None) -> None:
        if not turn_id:
            return
        try:
            self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout_sec=5.0)
        except RuntimeError:
            pass

    def ask(
        self,
        *,
        prompt: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        thread_id: str | None = None,
        cwd: str | None = None,
        timeout_sec: float = 180.0,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        target_cwd = cwd
        if target_cwd is None and thread_id:
            with self._state_lock:
                target_cwd = self._threads.get(thread_id, {}).get("cwd")
        if target_cwd is None:
            target_cwd = self._get_ask_cwd()
        defaults = read_codex_defaults()
        call_id = self.telemetry.start_call(
            tool="codex_ask",
            model=model or defaults.get("default_model"),
            reasoning_effort=reasoning_effort or defaults.get("default_reasoning_effort"),
            sandbox="read-only",
            cwd=target_cwd,
            prompt=prompt,
            thread_id=thread_id,
        )
        t0 = time.monotonic()

        def _on_progress(tid: str, _turn_id: str | None, m: str | None, e: str | None, _st: str, note: str | None) -> None:
            self.telemetry.update_call(call_id, thread_id=tid, model=m, reasoning_effort=e, progress_note=note)

        try:
            while True:
                try:
                    with (self._workspace_lock(target_cwd, False, cancel_event),
                          self._thread_turn_lock(thread_id, cancel_event)):
                        res = self._execute_turn(
                            prompt=prompt, cwd=target_cwd, sandbox="read-only", model=model,
                            reasoning_effort=reasoning_effort, thread_id=thread_id, timeout_sec=timeout_sec,
                            cwd_explicit=cwd is not None, cancel_event=cancel_event, progress_cb=_on_progress,
                            milestone_cb=lambda kind, label: self.telemetry.record_step(call_id, kind, label),
                        )
                    break
                except _UseThreadCwd as redirect:
                    target_cwd = redirect.args[0]
                    self.telemetry.update_call(call_id, cwd=target_cwd)
            _check_cancelled(cancel_event)
            self.telemetry.finish_call(
                call_id,
                status="completed",
                model=res.get("model"),
                reasoning_effort=res.get("reasoning_effort"),
                sandbox=res.get("sandbox"),
                cwd=res.get("cwd"),
                thread_id=res.get("thread_id"),
                duration_ms=res.get("duration_ms", 0),
                token_usage=res.get("token_usage"),
                summary_preview=res.get("text", ""),
            )
            return res
        except Exception as exc:
            cancelled = isinstance(exc, TaskCancelledError) or (cancel_event is not None and cancel_event.is_set())
            self.telemetry.finish_call(
                call_id,
                status="cancelled" if cancelled else "failed",
                duration_ms=int((time.monotonic() - t0) * 1000),
                error=str(exc),
            )
            _check_cancelled(cancel_event)
            raise

    def run_task(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str = "workspace-write",
        thread_id: str | None = None,
        timeout_sec: float = 300.0,
        progress_cb: Any = None,
        _telemetry_tool: str = "codex_run_task",
        _job_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("sandbox must be 'read-only' or 'workspace-write'.")

        defaults = read_codex_defaults()
        call_id = self.telemetry.start_call(
            tool=_telemetry_tool,
            model=model or defaults.get("default_model"),
            reasoning_effort=reasoning_effort or defaults.get("default_reasoning_effort"),
            sandbox=sandbox,
            cwd=cwd,
            prompt=prompt,
            thread_id=thread_id,
            job_id=_job_id,
        )
        t0 = time.monotonic()

        def _combined_progress(tid: str, turn_id: str | None, m: str | None, e: str | None, st: str, note: str | None) -> None:
            self.telemetry.update_call(call_id, thread_id=tid, model=m, reasoning_effort=e, progress_note=note)
            if progress_cb:
                progress_cb(tid, turn_id, m, e, st, note)

        try:
            with (self._workspace_lock(cwd, sandbox == "workspace-write", cancel_event),
                  self._thread_turn_lock(thread_id, cancel_event)):
                before_map = get_git_status_map(cwd)
                result = self._execute_turn(
                    prompt=prompt,
                    cwd=cwd,
                    sandbox=sandbox,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    thread_id=thread_id,
                    timeout_sec=timeout_sec,
                    progress_cb=_combined_progress,
                    cancel_event=cancel_event,
                    cwd_explicit=True,
                    milestone_cb=lambda kind, label: self.telemetry.record_step(call_id, kind, label),
                )
                result.update(compute_git_delta(cwd, before_map))
            if _job_id:
                self._finish_job(_job_id, result=result)
            _check_cancelled(cancel_event)
            self.telemetry.finish_call(
                call_id,
                status="completed",
                model=result.get("model"),
                reasoning_effort=result.get("reasoning_effort"),
                sandbox=result.get("sandbox"),
                cwd=result.get("cwd"),
                thread_id=result.get("thread_id"),
                duration_ms=result.get("duration_ms", 0),
                token_usage=result.get("token_usage"),
                summary_preview=result.get("text", ""),
                changed_files=result.get("changed_files"),
                diff_stat=result.get("diff_stat", ""),
            )
            return result
        except Exception as exc:
            if _job_id:
                self._finish_job(_job_id, error=exc)
            cancelled = isinstance(exc, TaskCancelledError) or (cancel_event is not None and cancel_event.is_set())
            self.telemetry.finish_call(
                call_id,
                status="cancelled" if cancelled else "failed",
                duration_ms=int((time.monotonic() - t0) * 1000),
                error=str(exc),
            )
            _check_cancelled(cancel_event)
            raise

    def start_task(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str = "workspace-write",
        thread_id: str | None = None,
        timeout_sec: float = 600.0,
    ) -> dict[str, Any]:
        if not os.path.isdir(cwd):
            raise ValueError(f"Working directory does not exist: {cwd}")
        if sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("sandbox must be 'read-only' or 'workspace-write'.")

        defaults = read_codex_defaults()
        expected_model = model or defaults.get("default_model")
        expected_effort = reasoning_effort or defaults.get("default_reasoning_effort")
        job_id = uuid.uuid4().hex[:10]
        cancel_event = threading.Event()

        job = {
            "job_id": job_id,
            "status": "running",
            "cwd": cwd,
            "sandbox": sandbox,
            "model": expected_model,
            "reasoning_effort": expected_effort,
            "thread_id": thread_id,
            "turn_id": None,
            "started_at": time.monotonic(),
            "finished_at": None,
            "cancel_event": cancel_event,
            "progress_note": "starting",
            "result": None,
            "error": None,
        }

        def _on_progress(tid: str, turn_id: str | None, m: str | None, e: str | None, st: str, note: str | None) -> None:
            with self._state_lock:
                j = self._jobs.get(job_id)
                if not j or j["status"] != "running":
                    return
                j["thread_id"] = tid
                if turn_id:
                    j["turn_id"] = turn_id
                if m:
                    j["model"] = m
                if e:
                    j["reasoning_effort"] = e
                if note:
                    j["progress_note"] = note

        def _worker() -> None:
            try:
                self.run_task(
                    prompt=prompt,
                    cwd=cwd,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    sandbox=sandbox,
                    thread_id=thread_id,
                    timeout_sec=timeout_sec,
                    progress_cb=_on_progress,
                    _telemetry_tool="codex_start_task",
                    _job_id=job_id,
                    cancel_event=cancel_event,
                )
            except Exception as exc:
                self._finish_job(job_id, error=exc)
            finally:
                with self._state_lock:
                    self._workers.discard(threading.current_thread())

        worker = threading.Thread(target=_worker, daemon=True)
        with self._state_lock:
            if self._stopping:
                raise TaskCancelledError("Client is shutting down.")
            self._jobs[job_id] = job
            self._workers.add(worker)
            try:
                worker.start()
            except RuntimeError:
                self._jobs.pop(job_id)
                self._workers.discard(worker)
                raise
            self._trim_jobs_locked()
        return {
            "job_id": job_id,
            "status": "running",
            "model": expected_model,
            "reasoning_effort": expected_effort,
            "sandbox": sandbox,
            "thread_id": thread_id,
            "cwd": cwd,
        }

    def _finish_job(self, job_id: str, *, result: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        with self._state_lock:
            job = self._jobs.get(job_id)
            if not job or job["status"] != "running":
                return
            job["finished_at"] = time.monotonic()
            if result is not None:
                job.update(status="completed", result=result)
                for key in ("model", "reasoning_effort", "thread_id", "turn_id"):
                    job[key] = result.get(key)
            elif isinstance(error, TaskCancelledError):
                self._cancel_job_locked(job)
            else:
                job.update(status="failed", error=str(error))
            self._trim_jobs_locked()

    def _trim_jobs_locked(self) -> None:
        if len(self._jobs) > 200:
            for key, job in list(self._jobs.items()):
                if job["status"] != "running":
                    del self._jobs[key]
                    if len(self._jobs) <= 200:
                        break

    @staticmethod
    def _job_snapshot(job: dict[str, Any]) -> dict[str, Any]:
        snapshot = dict(job)
        snapshot.pop("cancel_event")
        end = snapshot.pop("finished_at") or time.monotonic()
        snapshot["elapsed_ms"] = int((end - snapshot.pop("started_at")) * 1000)
        return snapshot

    def task_status(self, job_id: str) -> dict[str, Any]:
        with self._state_lock:
            job = self._jobs.get(job_id)
            if not job:
                raise ValueError(f"Unknown job_id: {job_id}")
            return self._job_snapshot(job)

    def _cancel_job_locked(self, job: dict[str, Any]) -> None:
        job.update(status="cancelled", finished_at=time.monotonic(), progress_note="cancelled")
        self._wake_cancelled_locked(job["cancel_event"])

    def cancel_task(self, job_id: str) -> dict[str, Any]:
        with self._state_lock:
            job = self._jobs.get(job_id)
            if not job:
                raise ValueError(f"Unknown job_id: {job_id}")
            if job["status"] != "running":
                return self._job_snapshot(job)
            self._cancel_job_locked(job)
            snapshot = self._job_snapshot(job)
            self._trim_jobs_locked()
            event = job["cancel_event"]
            tid, turn_id = job["thread_id"], job["turn_id"]
            send = tid and turn_id and event not in self._interrupting
            if send and event in self._cancel_queues:
                self._interrupting.add(event)
        if send:
            self._try_interrupt(tid, turn_id)
        return snapshot

    def manage_threads(self, action: str, thread_id: str | None = None) -> dict[str, Any]:
        if action == "list":
            with self._state_lock:
                threads = [dict(v) for v in self._threads.values()]
            return {"action": "list", "count": len(threads), "threads": threads}

        if action == "close":
            if not thread_id:
                raise ValueError("thread_id is required when action is 'close'.")
            with self._state_lock:
                removed = self._threads.pop(thread_id, None)
            return {
                "action": "close",
                "thread_id": thread_id,
                "closed": removed is not None,
            }

        if action == "reset":
            with self._lifecycle_lock:
                self._terminate_proc_locked()
                with self._state_lock:
                    cleared = len(self._threads)
                    self._threads.clear()
            return {"action": "reset", "cleared_threads": cleared}

        raise ValueError("action must be one of: 'list', 'close', 'reset'.")

    def get_telemetry(self, limit: int = 50) -> dict[str, Any]:
        defaults = read_codex_defaults()
        exe_path: str | None = None
        try:
            exe_path = self.codex_exe
        except FileNotFoundError:
            exe_path = None
        return self.telemetry.get_snapshot(
            limit=limit,
            defaults={
                "default_model": defaults.get("default_model"),
                "default_reasoning_effort": defaults.get("default_reasoning_effort"),
                "codex_exe": exe_path,
            },
        )

    def clear_telemetry(self) -> dict[str, Any]:
        return self.telemetry.clear()
