from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from test_codex_p4_audit import AuditTestCase, audit, bridge


class HookReliabilityTests(AuditTestCase):
    def test_mixed_patch_keeps_local_target_without_claiming_foreign_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "project"
            project.mkdir()
            ctx = self.make_context(root / "data", project)
            patch = "*** Update File: ../other.txt\n*** Add File: local.txt\n"
            result = audit.analyze_tool_paths(ctx, {"tool_name": "apply_patch",
                                                    "tool_input": {"patch": patch}})
            self.assertEqual(result.paths, [project / "local.txt"])
            self.assertEqual(result.warnings, ["apply-patch-outside-project"])

    def test_busy_index_queues_durable_note_and_recovers_without_duplicate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "project"
            project.mkdir()
            ctx = self.make_context(root / "data", project)
            target = project / "new.txt"
            self.start_turn(ctx, "busy")
            audit.record_before_path(ctx, "busy", target)
            target.write_bytes(b"after")
            lock = project / ".git/index.lock"
            lock.write_bytes(b"external")
            with mock.patch.object(bridge, "readonly_fstat", return_value=None), \
                    mock.patch.object(audit, "PROJECT_LOCK_WAIT_SECONDS", 0.05):
                result = self.finalize(ctx, "busy")
            self.assertEqual(result["status"], "index-sync-pending")
            self.assertEqual(lock.read_bytes(), b"external")
            self.assertEqual(audit.current_history_head(ctx), result["commit"])
            txn = audit.read_json_if_exists(audit.transaction_path(ctx, "busy"), {})
            self.assertEqual(txn["phase"], "note-updated")
            self.assertTrue(audit.recovery_marker_path(ctx, ctx.session_id, "busy").exists())
            lock.unlink()
            self.assertEqual(audit.retry_previous_turn(ctx, "next")["status"], "committed")
            self.assertEqual(audit.current_history_head(ctx), result["commit"])
            self.assertEqual(audit.index_entries(ctx, ["new.txt"]), txn["updateEntries"])
            self.assertFalse(audit.recovery_marker_path(ctx, ctx.session_id, "busy").exists())

    def test_recovery_stops_between_turns_without_dropping_pending_work(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "project"
            project.mkdir()
            ctx = self.make_context(root / "data", project)
            session = audit.base_session(ctx)
            session["pendingRecoveryTurnIds"] = ["one", "two"]
            audit.save_session(ctx, session)
            clock = [0.]
            def slow(*args):
                clock[0] += 15
                return {"status": "awaiting-child-tools"}
            with mock.patch.object(audit.time, "monotonic", side_effect=lambda: clock[0]), \
                    mock.patch.object(audit, "finalize_turn", side_effect=slow) as finalize:
                result = audit.retry_previous_turn(ctx, "next")
            self.assertEqual(result["remainingCount"], 1)
            self.assertEqual(finalize.call_count, 1)
            self.assertIn("two", audit.load_session(ctx)["pendingRecoveryTurnIds"])

    def test_powershell_here_strings_do_not_expose_embedded_operators(self):
        for quote in ("'", '"'):
            command = "$src = @" + quote + "\nprint(" + quote + "Preview->ActorTypeId" + quote + ")\n" + quote + "@\n$src > actual.txt"
            targets = audit.shell_redirection_targets(audit.shell_tokens(command))
            self.assertEqual([t.value for t in targets], ["actual.txt"])

    def test_windows_bash_label_does_not_override_explicit_powershell(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            ctx = audit.AuditContext({}, root, "s", "codex/local-history", root, root / "state", root / "state/s", "git")
            command = "@'\nprint('Preview->ActorTypeId')\n'@ | python -"
            for shell in ("powershell.exe", "pwsh.exe", *([""] if os.name == "nt" else [])):
                with self.subTest(shell=shell):
                    result = audit.analyze_tool_paths(ctx, {"tool_name": "Bash", "tool_input": {"shell": shell, "command": command}})
                    self.assertEqual(result.paths, [])
                    assigned = audit.analyze_tool_paths(ctx, {"tool_name": "Bash", "tool_input": {"shell": shell, "command": "$src=" + command}})
                    self.assertEqual(assigned.paths, [])
            with mock.patch.object(audit, "analyze_shell_command", return_value=audit.ShellAnalysis([])) as analyze:
                audit.analyze_tool_paths(ctx, {"tool_name": "Bash", "tool_input": {"shell": "bash.exe", "command": command}})
                self.assertEqual(analyze.call_args.args[-1], "posix")

    def test_chinese_and_json_credentials_are_redacted(self):
        cases = [
            "密码fake-secret", "密码：fake-secret", "密码是 fake-secret", "口令=fake-secret",
            '{"password": "fake-secret"}', '{"api_key":"fake-secret"}',
            r'{\"password\":\"fake-secret\"}', '密码："fake-secret with spaces"',
            "token=fake-secret", "Bearer fake-secret",
        ]
        for value in cases:
            with self.subTest(value=value):
                result = audit.redact_summary(value)
                self.assertNotIn("fake-secret", result)
                self.assertIn("<redacted>", result)

    def test_doctor_detects_index_lock_and_pending_recovery_without_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "project"
            project.mkdir()
            ctx = self.make_context(root / "data", project)
            lock = project / ".git/index.lock"
            lock.write_bytes(b"foreign")
            recovery = ctx.state_root / "recovery"
            recovery.mkdir(exist_ok=True)
            (recovery / "pending.json").write_text('{}', encoding="utf-8")
            with mock.patch.object(bridge, "resolve_project_p4_context", return_value=(project, ctx.p4)), mock.patch.object(bridge, "user_data_root", return_value=root / "data"):
                report = bridge.doctor_report(project, initialize=False)
            self.assertFalse(report["ready"])
            self.assertEqual(report["pendingRecoveryCount"], 1)
            self.assertTrue(report["indexLock"]["exists"])
            self.assertFalse(report["indexLock"]["ownerRecorded"])
            self.assertEqual(lock.read_bytes(), b"foreign")

    def test_recovery_blocked_by_unknown_index_lock_does_not_retry_every_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "project"
            project.mkdir()
            ctx = self.make_context(root / "data", project)
            session = audit.base_session(ctx)
            session["pendingRecoveryTurnIds"] = ["one", "two"]
            audit.save_session(ctx, session)
            (project / ".git/index.lock").write_bytes(b"foreign")
            with mock.patch.object(audit, "finalize_turn") as finalize:
                result = audit.retry_previous_turn(ctx, None)
            self.assertEqual(result["status"], "recovery-blocked-index-lock")
            self.assertEqual(result["pendingCount"], 2)
            finalize.assert_not_called()
            self.assertEqual(audit.load_session(ctx)["pendingRecoveryTurnIds"], ["one", "two"])

    def test_empty_index_update_does_not_acquire_git_lock(self):
        with mock.patch.object(audit, "project_lock", side_effect=AssertionError("must not lock")):
            self.assertEqual(audit.sync_main_index_safely(None, {}, {}), [])

    def test_hook_log_contains_correlated_start_and_error_without_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            event = {"hook_event_name": "Stop", "session_id": "session-test", "turn_id": "turn-test", "prompt": "private-prompt", "tool_input": {"cmd": "private-command"}}
            stdin = io.TextIOWrapper(io.BytesIO(json.dumps(event).encode()), encoding="utf-8")
            output = io.StringIO()
            with mock.patch.object(bridge, "user_data_root", return_value=Path(temp)), mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", output), mock.patch.object(audit, "handle_event", side_effect=RuntimeError("密码fake-secret")):
                self.assertEqual(audit.hook_main(), 0)
            log = Path(temp) / "CodexP4Diff/Logs/hooks.jsonl"
            raw = log.read_text(encoding="utf-8")
            records = [json.loads(line) for line in raw.splitlines()]
            self.assertEqual([r["phase"] for r in records], ["start", "finish"])
            self.assertEqual(records[0]["invocationId"], records[1]["invocationId"])
            self.assertEqual(records[1]["status"], "error")
            self.assertEqual(records[1]["errorType"], "RuntimeError")
            self.assertIn("durationMs", records[1])
            self.assertTrue(records[1]["stack"])
            for secret in ("private-prompt", "private-command", "fake-secret"):
                self.assertNotIn(secret, raw)
                self.assertNotIn(secret, output.getvalue())

    def test_hook_log_rotates_and_logging_failure_does_not_fail_hook(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(bridge, "user_data_root", return_value=Path(temp)):
            root = Path(temp) / "CodexP4Diff/Logs"
            root.mkdir(parents=True)
            (root / "hooks.jsonl").write_bytes(b"x" * (2 * 1024 * 1024))
            audit.write_hook_diagnostic({"phase": "start"})
            self.assertTrue((root / "hooks.jsonl.1").exists())
            self.assertLess((root / "hooks.jsonl").stat().st_size, 1024)
            with mock.patch.object(audit, "project_lock", side_effect=OSError("disk unavailable")):
                audit.write_hook_diagnostic({"phase": "finish"})


if __name__ == "__main__":
    unittest.main()
