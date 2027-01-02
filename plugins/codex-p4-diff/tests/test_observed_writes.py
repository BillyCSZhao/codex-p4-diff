import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from test_description_workflow import DescriptionWorkflowBase, audit

observe = audit.observe


class ObservationTests(DescriptionWorkflowBase):
    def test_outside_patch_does_not_disqualify_another_sessions_files(self):
        self.write("local.cpp", "value\n")
        other = self.make_context(self.ctx.state_root.parents[2], self.project, "plugin-maintenance")
        self.assertEqual(self.ctx.state_root, other.state_root)
        self.start_turn(other, "elsewhere")
        patch = "*** Update File: " + str(self.project.parent / "plugin.py") + "\n"
        event = dict(tool_name="apply_patch", turn_id="elsewhere", tool_use_id="outside",
                     tool_input={"command": patch}, hook_event_name="PreToolUse")
        self.assertEqual(audit.prepare_tool(other, event), 0)
        self.assertIn("apply-patch-outside-project", event["_codexP4DiffWarnings"])
        audit.finish_tool(other, dict(event, hook_event_name="PostToolUse"))
        self.assertFalse(audit.has_foreign_uncertainty_since(self.ctx, "parent", "local.cpp", 0))
        self.report()
        note = self.receipt(self.finalize(self.ctx, "parent")["commit"])
        self.assertEqual(note["files"][0]["ownershipAttribution"], "exact")
        self.assertEqual(self.git("show", "HEAD:local.cpp"), (self.project / "local.cpp").read_bytes())

    def event(self, command):
        return dict(hook_event_name="PreToolUse", tool_name="Bash", turn_id="parent",
                    tool_use_id="call", cwd=str(self.project), tool_input={"command": command})

    def test_sealed_turn_continues_with_its_own_report_and_snapshot(self):
        self.write("local.cpp", "first\n")
        self.report()
        first = self.finalize(self.ctx, "parent")["commit"]
        old = audit.transaction_path(self.ctx, "parent").read_bytes()
        note = self.receipt(first)
        self.start_turn(self.ctx, "parent", "继续修改现有文件")
        self.write("local.cpp", "second\n")
        self.write("next.cpp", "added\n")
        # A Post from before the first Stop must not claim a new path.
        late = dict(hook_event_name="PostToolUse", turn_id="parent", tool_name="Write",
                    tool_use_id="previous", tool_input={"file_path": str(self.project / "old.cpp")})
        self.assertEqual(audit.finish_tool(self.ctx, late), 0)
        path = self.report()
        prepared = audit.description.prepare(self.ctx, "parent")
        self.assertTrue(prepared["reportReady"])
        second = self.finalize(self.ctx, "parent")["commit"]
        self.assertNotEqual(first, second)
        result = self.receipt(second)
        self.assertEqual(result["parentTurnId"], "parent")
        self.assertEqual(result["requestText"], "继续修改现有文件")
        self.assertEqual(path.parent, audit.turn_root(self.ctx, result["turnId"]))
        self.assertEqual(result["descriptionStatus"], "accepted")
        self.assertIn("-first", result["textPatch"])
        self.assertEqual(self.git("show", "HEAD:local.cpp"), (self.project / "local.cpp").read_bytes())
        self.assertEqual(self.git("show", "HEAD:next.cpp"), (self.project / "next.cpp").read_bytes())
        self.assertEqual(self.finalize(self.ctx, "parent")["status"], "already-committed")
        self.assertEqual(audit.transaction_path(self.ctx, "parent").read_bytes(), old)
        self.assertEqual(self.receipt(first), note)

    def test_empty_stop_is_sealed_and_cannot_capture_an_external_edit(self):
        path = self.project / "stable.cpp"
        path.write_bytes(b"before")
        self.write(path.name, "before")
        self.assertEqual(self.finalize(self.ctx, "parent")["status"], "no-changes")
        path.write_bytes(b"external")
        self.assertEqual(self.finalize(self.ctx, "parent")["status"], "no-changes")
        self.write(path.name, "new")
        self.report()
        result = self.finalize(self.ctx, "parent")
        self.assertIn("-external", self.receipt(result["commit"])["textPatch"])

    def test_waiting_for_child_accepts_only_the_pinned_observation(self):
        pre = dict(self.event("external"), turn_id="child", agent_id="agent")
        audit.prepare_tool(self.ctx, dict(pre), runtime=True, monitor=True)
        self.assertEqual(self.finalize(self.ctx, "parent")["status"], "awaiting-child-tools")
        path = self.project / "child.txt"
        path.write_bytes(b"child")
        post = dict(pre, hook_event_name="PostToolUse", _observerTurn="parent")
        base = dict(exists=False, captured=True, path=path.name, recordedEpoch=0)
        with patch.object(observe, "collect", return_value={path: (base, audit.sha256_bytes(b"child"))}):
            self.assertEqual(audit.finish_tool(self.ctx, post), 1)
        self.assertNotIn("observed-late-tool", post["_codexP4DiffWarnings"])
        result = self.finalize(self.ctx, "parent")
        self.assertEqual(result["status"], "committed")
        self.assertEqual(self.git("show", "HEAD:child.txt"), b"child")

    def test_delayed_empty_observation_does_not_warn_or_reopen(self):
        self.write("local.cpp", "before")
        first = self.finalize(self.ctx, "parent")["commit"]
        post = dict(self.event("Get-Content local.cpp"), hook_event_name="PostToolUse")
        with patch.object(observe, "collect", return_value={}):
            self.assertEqual(audit.finish_tool(self.ctx, post), 0)
        self.assertFalse(post["_codexP4DiffWarnings"])
        self.assertIsNone(audit.load_session(self.ctx)["activeTurnId"])
        self.assertEqual(self.finalize(self.ctx, "parent")["commit"], first)

    def test_index_sync_pending_recovers_original_after_continuation(self):
        self.write("first.txt", "first")
        self.report()
        with patch.object(audit, "sync_main_index_safely", side_effect=audit.IndexLockBusy("busy")):
            original = self.finalize(self.ctx, "parent")
        self.assertEqual(original["status"], "index-sync-pending")
        self.write("second.txt", "second")
        self.report()
        second = self.finalize(self.ctx, "parent")
        self.assertEqual(second["status"], "committed")
        recovered = audit.retry_previous_turn(self.ctx, None)
        self.assertEqual(recovered["commit"], original["commit"])
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), second["commit"])
        self.assertEqual(self.git("show", "HEAD:first.txt"), b"first")
        self.assertEqual(self.git("show", "HEAD:second.txt"), b"second")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"")

    def test_scope(self):
        event = self.event("Write-Output 'hello'")
        self.assertFalse(observe.eligible(self.ctx, event))
        with patch.object(observe, "enabled", return_value=True):
            self.assertTrue(observe.eligible(self.ctx, event))
            for extra in ({"shell": "bash"}, {"sandbox_permissions": "require_escalated"},
                          {"prefix_rule": ["python"]}, {"justification": "manual"}):
                self.assertFalse(observe.eligible(self.ctx, dict(event, tool_input={**event["tool_input"], **extra})))
            self.assertFalse(observe.eligible(self.ctx, self.event(audit.python_writes.report_command(self.ctx, "parent"))))
        for command in ("x" * 11000, "x\u2019;exit"):
            with self.assertRaises(ValueError):
                observe.wrap(Path("temp"), Path("ms"), command)

    def test_log_filters_and_overflow(self):
        directory = self.project.parent / "logs"
        directory.mkdir()
        paths = [self.project / "first.txt", self.project.parent / "outside", self.project / ".git/config",
                 self.project / "code.py", self.project / "extra.txt"]
        (directory / "tool.write.1.tlog").write_text("\n".join(map(str, paths)), encoding="utf-16")
        (directory / "tool.read.1.tlog").write_text(str(self.project / "readonly"), encoding="utf-16")
        warnings = []
        with patch.object(observe, "LIMIT", 2):
            result = observe.logged_paths(audit, self.ctx, directory, warnings)
        self.assertEqual(set(result), {"first.txt", "code.py"})
        self.assertIn("observed-log-limit", warnings)

    def test_no_tracker(self):
        event = self.event("Write-Output 'hello'")
        with patch.object(audit, "resolve_context", return_value=self.ctx), \
                patch.object(observe, "enabled", return_value=True), patch.object(observe, "tracker", return_value=None):
            result = audit.handle_event(event)["hookSpecificOutput"]
        self.assertNotIn("updatedInput", result)
        self.assertIn("observed-start-failed", result["additionalContext"])


@unittest.skipUnless(os.name == "nt" and shutil.which("pwsh") and observe.tracker(), "Windows MSBuild Tracker")
class WindowsTrackerTests(DescriptionWorkflowBase):
    def setUp(self):
        super().setUp()
        try:
            with observe.Journal(self.project) as journal:
                list(journal.events(journal.cursor(), set(), set()))
        except OSError as exc:
            self.skipTest(f"No readable NTFS journal: {exc}")
        audit.atomic_write_json(self.ctx.state_root / "observe-writes.json", {"enabled": True})
        context = patch.object(audit, "resolve_context", return_value=self.ctx)
        context.start()
        self.addCleanup(context.stop)

    def run_tool(self, command, *, early=False, gap=False, overwrite=None):
        event = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": command},
                     tool_use_id="test-one", turn_id="parent", cwd=str(self.project))
        inputs = audit.handle_event(event)["hookSpecificOutput"]["updatedInput"]
        self.assertIn("Tracker.exe", inputs["command"])
        post = dict(event, hook_event_name="PostToolUse", tool_input=inputs)
        folder = observe.ticket(self.ctx, event)
        if early:
            audit.handle_event(post)
            self.assertTrue((folder / "ticket.json").is_file())
        result = subprocess.run(["pwsh", "-NoProfile", "-Command", inputs["command"]],
                                cwd=self.project, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr[:500])
        (self.project / "someone-else.txt").write_bytes(b"user")
        if overwrite:
            (self.project / overwrite).write_bytes(b"manual")
        if gap:
            with patch.object(observe.Journal, "events", side_effect=ValueError("gap")):
                audit.handle_event(post)
        elif early:
            audit.description.prepare(self.ctx, "parent")
        else:
            audit.handle_event(post)
        self.assertFalse(folder.exists())
        turn = audit.normalize_turn_id(self.ctx, event, audit.load_session(self.ctx))
        files = audit.load_before_manifest(self.ctx, turn)["files"]
        self.assertNotIn("someone-else.txt", files)
        return files

    def test_sealed_reader_then_isolated_process_writes_on_same_host_turn(self):
        self.write("old.txt", "before")
        self.report()
        first = self.finalize(self.ctx, "parent")["commit"]
        self.assertFalse(self.run_tool("Get-Content -LiteralPath ./old.txt"))
        reader = self.finalize(self.ctx, "parent")
        self.assertEqual(reader["status"], "no-changes")
        self.assertEqual(reader["auditCoverage"], "exact")
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), first)
        files = self.run_tool("""& python -I -S -c "from pathlib import Path;Path('old.txt').write_bytes(b'after');Path('new'+str(7)+'.txt').write_bytes(b'new')" """, early=True)
        self.assertEqual(set(files), {"old.txt", "new7.txt"})
        self.report()
        result = self.finalize(self.ctx, "parent")
        self.assertEqual(result["status"], "committed")
        self.assertEqual(result["auditCoverage"], "exact")
        self.assertEqual(self.git("show", "HEAD:old.txt"), b"after")
        self.assertEqual(self.git("show", "HEAD:new7.txt"), b"new")
        self.assertEqual(self.git("rev-list", "--count", first + "..HEAD").strip(), b"1")
        self.assertIn("-before", self.receipt(result["commit"])["textPatch"])

    def test_isolated_interpreter_rename_delete_and_real_original(self):
        names = ("exists.cpp", "old.dat", "remove.me")
        for name in names:
            (self.project / name).write_bytes(b"git base")
        self.git("add", "-f", "--", *names)
        self.git("-c", "user.name=Tester", "-c", "user.email=t@localhost", "commit", "-m", "base")
        (self.project / "exists.cpp").write_bytes(b"local original")
        files = self.run_tool("""& python -I -S -c "from pathlib import Path;Path('exists.cpp').write_text('new');Path('old.dat').rename('moved.dat');Path('remove.me').unlink();Path('foo' + str(4) + '.TXT').write_bytes(b'generated')" """)
        self.assertEqual(set(files), {*names, "moved.dat", "foo4.TXT"})
        self.assertTrue(all("observedFinal" in row for row in files.values()))
        self.assertTrue(files["exists.cpp"]["observedBaseline"])
        self.assertEqual(Path(files["exists.cpp"]["snapshotPath"]).read_bytes(), b"local original")
        self.report()
        result = self.finalize(self.ctx, "parent")
        note = self.receipt(result["commit"])
        self.assertEqual(note["descriptionStatus"], "accepted")
        self.assertIn("-local original", note["textPatch"])
        self.assertEqual(self.git("show", "HEAD:foo4.TXT"), b"generated")
        self.assertEqual(self.git("show", "HEAD:moved.dat"), b"git base")
        self.assertNotIn(b"old.dat", self.git("ls-tree", "--name-only", "HEAD"))
        self.assertFalse((audit.turn_root(self.ctx, "parent") / "observed-base").exists())

    def test_early_post_native_child_and_later_user_edit(self):
        files = self.run_tool("$n = 'proof' + 7; & cmd.exe /d /c (('echo tool>' + $n) + '.txt')", early=True)
        self.assertIn("observedFinal", files["proof7.txt"])
        (self.project / "proof7.txt").write_bytes(b"manual")
        self.report()
        result = self.finalize(self.ctx, "parent")
        note = self.receipt(result["commit"])
        self.assertEqual(note["files"][0]["ownershipAttribution"], "uncertain")
        self.assertNotIn(b"proof7.txt", self.git("ls-tree", "--name-only", "HEAD"))

    def test_missing_usn_never_invents_new_file(self):
        files = self.run_tool("""& python -I -S -c "from pathlib import Path;Path('test'+str(5)).write_bytes(b'data')" """, gap=True)
        self.assertNotIn("test5", files)
        warnings = audit.load_coverage_record(self.ctx, "parent")["warnings"]
        self.assertIn("observed-journal-gap", {w["code"] for w in warnings})

    def test_user_edit_before_delayed_collection_is_excluded(self):
        files = self.run_tool("""& python -I -S -c "from pathlib import Path;Path('foo'+str(5)).write_bytes(b'tool')" """,
                              early=True, overwrite="foo5")
        self.assertTrue(files["foo5"]["observedConflict"])
        self.report()
        item = self.receipt(self.finalize(self.ctx, "parent")["commit"])["files"][0]
        self.assertEqual(item["ownershipAttribution"], "uncertain")
        self.assertNotIn("observedAfterRef", item)
        self.assertNotIn(b"foo5", self.git("ls-tree", "--name-only", "HEAD"))

    def test_unknown_original_keeps_only_final_bytes_in_git(self):
        (self.project / "user5").write_bytes(b"unknown")
        files = self.run_tool("""& python -I -S -c "from pathlib import Path;Path('user'+str(5)).write_bytes(b'result')" """)
        self.assertIsNone(files["user5"]["exists"])
        self.report()
        item = self.receipt(self.finalize(self.ctx, "parent")["commit"])["files"][0]
        self.assertEqual(item["historyState"], "after-only-receipt")
        self.assertEqual(self.git("cat-file", "blob", item["observedAfterRef"]), b"result")
        self.assertNotIn(b"user5", self.git("ls-tree", "--name-only", "HEAD"))

    def test_isolated_long_path(self):
        rel = "a" * 115 + "/" + "b" * 115 + "/missing-name.txt"
        target = audit.io_path(self.project / rel)
        self.addCleanup(lambda: target.parent.rmdir() if target.parent.exists() else None)
        self.addCleanup(lambda: target.unlink(missing_ok=True))
        command = ("from pathlib import Path; p=Path(" + repr(str(target)) + ");"
                   "p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'long')")
        files = self.run_tool('& python -I -S -c "' + command + '"')
        self.assertEqual(files[rel]["observedFinal"], audit.sha256_bytes(b"long"))
        self.assertIs(files[rel]["exists"], False)
