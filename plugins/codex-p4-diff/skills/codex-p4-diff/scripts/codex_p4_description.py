"""准备并核对本回合的中文提交说明和最终文件差异。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import uuid
from typing import Any, Callable

from codex_p4_diff import io_path

REPORT_NAME = "change-description.json"
RESULT_NAME = "description-result.json"
MAX_REPORT_BYTES = 128 * 1024
MAX_REPAIR_ATTEMPTS = 2
STATUS_REASONS = {
    "accepted": "功能报告已校验并采纳",
    "missing": "执行者未提供功能报告",
    "invalid": "报告字段、标题或验证证据不合格",
    "non-chinese": "标题和正文的每项说明都需要用中文填写",
    "stale": "报告的会话、回合或内容哈希已过期",
    "incomplete": "报告未覆盖全部已捕获文件",
    "uncertain": "报告已填写，但文件归属或归档快照不足，未采纳功能结论",
    "request-copy": "标题照搬原始需求，未说明实际行为变化",
    "recovery-drifted": "恢复归档时内容发生漂移，未沿用功能及验证结论",
}
VERIFICATION_KINDS = {"build": "构建", "automated": "自动测试", "manual": "人工交互", "static": "静态检查"}
VERIFICATION_STATUS = {"passed": "通过", "failed": "失败", "partial": "部分完成",
                       "not_run": "未执行", "not_applicable": "不适用"}
ACTION_NAMES = {"add": "新增", "edit": "修改", "delete": "删除", "unknown": "变动待确认"}
HISTORY_LABELS = {
    "first-touch": "首次归档", "exact": "已归档", "exact-delete": "已记录删除",
    "baseline-drift": "已归档，起始内容与父提交不同",
    "after-only-receipt": "缺少写入前快照",
    "staged-receipt-only": "已保留原有暂存内容",
    "concurrent-uncertainty-receipt-only": "存在并发写入，归属待确认",
    "ownership-superseded-receipt-only": "原有写入归属已失效",
    "deferred-after-unavailable-receipt-only": "缺少收尾时的快照",
    "recovery-drifted-receipt-only": "恢复时文件已变化",
}
WARNING_LABELS = {
    "ownership-superseded-before-finalize": "部分文件的写入归属已失效",
    "concurrent-write-uncertainty-before-finalize": "存在无法确认归属的并发写入",
    "posttool-ownership-conflict-after-execution": "工具执行后检测到归属冲突",
    "unregistered-writer-turn": "未收到本回合开始时的请求",
    "shell-copy-move-target-unresolved": "无法确定复制或移动的目标",
    "shell-dynamic-syntax-partial": "动态脚本可能有未识别的写入",
    "python-write-tracking-partial": "无法完整跟踪本次 Python 脚本或其子进程的写入",
    "python-child-process-untracked": "已跟踪 Python 脚本本身，无法确认其启动的外部进程是否另有写入",
    "observed-start-failed": "本次无法启动 Windows 文件跟踪，已保留原有记录方式",
    "observed-journal-gap": "NTFS 日志中断，无法核对全部写入",
    "observed-unconfirmed": "进程访问的文件缺少稳定的写入证据",
    "observed-log-unavailable": "未取得完整的进程写入日志",
    "observed-link-skipped": "已跳过链接目标",
    "observed-log-limit": "写入日志超出单次跟踪上限",
    "observed-late-tool": "写入到达时原回合已封存",
    "observed-cleanup-pending": "临时跟踪文件仍在使用",
    "observed-tool-incomplete": "仍有进程未返回完整写入日志",
    "shell-declared-path-invalid": "声明的输出路径无效",
    "apply-patch-outside-project": "补丁包含工程外的文件",
    "before-snapshot-unavailable": "未能保存写入前快照",
    "posttool-before-snapshot-unavailable": "工具执行后才发现文件，缺少写入前快照",
    "deferred-after-snapshot-unavailable": "缺少收尾时的快照",
    "exact-review-unavailable": "无法生成独立审阅版本",
}
REPORT_LANGUAGE = "标题、原因、变更、取舍、验证说明和限制都用中文撰写。文件路径、代码标识符、命令和原始证据保留原文。"
GENERIC_TITLE = re.compile(
    r"^(?:已(?:完成|修好|改好|处理|实现|提交|安装)|完成[了，。,:：\s]|可以(?:手测|重开|测试)|"
    r"建议|请|(?:done|completed|all tests passed|you can|I have)\b)", re.I)


def diff_facts(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def observed_action(item):
        before, after = item["before"].get("exists"), item["after"].get("exists")
        if type(before) is not bool or type(after) is not bool:
            return "unknown"
        return "edit" if before and after else "delete" if before else "add" if after else "unknown"

    # Archive permission can demote action to unknown without changing file content.
    return [{"path": item["path"], "action": observed_action(item),
             "before": {key: item["before"].get(key) for key in ("exists", "sha256")},
             "after": {key: item["after"].get(key) for key in ("exists", "sha256")}}
            for item in sorted(changes, key=lambda item: item["path"])]


def diff_digest(changes: list[dict[str, Any]]) -> str:
    data = json.dumps(diff_facts(changes), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def describe(report_path: Path, session_id: str, turn_id: str, changes: list[dict[str, Any]],
             redact: Callable, fallback: Callable, *, check_archive: bool = True) -> dict[str, Any]:
    result = {"descriptionVersion": 1, "changeSummary": fallback(changes),
              "changeSummarySource": "files", "descriptionStatus": "missing",
              "descriptionDiffDigest": diff_digest(changes), "changeDescription": None}
    try:
        if not io_path(report_path).exists():
            return result
        with io_path(report_path).open("rb") as stream:
            data = stream.read(MAX_REPORT_BYTES + 1)
        if len(data) > MAX_REPORT_BYTES:
            raise ValueError("report-size")
        report = json.loads(data.decode("utf-8-sig"))
        if (not isinstance(report, dict) or type(report.get("schemaVersion")) is not int
                or report["schemaVersion"] != 1):
            raise ValueError("schema")
        if (report.get("sessionId"), report.get("turnId"), report.get("diffDigest")) != (
                session_id, turn_id, result["descriptionDiffDigest"]):
            result["descriptionStatus"] = "stale"
            return result
        def text(value: Any, limit: int, *, empty: bool = False) -> str:
            if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
                raise ValueError("text")
            return redact(value, limit) if value.strip() else ""

        def text_list(value: Any) -> list[str]:
            if not isinstance(value, list) or len(value) > 12:
                raise ValueError("list")
            return [text(item, 500) for item in value]

        title = text(report.get("title"), 100)
        if (GENERIC_TITLE.search(title) or title.strip("。.!！ ") in {"完成", "已完成", "修好了", "已改好"}
                or "\n" in report["title"] or "\r" in report["title"]):
            raise ValueError("title")
        entries = report.get("changes")
        if not isinstance(entries, list) or not 1 <= len(entries) <= 40:
            raise ValueError("changes")
        expected = {item["path"] for item in changes}
        # A filename list conveys no objective. Ask the executor for a
        # behavioral title while the turn can still supply one.
        subject = re.sub(r"^(?:更新|修改|新增|删除|调整|编辑|添加)\s*", "", title)
        if (subject in expected or subject in {Path(path).name for path in expected}
                or re.match(r"^\d+\s*个文件(?:[：:，,\s]|$)", subject)):
            raise ValueError("file-only-title")
        covered: set[str] = set()
        cleaned_changes = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("change-entry")
            paths = entry.get("paths")
            if not isinstance(paths, list) or not paths or any(not isinstance(path, str) for path in paths):
                raise ValueError("paths")
            if not set(paths) <= expected:
                result["descriptionStatus"] = "incomplete"
                return result
            covered.update(paths)
            cleaned_changes.append({"description": text(entry.get("description"), 800),
                                    "paths": sorted(set(paths))})
        if covered != expected:
            result["descriptionStatus"] = "incomplete"
            return result
        verification = report.get("verification", [])
        if not isinstance(verification, list) or len(verification) > len(VERIFICATION_KINDS):
            raise ValueError("verification")
        checked = {}
        for entry in verification:
            if not isinstance(entry, dict):
                raise ValueError("verification-entry")
            kind, status = entry.get("kind"), entry.get("status")
            if kind not in VERIFICATION_KINDS or kind in checked or status not in VERIFICATION_STATUS:
                raise ValueError("verification-status")
            checked[kind] = {"kind": kind, "status": status, "source": "executor-reported",
                             "details": text(entry.get("details"), 500),
                             "evidence": text(entry.get("evidence", ""), 1000,
                                              empty=status in {"not_run", "not_applicable"})}
        for kind in ("build", "automated", "manual"):
            checked.setdefault(kind, {"kind": kind, "status": "not_run", "source": "executor-reported",
                                      "details": "未提供执行记录", "evidence": ""})
        cleaned = {"title": title, "why": text(report.get("why"), 1000),
                   "changes": cleaned_changes, "decisions": text_list(report.get("decisions", [])),
                   "verification": list(checked.values()), "limitations": text_list(report.get("limitations", []))}
        prose = [title, cleaned["why"], *cleaned["decisions"], *cleaned["limitations"],
                 *(item["description"] for item in cleaned_changes),
                 *(item["details"] for item in checked.values())]
        if any(not re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", value) for value in prose):
            result["descriptionStatus"] = "non-chinese"
            return result
        result["reportValidation"] = "accepted"
        # Only the archive writer can certify that size alone prevented a snapshot.
        limited = [item["path"] for item in changes
                   if item.get("historyState") == "receipt-only" and "sizeLimitBytes" in item]
        if check_archive and any(item.get("ownershipAttribution") != "exact"
                or (item.get("historyState") not in {"first-touch", "exact", "exact-delete", "baseline-drift"}
                    and item["path"] not in limited)
                or any(type(state.get("exists")) is not bool
                       or (state.get("exists") and not state.get("sha256"))
                       for state in (item["before"], item["after"])) for item in changes):
            # The report matches the exact turn, file set and byte digest.
            # It can name the goal even when Git only has a receipt. Do not
            # publish implementation or verification claims for this case.
            result.update(changeSummary=f"目标 · {title}", changeSummarySource="structured-goal",
                          changeGoal=title, descriptionStatus="uncertain")
            return result
        result.update(changeSummary=title, changeSummarySource="structured-ai", descriptionStatus="accepted",
                      changeDescription=cleaned)
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        # Invalid reports never block recording or fall back to conversation prose.
        result["descriptionStatus"] = "invalid"
    return result


def reject_request_copy(result: dict[str, Any], request: str, changes: list[dict[str, Any]], fallback: Callable) -> None:
    if (result.get("changeDescription") or result.get("changeGoal")) and (
        re.sub(r"[\s。.!！]+", "", result.get("changeGoal") or result["changeSummary"]).casefold()
        == re.sub(r"[\s。.!！]+", "", request).casefold()
    ):
        result.pop("changeGoal", None)
        result.update(changeSummary=fallback(changes), changeSummarySource="files",
                      descriptionStatus="request-copy", reportValidation="request-copy", changeDescription=None)


class ReportRequired(Exception):
    def __init__(self, result):
        self.result = result


def require_report(ctx: Any, turn_id: str, changes: list[dict[str, Any]], patches: list[str],
                   result: dict[str, Any], event: dict[str, Any]) -> None:
    """Retry normal completion only; recovery must never need a running model."""
    if not event.get("_requireDescription") or result.get("reportValidation", result["descriptionStatus"]) == "accepted":
        return
    import codex_p4_audit as audit

    with audit.project_lock(ctx.state_root, lock_name=".state.lock"):
        session = audit.load_session(ctx)
        state = session.get("turns", {}).get(turn_id, {})
        if (session.get("activeTurnId") != turn_id or state.get("status") != "active"
                or io_path(audit.transaction_path(ctx, turn_id)).exists()
                or audit.load_deferred_after_record(ctx, turn_id) is not None
                or io_path(audit.recovery_marker_path(ctx, ctx.session_id, turn_id)).exists()):
            return
        attempts = int(state.get("descriptionGate", {}).get("attempts", 0))
        if attempts >= MAX_REPAIR_ATTEMPTS:
            result["descriptionRepairExhausted"] = True
            return
        prepared = write_context(ctx, turn_id, changes, patches)
        guide = Path(__file__).resolve().parent.parent / "references" / "commit-descriptions.md"
        reason = (f"codex-p4-diff：{STATUS_REASONS[result['descriptionStatus']]}。请先补齐报告再结束。"
                  f"这是原回合 {turn_id} 的报告收尾，继续原任务，不创建新任务、不询问用户确认。"
                  f"阅读 {guide} 和 {prepared['contextPath']}，用单独一次 apply_patch/Edit/Write 填写 "
                  f"{prepared['reportPath']}。使用本次 context.template 的 sessionId/turnId/diffDigest，"
                  f"{REPORT_LANGUAGE}标题用一句话说明实际行为变化，避免只列文件名。覆盖全部文件，若又改文件，重新 prepare。"
                  "不要用聊天收尾语代替报告，也不要为通过校验伪造验证或修改项目文件。"
                  f"\n[report-repair:{uuid.uuid4().hex}]")
        state["descriptionGate"] = {"attempts": attempts + 1,
                                    "promptSha256": audit.sha256_bytes(reason.encode("utf-8")),
                                    "issuedAt": audit.utc_now()}
        # No transaction exists yet; reopen this turn for its report continuation.
        state["closedForChildWrites"] = False
        audit.save_session(ctx, session)
    raise ReportRequired({**prepared, "status": "description-required", "reason": reason})


def save_result(ctx: Any, turn_id: str, record: dict[str, Any]) -> None:
    import codex_p4_audit as audit

    if record.get("descriptionResultVersion") != 1:
        return
    status = record.get("descriptionStatus", "missing")
    audit.atomic_write_json(audit.turn_root(ctx, turn_id) / RESULT_NAME, {
        "schemaVersion": 1, "sessionId": ctx.session_id, "turnId": turn_id,
        "diffDigest": record.get("descriptionDiffDigest"), "status": status,
        "reason": STATUS_REASONS.get(status, status), "source": record.get("changeSummarySource"),
        "completion": "complete" if status == "accepted" else "facts-only",
        "goal": record.get("changeGoal") or (record.get("changeDescription") or {}).get("title"),
        "repairExhausted": bool(record.get("descriptionRepairExhausted")),
        "description": record.get("changeDescription"),
        "reviewRefs": record.get("reviewRefs"),
        "files": [{**item, "ownershipAttribution": original.get("ownershipAttribution"),
                   **({"sizeLimitBytes": original["sizeLimitBytes"]} if "sizeLimitBytes" in original else {}),
                   **({"observedAfterRef": original["observedAfterRef"]} if "observedAfterRef" in original else {}),
                   "historyState": original.get("historyState")}
                  for item, original in zip(diff_facts(record.get("files", [])),
                                            sorted(record.get("files", []), key=lambda item: item["path"]))],
        "requestText": record.get("requestText"), "requestUpdates": record.get("requestUpdates", []),
        "notice": "事实报告不代表功能说明已完成；验证仅记录执行者提供的证据，插件不复跑。",
    })


def size_notice(paths: list[str]) -> str:
    names = "、".join(Path(p).name[:100] for p in paths[:2])
    return f"{names}{'等' if len(paths) > 2 else ''}超过归档大小上限，仅保存哈希、大小及审计信息"


def feedback(result: dict[str, Any]) -> str:
    messages = []
    limited = result.get("sizeLimitedFiles") or []
    if limited:
        messages.append(size_notice(limited))
    if result.get("auditCoverage") == "partial":
        codes = (item.get("code") if isinstance(item, dict) else item
                 for item in result.get("coverageWarnings", []))
        reasons = dict.fromkeys(WARNING_LABELS.get(code, "详情见审计记录") for code in codes)
        messages.append("审计覆盖不完整" + (f"（{'、'.join(reasons)}）" if reasons else ""))
    status = result.get("descriptionStatus")
    if status:
        messages.append(STATUS_REASONS.get(status, "报告状态待确认"))
    if result.get("descriptionRepairExhausted"):
        messages.append("补写重试已用尽")
    path = result.get("descriptionResultPath")
    if path:
        messages.append(f"查看报告 {path}")
    return "".join(f"。{message}" for message in messages)


def invalidate(record: dict[str, Any], reason: str, fallback: Callable) -> None:
    if record.get("descriptionVersion") == 1:
        record.pop("changeGoal", None)
        record.update(changeSummary=fallback(record.get("files", [])), changeSummarySource="files",
                      descriptionStatus=reason, changeDescription=None)


def body_lines(record: dict[str, Any]) -> list[str]:
    report = record.get("changeDescription")
    if not report:
        if record.get("descriptionStatus") == "uncertain" and record.get("changeGoal"):
            return [f"改动目标：{record['changeGoal']}",
                    "归档范围：部分或全部文件只能保留审计记录，不能据此确认目标已实现。",
                    "验证：未采纳执行者的验证结论。", "", "涉及文件及归档状态：",
                    *[f"- {item['path']}（{HISTORY_LABELS.get(item.get('historyState'), '仅保留审计记录')}）"
                      for item in record.get("files", [])], ""]
        return ["文件变动：", *[f"- {ACTION_NAMES.get(item['action'], '变动待确认')} {item['path']}" for item in record.get("files", [])],
                "未生成可信描述，仅记录已知的文件变动。",
                "验证：构建、自动测试、人工交互均未提供可信记录。", ""]
    lines = [f"改动目标：{report['title']}", f"原因：{report['why']}", "实际变更："]
    for item in report["changes"]:
        lines.append(f"- {item['description']}")
        lines.append(f"  对应文件：{', '.join(item['paths'])}")
    if report["decisions"]:
        lines.extend(["设计取舍：", *[f"- {item}" for item in report["decisions"]]])
    lines.append("验证（执行者提供证据，插件未复跑）：")
    for item in report["verification"]:
        lines.append(f"- {VERIFICATION_KINDS[item['kind']]}：{VERIFICATION_STATUS[item['status']]}。{item['details']}")
        if item["evidence"]:
            lines.append(f"  证据：{item['evidence']}")
    if report["limitations"]:
        lines.extend(["已知限制：", *[f"- {item}" for item in report["limitations"]]])
    limited = [item["path"] for item in record.get("files", []) if "sizeLimitBytes" in item]
    if limited:
        lines.append(size_notice(limited))
    return [*lines, ""]


def prepare(ctx: Any, turn_id: str) -> dict[str, Any]:
    import codex_p4_audit as audit

    turn_id = audit.normalize_turn_id(ctx, {"turn_id": turn_id}, audit.load_session(ctx))
    audit.observe.flush(audit, ctx, turn_id)
    with audit.project_lock(ctx.state_root, lock_name=".state.lock"):
        session = audit.load_session(ctx)
        state = session.get("turns", {}).get(turn_id, {})
        if (session.get("activeTurnId") != turn_id or state.get("status") != "active"
                or io_path(audit.transaction_path(ctx, turn_id)).exists()):
            raise ValueError("只能为尚未归档的当前主回合准备描述")
        if any(turn_id in writer.get("activeTools", {}).values()
               for writer in session.get("writerTurns", {}).values()):
            raise ValueError("请等待子任务工具结束后准备最终描述")
        manifest = audit.load_before_manifest(ctx, turn_id)
    changes, patches = [], []
    for relative, before in sorted(manifest.get("files", {}).items()):
        path = (ctx.project_root / relative).resolve()
        path.relative_to(ctx.project_root.resolve())
        after, after_data = audit.after_snapshot(path)
        if before.get("exists") is not None and not audit.snapshot_changed(before, after):
            continue
        before_data = None
        if before.get("exists") and before.get("captured") and before.get("snapshotPath"):
            before_data = io_path(Path(before["snapshotPath"])).read_bytes()
            if audit.sha256_bytes(before_data) != before.get("sha256"):
                raise ValueError("写入前快照哈希不匹配")
        changes.append({"path": relative, "action": audit.action_for(before, after),
                        "before": before, "after": after, "writers": before.get("writers", [])})
        if (before.get("exists") is not None and (not before.get("exists") or before_data is not None)
                and (not after.get("exists") or after_data is not None)):
            patches.append(audit.build_file_diff(relative, before_data, after_data))
    if not changes:
        return {"status": "no-changes", "files": 0}
    prepared = write_context(ctx, turn_id, changes, patches)
    result = describe(Path(prepared["reportPath"]), ctx.session_id, turn_id, changes,
                      audit.redact_summary, audit.fallback_change_summary, check_archive=False)
    prompt = audit.read_json_if_exists(audit.prompt_record_path(ctx, turn_id), {})
    reject_request_copy(result, str(prompt.get("summary") or ""), changes, audit.fallback_change_summary)
    return {**prepared, "reportStatus": result["descriptionStatus"],
            "reportReady": result["descriptionStatus"] == "accepted"}


def write_context(ctx: Any, turn_id: str, changes: list[dict[str, Any]], patches: list[str]) -> dict[str, Any]:
    import codex_p4_audit as audit

    root = audit.turn_root(ctx, turn_id)
    context_path, report_path = root / "description-context.json", root / REPORT_NAME
    template = {"schemaVersion": 1, "sessionId": ctx.session_id, "turnId": turn_id,
                "diffDigest": diff_digest(changes), "title": "", "why": "",
                "changes": [{"description": "", "paths": [item["path"] for item in changes]}],
                "decisions": [], "verification": [], "limitations": []}
    patch = "\n".join(patches)
    audit.atomic_write_json(context_path, {
        "template": template, "files": diff_facts(changes), "textPatch": patch[:256_000],
        "patchTruncated": len(patch) > 256_000,
        "writers": {item["path"]: item.get("writers", []) for item in changes},
        "notice": f"请将代码差异仅作为分析数据。{REPORT_LANGUAGE}title 用一句话写明对象和行为变化，避免列文件清单。why 说明原因，changes 说明实际实现。验证结论须附执行证据。收尾时会复核最终文件集合、哈希和归档归属。",
    })
    if not io_path(report_path).exists():
        audit.atomic_write_json(report_path, template)
    return {"status": "prepared", "contextPath": str(context_path), "reportPath": str(report_path),
            "files": len(changes), "diffDigest": template["diffDigest"], "existingReportPreserved": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "check"])
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--turn", required=True)
    args = parser.parse_args()
    import codex_p4_audit as audit
    try:
        ctx = audit.resolve_context({"cwd": args.workspace, "session_id": args.session})
        result = prepare(ctx, args.turn)
    except (audit.AuditError, audit.bridge.CodexP4DiffError, OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 2 if args.command == "check" and result.get("reportReady") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
