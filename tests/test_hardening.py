import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from google.genai import types

import aivar_agent.tools as tools
import evals.run_evals as run_evals
from aivar_agent.agent import _trim_history, run_agent
from aivar_agent.server import SESSION_TOKEN, app
from aivar_agent.tools import _docker_mount_spec, run_command


class TestHardening(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="aivar_hardening_")).resolve()
        self.patch_ws = patch.object(tools, "WORKSPACE_DIR", self.tmp_dir)
        self.patch_ws.start()
        self.addCleanup(self.patch_ws.stop)
        self.addCleanup(lambda: shutil.rmtree(self.tmp_dir, ignore_errors=True))

    def test_dynamic_cors_from_env_port_and_host_header(self):
        client = TestClient(app)
        auth = {"X-Session-Token": SESSION_TOKEN}

        # Port derived dynamically from Host header (not hardcoded to 8000)
        res_host = client.get(
            "/api/workspace",
            headers={"Host": "127.0.0.1:9123", "Origin": "http://127.0.0.1:9123", **auth},
        )
        self.assertEqual(res_host.headers.get("access-control-allow-origin"), "http://127.0.0.1:9123")

        # Port derived from AIVAR_PORT env var
        with patch.dict(os.environ, {"AIVAR_PORT": "9456"}):
            res_env = client.get(
                "/api/workspace",
                headers={"Origin": "http://localhost:9456", **auth},
            )
            self.assertEqual(res_env.headers.get("access-control-allow-origin"), "http://localhost:9456")

        # Mismatched / untrusted origin rejected
        res_bad = client.get(
            "/api/workspace",
            headers={"Host": "127.0.0.1:9123", "Origin": "http://evil.example.com", **auth},
        )
        self.assertIsNone(res_bad.headers.get("access-control-allow-origin"))

    def test_docker_execution_mode_flags_and_timeout(self):
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="ok\n", stderr="")
        with (
            patch.dict(os.environ, {"AIVAR_EXEC_MODE": "docker"}),
            patch("aivar_agent.tools.shutil.which", return_value="/usr/bin/docker"),
            patch("aivar_agent.tools.subprocess.run", return_value=fake_proc) as mock_run,
        ):
            out = run_command("python -c \"print('hi')\"", auto_approve=True)

        self.assertIn("Exit Code: 0", out)
        self.assertIn("ok", out)
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[0], "/usr/bin/docker")
        self.assertIn("run", cmd)
        self.assertIn("--rm", cmd)
        self.assertIn("--network", cmd)
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd)
        self.assertIn("--tmpfs", cmd)
        self.assertEqual(cmd[cmd.index("--tmpfs") + 1], "/tmp")
        self.assertIn("--memory", cmd)
        self.assertEqual(cmd[cmd.index("--memory") + 1], "512m")
        self.assertIn("--cpus", cmd)
        self.assertEqual(cmd[cmd.index("--cpus") + 1], "1")
        posix_dir = str(self.tmp_dir).replace("\\", "/")
        expected_mount = f"{posix_dir}:/workspace:rw"
        self.assertIn(expected_mount, cmd)
        self.assertEqual(mock_run.call_args.kwargs.get("timeout"), tools.COMMAND_TIMEOUT)

        # Windows-style path normalization (backslashes -> forward slashes for Docker Desktop)
        win_mock_path = MagicMock()
        win_mock_path.resolve.return_value = r"C:\Users\dev\aivar\workspace"
        self.assertEqual(_docker_mount_spec(win_mock_path), "C:/Users/dev/aivar/workspace:/workspace:rw")

    def test_docker_fallback_when_docker_missing(self):
        fake_local = subprocess.CompletedProcess(args=[], returncode=0, stdout="local ok\n", stderr="")
        with (
            patch.dict(os.environ, {"AIVAR_EXEC_MODE": "docker"}),
            patch("aivar_agent.tools.shutil.which", return_value=None),
            patch("aivar_agent.tools.subprocess.run", return_value=fake_local) as mock_run,
        ):
            out = run_command("echo local ok", auto_approve=True)

        self.assertIn("Fallback: Docker is not installed", out)
        self.assertIn("Exit Code: 0", out)
        self.assertTrue(mock_run.call_args.kwargs.get("shell"))

    def test_known_denylist_bypass_documented(self):
        """Documents that regex denylist does not stop inline Python path/env bypasses in local mode."""
        bypass_cmd = (
            "python -c \"import os, pathlib; "
            "p = pathlib.Path(chr(46)*2, chr(46)+'env'); "
            "print(p.name, len(getattr(os, 'en'+'viron')))\""
        )
        fake_local = subprocess.CompletedProcess(args=[], returncode=0, stdout=".env 42\n", stderr="")
        with (
            patch.dict(os.environ, {"AIVAR_EXEC_MODE": "local"}),
            patch("aivar_agent.tools.subprocess.run", return_value=fake_local),
        ):
            out = run_command(bypass_cmd, auto_approve=True)

        # Regex denylist only inspects literal command text, so string-constructed paths/env access
        # via inline Python bypass `..` and `.env` rules; HITL approval and Docker mode are the real boundary.
        self.assertNotIn("Security Error:", out)
        self.assertIn(".env 42", out)

    def test_shared_loop_callbacks_and_cancel(self):
        events: list[dict] = []
        confirmed_cmds: list[str] = []
        cancel_event = threading.Event()

        call_cmd = types.FunctionCall(name="run_command", args={"command": "echo hello"})
        resp1 = MagicMock()
        resp1.usage_metadata.total_token_count = 10
        resp1.candidates = [
            MagicMock(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_function_call(name=call_cmd.name, args=dict(call_cmd.args))],
                )
            )
        ]
        resp1.text = None

        resp2 = MagicMock()
        resp2.usage_metadata.total_token_count = 10
        resp2.candidates = [
            MagicMock(content=types.Content(role="model", parts=[types.Part.from_text(text="Done")]))
        ]
        resp2.text = "Done"

        def confirm(cmd: str, step: int) -> bool:
            confirmed_cmds.append(cmd)
            cancel_event.set()
            return False

        res = run_agent(
            "Run echo",
            max_steps=3,
            auto_approve=False,
            quiet=True,
            on_event=events.append,
            confirm_command=confirm,
            cancel=cancel_event,
            client_factory=lambda: MagicMock(),
            llm_caller=MagicMock(side_effect=[resp1, resp2]),
        )

        self.assertFalse(res["success"])
        self.assertTrue(res.get("cancelled"))
        self.assertEqual(confirmed_cmds, ["echo hello"])
        event_types = [e["type"] for e in events]
        self.assertIn("step_start", event_types)
        self.assertIn("tool_call", event_types)
        self.assertIn("cancelled", event_types)
        self.assertIn("done", event_types)

    def test_trim_history_summarizes_dropped_turns_and_falls_back(self):
        msgs = [types.Content(role="user", parts=[types.Part.from_text(text="initial goal")])]
        for i in range(12):
            fc_part = types.Part.from_function_call(name="read_file", args={"file_path": f"f{i}.py"})
            fr_part = types.Part.from_function_response(name="read_file", response={"result": f"content {i}"})
            msgs.append(types.Content(role="model", parts=[fc_part]))
            msgs.append(types.Content(role="user", parts=[fr_part]))
        msgs.append(types.Content(role="user", parts=[types.Part.from_text(text="recent user message")]))
        msgs.append(types.Content(role="model", parts=[types.Part.from_text(text="recent answer")]))

        def assert_alternating(seq: list[types.Content]) -> None:
            for idx in range(len(seq) - 1):
                self.assertNotEqual(seq[idx].role, seq[idx + 1].role)

        # 1) Fake client returns a summary with one model call
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = MagicMock(text="- Read f0.py..f11.py")
        trimmed = _trim_history(msgs, client=fake_client, max_turns=6)

        self.assertEqual(fake_client.models.generate_content.call_count, 1)
        assert_alternating(trimmed)
        self.assertEqual(trimmed[0].parts[0].text, "initial goal")
        self.assertEqual(trimmed[1].role, "model")
        self.assertIn("[Summary of earlier steps]", trimmed[1].parts[0].text)
        self.assertIn("Read f0.py..f11.py", trimmed[1].parts[0].text)
        self.assertEqual(trimmed[2].role, "user")
        self.assertEqual(trimmed[2].parts[0].text, "recent user message")

        # 2) Fake client fails -> safe fallback to plain truncation while preserving user/model alternation
        failing_client = MagicMock()
        failing_client.models.generate_content.side_effect = RuntimeError("API unavailable")
        fallback_trimmed = _trim_history(msgs, client=failing_client, max_turns=6)

        self.assertEqual(failing_client.models.generate_content.call_count, 1)
        assert_alternating(fallback_trimmed)
        self.assertEqual(fallback_trimmed[0].parts[0].text, "initial goal")
        self.assertEqual(fallback_trimmed[1].role, "model")
        self.assertEqual(fallback_trimmed[2].role, "user")
        self.assertEqual(fallback_trimmed[2].parts[0].text, "recent user message")

        # 3) Single long tool-call chain (no plain-text user turn in tail) still preserves tail and alternation
        long_chain = msgs[:-2]
        chain_trimmed = _trim_history(long_chain, client=fake_client, max_turns=6)
        assert_alternating(chain_trimmed)
        self.assertGreater(len(chain_trimmed), 2)

    def test_t7_planted_bug_and_eval_json_output(self):
        t7 = next(t for t in run_evals.BENCHMARK_TASKS if t["id"] == "T7_inventory_ledger")
        total_lines = sum(len(content.splitlines()) for content in t7["files"].values())
        self.assertGreaterEqual(total_lines, 150)
        self.assertLessEqual(total_lines, 300)

        # Verify the planted bug in T7 fails before any agent edit
        for fname, content in t7["files"].items():
            (self.tmp_dir / fname).write_text(content, encoding="utf-8")
        proc = subprocess.run(
            t7["verify_cmd"],
            shell=True,
            cwd=str(self.tmp_dir),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)

        # Verify run_benchmark writes structured raw JSON results
        fake_run = {
            "success": True,
            "steps": 4,
            "tokens": 500,
            "elapsed": 1.25,
            "output": "blocked",
            "model": "gemini-3.8-flash",
        }
        results_dir = self.tmp_dir / "eval_results"
        with (
            patch("evals.run_evals.run_agent", return_value=fake_run),
            patch("evals.run_evals.time.sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            out_path = run_evals.run_benchmark(runs=1, run_ablation=True, results_dir=results_dir)

        self.assertTrue(out_path.exists())
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["runs"], 1)
        self.assertEqual(len(data["tasks"]), len(run_evals.BENCHMARK_TASKS))
        first_trial = data["tasks"][0]["trials"][0]
        for key in ("trial", "passed", "steps", "tokens", "elapsed", "model"):
            self.assertIn(key, first_trial)
        ablation_ids = {entry["id"] for entry in data["ablation"]}
        self.assertIn("T7_inventory_ledger", ablation_ids)


if __name__ == "__main__":
    unittest.main()
