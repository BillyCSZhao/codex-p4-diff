"""Exercise a migrated repository without touching a real P4 project."""
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import tempfile
from unittest import mock

from test_codex_p4_audit import AuditTestCase, audit, bridge


class ExternalHistoryTest(AuditTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.project, self.history = base / "workspace", base / "history"
        self.project.mkdir()
        self.history.mkdir()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(Path, "home", return_value=base))
        stack.enter_context(mock.patch.object(bridge, "user_data_root", return_value=base / "local"))
        self.original = self.make_context(base / "local", self.project)
        stack.enter_context(mock.patch.object(bridge, "discover_p4_context", return_value=self.original.p4))
        (self.project / ".git").rename(self.history / ".git")
        self.git("config", "core.worktree", str(self.project))
        self.route = bridge.history_location_file(self.project)
        self.route.parent.mkdir(parents=True)
        self.route.write_text(json.dumps({
            "generatedBy": bridge.TOOL_NAME,
            "projectRoot": str(self.project),
            "historyRoot": str(self.history),
        }), encoding="utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.history), *args]).decode().strip()

    def test_nested_context_commits_and_notes(self):
        sub = self.project / "nested"
        sub.mkdir()
        ctx = audit.resolve_context({"cwd": str(sub), "session_id": "migrated"})
        self.assertEqual(ctx.project_root, self.project)
        self.assertEqual(ctx.history_root, self.history)
        self.assertEqual(ctx.state_root, self.original.state_root)
        report = bridge.doctor_report(sub)
        self.assertTrue(report["ready"], report)
        self.assertTrue(report["externalHistory"])
        self.assertEqual(Path(report["indexLock"]["path"]), self.history / ".git/index.lock")
        target = sub / "example.txt"
        self.start_turn(ctx, "turn-one")
        audit.record_before_path(ctx, "turn-one", target)
        target.write_text("external history\n", encoding="utf-8")
        self.assertEqual(self.finalize(ctx, "turn-one")["status"], "committed")
        self.assertEqual(self.git("show", "HEAD:nested/example.txt"), "external history")
        self.assertIn("turn-one", self.git("notes", "--ref=codex-p4-diff", "show", "HEAD"))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertFalse((self.project / ".git").exists())

    def test_missing_repository_does_not_reinitialize(self):
        (self.history / ".git").rename(self.history / "saved")
        self.assertFalse(bridge.doctor_report(self.project)["ready"])
        self.assertFalse((self.project / ".git").exists())
        self.assertFalse((self.history / ".git").exists())

    def test_conflicting_pointer_and_nested_git(self):
        sub = self.project / "nested"
        sub.mkdir()
        (sub / ".git").mkdir()
        with self.assertRaises(bridge.ForeignGitBoundaryError):
            bridge.find_owned_project(sub)
        pointer = self.project / ".git"
        pointer.write_text("gitdir: some-other-repo", encoding="utf-8")
        self.assertFalse(bridge.doctor_report(self.project)["ready"])
        self.assertEqual(pointer.read_text(encoding="utf-8"), "gitdir: some-other-repo")

    def test_wrong_worktree_and_bad_config_fail_closed(self):
        self.git("config", "--unset", "core.worktree")
        self.assertFalse(bridge.doctor_report(self.project)["ready"])
        self.route.write_text("{", encoding="utf-8")
        self.assertFalse(bridge.doctor_report(self.project)["ready"])
        self.assertFalse((self.project / ".git").exists())
