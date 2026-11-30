"""Zero-dependency Python stdio MCP server bridging Antigravity to local Codex."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
from typing import Any

from codex_client import CodexAppServerClient, TaskCancelledError


SERVER_INFO = {"name": "codex-mcp", "version": "1.2.0"}

CARD_URI = "ui://codex/card.html"
DASHBOARD_URI = "ui://codex/dashboard.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
UI_DIST_DIR = Path(__file__).resolve().parent / "ui" / "dist"
MAX_STRUCTURED_BYTES = 512 * 1024

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": CARD_URI,
        "name": "Codex Call Card",
        "description": "Inline Obsidian Prism call card showing Codex model, reasoning effort, tokens, and changed files.",
        "mimeType": MIME_MCP_APP,
        "_meta": {"ui": {"prefersBorder": False}},
    },
    {
        "uri": DASHBOARD_URI,
        "name": "Codex Monitor",
        "description": "Live dashboard for active and historical local Codex model calls, token usage, and diffs.",
        "mimeType": MIME_MCP_APP,
        "_meta": {"ui": {"prefersBorder": False}},
    },
]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "codex_list_models",
        "description": (
            "List locally available OpenAI Codex models, supported reasoning efforts, "
            "configured default model/effort, and detected codex.exe path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "codex_ask",
        "description": (
            "Ask local Codex a read-only question, architectural second opinion, "
            "root-cause diagnosis, or code review. Always returns the exact Codex model "
            "and reasoning effort used, plus thread_id for follow-up turns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "model": {"type": "string", "description": "Optional Codex model id (e.g. gpt-6.2-sol, gpt-6.2-astra)."},
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh", "max", "ultra"],
                    "description": "Optional reasoning effort level.",
                },
                "thread_id": {"type": "string", "description": "Optional existing thread_id for multi-turn follow-up."},
                "cwd": {"type": "string", "description": "Optional working directory for read-only inspection."},
                "timeout_sec": {"type": "number", "minimum": 10, "maximum": 900, "default": 180},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": True,
        },
        "_meta": {"ui": {"resourceUri": CARD_URI}},
    },
    {
        "name": "codex_run_task",
        "description": (
            "Delegate a coding task to local Codex sequentially in the given workspace cwd "
            "(defaults to sandbox='workspace-write'). Returns the exact Codex model and "
            "reasoning effort used, thread_id, summary text, changed_files, and diff_stat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1, "description": "Target workspace directory path."},
                "model": {"type": "string", "description": "Optional Codex model id."},
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh", "max", "ultra"],
                    "description": "Optional reasoning effort level.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only"],
                    "default": "workspace-write",
                },
                "thread_id": {"type": "string", "description": "Optional existing thread_id for rework/follow-up."},
                "timeout_sec": {"type": "number", "minimum": 10, "maximum": 1800, "default": 300},
            },
            "required": ["prompt", "cwd"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        },
        "_meta": {"ui": {"resourceUri": CARD_URI}},
    },
    {
        "name": "codex_start_task",
        "description": (
            "Start a long-running local Codex coding task asynchronously in the background. "
            "Returns job_id immediately so progress can be polled via codex_task_status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1},
                "model": {"type": "string"},
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh", "max", "ultra"],
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only"],
                    "default": "workspace-write",
                },
                "thread_id": {"type": "string"},
                "timeout_sec": {"type": "number", "minimum": 10, "maximum": 3600, "default": 600},
            },
            "required": ["prompt", "cwd"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        },
        "_meta": {"ui": {"resourceUri": CARD_URI}},
    },
    {
        "name": "codex_task_status",
        "description": "Check the status, active Codex model/effort, progress, or final result of an async job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "minLength": 1},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "_meta": {"ui": {"resourceUri": CARD_URI}},
    },
    {
        "name": "codex_cancel_task",
        "description": "Cancel a running async Codex background job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "minLength": 1},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "codex_manage_threads",
        "description": "List active Codex threads, close a tracked thread, or reset the persistent app-server process.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "close", "reset"]},
                "thread_id": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "codex_open_monitor",
        "description": "Open the Codex Monitor dashboard showing live in-flight Codex calls, model usage, tokens, and call history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 60},
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "_meta": {
            "ui": {"resourceUri": DASHBOARD_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Codex Monitor"},
                    {"type": "global", "title": "Codex Monitor"},
                ]
            },
        },
    },
    {
        "name": "codex_get_telemetry",
        "description": "App-only tool: fetch current Codex active calls, summary stats, and call history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 60},
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_clear_telemetry",
        "description": "App-only tool: clear persisted Codex call telemetry history.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "openWorldHint": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]

for public_name, app_name in (("codex_list_models", "codex_app_models"), ("codex_manage_threads", "codex_app_threads")):
    public_tool = next(tool for tool in TOOLS if tool["name"] == public_name)
    TOOLS.append({**public_tool, "name": app_name, "_meta": {"ui": {"visibility": ["app"]}}})


_STDOUT_LOCK = threading.Lock()
_REQUEST_LOCK = threading.Lock()
_active_requests: dict[Any, threading.Event] = {}
_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


def _write_stdout(message: dict[str, Any]) -> None:
    payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    with _STDOUT_LOCK:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()


def _bound_structured_content(data: dict[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(encoded) <= MAX_STRUCTURED_BYTES:
        return data
    bounded = dict(data)
    if isinstance(bounded.get("text"), str) and len(bounded["text"]) > 8000:
        bounded["text"] = bounded["text"][:8000] + "\n...[truncated for UI]"
    if isinstance(bounded.get("diff_stat"), str) and len(bounded["diff_stat"]) > 4000:
        bounded["diff_stat"] = bounded["diff_stat"][:4000] + "\n...[truncated]"
    return bounded


def _format_tool_output(tool_name: str, data: dict[str, Any]) -> str:
    if tool_name in {"codex_list_models", "codex_app_models"}:
        header = (
            f"[Codex Default Model: {data.get('configured_default_model') or 'unknown'} | "
            f"Default Reasoning: {data.get('configured_default_reasoning_effort') or 'unknown'} | "
            f"Binary: {data.get('codex_exe')}]"
        )
    elif tool_name in {"codex_manage_threads", "codex_app_threads"}:
        header = f"[Codex Threads Action: {data.get('action')}]"
    elif tool_name in {"codex_open_monitor", "codex_get_telemetry"}:
        stats = data.get("stats") or {}
        active = data.get("active_calls") or []
        header = (
            f"[Codex Monitor | Active: {len(active)} | "
            f"Today: {stats.get('today_calls', 0)} | Total: {stats.get('total_calls', 0)} | "
            f"Tokens: {stats.get('total_tokens', 0)}]"
        )
    elif tool_name == "codex_clear_telemetry":
        header = "[Codex Telemetry Cleared]"
    else:
        model = data.get("model") or "unknown"
        effort = data.get("reasoning_effort") or "unknown"
        sandbox = data.get("sandbox") or "unknown"
        thread_id = data.get("thread_id") or "pending"
        header = f"[Codex Model: {model} | Reasoning: {effort} | Sandbox: {sandbox} | Thread: {thread_id}]"

    return f"{header}\n{json.dumps(data, ensure_ascii=False, indent=2)}"


def _read_ui_resource(uri: str) -> str:
    uri_map = {
        CARD_URI: UI_DIST_DIR / "card.html",
        DASHBOARD_URI: UI_DIST_DIR / "dashboard.html",
    }
    target = uri_map.get(uri)
    if target is None:
        raise LookupError(f"Unknown UI resource: {uri}")
    if not target.is_file():
        raise FileNotFoundError(
            f"UI bundle not found at {target}. Run `npm run build` in {UI_DIST_DIR.parent}."
        )
    return target.read_text(encoding="utf-8")


def _call_tool(client: CodexAppServerClient, name: str, args: dict[str, Any],
               cancel_event: threading.Event | None = None) -> dict[str, Any]:
    schema = _TOOL_SCHEMAS.get(name)
    if schema is None:
        raise LookupError(f"Unknown tool: {name}")
    for key in schema.get("required", []):
        if not isinstance(args.get(key), str) or not args[key].strip():
            raise ValueError(f"{key} must be a non-empty string.")
    for key, value in args.items():
        field = schema["properties"].get(key)
        if field is None:
            raise ValueError(f"Unknown argument: {key}")
        if value is None and key in {"reasoning_effort", "model", "thread_id"}:
            continue
        if field["type"] == "string":
            if not isinstance(value, str) or ("enum" in field and value not in field["enum"]):
                raise ValueError(f"Invalid {key}.")
        else:
            numeric_type = int if field["type"] == "integer" else (int, float)
            if (isinstance(value, bool) or not isinstance(value, numeric_type)
                    or not field["minimum"] <= value <= field["maximum"]):
                raise ValueError(f"{key} must be in the range {field['minimum']}..{field['maximum']}.")
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("Request cancelled.")
    if name in {"codex_list_models", "codex_app_models"}:
        return client.list_models()
    if name == "codex_ask":
        return client.ask(
            prompt=args["prompt"],
            model=args.get("model"),
            reasoning_effort=args.get("reasoning_effort"),
            thread_id=args.get("thread_id"),
            cwd=args.get("cwd"),
            timeout_sec=args.get("timeout_sec", 180.0),
            cancel_event=cancel_event,
        )
    if name == "codex_run_task":
        return client.run_task(
            prompt=args["prompt"],
            cwd=args["cwd"],
            model=args.get("model"),
            reasoning_effort=args.get("reasoning_effort"),
            sandbox=args.get("sandbox", "workspace-write"),
            thread_id=args.get("thread_id"),
            timeout_sec=args.get("timeout_sec", 300.0),
            cancel_event=cancel_event,
        )
    if name == "codex_start_task":
        return client.start_task(
            prompt=args["prompt"],
            cwd=args["cwd"],
            model=args.get("model"),
            reasoning_effort=args.get("reasoning_effort"),
            sandbox=args.get("sandbox", "workspace-write"),
            thread_id=args.get("thread_id"),
            timeout_sec=args.get("timeout_sec", 600.0),
        )
    if name == "codex_task_status":
        return client.task_status(job_id=args["job_id"])
    if name == "codex_cancel_task":
        return client.cancel_task(job_id=args["job_id"])
    if name in {"codex_manage_threads", "codex_app_threads"}:
        return client.manage_threads(
            action=args["action"],
            thread_id=args.get("thread_id"),
        )
    if name in {"codex_open_monitor", "codex_get_telemetry"}:
        return client.get_telemetry(limit=args.get("limit", 60))
    if name == "codex_clear_telemetry":
        return client.clear_telemetry()
    raise LookupError(f"Unknown tool: {name}")


def handle_message(client: CodexAppServerClient, message: dict[str, Any],
                   cancel_event: threading.Event | None = None) -> dict[str, Any]:
    method = message.get("method")
    params = message.get("params") or {}

    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-03-26"),
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": SERVER_INFO,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "resources/list":
        return {"resources": RESOURCES}
    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ValueError("Invalid resources/read uri.")
        html = _read_ui_resource(uri)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": MIME_MCP_APP,
                    "text": html,
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            ]
        }
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(args, dict):
            raise ValueError("Invalid tools/call parameters.")
        try:
            data = _call_tool(client, name, args, cancel_event)
            return {
                "content": [{"type": "text", "text": _format_tool_output(name, data)}],
                "structuredContent": _bound_structured_content(data),
            }
        except (RuntimeError, ValueError, FileNotFoundError) as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}

    raise LookupError(f"Unknown MCP method: {method}")


def _dispatch_request(client: CodexAppServerClient, message: dict[str, Any],
                      cancel_event: threading.Event | None = None) -> None:
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    try:
        reply["result"] = handle_message(client, message, cancel_event)
    except LookupError as exc:
        reply["error"] = {"code": -32601, "message": str(exc)}
    except ValueError as exc:
        reply["error"] = {"code": -32602, "message": str(exc)}
    except Exception as exc:
        reply["error"] = {"code": -32603, "message": f"CodexMCP internal error: {exc}"}
    finally:
        if cancel_event is not None:
            with _REQUEST_LOCK:
                if _active_requests.get(message["id"]) is cancel_event:
                    del _active_requests[message["id"]]
    _write_stdout(reply)


def main(argv: list[str] | None = None) -> int:
    client = CodexAppServerClient()
    if "--doctor" in (sys.argv[1:] if argv is None else argv):
        report = client.run_doctor()
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    with (ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-turn") as turn_pool,
          ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-ctrl") as ctrl_pool):
        try:
            _serve(client, turn_pool, ctrl_pool)
        finally:
            with _REQUEST_LOCK:
                events = list(_active_requests.values())
            for event in events:
                event.set()
                client.cancel_active_turn(event)
            client.shutdown()
    return 0


def _serve(client: CodexAppServerClient, turn_pool: ThreadPoolExecutor, ctrl_pool: ThreadPoolExecutor) -> None:
    for raw_line in sys.stdin.buffer:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _write_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Invalid JSON."},
                }
            )
            continue

        if not isinstance(message, dict):
            continue
        params = message.get("params") or {}
        if "id" not in message:
            if message.get("method") == "notifications/cancelled" and isinstance(params, dict):
                request_id = params.get("requestId")
                if type(request_id) in (int, str):
                    with _REQUEST_LOCK:
                        event = _active_requests.get(request_id)
                    if event is not None:
                        event.set()
                        client.cancel_active_turn(event)
            continue
        if message.get("method") == "tools/call":
            request_id = message["id"]
            if type(request_id) not in (int, str) or not isinstance(params, dict):
                _write_stdout({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32600, "message": "Invalid request."}})
                continue
            event = threading.Event()
            with _REQUEST_LOCK:
                duplicate = request_id in _active_requests
                if not duplicate:
                    _active_requests[request_id] = event
            if duplicate:
                _write_stdout({"jsonrpc": "2.0", "id": request_id,
                               "error": {"code": -32600, "message": "Request id is already in use."}})
                continue
            pool = turn_pool if params.get("name") in ("codex_ask", "codex_run_task") else ctrl_pool
            pool.submit(_dispatch_request, client, message, event)
        else:
            _dispatch_request(client, message)


if __name__ == "__main__":
    sys.exit(main())
