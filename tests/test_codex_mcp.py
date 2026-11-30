"""Unit tests for CodexMCP discovery, config parsing, telemetry, git delta, and MCP App framing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

MCP_DIR = Path(__file__).resolve().parents[1]
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import codex_client
import run_server


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for test condition")
        time.sleep(0.01)


class TestCodexDiscoveryAndConfig(unittest.TestCase):
    def test_git_and_appx_subprocesses_do_not_inherit_stdin(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run:
            codex_client._run_git(".", ["status"])
            codex_client._query_appx_install_location()

        self.assertEqual([call.args[0][0] for call in run.call_args_list], ["git", "powershell"])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)

    def test_find_codex_exe_prefers_explicit_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "explicit.exe"
            env_exe = Path(tmp) / "env.exe"
            explicit.write_text("", encoding="utf-8")
            env_exe.write_text("", encoding="utf-8")

            self.assertEqual(
                codex_client.find_codex_exe(str(explicit), appx_location_fn=lambda: None),
                os.path.normpath(str(explicit)),
            )
            with mock.patch.dict(os.environ, {"CODEX_BIN": str(env_exe)}):
                self.assertEqual(
                    codex_client.find_codex_exe(None, appx_location_fn=lambda: None),
                    os.path.normpath(str(env_exe)),
                )

    def test_find_codex_exe_prefers_config_windowsapps_over_glob(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1120.6357.0_x64__abc"
            expected_exe = str(Path(fake_root) / "app" / "resources" / "codex.exe")

            cfg_file = Path(tmp) / "config.toml"
            cfg_file.write_text(
                f'notify = ["{fake_root.replace(chr(92), chr(92) * 2)}\\\\app\\\\tool.exe"]',
                encoding="utf-8",
            )

            with (
                mock.patch.dict(os.environ, {"CODEX_BIN": "", "LOCALAPPDATA": tmp}),
                mock.patch("codex_client.sys.platform", "win32"),
                mock.patch("codex_client.os.path.isfile",
                           side_effect=lambda p: os.path.normpath(p) in {expected_exe, str(cfg_file)}),
            ):
                resolved = codex_client.find_codex_exe(
                    None,
                    config_path=cfg_file,
                    appx_location_fn=lambda: None,
                )
            self.assertEqual(resolved, expected_exe)

    def test_find_codex_exe_uses_platform_fallbacks(self) -> None:
        cases = (
            ("darwin", "/Applications/Codex.app/Contents/Resources/codex"),
            ("darwin", "/opt/homebrew/bin/codex"),
            ("linux", str(Path.home() / ".local" / "bin" / "codex")),
            ("linux", "/usr/local/bin/codex"),
        )
        for platform, expected in cases:
            with (
                self.subTest(platform=platform, expected=expected),
                mock.patch("codex_client.sys.platform", platform),
                mock.patch.dict(os.environ, {"CODEX_BIN": ""}),
                mock.patch("codex_client.shutil.which", return_value=None),
                mock.patch("codex_client.os.path.isfile", side_effect=lambda path: path == expected),
            ):
                appx_location_fn = mock.Mock()
                actual = codex_client.find_codex_exe(appx_location_fn=appx_location_fn)
                self.assertEqual(actual, os.path.normpath(expected))
                appx_location_fn.assert_not_called()

    def test_windows_local_bundles_prefer_host_then_mtime_over_sandbox_bin(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        local = home / "Local"
        bundles = local / "OpenAI" / "Codex" / "bin"
        fallback = home / ".codex" / ".sandbox-bin" / "codex.exe"
        fallback.parent.mkdir(parents=True)
        fallback.touch()
        for name, timestamp, host in (("old", 1000, True), ("preferred", 2000, True), ("new", 3000, False)):
            exe = bundles / name / "codex.exe"
            exe.parent.mkdir(parents=True)
            exe.touch()
            os.utime(exe, (timestamp, timestamp))
            if host:
                exe.with_name("codex-code-mode-host.exe").touch()
        with (mock.patch.dict(os.environ, {"CODEX_BIN": "", "LOCALAPPDATA": str(local)}),
              mock.patch.object(Path, "home", return_value=home),
              mock.patch.object(sys, "platform", "win32"),
              mock.patch.object(codex_client.glob, "glob", return_value=[])):
            resolved = codex_client.find_codex_exe(appx_location_fn=lambda: None)
        self.assertEqual(Path(resolved), bundles / "preferred" / "codex.exe")

    def test_windows_local_bundle_precedes_windowsapps_sources(self) -> None:
        local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundle = local / "OpenAI" / "Codex" / "bin" / "current" / "codex.exe"
        config_root = local / "WindowsApps" / "OpenAI.Codex_config"
        appx_root = local / "WindowsApps" / "OpenAI.Codex_appx"
        glob_root = local / "WindowsApps" / "OpenAI.Codex_glob"
        glob_exe = glob_root / "app" / "resources" / "codex.exe"
        for exe in (bundle, glob_exe, *(root / "app" / "resources" / "codex.exe"
                                         for root in (config_root, appx_root))):
            exe.parent.mkdir(parents=True)
            exe.touch()
        bundle.with_name("codex-code-mode-host.exe").touch()
        appx_location = mock.Mock(return_value=str(appx_root))

        with (
            mock.patch.dict(os.environ, {"CODEX_BIN": "", "LOCALAPPDATA": str(local)}),
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(codex_client, "_extract_windowsapps_root_from_config", return_value=str(config_root)),
            mock.patch.object(codex_client.glob, "glob", return_value=[str(glob_exe)]),
        ):
            resolved = codex_client.find_codex_exe(appx_location_fn=appx_location)

        self.assertEqual(resolved, str(bundle))
        appx_location.assert_not_called()

    def test_read_codex_defaults_parses_toml_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "config.toml").write_text(
                'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\nservice_tier = "default"\n',
                encoding="utf-8",
            )
            (base / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-6.2-sol",
                                "display_name": "GPT-6.2-Sol",
                                "default_reasoning_level": "low",
                                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                                "visibility": "list",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            defaults = codex_client.read_codex_defaults(base)
            self.assertEqual(defaults["default_model"], "gpt-6.2-sol")
            self.assertEqual(defaults["default_reasoning_effort"], "medium")
            self.assertIn("gpt-6.2-sol", defaults["cached_models"])
            self.assertEqual(
                defaults["cached_models"]["gpt-6.2-sol"]["supported_reasoning_levels"],
                ["low", "high"],
            )

    def test_git_delta_reports_non_git_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(codex_client.get_git_status_map(tmp))
            delta = codex_client.compute_git_delta(tmp, None)
            self.assertEqual(delta, {"is_git_repo": False, "changed_files": [], "diff_stat": ""})

    def test_git_delta_detects_edits_to_already_dirty_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args: str) -> None:
                subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True)

            git("init")
            git("config", "core.autocrlf", "false")
            git("config", "commit.gpgsign", "false")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "CodexMCP Test")
            subdir = root / "workspace"
            subdir.mkdir()
            touched = subdir / "dirty file.txt"
            untouched = root / "previously-dirty.txt"
            for path in (touched, untouched):
                path.write_bytes(b"clean\n")
            git("add", ".")
            git("commit", "-m", "Initial commit")

            touched.write_bytes(b"dirty\n")
            untouched.write_bytes(b"user edits\n")
            untracked = root / "untracked.txt"
            untracked.write_bytes(b"first\n")
            before = codex_client.get_git_status_map(str(subdir))
            self.assertEqual(codex_client.compute_git_delta(str(subdir), before)["diff_stat"], "")

            old_stat = touched.stat()
            touched.write_bytes(b"codex\n")
            os.utime(touched, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            untracked.write_bytes(b"second\n")
            (root / "new.txt").write_bytes(b"new\n")
            delta = codex_client.compute_git_delta(str(subdir), before)
            self.assertEqual(delta["changed_files"], [
                {"path": "new.txt", "status": "??"},
                {"path": "untracked.txt", "status": "??"},
                {"path": "workspace/dirty file.txt", "status": "M"},
            ])
            self.assertIn("workspace/dirty file.txt", delta["diff_stat"])
            self.assertNotIn("previously-dirty.txt", delta["diff_stat"])


class TestTelemetryStore(unittest.TestCase):
    def test_privacy_enforced_in_memory_and_on_disk(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for setting, enabled in (("OFF", False), ("0", False), ("true", True)):
            path = folder / setting
            with (self.subTest(setting=setting),
                  mock.patch.dict(os.environ, {"CODEX_TELEMETRY_ENABLED": setting, "CODEX_TELEMETRY_REDACT": "On"})):
                store = codex_client.TelemetryStore(path)
                call = store.start_call(tool="codex_ask", model="test", reasoning_effort="low", sandbox="read-only",
                                        cwd="secret-dir", prompt="secret-prompt")
                store.update_call(call, cwd="secret-dir", progress_note="secret-note")
                store.record_step(call, "agentMessage", "secret-summary")
                self.assertNotIn("secret", json.dumps(store._active))
                self.assertNotIn("secret", json.dumps(store.get_snapshot()))
                record = store.finish_call(call, status="failed", cwd="secret-dir", error="secret-error",
                                           diff_stat="secret-file", summary_preview="secret-summary",
                                           changed_files=[{"path": "secret-file"}], duration_ms=12,
                                           token_usage={"total_tokens": 31})
                for key in ("cwd", "prompt_preview", "summary_preview", "diff_stat", "error"):
                    self.assertEqual(record[key], "[redacted]")
                self.assertEqual(record["changed_files"], [])
                self.assertEqual(path.exists(), enabled)
                if enabled:
                    self.assertEqual(json.loads(path.read_text(encoding="utf-8")), record)
                    self.assertNotIn("secret", path.read_text(encoding="utf-8"))
                    if os.name != "nt":
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(record["status"], "failed")
                    self.assertEqual(record["sandbox"], "read-only")
                    self.assertEqual(record["duration_ms"], 12)
                    self.assertEqual(store.get_snapshot()["stats"]["total_tokens"], 31)
                    self.assertEqual(record["reasoning_effort"], "low")
                    self.assertEqual(record["model"], "test")

    def test_trim_replaces_file_atomically(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = codex_client.TelemetryStore(folder / "history")
        store.MAX_RECORDS, store.TRIM_THRESHOLD = 2, 3
        with mock.patch.object(os, "replace", wraps=os.replace) as replace:
            for i in range(4):
                store.finish_call(str(i), status="completed")
            replace.assert_called_once()
            src, dst = replace.call_args.args
            self.assertEqual(Path(src).parent, folder)
            self.assertEqual(dst, store.path)
            self.assertEqual([r["call_id"] for r in store.get_snapshot()["history"]], ["3", "2"])
            self.assertEqual(list(folder.iterdir()), [store.path])
    def test_daily_trend_and_p95_use_all_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "telemetry.jsonl"
            store = codex_client.TelemetryStore(path=path)
            today = datetime.now().astimezone().date()
            days = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
            self.assertEqual(store.get_snapshot()["stats"]["p95_duration_ms"], 0)
            records = [
                {"date": days[-1], "duration_ms": i, "status": "completed", "token_usage": {"total_tokens": 2}}
                for i in range(1, 19)
            ]
            records.extend([
                {"date": days[-1], "duration_ms": 19, "status": "failed"},
                {"date": (today - timedelta(days=7)).isoformat(), "duration_ms": 200, "status": "completed"},
            ])
            path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")

            snapshot = store.get_snapshot(limit=1)
            stats = snapshot["stats"]
            self.assertEqual(len(snapshot["history"]), 1)
            self.assertEqual(stats["p95_duration_ms"], 19)
            self.assertEqual([day["date"] for day in stats["daily_7d"]], days)
            self.assertEqual(stats["daily_7d"][0], {
                "date": days[0], "label": days[0][5:], "calls": 0, "tokens": 0, "failed": 0,
            })
            self.assertEqual(stats["daily_7d"][-1], {
                "date": days[-1], "label": days[-1][5:], "calls": 19, "tokens": 36, "failed": 1,
            })

    def test_record_active_complete_aggregate_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = codex_client.TelemetryStore(path=Path(tmp) / "telemetry.jsonl")
            cid = store.start_call(
                tool="codex_ask",
                model="gpt-6.1-sol",
                reasoning_effort="low",
                sandbox="read-only",
                cwd=tmp,
                prompt="Explain X",
            )
            snap_live = store.get_snapshot(limit=10)
            self.assertEqual(len(snap_live["active_calls"]), 1)
            self.assertEqual(snap_live["active_calls"][0]["model"], "gpt-6.1-sol")

            store.finish_call(
                cid,
                status="completed",
                model="gpt-6.1-sol",
                reasoning_effort="low",
                sandbox="readOnly",
                cwd=tmp,
                thread_id="th-1",
                duration_ms=1200,
                token_usage={
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "output_tokens": 150,
                    "reasoning_output_tokens": 20,
                    "total_tokens": 1150,
                },
                summary_preview="Done",
            )

            snap = store.get_snapshot(limit=10)
            self.assertEqual(len(snap["active_calls"]), 0)
            self.assertEqual(snap["stats"]["total_calls"], 1)
            self.assertEqual(snap["stats"]["success_count"], 1)
            self.assertEqual(snap["stats"]["total_tokens"], 1150)
            self.assertEqual(snap["stats"]["cache_hit_rate"], 40.0)
            self.assertEqual(snap["stats"]["by_model"][0]["model"], "gpt-6.1-sol")
            self.assertEqual(snap["history"][0]["thread_id"], "th-1")

            store.clear()
            snap_cleared = store.get_snapshot(limit=10)
            self.assertEqual(snap_cleared["stats"]["total_calls"], 0)
            self.assertEqual(snap_cleared["history"], [])


class TestAppServerClient(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.client = codex_client.CodexAppServerClient(sys.executable)
        self.client.telemetry = codex_client.TelemetryStore(Path(self.tmp) / "telemetry.jsonl")
        self.addCleanup(self.client.shutdown)

    def test_turn_notifications_update_live_steps_and_keep_final_message(self) -> None:
        snapshots = []
        def request(method, params, *, timeout_sec):
            if method == "thread/start":
                return {"thread": {"id": "th-1"}}
            self.assertEqual(method, "turn/start")
            events = self.client._thread_queues["th-1"]
            for kind in ("commandExecution", "fileChange", "reasoning", "mcpToolCall", "plan", "agentMessage"):
                item = {"type": kind, "phase": "final_answer", "text": "Final answer"}
                for state in ("started", "completed"):
                    events.put({"method": f"item/{state}", "params": {"turnId": "turn-1", "item": item}})
            events.put({"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}})
            return {"turn": {"id": "turn-1"}}

        telemetry = self.client.telemetry
        record_step = telemetry.record_step

        def on_step(call_id, kind, label):
            record_step(call_id, kind, label)
            snapshots.append(telemetry.get_snapshot()["active_calls"][0])

        with (
            mock.patch.object(self.client, "ensure_started"),
            mock.patch.object(self.client, "_request", side_effect=request),
            mock.patch.object(telemetry, "record_step", side_effect=on_step),
        ):
            result = self.client.ask(prompt="Test", cwd=self.tmp)

        self.assertEqual(result["text"], "Final answer")
        self.assertEqual(snapshots[0]["progress_note"], "Started command execution")
        self.assertEqual(len(snapshots[0]["steps"]), 1)
        self.assertEqual(len(snapshots[-1]["steps"]), 12)
        self.assertEqual(snapshots[-1]["steps"][-1]["label"], "Final answer")
        self.assertEqual(snapshots[-1]["steps"][-1]["kind"], "agentMessage")
        self.assertIn("ts", snapshots[-1]["steps"][-1])

    def test_step_history_is_bounded(self) -> None:
        store = self.client.telemetry
        call_id = store.start_call(tool="codex_ask", model=None, reasoning_effort=None,
                                   sandbox="read-only", cwd=self.tmp, prompt="Test")
        for i in range(14):
            store.record_step(call_id, "reasoning", str(i))
        active = store.get_snapshot()["active_calls"][0]
        self.assertEqual([step["label"] for step in active["steps"]], list(map(str, range(2, 14))))
        self.assertEqual(active["progress_note"], "13")

    def test_tracked_thread_requires_exact_sandbox_and_explicit_cwd(self) -> None:
        other = Path(self.tmp) / "other"
        other.mkdir()
        with (mock.patch.object(self.client, "ensure_started"),
              mock.patch.object(self.client, "_request") as request,
              mock.patch.object(self.client, "_run_turn", return_value={"cwd": self.tmp}) as turn):
            for actual, requested in (("workspaceWrite", "read-only"), ("readOnly", "workspace-write"),
                                      ("dangerFullAccess", "read-only"), ("future", "read-only"), (None, "read-only")):
                with self.subTest(actual=actual, requested=requested):
                    self.client._threads["t"] = {"cwd": self.tmp, "sandbox": actual}
                    with self.assertRaisesRegex(ValueError, "sandbox"):
                        self.client.run_task(prompt="test", cwd=self.tmp, thread_id="t", sandbox=requested)
            self.client._threads["t"]["sandbox"] = "workspaceWrite"
            with self.assertRaisesRegex(ValueError, "sandbox"):
                self.client.ask(prompt="test", thread_id="t")
            self.client._threads["t"]["sandbox"] = "readonly"
            with self.assertRaisesRegex(ValueError, "cwd"):
                self.client.ask(prompt="test", cwd=str(other), thread_id="t")
            turn.assert_not_called()
            for cwd in (None, os.path.join(self.tmp, ".")):
                self.client.ask(prompt="test", thread_id="t", cwd=cwd)
                self.assertEqual(turn.call_args.args[3], self.tmp)
            request.assert_not_called()

    def test_resume_fails_closed_before_caching(self) -> None:
        params = dict(thread_id="t", cwd=self.tmp, model=None, reasoning_effort=None, sandbox="read-only")
        for metadata in ({"sandbox": {"type": "workspaceWrite"}, "cwd": self.tmp},
                         {"sandbox": "dangerFullAccess", "cwd": self.tmp}, {"cwd": self.tmp},
                         {"sandbox": "unknown", "cwd": self.tmp}, {"sandbox": {}},
                         {"sandbox": "readOnly"}, {"sandbox": "readOnly", "cwd": os.path.dirname(self.tmp)}):
            with (self.subTest(metadata=metadata), mock.patch.object(self.client, "_request", return_value=metadata)
                  as request, self.assertRaises(ValueError)):
                self.client._start_or_resume_thread(**params)
            self.assertEqual(self.client._threads, {})
            request.assert_called_once_with("thread/resume", {"threadId": "t"}, timeout_sec=15.0)
        with mock.patch.object(self.client, "_request", return_value={"sandbox": {"type": "workspaceWrite"},
                                                                      "cwd": self.tmp}):
            params["sandbox"] = "workspace-write"
            tid, meta = self.client._start_or_resume_thread(**params)
            self.assertEqual(self.client._threads[tid]["sandbox"], "workspace-write")
            self.assertEqual(meta["cwd"], self.tmp)

    def test_new_thread_validates_sandbox_and_publishes_only_under_lock(self) -> None:
        self.enterContext(mock.patch.object(self.client, "ensure_started"))
        for sandbox in ("dangerFullAccess", "workspaceWrite", "unknown", None):
            with (self.subTest(sandbox=sandbox), mock.patch.object(self.client, "_request",
                  return_value={"thread": {"id": "new"}, "sandbox": sandbox}), self.assertRaises(RuntimeError)):
                self.client.ask(prompt="test", cwd=self.tmp)
            self.assertEqual(self.client._threads, {})
        with (mock.patch.object(self.client, "_request", return_value={"thread": {"id": "new"}}),
              mock.patch.object(self.client, "_run_turn", return_value={}), ThreadPoolExecutor(1) as pool):
            with self.client._thread_turn_lock("new"):
                future = pool.submit(self.client.ask, prompt="test", cwd=self.tmp)
                wait_until(lambda: self.client._thread_lock_users.get("new") == 2)
                self.assertNotIn("new", self.client._threads)
            future.result(5)
            self.assertEqual(self.client._threads["new"]["sandbox"], "read-only")

    def test_implicit_resume_locks_the_reported_workspace(self) -> None:
        with (mock.patch.object(self.client, "ensure_started"),
              mock.patch.object(self.client, "_request", return_value={"sandbox": "readOnly", "cwd": self.tmp}) as rpc,
              mock.patch.object(self.client, "_run_turn", return_value={}) as turn, ThreadPoolExecutor(1) as pool):
            with self.client._workspace_lock(self.tmp, True):
                future = pool.submit(self.client.ask, thread_id="restored", prompt="follow up")
                wait_until(lambda: 2 in self.client._workspace_lock_users.values())
                turn.assert_not_called()
            future.result(5)
            rpc.assert_called_once_with("thread/resume", {"threadId": "restored"}, timeout_sec=15.0)
            self.assertEqual(turn.call_args.args[3], self.tmp)
            self.assertEqual(self.client._workspace_locks, {})

    def test_writers_serialize_git_snapshots_across_subdirectories(self) -> None:
        root = Path(self.tmp) / "repo"
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for name in ("one", "two"):
            (root / name).mkdir()
            for filename in ("first", "second"):
                (root / name / filename).write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        for subdir in ("one", "two"):
            in_delta, release, second_turn = threading.Event(), threading.Event(), threading.Event()
            delta = codex_client.compute_git_delta

            def execute(*, cwd, prompt, **kwargs):
                if prompt == "second":
                    second_turn.set()
                with (Path(cwd) / prompt).open("a", encoding="utf-8") as f:
                    f.write("change\n")
                return {}

            def compute(cwd, before):
                if not in_delta.is_set():
                    in_delta.set()
                    self.assertTrue(release.wait(5))
                return delta(cwd, before)

            with (self.subTest(subdir=subdir), mock.patch.object(self.client, "_execute_turn", side_effect=execute),
                  mock.patch.object(codex_client, "compute_git_delta", side_effect=compute), ThreadPoolExecutor(1) as pool):
                first = pool.submit(self.client.run_task, cwd=str(root / "one"), prompt="first")
                try:
                    self.assertTrue(in_delta.wait(5))
                    job = self.client.start_task(cwd=str(root / subdir), prompt="second")["job_id"]
                    wait_until(lambda: 2 in self.client._workspace_lock_users.values())
                    self.assertFalse(second_turn.is_set())
                finally:
                    release.set()
                result = first.result(5)
                wait_until(lambda: self.client.task_status(job)["status"] != "running")
                other = self.client.task_status(job)["result"]
                self.assertEqual([f["path"] for f in result["changed_files"]], ["one/first"])
                self.assertEqual([f["path"] for f in other["changed_files"]], [subdir + "/second"])
                self.assertIn("one/first", result["diff_stat"])
                self.assertNotIn("second", result["diff_stat"])
                self.assertIn(subdir + "/second", other["diff_stat"])
                self.assertNotIn("first", other["diff_stat"])
                self.assertEqual(self.client._workspace_locks, {})
                self.assertEqual(self.client._workspace_lock_users, {})

    def test_shared_readers_and_writer_preference(self) -> None:
        both_reading = threading.Barrier(3)
        release, writing, late_reader, end_write = (threading.Event() for _ in range(4))

        def execute(*, prompt, **kwargs):
            if prompt == "read":
                both_reading.wait(5)
                self.assertTrue(release.wait(5))
            elif prompt == "write":
                writing.set()
                self.assertTrue(end_write.wait(5))
            else:
                late_reader.set()
            return {}

        with (mock.patch.object(self.client, "_execute_turn", side_effect=execute), ThreadPoolExecutor(4) as pool):
            first = pool.submit(self.client.ask, prompt="read", cwd=self.tmp)
            second = pool.submit(self.client.run_task, prompt="read", cwd=self.tmp, sandbox="read-only")
            both_reading.wait(5)
            writer = pool.submit(self.client.run_task, prompt="write", cwd=self.tmp)
            wait_until(lambda: 3 in self.client._workspace_lock_users.values())
            last = pool.submit(self.client.ask, prompt="last", cwd=self.tmp)
            try:
                wait_until(lambda: 4 in self.client._workspace_lock_users.values())
                self.assertFalse(writing.is_set())
                release.set()
                self.assertTrue(writing.wait(5))
                self.assertFalse(late_reader.is_set())
            finally:
                release.set()
                end_write.set()
            for future in (first, second, writer, last):
                future.result(5)
        self.assertEqual(self.client._workspace_lock_users, {})
        self.assertEqual(self.client._workspace_locks, {})

    def test_followup_turns_serialize_and_close_and_reset_release_idle_locks(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        waiting = threading.Event()
        second_entered = threading.Event()

        def execute(*, prompt, thread_id, **kwargs):
            if prompt == "first":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("Test did not release the first turn")
            else:
                second_entered.set()
            return {"thread_id": thread_id}

        start_call = self.client.telemetry.start_call

        def track_call(**kwargs):
            call_id = start_call(**kwargs)
            if kwargs["prompt"] == "second":
                waiting.set()
            return call_id

        with (
            mock.patch.object(self.client, "_execute_turn", side_effect=execute),
            mock.patch.object(self.client.telemetry, "start_call", side_effect=track_call),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            self.client._threads["th-1"] = {"thread_id": "th-1"}
            first = pool.submit(self.client.ask, prompt="first", cwd=self.tmp, thread_id="th-1")
            try:
                self.assertTrue(entered.wait(5))
                second = pool.submit(self.client.ask, prompt="second", cwd=self.tmp, thread_id="th-1")
                self.assertTrue(waiting.wait(5))
                self.assertFalse(second_entered.wait(0.1))
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        self.assertTrue(second_entered.is_set())
        self.assertTrue(self.client.manage_threads("close", "th-1")["closed"])
        self.assertEqual(self.client._thread_locks, {})
        self.client._threads["th-2"] = {"thread_id": "th-2"}
        with self.client._thread_turn_lock("th-2"):
            pass
        self.assertEqual(self.client.manage_threads("reset")["cleared_threads"], 1)
        self.assertEqual(self.client._thread_locks, {})

    def test_cancel_job_waiting_for_workspace_or_thread_lock(self) -> None:
        with (mock.patch.object(self.client, "ensure_started") as started,
              mock.patch.object(self.client, "_request") as request):
            for kind in ("workspace", "thread"):
                lock = (self.client._workspace_lock(self.tmp, True) if kind == "workspace"
                        else self.client._thread_turn_lock("t"))
                users = self.client._workspace_lock_users if kind == "workspace" else self.client._thread_lock_users
                with self.subTest(kind=kind), lock:
                    job = self.client.start_task(prompt="queued", cwd=self.tmp, thread_id="t")["job_id"]
                    wait_until(lambda: 2 in users.values())
                    cancelled = self.client.cancel_task(job)
                    self.assertEqual(cancelled["status"], "cancelled")
                    self.assertEqual(cancelled["progress_note"], "cancelled")
                    self.assertNotIn("finished_at", cancelled)
                    self.assertNotIn("cancel_event", cancelled)
                    wait_until(lambda: any(r["job_id"] == job and r["status"] == "cancelled"
                                           for r in self.client.telemetry.get_snapshot()["history"]))
                    self.assertEqual(self.client.cancel_task(job), cancelled)
                self.assertEqual(users, {})
            started.assert_not_called()
            request.assert_not_called()

    def test_cancel_before_and_during_turn_start_and_while_running(self) -> None:
        self.enterContext(mock.patch.object(self.client, "ensure_started"))
        for phase in ("thread/start", "turn/start", "running"):
            reached, release, interrupted = (threading.Event() for _ in range(3))
            calls = []
            def request(method, params, *, timeout_sec):
                calls.append(method)
                if method == phase:
                    reached.set()
                    self.assertTrue(release.wait(5))
                if method == "thread/start":
                    return {"thread": {"id": "t"}}
                if method == "turn/start":
                    return {"turn": {"id": "turn"}}
                self.assertEqual(method, "turn/interrupt")
                self.assertEqual(params, {"threadId": "t", "turnId": "turn"})
                interrupted.set()
                return {}

            with self.subTest(phase=phase), mock.patch.object(self.client, "_request", side_effect=request):
                job = self.client.start_task(prompt="cancel me", cwd=self.tmp)["job_id"]
                try:
                    if phase == "running":
                        wait_until(lambda: self.client.task_status(job)["turn_id"] == "turn")
                    else:
                        self.assertTrue(reached.wait(5))
                    snapshot = self.client.cancel_task(job)
                finally:
                    release.set()
                if phase != "thread/start":
                    self.assertTrue(interrupted.wait(5))
                    self.assertIn("t", self.client._thread_locks)
                    self.client._thread_queues["t"].put({"method": "turn/completed",
                                                         "params": {"turn": {"id": "turn", "status": "interrupted"}}})
                wait_until(lambda: any(r["job_id"] == job for r in self.client.telemetry.get_snapshot()["history"]))
                self.assertEqual(self.client.telemetry.get_snapshot()["history"][0]["status"], "cancelled")
                self.assertEqual(snapshot, self.client.cancel_task(job))
                self.assertEqual(snapshot["progress_note"], "cancelled")
                self.assertEqual(calls.count("turn/start"), int(phase != "thread/start"))
                self.assertEqual(calls.count("turn/interrupt"), int(phase != "thread/start"))
                self.assertEqual(self.client._thread_locks, {})
                self.assertEqual(self.client._cancel_queues, {})

    def test_cancel_finished_jobs_is_idempotent(self) -> None:
        def execute(*, prompt, progress_cb, **kwargs):
            progress_cb("t", "turn", "m", "low", "inProgress", "running")
            if prompt == "failed":
                raise RuntimeError("test failure")
            return {"thread_id": "t", "turn_id": "turn"}

        with (mock.patch.object(self.client, "_execute_turn", side_effect=execute),
              mock.patch.object(self.client, "_try_interrupt") as interrupt):
            for status in ("completed", "failed"):
                job = self.client.start_task(prompt=status, cwd=self.tmp)["job_id"]
                wait_until(lambda: self.client.task_status(job)["status"] == status)
                snapshot = self.client.task_status(job)
                self.assertEqual(snapshot["turn_id"], "turn")
                self.assertEqual(self.client.cancel_task(job), snapshot)
                self.assertEqual(self.client.cancel_task(job), snapshot)
            interrupt.assert_not_called()

    def test_completion_and_telemetry_agree_when_cancel_races_with_persistence(self) -> None:
        writing, release = threading.Event(), threading.Event()
        finish_call = self.client.telemetry.finish_call

        def finish(call_id, **fields):
            writing.set()
            self.assertTrue(release.wait(5))
            return finish_call(call_id, **fields)

        with (mock.patch.object(self.client, "_execute_turn", return_value={"thread_id": "t", "turn_id": "turn"}),
              mock.patch.object(self.client.telemetry, "finish_call", side_effect=finish),
              mock.patch.object(self.client, "_try_interrupt") as interrupt):
            job = self.client.start_task(prompt="done", cwd=self.tmp)["job_id"]
            try:
                self.assertTrue(writing.wait(5))
                self.assertEqual(self.client.cancel_task(job)["status"], "completed")
            finally:
                release.set()
            wait_until(lambda: bool(self.client.telemetry.get_snapshot()["history"]))
            self.assertEqual(self.client.telemetry.get_snapshot()["history"][0]["status"], "completed")
            interrupt.assert_not_called()

    def test_timeout_drains_only_matching_completion(self) -> None:
        clock = [0.0]
        class Events(Queue):
            def get(self, timeout):
                if self.empty():
                    clock[0] += 11
                    raise codex_client.Empty
                return super().get(timeout=timeout)

        events = Events()
        def request(method, params, *, timeout_sec):
            if method == "turn/start":
                return {"turn": {"id": "active"}}
            self.assertEqual((method, params["turnId"]), ("turn/interrupt", "active"))
            for tid in ("stale", "active"):
                events.put({"method": "turn/completed", "params": {"turn": {"id": tid}}})
            return {}

        with (mock.patch.object(codex_client.time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(codex_client, "Queue", return_value=events),
              mock.patch.object(self.client, "_request", side_effect=request),
              self.assertRaisesRegex(RuntimeError, "timed out")):
            self.client._run_turn("t", {}, "test", self.tmp, "read-only", None, None, 10, 0, None, None)
        self.assertTrue(events.empty())
        self.assertEqual(self.client._thread_queues, {})

    def test_job_limit_keeps_running_jobs(self) -> None:
        self.client._jobs = {str(i): {"status": "running" if i % 5 == 0 else "completed"}
                             for i in range(204)}
        with self.client._state_lock:
            self.client._trim_jobs_locked()
        self.assertEqual(len(self.client._jobs), 200)
        self.assertTrue(all(str(i) in self.client._jobs for i in range(0, 204, 5)))
        self.assertTrue(all(str(i) not in self.client._jobs for i in (1, 2, 3, 4)))
        self.client._jobs.clear()

    def test_start_retries_distinct_existing_candidates_after_launch_error(self) -> None:
        folder = Path(self.tmp)
        first, fallback = folder / "first.exe", folder / "fallback.exe"
        first.touch()
        fallback.touch()
        duplicate = os.path.join(self.tmp, ".", first.name)
        candidates = [str(first), duplicate, str(folder / "missing.exe"), str(fallback)]
        proc = mock.Mock()
        proc.poll.return_value = 0
        self.client._explicit_exe = None

        for error, cached in ((PermissionError("Access is denied"), None),
                              (FileNotFoundError("Old bundle was removed"), str(first))):
            with self.subTest(error=type(error).__name__):
                self.client._resolved_exe = cached
                with (
                    mock.patch.object(codex_client, "_iter_codex_exe_candidates", return_value=iter(candidates)),
                    mock.patch.object(subprocess, "Popen", side_effect=[error, proc]) as popen,
                    mock.patch.object(self.client, "_read_stderr"),
                    mock.patch.object(self.client, "_reader_loop"),
                    mock.patch.object(self.client, "_request", return_value={"account": {"type": "chatgpt"}}),
                    mock.patch.object(self.client, "_send_json"),
                ):
                    self.client.ensure_started()

                self.assertEqual([call.args[0] for call in popen.call_args_list], [
                    [str(first), "app-server", "--stdio"],
                    [str(fallback), "app-server", "--stdio"],
                ])
                self.assertIs(self.client._proc, proc)
                self.assertEqual(self.client._resolved_exe, str(fallback))

    def test_failed_start_reports_last_60_stderr_lines_and_clears_stale_threads(self) -> None:
        popen = subprocess.Popen
        script = "import sys\nfor i in range(80): print(f'diagnostic {i:02}', file=sys.stderr)"
        self.client._threads["stale"] = {"thread_id": "stale"}
        with mock.patch.object(codex_client.subprocess, "Popen",
                               side_effect=lambda args, **kwargs: popen([sys.executable, "-c", script], **kwargs)):
            with self.assertRaises(RuntimeError) as error:
                self.client.ensure_started()
        self.assertEqual(self.client.manage_threads("list")["count"], 0)
        lines = str(error.exception).splitlines()
        self.assertEqual(lines[-60:], [f"diagnostic {i:02}" for i in range(20, 80)])
        self.assertNotIn("diagnostic 19", lines)

    def test_doctor_reports_bundle_health_and_model_metadata(self) -> None:
        dist = Path(self.tmp) / "ui" / "dist"
        dist.mkdir(parents=True)
        (dist / "card.html").write_bytes(b"card")
        models = {
            "user_agent": "codex/test", "account": {"type": "chatgpt"},
            "configured_default_model": "test-model", "configured_default_reasoning_effort": "high",
            "models": [{"id": "test-model"}],
        }
        with (
            mock.patch.object(codex_client, "__file__", str(Path(self.tmp) / "codex_client.py")),
            mock.patch.object(self.client, "ensure_started") as ensure_started,
            mock.patch.object(self.client, "list_models", return_value=models) as list_models,
        ):
            missing = self.client.run_doctor()
            self.assertFalse(missing["ok"])
            self.assertFalse(missing["ui_bundles"]["dashboard"]["exists"])
            (dist / "dashboard.html").write_bytes(b"dashboard")
            report = self.client.run_doctor()

        self.assertEqual(ensure_started.call_count, 2)
        self.assertEqual(list_models.call_count, 2)
        self.assertTrue(report["ok"])
        self.assertEqual(report["python_version"], sys.version.split()[0])
        self.assertEqual(report["codex_exe"], os.path.normpath(sys.executable))
        self.assertEqual(report["account"], {"type": "chatgpt"})
        self.assertEqual(report["user_agent"], "codex/test")
        self.assertEqual(report["configured_default_model"], "test-model")
        self.assertEqual(report["configured_default_reasoning_effort"], "high")
        self.assertEqual(report["model_count"], 1)
        self.assertEqual(report["ui_bundles"]["card"]["size_bytes"], 4)
        self.assertEqual(report["ui_bundles"]["dashboard"]["size_bytes"], 9)


class TestMcpFramingAndApps(unittest.TestCase):
    def test_schema_validation_returns_tool_errors(self) -> None:
        client = mock.Mock()
        for name in ("codex_ask", "codex_run_task", "codex_start_task"):
            args = {"prompt": "test", "cwd": "."}
            maximum = {"codex_ask": 900, "codex_run_task": 1800, "codex_start_task": 3600}[name]
            invalid = [{}, {"prompt": " "}, {"prompt": 3}, {**args, "reasoning_effort": "future"},
                       {**args, "reasoning_effort": []}]
            invalid.extend({**args, "timeout_sec": v}
                           for v in (float("nan"), float("inf"), -1, True, 9.9, maximum + 1))
            if name != "codex_ask":
                invalid.extend([{"prompt": "test"}, {**args, "sandbox": "danger-full-access"}])
            for arguments in invalid:
                with self.subTest(name=name, arguments=arguments):
                    result = run_server.handle_message(client, {"method": "tools/call",
                        "params": {"name": name, "arguments": arguments}})
                    self.assertTrue(result["isError"])
        for name, arguments in (("codex_cancel_task", {}), ("codex_task_status", {"job_id": " "}),
                                ("codex_app_threads", {}), ("codex_get_telemetry", {"limit": True}),
                                ("codex_open_monitor", {"limit": 0}), ("codex_get_telemetry", {"limit": 201}),
                                ("codex_get_telemetry", {"limit": 1.1})):
            with self.subTest(name=name, arguments=arguments), self.assertRaises(ValueError):
                run_server._call_tool(client, name, arguments)
        self.assertEqual(client.mock_calls, [])

    def test_control_pool_notifications_and_eof_with_all_turn_workers_busy(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        client = codex_client.CodexAppServerClient(sys.executable)
        self.addCleanup(client.shutdown)
        client.telemetry = codex_client.TelemetryStore(folder / "history")
        responses = Queue()
        started = {str(i): threading.Event() for i in range(6)}
        interrupted = {tid: threading.Event() for tid in started}
        for tid in started:
            (folder / tid).mkdir()

        def request(method, params, *, timeout_sec):
            if method == "thread/start":
                return {"thread": {"id": Path(params["cwd"]).name}}
            tid = params["threadId"]
            if method == "turn/start":
                started[tid].set()
                return {"turn": {"id": "turn-" + tid}}
            self.assertEqual(method, "turn/interrupt")
            self.assertEqual(params["turnId"], "turn-" + tid)
            interrupted[tid].set()
            client._thread_queues[tid].put({"method": "turn/completed",
                "params": {"turn": {"id": "turn-" + tid, "status": "interrupted"}}})
            return {}

        def call(request_id, name, **arguments):
            return json.dumps({"id": request_id, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}}).encode()

        def stdin_lines():
            for i in range(4):
                name = "codex_ask" if i % 2 == 0 else "codex_run_task"
                yield call(i, name, cwd=str(folder / str(i)), prompt="sync")
            for i in range(4):
                self.assertTrue(started[str(i)].wait(5))
            jobs = []
            for i in (4, 5):
                yield call(10 + i, "codex_start_task", cwd=str(folder / str(i)), prompt="async")
                reply = responses.get(timeout=5)
                jobs.append(reply["result"]["structuredContent"]["job_id"])
                self.assertTrue(started[str(i)].wait(5))
            for i, (name, args) in enumerate((("codex_task_status", {"job_id": jobs[0]}),
                                               ("codex_cancel_task", {"job_id": jobs[0]}),
                                               ("codex_get_telemetry", {"limit": 1})), 20):
                yield call(i, name, **args)
                reply = responses.get(timeout=5)
                self.assertEqual(reply["id"], i)
                self.assertIn("structuredContent", reply["result"])
            for i in (0, 1):
                yield json.dumps({"method": "notifications/cancelled", "params": {"requestId": i}}).encode()
                reply = responses.get(timeout=5)
                self.assertEqual(reply["id"], i)
                self.assertTrue(reply["result"]["isError"])
                self.assertTrue(interrupted[str(i)].is_set())
            # EOF cancels the two remaining sync turns and the remaining background job.

        with (mock.patch.object(run_server, "CodexAppServerClient", return_value=client),
              mock.patch.object(client, "ensure_started"),
              mock.patch.object(client, "_request", side_effect=request),
              mock.patch.object(run_server.sys, "stdin", buffer=stdin_lines()),
              mock.patch.object(run_server, "_write_stdout", side_effect=responses.put)):
            self.assertEqual(run_server.main([]), 0)
            wait_until(lambda: len(client.telemetry.get_snapshot()["history"]) == 6)
        self.assertTrue(all(event.is_set() for event in interrupted.values()))
        self.assertEqual(run_server._active_requests, {})
        self.assertEqual({r["status"] for r in client.telemetry.get_snapshot()["history"]}, {"cancelled"})

    def test_initialize_tools_and_resources(self) -> None:
        dummy_client = mock.MagicMock()
        init_res = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        self.assertEqual(init_res["protocolVersion"], "2025-03-26")
        self.assertEqual(init_res["serverInfo"]["version"], "1.2.0")
        self.assertEqual(init_res["capabilities"], {"tools": {}, "resources": {}})

        tools_res = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        by_name = {tool["name"]: tool for tool in tools_res["tools"]}
        self.assertEqual(
            list(by_name),
            [
                "codex_list_models",
                "codex_ask",
                "codex_run_task",
                "codex_start_task",
                "codex_task_status",
                "codex_cancel_task",
                "codex_manage_threads",
                "codex_open_monitor",
                "codex_get_telemetry",
                "codex_clear_telemetry",
                "codex_app_models",
                "codex_app_threads",
            ],
        )
        self.assertEqual(by_name["codex_ask"]["_meta"]["ui"]["resourceUri"], run_server.CARD_URI)
        self.assertEqual(by_name["codex_run_task"]["_meta"]["ui"]["resourceUri"], run_server.CARD_URI)
        self.assertEqual(by_name["codex_open_monitor"]["_meta"]["ui"]["resourceUri"], run_server.DASHBOARD_URI)
        self.assertEqual(
            [ep["type"] for ep in by_name["codex_open_monitor"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]],
            ["aux_pane", "global"],
        )
        self.assertEqual(by_name["codex_get_telemetry"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(by_name["codex_clear_telemetry"]["_meta"]["ui"]["visibility"], ["app"])
        for app_name, public_name in (("codex_app_models", "codex_list_models"), ("codex_app_threads", "codex_manage_threads")):
            self.assertEqual(by_name[app_name]["_meta"]["ui"]["visibility"], ["app"])
            self.assertEqual(by_name[app_name]["inputSchema"], by_name[public_name]["inputSchema"])

        res_list = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        )
        uris = [r["uri"] for r in res_list["resources"]]
        self.assertEqual(uris, [run_server.CARD_URI, run_server.DASHBOARD_URI])

    def test_app_tools_dispatch_and_format_output(self) -> None:
        client = mock.Mock()
        client.list_models.return_value = {"models": [], "configured_default_model": "test-model"}
        client.manage_threads.return_value = {"action": "close", "closed": True}
        for name, arguments, data, header in (
            ("codex_app_models", {}, client.list_models.return_value, "[Codex Default Model: test-model"),
            ("codex_app_threads", {"action": "close", "thread_id": "th-1"}, client.manage_threads.return_value,
             "[Codex Threads Action: close]"),
        ):
            with self.subTest(name=name):
                result = run_server.handle_message(client, {
                    "method": "tools/call", "params": {"name": name, "arguments": arguments},
                })
                self.assertEqual(result["structuredContent"], data)
                self.assertTrue(result["content"][0]["text"].startswith(header))
        client.list_models.assert_called_once_with()
        client.manage_threads.assert_called_once_with(action="close", thread_id="th-1")

    def test_doctor_cli_prints_json_and_returns_health_status(self) -> None:
        for ok in (True, False):
            with (
                self.subTest(ok=ok),
                mock.patch.object(sys, "argv", ["run_server.py", "--doctor"]),
                mock.patch.object(run_server, "CodexAppServerClient") as client_class,
                redirect_stdout(StringIO()) as output,
            ):
                report = {"ok": ok, "model_count": int(ok)}
                client_class.return_value.run_doctor.return_value = report
                self.assertEqual(run_server.main(), 0 if ok else 1)
                self.assertEqual(json.loads(output.getvalue()), report)
                client_class.return_value.run_doctor.assert_called_once_with()

    def test_resources_read_and_structured_content(self) -> None:
        dummy_client = mock.MagicMock()
        dummy_client.ask.return_value = {
            "status": "completed",
            "thread_id": "th-9",
            "model": "gpt-6.1-sol",
            "reasoning_effort": "low",
            "sandbox": "readOnly",
            "text": "OK",
        }

        call_res = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "codex_ask", "arguments": {"prompt": "hi"}}},
        )
        self.assertIn("structuredContent", call_res)
        self.assertEqual(call_res["structuredContent"]["model"], "gpt-6.1-sol")
        self.assertIn("gpt-6.1-sol", call_res["content"][0]["text"].splitlines()[0])

        card_read = run_server.handle_message(
            dummy_client,
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": run_server.CARD_URI}},
        )
        self.assertEqual(card_read["contents"][0]["mimeType"], run_server.MIME_MCP_APP)
        self.assertIn("<!doctype html>", card_read["contents"][0]["text"].lower())


if __name__ == "__main__":
    unittest.main()
