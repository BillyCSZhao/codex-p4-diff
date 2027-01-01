from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "codex-p4-diff" / "scripts"))
import codex_p4_audit as audit
from codex_p4_powershell import expand_writes


class PowerShellWritesTest(unittest.TestCase):
    def targets(self, command):
        analysis = audit.analyze_shell_command(SimpleNamespace(project_root=ROOT), command, ROOT)
        return [p.relative_to(ROOT).as_posix() for p in analysis.paths]

    def test_ordered_join_and_subexpressions(self):
        cmd = ("$dir=Join-Path -Path $PWD -ChildPath '目录 A'; $f=Join-Path $dir 'a.txt'\n"
               "Set-Content -LiteralPath $F -Value x; "
               "$f = $(Join-Path $dir 'b.txt'); Add-Content $f y\n"
               "Get-Content source | Out-File -FilePath (Join-Path (Join-Path $pwd.Path 'out') 'c.csv')")
        self.assertEqual(self.targets(cmd), ["目录 A/a.txt", "目录 A/b.txt", "out/c.csv"])

    def test_dotnet_writes_never_claim_the_read_operand(self):
        for method in ("WriteAllText", "WriteAllBytes", "AppendAllText", "WriteAllLines", "AppendAllLines"):
            with self.subTest(method=method):
                cmd = ("Get-Content source; $dir='out'; "
                       f"[System.IO.File]::{method}(\"$dir/result\", (Get-Content -LiteralPath source)); "
                       "Set-Content static x")
                self.assertEqual(self.targets(cmd), ["out/result", "static"])

    def test_literals_comments_and_here_strings(self):
        fake = "[IO.File]::WriteAllText('fake', $data)"
        cmd = (f"# {fake}\n<#\n{fake}\n#>\nWrite-Output \"{fake}\"\n"
               f"$code=@'\n{fake}\n'@\n@\"\n{fake}\n\"@\n"
               "[IO.File]::WriteAllText($(Join-Path $PWD 'real'), $code)")
        self.assertEqual(self.targets(cmd), ["real"])

    def test_read_in_value_is_not_a_second_write(self):
        cmd = ("$dir='results'; Set-Content -LiteralPath (Join-Path $dir 'a.log') "
               "-Value $(Get-Content -Raw -LiteralPath source); Set-Content other done")
        self.assertEqual(self.targets(cmd), ["results/a.log", "other"])

    def test_unknowns_do_not_reuse_previous_target(self):
        self.assertEqual(self.targets("$d='v1+personal'; Add-Content (Join-Path $d 'log') body"), ["v1+personal/log"])
        self.assertEqual(self.targets("Add-Content $unknown body"), [])
        self.assertEqual(self.targets("Set-Content -Encoding utf8 $unknown body"), [])
        for rhs in ("Get-Content source", "$missing", "'part' + $unknown", "Join-Path $env:TEMP 'a'"):
            cmd = f"$p='old'; $p={rhs}; [IO.File]::WriteAllText($p, 'data')"
            self.assertEqual(expand_writes(cmd, ROOT), cmd)
        for cmd in ("[IO.File]::ReadAllText('read')", "[IO.File]::WriteAllBytes($out + '.bin', $data)",
                    "cd elsewhere; [IO.File]::WriteAllText('unknown', 'value')",
                    "Set-Content -Path $(Find-Path 'maybe') -Value 'content'"):
            self.assertEqual(expand_writes(cmd, ROOT), cmd)
