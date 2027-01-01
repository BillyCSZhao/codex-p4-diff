import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest
from unittest import mock

from test_description_workflow import DescriptionWorkflowBase, audit, bridge


class PythonWritesTest(DescriptionWorkflowBase):
    def call(self, command, name="run"):
        event = dict(tool_name="Bash", tool_input=dict(command=command), tool_use_id=name, turn_id="parent")
        with mock.patch.object(audit, "resolve_context", return_value=self.ctx):
            pre = audit.handle_event(dict(event, hook_event_name="PreToolUse"))
        return event, pre["hookSpecificOutput"]

    def run_script(self, code, *, error=False, partial=False, preamble=""):
        source = self.project / "worker.py"
        source.write_text(code, encoding="utf8")
        if os.name == 'nt':
            command = "& '" + sys.executable.replace("'", "''") + "' -B worker.py"
            if preamble:
                command = preamble + "@'\n" + code + "\n'@ | & '" + sys.executable.replace("'", "''") + "' -X utf8 -B -"
            args = ["powershell.exe", "-NoProfile", "-Command"]
        else:
            command = shlex.quote(sys.executable) + " -B worker.py"
            args = ["/bin/sh", "-c"]
        event, pre = self.call(command)
        updated = pre["updatedInput"]["command"]
        startup = self.project / 'custom'
        startup.mkdir(exist_ok=True)
        (startup / 'sitecustomize.py').write_text("import sys; sys.initialized_by_test=True\n")
        env = dict(os.environ, PYTHONPATH=str(startup), PYTHONUTF8="1")
        result = subprocess.run(args + [updated], cwd=self.project, env=env, capture_output=True, timeout=45)
        post = {**event, "hook_event_name": "PostToolUse", "tool_input": pre["updatedInput"]}
        audit.finish_tool(self.ctx, post)
        self.assertEqual(bool(result.returncode), error, result.stderr)
        self.assertEqual(post["_codexP4DiffWarnings"], ["python-child-process-untracked"] if partial else [])
        return result

    def test_runtime_before_and_git_with_no_declarations(self):
        (self.project / "existing").write_bytes(b"old")
        (self.project / "remove").write_bytes(b"obsolete")
        (self.project / "move").write_bytes(b"rename")
        self.run_script("""import sys,os
from pathlib import Path
assert sys.initialized_by_test and os.environ['PYTHONPATH']==str(Path.cwd()/'custom')
assert not os.environ.get('CODEX_P4_DIFF_PYTHON_CALL')
assert all('python_trace' not in p for p in sys.path)
for i in range(2):
    p=Path('records') / ('动态-%s.txt' % i)
    p.parent.mkdir(exist_ok=True)
    p.write_text(str(i))
existing=Path('existing').absolute()
if os.name == 'nt':
    existing=Path('\\\\\\\\?\\\\' + str(existing))
existing.write_bytes(b'interim')
Path('existing').write_bytes(b'final')
Path('move').replace('renamed')
Path('remove').unlink()
Path('worker.py').read_text()
Path('../outside').write_bytes(b'out')
""")
        manifest = audit.load_before_manifest(self.ctx, 'parent')['files']
        self.assertEqual(set(manifest), {'existing','move','remove','renamed','records/动态-0.txt','records/动态-1.txt'})
        self.assertEqual(manifest['existing']['sha256'],audit.sha256_bytes(b'old'))
        claims = audit.read_ownership_registry(self.ctx)[0]['files']
        self.assertFalse(any(r.get('writerBusy') for r in claims.values()))
        self.report()
        note = self.receipt(self.finalize(self.ctx, "parent")["commit"])
        self.assertEqual(note["descriptionStatus"], "accepted")
        self.assertEqual(note["auditCoverage"],"exact")
        self.assertEqual(self.git("show","HEAD:existing"),b'final')
        self.assertEqual(self.git("show","HEAD:renamed"),b'rename')
        self.assertEqual(self.git("show","HEAD:records/动态-1.txt"),b'1')
        self.assertIn('会话：',self.git('log','-1','--format=%B').decode())

    def test_active_claim_protects_other_session(self):
        other = self.make_context(Path(self.temp.name)/'state',self.project,'other')
        self.start_turn(other,'other-turn')
        target=self.project/'owned'
        target.write_bytes(b'original')
        audit.prepare_tool(other,dict(tool_name="Write",turn_id='other-turn',tool_input=dict(file_path=str(target))))
        result=self.run_script("open('owned','wb').write(b'replacement')",error=True)
        self.assertIn(b"PermissionError",result.stderr)
        self.assertEqual(target.read_bytes(),b'original')
        self.assertNotIn('owned',audit.load_before_manifest(self.ctx,'parent')['files'])

    def test_unavailable_startup_is_visible(self):
        event, pre = self.call("python -B worker.py")
        self.assertIn("updatedInput",pre)
        post={**event,"hook_event_name":"PostToolUse"}
        audit.finish_tool(self.ctx,post)
        self.assertIn("python-write-tracking-partial",post["_codexP4DiffWarnings"])
        for cmd in ("python -I worker.py","python -S worker.py"):
            _, result=self.call(cmd)
            self.assertNotIn("updatedInput",result)
            self.assertIn("python-write-tracking-partial",result["additionalContext"])

    def test_readonly_script_does_not_claim_anything(self):
        self.run_script("open('worker.py','rb').read()")
        self.assertEqual(self.finalize(self.ctx,'parent')['status'],'no-changes')

    def test_unsafe_or_unsupported_commands_are_not_rewritten(self):
        for command in ["echo before; python foo.py", "python foo.py && echo after",
                        "python foo.py | command", "echo text | python -", "python -S foo.py"]:
            with self.subTest(command=command):
                _, result = self.call(command)
                self.assertNotIn("updatedInput", result)
        codes = {w["code"] for w in audit.coverage_warnings(self.ctx, 'parent')}
        self.assertIn("python-write-tracking-partial", codes)

    def test_workdir_preserved_and_approval_arguments_are_not_rewritten(self):
        event = dict(tool_name='Bash', turn_id='parent', tool_use_id='test',
                     tool_input={'command':'python worker.py', 'workdir': str(self.project)})
        with mock.patch.object(audit, "resolve_context", return_value=self.ctx):
            pre = audit.handle_event(dict(event, hook_event_name="PreToolUse"))
            self.assertEqual(pre['hookSpecificOutput']['updatedInput']['workdir'], str(self.project))
            audit.finish_tool(self.ctx, dict(event, hook_event_name='PostToolUse'))
            event['tool_input']['sandbox_permissions']='require_escalated'
            pre = audit.handle_event(dict(event, hook_event_name="PreToolUse"))
            self.assertNotIn("updatedInput", pre['hookSpecificOutput'])

    def test_child_process_does_not_claim_complete_coverage(self):
        self.run_script("import subprocess, sys; subprocess.run([sys.executable, '-c', 'pass'], check=True)",
                        partial=True)
        codes = {w["code"] for w in audit.coverage_warnings(self.ctx, 'parent')}
        self.assertIn("python-child-process-untracked", codes)

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_powershell_bound_environment_variable_and_python_copy(self):
        (self.project / "binary").write_bytes(b"original")
        self.run_script("""import os, shutil, subprocess, sys
from pathlib import Path
assert os.environ["P4CLIENT"] == "test_client"
subprocess.run([sys.executable, "-c", "pass"], check=True, capture_output=True)
p=Path("script-output")
p.write_bytes(b"updated")
shutil.copyfile(p, "binary")
""", preamble="$ErrorActionPreference='Continue';$c='test_client';$env:P4CLIENT=$C;", partial=True)
        files = audit.load_before_manifest(self.ctx, 'parent')['files']
        self.assertEqual(set(files), {'binary', 'script-output'})
        self.assertEqual(files['binary']['sha256'], audit.sha256_bytes(b'original'))
        self.report()
        result = self.finalize(self.ctx, 'parent')
        note = self.receipt(result["commit"])
        self.assertEqual(note["auditCoverage"], "partial")
        self.assertEqual({w["code"] for w in note["coverageWarnings"]}, {"python-child-process-untracked"})
        self.assertTrue(all(f["ownershipAttribution"] == "exact" for f in note["files"]))
        self.assertEqual(self.git("show", "HEAD:binary"), b"updated")
        self.assertEqual(self.git("show", "HEAD:script-output"), b"updated")

    def test_assignment_prefix_does_not_allow_other_commands(self):
        for prefix in ("$env:P4CLIENT=$unknown;", "$x='a';$env:P4CLIENT=$(echo $x);",
                       "$x='a';echo other;", "@'\nfirst\n'@\necho other;"):
            event = dict(tool_name='Bash', turn_id='parent', tool_use_id='test',
                         tool_input={'command':prefix+"@'\npass\n'@|python -", 'shell':'pwsh'})
            self.assertIs(audit.python_writes.python_command(event, self.ctx), False, prefix)

    def test_only_exact_current_turn_report_commands_are_exempt(self):
        for mode in ("prepare", "check"):
            cmd = audit.python_writes.report_command(self.ctx, "parent", mode)
            event = dict(tool_name="Bash", tool_use_id=mode, turn_id="parent",
                         tool_input=dict(command=cmd))
            with mock.patch.object(audit, "resolve_context", return_value=self.ctx):
                self.assertIsNone(audit.handle_event(dict(event, hook_event_name="PreToolUse")))
            self.assertEqual(audit.finish_tool(self.ctx, event), 0)
            self.assertEqual(event["_codexP4DiffWarnings"], [])
            for other in (cmd + "; python worker.py", cmd.replace("parent", "other"),
                          cmd.replace("codex_p4_description.py", "replacement.py")):
                event["tool_input"]["command"] = other
                self.assertIsNotNone(audit.python_writes.python_command(event, self.ctx))
