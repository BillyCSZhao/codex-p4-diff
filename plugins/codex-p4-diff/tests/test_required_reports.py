import json
from pathlib import Path
from unittest import mock

from test_description_workflow import DescriptionWorkflowBase, audit, bridge


class RequiredReportTest(DescriptionWorkflowBase):
    def hook(self, name="Stop", turn="parent", **kwargs):
        with mock.patch.object(audit, "resolve_context", return_value=self.ctx), \
                mock.patch.object(bridge, "readonly_fstat", return_value=None):
            return audit.handle_event({"hook_event_name": name, "turn_id": turn, **kwargs})

    def final_report(self):
        return json.loads((audit.turn_root(self.ctx, "parent") / audit.description.RESULT_NAME).read_text(encoding="utf-8"))

    def test_hooks_enabled_mid_turn_preserve_expired_claim_and_request_report(self):
        self.ctx = self.make_context(Path(self.temp.name) / "state", self.project, "resumed")
        self.write("Panel.cpp", "first edit\n")
        with mock.patch.object(audit.time, "time", return_value=audit.time.time() + 3600):
            self.write("Validation.md", "second edit\n")
            retry = self.hook()
            self.assertEqual(retry.get("decision"), "block")
            self.start_turn(self.ctx, "continuation", retry["reason"])
            self.report()
            self.assertIn("已校验并采纳", self.hook(turn="continuation", stop_hook_active=True)["systemMessage"])
        note = self.receipt("HEAD")
        self.assertEqual(note["turnId"], "parent")
        self.assertIsNone(note["requestText"])
        self.assertEqual(note["requestCapture"], "missing")
        self.assertIn("unregistered-writer-turn", [w["code"] for w in note["coverageWarnings"]])
        for path in ("Panel.cpp", "Validation.md"):
            self.assertEqual(self.git("show", f"HEAD:{path}"), (self.project / path).read_bytes())

    def test_mid_turn_activation_recovers_on_next_prompt_if_stop_was_missed(self):
        self.ctx = self.make_context(Path(self.temp.name) / "state", self.project, "resumed")
        late = self.project / "Late.cpp"
        late.write_bytes(b"already written\n")
        audit.finish_tool(self.ctx, {"hook_event_name": "PostToolUse", "turn_id": "parent",
                                     "tool_name": "Write", "tool_input": {"file_path": str(late)}})
        self.assertIsNone(audit.load_session(self.ctx)["activeTurnId"])
        self.write("Panel.cpp", "first edit\n")
        with mock.patch.object(bridge, "readonly_fstat", return_value=None):
            self.start_turn(self.ctx, "next")
        note = self.receipt("HEAD")
        self.assertEqual(note["turnId"], "parent")
        self.assertEqual({f["path"]: f["historyState"] for f in note["files"]},
                         {"Late.cpp": "after-only-receipt", "Panel.cpp": "first-touch"})
        self.assertEqual(audit.load_session(self.ctx)["activeTurnId"], "next")

    def test_missing_report_blocks_without_committing_or_sealing_the_turn(self):
        self.write("Source/Panel.cpp", "marker\n")
        self.write("Source/Child.cpp", "child\n", child=True)
        head = self.git("rev-parse", "HEAD")
        index = (self.project / ".git/index").read_bytes()
        before = audit.before_manifest_path(self.ctx, "parent").read_bytes()
        result = self.hook()
        self.assertEqual(result["decision"], "block")
        self.assertIn("未提供功能报告", result["reason"])
        self.assertIn("change-description.json", result["reason"])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.project / ".git/index").read_bytes(), index)
        self.assertEqual(audit.before_manifest_path(self.ctx, "parent").read_bytes(), before)
        self.assertFalse(audit.transaction_path(self.ctx, "parent").exists())
        state = audit.load_session(self.ctx)["turns"]["parent"]
        self.assertEqual(state["status"], "active")
        self.assertFalse(state["closedForChildWrites"])
        self.assertFalse(audit.recovery_marker_path(self.ctx, self.ctx.session_id, "parent").exists())

    def test_dynamic_script_declares_literal_outputs_before_it_runs(self):
        folder = self.project / "Project/Saved/Reports"
        folder.mkdir(parents=True)
        previous = folder / "index.html"
        previous.write_bytes(b"old")
        cmd = ("# codex-p4-write Project/Saved/Reports/index.html\n"
               "# codex-p4-write Project/Saved/Reports/对照 表.csv\n"
               "@'\n# codex-p4-write injected.txt\nprint('<td>')\n'@ | python -")
        event = {"turn_id": "parent", "hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "tool_input": {"shell": "pwsh", "command": cmd, "workdir": str(folder)}}
        self.assertEqual(audit.prepare_tool(self.ctx, event), 2)
        previous.write_bytes(b"new")
        (folder / "对照 表.csv").write_bytes(b"rows")
        event["hook_event_name"] = "PostToolUse"
        audit.finish_tool(self.ctx, event)
        self.report()
        self.assertIn("已校验并采纳", self.hook()["systemMessage"])
        note = self.receipt("HEAD")
        self.assertEqual(note["auditCoverage"], "partial")
        files = {f["path"]: f for f in note["files"]}
        self.assertEqual(len(files), 2)
        self.assertEqual(files["Project/Saved/Reports/index.html"]["before"]["sha256"], audit.sha256_bytes(b"old"))
        self.assertEqual(self.git("show", "HEAD:Project/Saved/Reports/对照 表.csv"), b"rows")

    def test_invalid_script_outputs_do_not_mask_normal_shell_writes(self):
        cmd = "".join(f"# codex-p4-write {p}\n" for p in
                      ("../outside.txt", "dir/.git/config", "Project/*.csv", ".git/HEAD", "/abs", "C:/outside"))
        analysis = audit.analyze_shell_command(self.ctx, cmd + "Set-Content -Path good.txt -Value ok", self.project)
        self.assertEqual(analysis.paths, [self.project / "good.txt"])
        self.assertIn("shell-declared-path-invalid", analysis.warnings)

    def test_new_physical_turn_continues_original_changes_request_and_single_commit(self):
        self.write("A.cpp", "one\n")
        request = audit.prompt_record_path(self.ctx, "parent").read_bytes()
        head = self.git("rev-parse", "HEAD").decode().strip()
        retry = self.hook()
        self.start_turn(self.ctx, "continuation", retry["reason"])
        self.assertEqual(audit.load_session(self.ctx)["activeTurnId"], "parent")
        self.assertEqual(audit.prompt_record_path(self.ctx, "parent").read_bytes(), request)
        self.assertFalse(audit.prompt_record_path(self.ctx, "continuation").exists())
        extra = self.project / "Extra.cpp"
        event = {"turn_id": "continuation", "tool_name": "Write", "tool_input": {"file_path": str(extra)}}
        audit.prepare_tool(self.ctx, event)
        extra.write_text("extra\n")
        audit.finish_tool(self.ctx, event)
        self.write("Child.cpp", "child\n", child=True)
        path = self.report()
        metadata = {"turn_id": "continuation", "tool_name": "Write", "tool_input": {"file_path": str(path)}}
        self.assertFalse(audit.analyze_tool_paths(self.ctx, metadata).mutating)
        response = self.hook(turn="continuation", stop_hook_active=True)
        self.assertIn("已校验并采纳", response["systemMessage"])
        self.assertIn("description-result.json", response["systemMessage"])
        self.assertEqual(self.git("rev-list", "--count", f"{head}..HEAD").strip(), b"1")
        note = self.receipt("HEAD")
        self.assertEqual(note["turnId"], "parent")
        self.assertEqual({f["path"] for f in note["files"]}, {"A.cpp", "Extra.cpp", "Child.cpp"})
        extra_record = next(f for f in note["files"] if f["path"] == "Extra.cpp")
        self.assertEqual(extra_record["writers"][0]["turnId"], "continuation")
        self.assertEqual(self.final_report()["completion"], "complete")
        self.assertIn("已校验并采纳", self.hook(turn="continuation")["systemMessage"])

    def test_same_turn_continuation_keeps_request_and_allows_report_repair(self):
        self.write("A.cpp", "one\n")
        retry = self.hook()
        self.start_turn(self.ctx, "parent", retry["reason"])
        prompt = json.loads(audit.prompt_record_path(self.ctx, "parent").read_text(encoding="utf-8"))
        self.assertEqual(prompt["requestText"], "增加机关名称标记并保留激光编辑")
        self.assertNotIn("requestUpdates", prompt)
        self.report()
        self.assertIn("已校验并采纳", self.hook(stop_hook_active=True)["systemMessage"])

    def test_continuation_user_reply_stays_in_the_original_logical_turn(self):
        self.write("A.cpp", "one\n")
        retry = self.hook()
        self.start_turn(self.ctx, "continuation", retry["reason"])
        self.start_turn(self.ctx, "continuation", "补充：人工交互还未测试")
        session = audit.load_session(self.ctx)
        self.assertEqual(session["activeTurnId"], "parent")
        self.assertFalse(audit.transaction_path(self.ctx, "parent").exists())
        prompt = json.loads(audit.prompt_record_path(self.ctx, "parent").read_text(encoding="utf-8"))
        self.assertEqual(prompt["requestUpdates"][0]["requestText"], "补充：人工交互还未测试")
        self.report()
        self.assertIn("已校验并采纳", self.hook(turn="continuation")["systemMessage"])

    def test_normal_user_prompt_does_not_impersonate_report_continuation(self):
        self.write("A.cpp", "one\n")
        retry = self.hook()
        with mock.patch.object(bridge, "readonly_fstat", return_value=None):
            self.start_turn(self.ctx, "next-user-turn", retry["reason"] + "这是用户新要求")
        session = audit.load_session(self.ctx)
        self.assertEqual(session["activeTurnId"], "next-user-turn")
        self.assertNotIn("next-user-turn", session.get("descriptionContinuations", {}))
        self.assertEqual(self.final_report()["completion"], "facts-only")
        self.assertEqual(session["turns"]["parent"]["status"], "committed")

    def test_user_confirmation_preserves_original_request_and_redacted_updates(self):
        self.start_turn(self.ctx, "parent", "已关闭编辑器 token=secret-update")
        self.write("A.cpp", "one\n")
        self.report()
        self.hook()
        note = self.receipt("HEAD")
        self.assertEqual(note["requestText"], "增加机关名称标记并保留激光编辑")
        self.assertIn("已关闭编辑器", note["requestUpdates"][0]["requestText"])
        self.assertNotIn("secret-update", json.dumps(note))
        self.assertIn("补充需求：已关闭编辑器", self.git("show", "-s", "--format=%B").decode("utf-8"))

    def test_english_title_requires_a_chinese_repair_before_commit(self):
        self.write("A.cpp", "one\n")
        self.report("Fix scene marker selection")
        prepared = audit.description.prepare(self.ctx, "parent")
        self.assertFalse(prepared["reportReady"])
        self.assertIn("用中文撰写", json.loads(Path(prepared["contextPath"]).read_text(encoding="utf8"))["notice"])
        retry = self.hook()
        self.assertEqual(retry["decision"], "block")
        self.assertIn("用中文", retry["reason"])
        self.report()
        self.assertIn("已校验并采纳", self.hook()["systemMessage"])
        self.assertEqual(self.git("log", "-1", "--format=%s").decode().strip(), "[Codex] 为机关名称标记增加选取能力")

    def test_stale_report_must_be_refreshed_from_new_template_before_commit(self):
        self.write("A.cpp", "one\n")
        path = self.report()
        old = path.read_bytes()
        self.write("A.cpp", "two\n")
        response = self.hook()
        self.assertEqual(response["decision"], "block")
        self.assertIn("已过期", response["reason"])
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(audit.description.prepare(self.ctx, "parent")["reportReady"])
        self.report()
        self.assertTrue(audit.description.prepare(self.ctx, "parent")["reportReady"])
        self.assertIn("已校验并采纳", self.hook()["systemMessage"])

    def test_retry_limit_leaves_explicit_factual_report_without_infinite_continuations(self):
        self.write("A.cpp", "one\n")
        for _ in range(audit.description.MAX_REPAIR_ATTEMPTS):
            response = self.hook(stop_hook_active=True)
            self.assertEqual(response["decision"], "block")
        response = self.hook(stop_hook_active=True)
        self.assertNotIn("decision", response)
        self.assertIn("补写重试已用尽", response["systemMessage"])
        result = self.final_report()
        self.assertEqual(result["completion"], "facts-only")
        self.assertTrue(result["repairExhausted"])
        self.assertIsNone(result["description"])
        self.assertEqual(result["files"][0]["path"], "A.cpp")

    def test_next_prompt_recovers_interrupted_turn_without_restarting_the_model(self):
        self.write("A.cpp", "one\n")
        with mock.patch.object(bridge, "readonly_fstat", return_value=None):
            self.start_turn(self.ctx, "next", "继续下一个任务")
        self.assertEqual(self.final_report()["completion"], "facts-only")
        self.assertEqual(audit.load_session(self.ctx)["activeTurnId"], "next")

    def test_session_end_recovers_with_report_without_requiring_an_executor(self):
        self.write("A.cpp", "one\n")
        self.hook()
        self.hook("SessionEnd")
        self.assertEqual(self.final_report()["completion"], "facts-only")
        self.assertEqual(audit.load_session(self.ctx)["turns"]["parent"]["status"], "committed")

    def test_result_write_failure_recovers_from_prepared_transaction(self):
        self.write("A.cpp", "one\n")
        self.report()
        with mock.patch.object(audit.description, "save_result", side_effect=OSError("disk unavailable")):
            with self.assertRaises(audit.AuditError):
                self.hook()
        transaction = json.loads(audit.transaction_path(self.ctx, "parent").read_text(encoding="utf-8"))
        self.assertEqual(transaction["phase"], "prepared")
        self.assertIn("已校验并采纳", self.hook()["systemMessage"])
        self.assertEqual(self.final_report()["completion"], "complete")

    def test_frozen_continuation_keeps_original_turn_and_does_not_reopen_for_repair(self):
        self.write("A.cpp", "one\n")
        original = (self.project / "A.cpp").read_bytes()
        retry = self.hook()
        self.start_turn(self.ctx, "continuation", retry["reason"])
        with audit.project_lock(self.ctx.state_root):
            with self.assertRaises(audit.ProjectLockTimeout):
                self.hook(turn="continuation", _historyLockWaitSeconds=0.01)
        self.assertIsNotNone(audit.load_deferred_after_record(self.ctx, "parent"))
        self.assertIsNone(audit.load_deferred_after_record(self.ctx, "continuation"))
        self.assertEqual(audit.load_session(self.ctx)["turns"]["parent"]["status"], "commit-deferred")
        (self.project / "A.cpp").write_text("later external bytes\n")
        response = self.hook(turn="continuation")
        self.assertNotIn("decision", response)
        self.assertEqual(self.final_report()["completion"], "facts-only")
        self.assertEqual(self.git("show", "HEAD:A.cpp"), original)

    def test_no_change_creates_neither_report_nor_commit(self):
        head = self.git("rev-parse", "HEAD")
        self.assertIn("没有文件变化", self.hook()["systemMessage"])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse((audit.turn_root(self.ctx, "parent") / audit.description.RESULT_NAME).exists())

    def test_archive_uncertainty_reports_reason_without_endless_rewrite(self):
        self.write("A.cpp", "one\n")
        self.report()
        with mock.patch.object(audit, "has_foreign_uncertainty_since", return_value=True):
            response = self.hook()
        self.assertNotIn("decision", response)
        self.assertIn("未采纳功能结论", response["systemMessage"])
        self.assertNotIn("已过期", response["systemMessage"])
        self.assertIsNone(self.final_report()["description"])
        self.assertEqual(self.receipt("HEAD")["files"][0]["action"], "unknown")
        self.assertEqual(self.final_report()["goal"], "为机关名称标记增加选取能力")
        self.assertEqual(self.final_report()["completion"], "facts-only")
        message = self.git("log", "-1", "--format=%B").decode("utf-8")
        self.assertTrue(message.startswith("[Codex] 目标 · 为机关名称标记增加选取能力\n"))
        self.assertIn("不能据此确认目标已实现", message)
        self.assertIn("存在并发写入，归属待确认", message)
        self.assertNotIn("concurrent-uncertainty-receipt-only", message)
        self.assertNotIn("范围检查断言通过", message)

    def test_bare_key_cannot_enter_goal_or_request_update(self):
        token = "sk-" + "example" * 4
        self.assertNotIn(token, audit.redact_summary("用这个 key " + token))
        self.write("A.cpp", "one\n")
        self.report("保护配置里的 " + token)
        with mock.patch.object(audit, "has_foreign_uncertainty_since", return_value=True):
            self.hook()
        self.assertNotIn(token, self.git("log", "-1", "--format=%B").decode("utf8"))
        self.assertNotIn(token, self.final_report()["goal"])
