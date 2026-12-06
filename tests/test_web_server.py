import os
import queue
import shutil
import stat
import threading
import unittest

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aivar_agent.agent import MODELS
from aivar_agent.server import (
    SESSION_TOKEN,
    app,
    get_checkpoints,
    get_file_content,
    get_workspace,
    parse_diff,
    run_agent,
    serve_index,
    session,
)
from aivar_agent.tools import WORKSPACE_DIR, edit_file, write_file


class MockFuture:
    def __init__(self):
        self._done = False
        self._result = None

    def done(self):
        return self._done

    def set_result(self, val):
        self._done = True
        self._result = val

    def result(self):
        return self._result


class TestWebServer(unittest.TestCase):
    def setUp(self):
        def _rm_readonly(func, path, _):
            os.chmod(path, stat.S_IWRITE)
            func(path)

        for item in WORKSPACE_DIR.iterdir():
            if item.is_dir():
                shutil.rmtree(item, onerror=_rm_readonly)
            else:
                item.unlink()
        session.reset()
        self.client = TestClient(app)
        self.auth_headers = {"X-Session-Token": SESSION_TOKEN}

    def test_serve_index(self):
        res = serve_index()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(os.path.exists(res.path))
        with open(res.path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("AIVAR WORKSTATION", content)
        self.assertIn("01 // WORKSPACE", content)
        self.assertIn("02 // AGENT PLAN", content)
        self.assertIn("03 // TELEMETRY", content)
        self.assertIn("/static/styles.css", content)
        self.assertIn("/static/app.js", content)

        css_res = self.client.get("/static/styles.css")
        self.assertEqual(css_res.status_code, 200)
        self.assertIn(".app-container", css_res.text)

        js_res = self.client.get("/static/app.js")
        self.assertEqual(js_res.status_code, 200)
        self.assertIn("X-Session-Token", js_res.text)

        session_res = self.client.get("/api/session")
        self.assertEqual(session_res.status_code, 200)
        self.assertEqual(session_res.json()["token"], SESSION_TOKEN)

        bad_host = self.client.get("/api/workspace", headers={"Host": "evil.example.com"})
        self.assertEqual(bad_host.status_code, 400)

        good_cors = self.client.get(
            "/api/workspace",
            headers={"Host": "localhost:9000", "Origin": "http://localhost:9000", **self.auth_headers},
        )
        self.assertEqual(good_cors.headers.get("access-control-allow-origin"), "http://localhost:9000")
        self.assertNotIn("access-control-allow-credentials", good_cors.headers)

        bad_cors = self.client.get(
            "/api/workspace",
            headers={"Origin": "http://evil.example.com", **self.auth_headers},
        )
        self.assertIsNone(bad_cors.headers.get("access-control-allow-origin"))

    def test_get_workspace_empty_and_populated(self):
        unauth = self.client.get("/api/workspace")
        self.assertEqual(unauth.status_code, 401)

        data = get_workspace()
        self.assertIn("files", data)
        self.assertEqual(len(data["files"]), 0)

        write_file("module.py", "x = 42\n")
        res = self.client.get("/api/workspace", headers=self.auth_headers)
        self.assertEqual(res.status_code, 200)
        paths = [f["path"] for f in res.json()["files"]]
        self.assertIn("module.py", paths)

    def test_get_file_valid_and_traversal(self):
        unauth = self.client.get("/api/file", params={"path": "note.txt"})
        self.assertEqual(unauth.status_code, 401)

        write_file("note.txt", "hello world")
        res = get_file_content("note.txt")
        self.assertEqual(res["content"], "hello world")

        # Path traversal refusal check
        res_traversal = self.client.get("/api/file", params={"path": "../.env"}, headers=self.auth_headers)
        self.assertEqual(res_traversal.status_code, 403)
        self.assertIn("Access denied", res_traversal.text)

    def test_undo_endpoint(self):
        write_file("undo_test.txt", "v1\n")
        edit_file("undo_test.txt", "v1", "v2")

        unauth = self.client.post("/api/undo")
        self.assertEqual(unauth.status_code, 401)

        res = self.client.post("/api/undo", headers=self.auth_headers)
        self.assertEqual(res.status_code, 200)
        self.assertIn("Rolled back", res.json()["message"])

    def test_reset_endpoint(self):
        session.steps_used = 5
        session.total_tokens = 1000

        unauth = self.client.post("/api/reset")
        self.assertEqual(unauth.status_code, 401)

        res = self.client.post(f"/api/reset?token={SESSION_TOKEN}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "ok")
        self.assertEqual(session.steps_used, 0)
        self.assertEqual(session.total_tokens, 0)

    def test_approve_endpoint_no_pending(self):
        unauth = self.client.post("/api/approve", json={"approved": True})
        self.assertEqual(unauth.status_code, 401)

        res = self.client.post("/api/approve", json={"approved": True}, headers=self.auth_headers)
        self.assertEqual(res.status_code, 400)

    def test_approve_endpoint_with_pending(self):
        future = MockFuture()
        session.pending_approval = {
            "id": "test-id",
            "command": "pytest",
            "future": future,
            "step": 1,
        }
        res = self.client.post(
            "/api/approve",
            json={"approved": True, "approval_id": "test-id"},
            headers=self.auth_headers,
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["approved"])
        self.assertTrue(future.done())
        self.assertTrue(future.result())

        with self.assertRaises(WebSocketDisconnect) as ctx:
            with self.client.websocket_connect("/ws"):
                pass
        self.assertEqual(ctx.exception.code, 1008)

    def test_get_checkpoints(self):
        unauth = self.client.get("/api/checkpoints")
        self.assertEqual(unauth.status_code, 401)

        res = self.client.get("/api/checkpoints", headers=self.auth_headers)
        self.assertEqual(res.status_code, 200)
        data = get_checkpoints()
        self.assertIn("checkpoints", data)
        self.assertIsInstance(data["checkpoints"], list)
        self.assertEqual(MODELS, ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.5-flash"])
        self.assertEqual(session.active_model, MODELS[0])

    def test_run_agent_queue_and_heartbeat(self):
        import json
        from unittest.mock import MagicMock, patch

        from google.genai import types

        write_file("discount.py", "def calc(price):\n    return price\n")

        # Mock responses:
        # Step 1: edit_file (triggers diff_ready)
        # Step 2: run_command (triggers approval_required)
        # Step 3: final text (triggers assistant_done)
        call_edit = types.FunctionCall(
            name="edit_file",
            args={"file_path": "discount.py", "old_str": "return price", "new_str": "return price * 0.9"},
        )
        resp1 = MagicMock()
        resp1.usage_metadata.total_token_count = 50
        part1 = types.Part.from_function_call(name=call_edit.name, args=dict(call_edit.args))
        resp1.candidates = [MagicMock(content=types.Content(role="model", parts=[part1]))]
        resp1.text = None

        call_cmd = types.FunctionCall(name="run_command", args={"command": "python -c 1"})
        resp2 = MagicMock()
        resp2.usage_metadata.total_token_count = 50
        part2 = types.Part.from_function_call(name=call_cmd.name, args=dict(call_cmd.args))
        resp2.candidates = [MagicMock(content=types.Content(role="model", parts=[part2]))]
        resp2.text = None

        resp3 = MagicMock()
        resp3.usage_metadata.total_token_count = 50
        part3 = types.Part.from_text(text="Done discount logic.")
        resp3.candidates = [MagicMock(content=types.Content(role="model", parts=[part3]))]
        resp3.text = "Done discount logic."

        events_received = []
        thread_queue = queue.Queue()

        class MockLoop:
            def call_soon_threadsafe(self, fn, arg):
                fn(arg)

        mock_loop = MockLoop()
        mock_queue = MagicMock()
        mock_queue.put_nowait.side_effect = lambda item: thread_queue.put(item)

        clean_env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        with (
            patch.dict(os.environ, clean_env, clear=True),
            patch("aivar_agent.server._build_client"),
            patch("aivar_agent.server.call_gemini", side_effect=[resp1, resp2, resp3]),
            patch("aivar_agent.server.run_command", return_value="Exit Code: 0\n"),
            patch("aivar_agent.tools.checkpoint_workspace"),
            patch("aivar_agent.server.get_checkpoints_list", return_value=[]),
        ):
            t = threading.Thread(
                target=run_agent,
                args=("Add discount", mock_queue, mock_loop),
                kwargs={"auto_approve": False, "max_steps": 5},
                daemon=True,
            )
            t.start()

            while True:
                item = thread_queue.get(timeout=3.0)
                if item is None:
                    break
                if item.startswith("data: "):
                    data = json.loads(item[6:].strip())
                    events_received.append(data)
                    if data.get("type") == "approval_required":
                        session.pending_approval["data"]["approved"] = True
                        session.pending_approval["event"].set()
            t.join(timeout=3.0)

        types_list = [e.get("type") for e in events_received]
        self.assertIn("step_start", types_list)
        self.assertIn("tool_call", types_list)
        self.assertIn("diff_ready", types_list)
        self.assertIn("approval_required", types_list)
        self.assertIn("assistant_done", types_list)

    def test_parse_diff(self):
        diff_text = "--- a/test.py\n+++ b/test.py\n@@ -1,1 +1,1 @@\n-old\n+new\n context"
        lines = parse_diff(diff_text)
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[0]["type"], "header")
        self.assertEqual(lines[1]["type"], "header")
        self.assertEqual(lines[2]["type"], "range")
        self.assertEqual(lines[3]["type"], "del")
        self.assertEqual(lines[4]["type"], "add")
        self.assertEqual(lines[5]["type"], "context")


if __name__ == "__main__":
    unittest.main()
