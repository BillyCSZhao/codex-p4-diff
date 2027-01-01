"""Exercise real deep State files using a disposable repository and mocked P4."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_codex_p4_audit import AuditTestCase, audit, bridge


class LongPathsTest(AuditTestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()).resolve()
        temp = tempfile.TemporaryDirectory(prefix="p4-", dir=bridge.io_path(base, reserve=260))
        self.addCleanup(temp.cleanup)
        self.root = base / Path(temp.name).name
        self.project = self.root / "project"
        self.project.mkdir()

    @unittest.skipUnless(os.name == "nt", "Windows path syntax")
    def test_extended_paths_are_idempotent_and_preserve_unc_shares(self):
        self.assertEqual(bridge.io_path(self.project), self.project)
        for root, prefix in [(r"C:\work", "\\\\?\\C:\\work"),
                             (r"\\server\share", r"\\?\UNC\server\share")]:
            path = Path(root) / ("🌏" * 100) / ("a" * 54)
            extended = bridge.io_path(path)
            self.assertEqual(extended, Path(prefix, *path.parts[-2:]))
            self.assertEqual(bridge.io_path(extended), extended)
            env = {"GIT_INDEX_FILE": str(extended)}
            with mock.patch.object(bridge.subprocess, "run") as run:
                run.return_value.returncode = 0
                bridge.run_command(["git.exe", "read-tree", "HEAD"], env=env)
            self.assertEqual(run.call_args.kwargs["env"]["GIT_INDEX_FILE"], str(path))
            self.assertEqual(env["GIT_INDEX_FILE"], str(extended))

    def test_pending_prompt_at_265_characters_recovers_on_pre(self):
        ctx = self.make_context(self.root / "temporary-state-root", self.project, "s" * 36)
        example = audit.turn_root(ctx, "t") / "pending-prompt-1000000000000000000-00000000.json"
        turn = "t" * max(1, 266 - len(str(example)))
        with mock.patch.object(audit, "project_lock", side_effect=audit.ProjectLockTimeout("busy")):
            with self.assertRaises(audit.ProjectLockTimeout):
                self.start_turn(ctx, turn, "keep this request")
        pending, = audit.state_glob(audit.turn_root(ctx, turn), "pending-prompt-*.json")
        self.assertEqual(len(str(pending)), max(265, len(str(example))))
        self.assertEqual(audit.prepare_tool(ctx, {
            "hook_event_name": "PreToolUse", "turn_id": turn, "tool_name": "Write",
            "tool_input": {"file_path": str(self.project / "file.txt")},
        }), 1)
        self.assertFalse(bridge.io_path(pending).exists())
        prompt = audit.read_json_if_exists(audit.prompt_record_path(ctx, turn), {})
        self.assertEqual(prompt["requestText"], "keep this request")
        self.assertEqual(audit.load_session(ctx)["activeTurnId"], turn)

    def test_deep_snapshots_description_transaction_note_and_review(self):
        ctx = self.make_context(self.root / ("d" * 100), self.project, "s" * 80)
        turn = "t" * 80
        self.assertGreater(len(str(audit.turn_root(ctx, turn))), 260)
        self.start_turn(ctx, turn, "Track a deep file")
        target = self.project / ("a" * 120) / ("b" * 120) / "file.txt"
        self.assertGreater(len(str(target)), 260)
        bridge.io_path(target.parent).mkdir(parents=True)
        bridge.io_path(target).write_bytes(b"old\n")
        event = {"hook_event_name": "PreToolUse", "turn_id": turn, "tool_name": "Write",
                 "tool_input": {"file_path": str(target)}}
        self.assertEqual(audit.prepare_tool(ctx, event), 1)
        bridge.io_path(target).write_bytes(b"new\n")
        event["hook_event_name"] = "PostToolUse"
        self.assertEqual(audit.finish_tool(ctx, event), 1)
        relative = target.relative_to(self.project).as_posix()
        before = audit.load_before_manifest(ctx, turn)["files"][relative]
        self.assertFalse(before["snapshotPath"].startswith("\\\\?\\"))
        self.assertEqual(bridge.io_path(Path(before["snapshotPath"])).read_bytes(), b"old\n")
        prepared = audit.description.prepare(ctx, turn)
        context = audit.read_json_if_exists(Path(prepared["contextPath"]), {})
        self.assertIn("-old\n+new", context["textPatch"])
        report = context["template"]
        report.update(title="保留深层目录中的更改", why="超长路径需要一并归档。")
        report["changes"][0]["description"] = "更新深层目录中的文本并保存原内容。"
        report["verification"] = [{"kind": "manual", "status": "not_run", "details": "未做人工检查。"}]
        audit.atomic_write_json(Path(prepared["reportPath"]), report)
        self.assertTrue(audit.description.prepare(ctx, turn)["reportReady"])
        self.assertEqual(audit.capture_deferred_after(ctx, turn), [])
        bridge.io_path(target).write_bytes(b"later\n")
        result = self.finalize(ctx, turn)
        self.assertEqual(result["status"], "committed")

        def git(*args):
            return bridge.run_command([ctx.git_exe, "-C", str(ctx.history_root), *args]).stdout

        note = json.loads(git("notes", "--ref=codex-p4-diff", "show", "HEAD"))
        self.assertEqual(note["requestText"], "Track a deep file")
        self.assertEqual(git("show", f"HEAD:{relative}"), b"new\n")
        self.assertEqual(git("show", f"{note['reviewRefs']['beforeRef']}:{relative}"), b"old\n")
        self.assertEqual(git("diff", "--cached", "--name-only"), b"")
        self.assertEqual(audit.load_session(ctx)["turns"][turn]["status"], "committed")
        self.assertTrue(bridge.io_path(audit.turn_root(ctx, turn) / audit.description.RESULT_NAME).is_file())
