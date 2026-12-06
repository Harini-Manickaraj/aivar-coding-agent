import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from google.genai import types

import aivar_agent.tools as tools
from aivar_agent.agent import _trim_history
from aivar_agent.tools import (
    edit_file,
    read_file,
    run_command,
    undo_last_checkpoint,
    write_file,
)


class TestSecurityAndCheckpoints(unittest.TestCase):
    def setUp(self):
        # Build a throw-away "project" in a temp folder so the real workspace/ is never touched:
        #   <tmp>/            -> fake parent git repo (used by the walk-up test)
        #   <tmp>/workspace/  -> fake workspace used by all tools during the test
        self.tmp_root = Path(tempfile.mkdtemp(prefix="aivar_test_")).resolve()
        subprocess.run(["git", "init", "-q"], cwd=self.tmp_root, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=self.tmp_root, check=True)
        subprocess.run(["git", "config", "user.name", "tester"], cwd=self.tmp_root, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "parent root"], cwd=self.tmp_root, check=True)
        self.workspace = self.tmp_root / "workspace"
        self.workspace.mkdir()
        patcher = patch.object(tools, "WORKSPACE_DIR", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup_tmp)

    def _cleanup_tmp(self):
        def _rm_readonly(func, path, _):
            os.chmod(path, stat.S_IWRITE)
            func(path)

        shutil.rmtree(self.tmp_root, onerror=_rm_readonly)

    def test_parent_traversal_blocked(self):
        res = read_file("../.env")
        self.assertIn("Access denied", res)

    def test_sibling_prefix_traversal_blocked(self):
        res = write_file("../workspace_evil/pwn.txt", "bad")
        self.assertIn("Access denied", res)

    def test_git_metadata_access_blocked(self):
        write_file("hello.txt", "v1")
        res = read_file(".git/config")
        self.assertIn("Access denied", res)

    def test_denylist_blocks_env_and_parent(self):
        self.assertIn("Security Error", run_command("cat ../.env", auto_approve=True))
        self.assertIn("Security Error", run_command("rm -rf /", auto_approve=True))

    def test_edit_file_returns_diff_and_undo_restores_previous_state(self):
        write_file("calc.py", "def add(a, b):\n    return a - b\n")
        edit_res = edit_file("calc.py", "return a - b", "return a + b")
        self.assertIn("Diff:", edit_res)
        self.assertIn("+    return a + b", edit_res)
        self.assertIn("return a + b", read_file("calc.py"))

        undo_res = undo_last_checkpoint()
        self.assertIn("Rolled back workspace", undo_res)
        self.assertIn("return a - b", read_file("calc.py"))

    def test_corrupt_empty_git_dir_never_touches_parent_repo(self):
        parent_dir = self.workspace.parent
        parent_head_before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(parent_dir), capture_output=True, text=True
        ).stdout.strip()

        # Simulate Windows partial-cleanup bug: an empty workspace/.git folder
        (self.workspace / ".git").mkdir(parents=True, exist_ok=True)

        write_file("isolated.py", "x = 1\n")
        undo_res = undo_last_checkpoint()
        self.assertIn("Rolled back workspace", undo_res)
        self.assertFalse((self.workspace / "isolated.py").exists())

        parent_head_after = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(parent_dir), capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(parent_head_before, parent_head_after)

    def test_consecutive_edits_undo_one_step_at_a_time(self):
        write_file("steps.txt", "v1\n")
        edit_file("steps.txt", "v1", "v2")
        edit_file("steps.txt", "v2", "v3")
        self.assertEqual(read_file("steps.txt").replace("\r\n", "\n"), "v3\n")

        undo_last_checkpoint()
        self.assertEqual(read_file("steps.txt").replace("\r\n", "\n"), "v2\n")

        undo_last_checkpoint()
        self.assertEqual(read_file("steps.txt").replace("\r\n", "\n"), "v1\n")

    def test_trim_history_preserves_user_boundary(self):
        msgs = [types.Content(role="user", parts=[types.Part.from_text(text="initial task")])]
        for i in range(25):
            msgs.append(
                types.Content(
                    role="model",
                    parts=[types.Part.from_function_call(name="list_files", args={})],
                )
            )
            msgs.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_function_response(name="list_files", response={"result": f"ok {i}"})],
                )
            )
        msgs.append(types.Content(role="user", parts=[types.Part.from_text(text="follow up question")]))
        msgs.append(types.Content(role="model", parts=[types.Part.from_text(text="final answer")]))

        trimmed = _trim_history(msgs)
        self.assertEqual(trimmed[0].parts[0].text, "initial task")
        first_tail_has_fn_resp = any(
            getattr(p, "function_response", None) is not None for p in (trimmed[1].parts or [])
        )
        self.assertFalse(first_tail_has_fn_resp)


if __name__ == "__main__":
    unittest.main()
