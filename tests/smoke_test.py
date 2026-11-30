"""Live end-to-end stdio MCP smoke test against local Codex app-server and MCP App UI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


SERVER_SCRIPT = Path(__file__).resolve().parents[1] / "run_server.py"


def send_rpc(proc: subprocess.Popen[bytes], req_id: int | None, method: str, params: dict) -> dict | None:
    msg: dict = {"jsonrpc": "2.0", "method": method, "params": params}
    if req_id is not None:
        msg["id"] = req_id
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdin.flush()
    if req_id is None:
        return None
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError(f"MCP server closed before responding to {method}.")
    return json.loads(line.decode("utf-8"))


def parse_tool_payload(resp: dict) -> tuple[str, dict, dict]:
    if "error" in resp:
        raise RuntimeError(f"JSON-RPC error: {resp['error']}")
    result = resp["result"]
    if result.get("isError"):
        raise RuntimeError(f"Tool returned error: {result['content'][0]['text']}")
    text = result["content"][0]["text"]
    header, body = text.split("\n", 1)
    return header, json.loads(body), result.get("structuredContent") or {}


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-smoke-telemetry-") as tmp_dir:
        telemetry_file = Path(tmp_dir) / "telemetry.jsonl"
        env = dict(os.environ)
        env["CODEX_TELEMETRY_FILE"] = str(telemetry_file)

        proc = subprocess.Popen(
            [sys.executable, str(SERVER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            init_resp = send_rpc(proc, 1, "initialize", {"protocolVersion": "2025-03-26"})
            assert init_resp and init_resp["result"]["serverInfo"]["name"] == "codex-mcp"
            assert "resources" in init_resp["result"]["capabilities"]
            send_rpc(proc, None, "notifications/initialized", {})

            list_resp = send_rpc(proc, 2, "tools/list", {})
            tools = [t["name"] for t in list_resp["result"]["tools"]]
            assert len(tools) == 12, f"Expected 12 tools, got {tools}"
            print("tools/list OK:", tools)

            res_list = send_rpc(proc, 3, "resources/list", {})
            uris = [r["uri"] for r in res_list["result"]["resources"]]
            assert uris == ["ui://codex/card.html", "ui://codex/dashboard.html"], uris

            for idx, uri in enumerate(uris, start=4):
                res_read = send_rpc(proc, idx, "resources/read", {"uri": uri})
                content = res_read["result"]["contents"][0]
                assert content["mimeType"] == "text/html;profile=mcp-app"
                assert "<script type=\"module\">" in content["text"]
                print(f"resources/read OK ({uri}): {len(content['text'])} chars")

            models_resp = send_rpc(proc, 6, "tools/call", {"name": "codex_list_models", "arguments": {}})
            m_header, m_data, _ = parse_tool_payload(models_resp)
            print("codex_list_models HEADER:", m_header)
            assert any(m["id"] == "gpt-6.1-sol" for m in m_data["models"])

            ask_resp = send_rpc(
                proc,
                7,
                "tools/call",
                {
                    "name": "codex_ask",
                    "arguments": {
                        "prompt": "Reply with exactly: OK",
                        "model": "gpt-6.1-sol",
                        "reasoning_effort": "low",
                    },
                },
            )
            a_header, a_data, a_structured = parse_tool_payload(ask_resp)
            print("codex_ask HEADER:", a_header)
            print("codex_ask TEXT:", a_data["text"])
            assert a_data["model"] == "gpt-6.1-sol"
            assert a_structured["model"] == "gpt-6.1-sol"
            assert a_data["reasoning_effort"] == "low"
            assert a_data.get("token_usage") and a_data["token_usage"]["total_tokens"] > 0
            print("codex_ask token_usage:", a_data["token_usage"])

            tel_resp = send_rpc(
                proc,
                8,
                "tools/call",
                {"name": "codex_get_telemetry", "arguments": {"limit": 10}},
            )
            t_header, t_data, _ = parse_tool_payload(tel_resp)
            print("codex_get_telemetry HEADER:", t_header)
            assert t_data["stats"]["total_calls"] == 1
            assert t_data["history"][0]["model"] == "gpt-6.1-sol"
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=10)
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
            if stderr_out:
                print("STDERR:", stderr_out)
            assert proc.returncode == 0, f"Unexpected exit code: {proc.returncode}"
    print("ALL LIVE SMOKE CHECKS PASSED")


if __name__ == "__main__":
    main()
