"""Per-command Python write tracking. No global Python or shell configuration."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import threading
import time

from codex_p4_diff import io_path, ordinary_path

_PYTHON = re.compile(r"""(?im)(?:^|[;|&])[ \t]*(?:&[ \t]*)?(?:["'](?:[^'"\n]*[\\/])?|(?:[^\s"';&|]*[\\/])?)(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?["']?[ \t]+([^\n]*)""")
_KEY = "CODEX_P4_DIFF_PYTHON_CALL"
_PS_ASSIGNMENT = re.compile(
    r"""\s*\$((?i:env:)?\w+)\s*=\s*(?:'[^'\r\n]*'|"((?:[^"$\x60\r\n]|\$\w+(?![\w:]))*)"|\d+|\$(\w+))[ \t]*[\r\n;]\s*"""
)


def _skip_assignments(text):
    # Interpolation is safe only for simple names bound earlier in this command.
    known = set()
    pos = 0
    while match := _PS_ASSIGNMENT.match(text, pos):
        names = [match[3]] if match[3] else re.findall(r"\$(\w+)", match[2] or "")
        if any(name.casefold() not in known for name in names):
            break
        known.add(match[1].casefold())
        pos = match.end()
    return text[pos:]


def report_command(ctx, turn_id, mode="prepare"):
    script = Path(__file__).with_name("codex_p4_description.py")
    return (f'python -X utf8 -B "{script}" {mode} --workspace "{ctx.project_root}" '
            f'--session "{ctx.session_id}" --turn "{turn_id}"')


def python_command(event, ctx=None):
    if event.get("tool_name") not in {"Bash", "exec_command", "shell_command"}:
        return None
    inputs = event.get("tool_input") or {}
    cmd = str(inputs.get("command") or inputs.get("cmd") or "")
    # The exact report command only updates plugin State. Don't instrument its
    # own read-only P4/Git subprocesses or exempt a larger command around it.
    if (ctx is not None and event.get("turn_id") and "codex_p4_description.py" in cmd
            and not re.search(r"[$\x60\r\n]", cmd)
            and any(cmd == report_command(ctx, event["turn_id"], mode) for mode in ("prepare", "check"))):
        return None
    match = _PYTHON.search(cmd)
    if not match:
        return None
    shell = Path(str(inputs.get("shell") or "")).stem.lower()
    ps = shell in ("powershell", "pwsh") or (os.name == "nt" and shell not in ("sh", "bash", "zsh"))
    # Only a direct Python invocation or a single literal stdin pipeline.
    # Never authorize a larger command containing a Python-looking substring.
    lead = cmd[:match.start()].strip()
    lead = re.sub(r"(?m)^#[^\n]*(?:\n|$)", "", lead).strip() if lead.startswith("#") else lead
    if ps:
        lead = _skip_assignments(lead)
    tail = cmd[match.end():].strip()
    if ps and cmd[match.start()] == "|":
        end = re.search(r"(?m)^'@", lead)
        if not lead.startswith(("@'\n", "@'\r\n")) or not end:
            return False
        lead = lead[end.end():].strip()
    if not ps and tail:
        heredoc = re.search(r"""<<\s*['"]?(\w+)['"]?\s*$""", match[1])
        if heredoc and tail.splitlines()[-1] == heredoc[1] and heredoc[1] not in tail.splitlines()[:-1]:
            tail = ""
    args = re.sub(r"""'(?:[^']|'')*'|\x22[^\x22$\x60]*\x22""", "", match[1])
    env_check = cmd.upper() if ps else cmd
    # Don't change commands with explicit approval parameters, interpreter
    # isolation, custom startup settings, or an unknown host input shape.
    if (not event.get("tool_use_id") or not event.get("turn_id")
            or event.get("tool_name") != "Bash" or not inputs.get("command")
            or set(inputs) - {"command", "shell", "workdir", "cwd", "timeout_ms", "timeout"}
            or lead or tail or re.search(r"[;&|$\x60]", args)
            or (shell and shell not in {"bash", "sh", "zsh", "pwsh", "powershell"})
            or re.search(r"(?:^|\s)-[a-zA-Z]*[ISE](?:\s|$)", match[1])
            or "PYTHONPATH" in env_check or _KEY in env_check or _KEY in os.environ
            or (ps and re.search(r"(?im)^\s*(?:#requires|using\s|param\s*\()", cmd))):
        return False
    return cmd, ps


def ticket(ctx, event):
    identity = [ctx.session_id, event.get("turn_id"), event.get("agent_id"), event.get("tool_use_id")]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]
    return io_path(ctx.state_root / "python-calls" / (key + ".json"))


def begin(ctx, event, command):
    import codex_p4_audit as audit

    cmd, ps = command
    path = ticket(ctx, event)
    root = Path(__file__).resolve().parent / "python_trace"
    if not (root / "sitecustomize.py").is_file() or os.pathsep in str(root):
        raise OSError("Python 记录组件不可用")
    data = dict(session=ctx.session_id, turn=event["_codexP4DiffAuditTurnId"],
                writer=event["_codexP4DiffWriter"], call=event["tool_use_id"],
                project=str(ctx.project_root), history=str(ctx.history_root), status="pending")
    audit.atomic_write_json(path, data)
    if ps:
        prefix = ("$env:" + _KEY + "='" + str(path).replace("'", "''") + "'\n"
                  "$env:PYTHONPATH='" + str(root).replace("'", "''") + "' + "
                  "$(if ($env:PYTHONPATH) { [IO.Path]::PathSeparator.ToString() + $env:PYTHONPATH })\n")
    else:
        prefix = ("export " + _KEY + "=" + shlex.quote(str(path)) + "\n"
                  "export PYTHONPATH=" + shlex.quote(str(root)) + '${PYTHONPATH:+":$PYTHONPATH"}\n')
    return prefix + cmd


def close(ctx, event, warnings):
    if not event.get("tool_use_id") or event.get("tool_name") != "Bash":
        return False
    path = ticket(ctx, event)
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_bytes())
        if data.get("status") == "child":
            warnings.append("python-child-process-untracked")
        elif data.get("status") != "started":
            warnings.append("python-write-tracking-partial")
        path.unlink()
    except (OSError, ValueError):
        warnings.append("python-write-tracking-partial")
    return True


def ubt_outputs(audit, ctx, executable, args):
    """Read explicit project outputs before a direct UBT action build. No tree scan."""
    def checked(value):
        if isinstance(value, str):
            path = Path(ordinary_path(value))
            if path.is_relative_to(ctx.project_root):
                return audit.declared_shell_output(ctx, path.relative_to(ctx.project_root).as_posix())

    try:
        # Windows passes a list2cmdline string and often no separate executable.
        if isinstance(args, str):
            if "unrealbuildtool" not in args.lower():
                return
            args = [a.strip('"') for a in shlex.split(args, posix=False)]
        if not args or any(Path(os.fsdecode(x)).name.lower() not in {"unrealbuildtool.exe", "unrealbuildtool"}
                           for x in (executable or args[0], args[0])):
            return
        opts = {k.lower(): v for k, _, v in (os.fsdecode(a).partition("=") for a in args[1:])}
        source = checked(opts.get("-actions"))
        if opts.get("-mode", "").lower() != "execute" or not source or source.suffix.lower() != ".json":
            return
        with io_path(source).open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return
        actions = json.loads(raw)["Actions"]
        if not isinstance(actions, list):
            return
        log = checked(opts.get("-log"))
        if log and log.suffix.lower() == ".log":
            for suffix in (".log", ".json", ".uba"):
                if target := checked(str(log.with_suffix(suffix))):
                    yield target
            if os.name == "nt" and io_path(log).is_file():
                # EpicGames.Core Log.BackupLogFile uses the previous log's UTC creation second.
                stat = io_path(log).stat()
                created = getattr(stat, "st_birthtime_ns", stat.st_ctime_ns) // 1_000_000_000
                for offset in range(16):
                    stamp = time.strftime("%Y.%m.%d-%H.%M.%S", time.gmtime(created + offset))
                    backup = log.with_name(f"{log.stem}-backup-{stamp}{log.suffix}")
                    if not io_path(backup).exists():
                        if target := checked(str(backup)):
                            yield target
                        break
        count = 0
        for action in actions:
            items = action.get("ProducedItems") if isinstance(action, dict) else None
            if not isinstance(items, list):
                continue
            for item in items:
                count += 1
                if count > 512:
                    return
                if target := checked(item):
                    yield target
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return


def install(audit, ticket_path):
    """Called from the interpreter that will perform the write, before user code."""
    path = Path(ticket_path)
    data = json.loads(path.read_bytes())
    state = Path(ordinary_path(str(path.parent.parent)))
    session = data["session"]
    ctx = audit.AuditContext({}, Path(data["project"]), session, audit.bridge.HISTORY_BRANCH,
                             Path(data["history"]), state,
                             state / "sessions" / audit.bridge.sanitize_component(session, 80), "")
    turn, writer, call = data["turn"], data["writer"], data["call"]
    seen = set()
    local = threading.local()
    pid = os.getpid()

    def partial(reason="partial"):
        if data["status"] not in ("partial", reason) and path.is_file():
            data["status"] = reason
            try:
                audit.atomic_write_json(path, data)
            except OSError:
                pass

    def capture(target):
        if isinstance(target, int):
            partial()
            return
        target = Path(os.path.abspath(ordinary_path(os.fsdecode(target))))
        if not target.is_relative_to(ctx.project_root):
            return
        rel = target.relative_to(ctx.project_root)
        if (not rel.parts or ".git" in (p.casefold() for p in rel.parts)
                or audit.is_ignored_path(ctx, target) or io_path(target).is_dir()):
            return
        if ((len(seen) >= 512 and target not in seen) or any(audit.path_is_link_like(p) for p in
                (target, *target.parents) if p.is_relative_to(ctx.project_root))):
            partial()
            return
        if not path.is_file():
            return
        try:
            with audit.project_lock(state, lock_name=".state.lock", wait_seconds=audit.TOOL_LOCK_WAIT_SECONDS):
                current = audit.load_session(ctx)
                record = current["turns"].get(turn, {})
                if (not path.is_file() or record.get("status") != "active"
                        or record.get("closedForChildWrites") or io_path(audit.transaction_path(ctx, turn)).exists()):
                    partial()
                    return
                claim = audit.claim_paths(ctx, current, turn, [target], writer=writer,
                                          tool_use_id=call, tool_name="Python")
                if target in seen:
                    return
                generation = claim.generations[audit.relative_path(ctx, target)]
                audit.reserve_before_path_locked(ctx, turn, target, generation, writer=writer)
                audit.save_session(ctx, current)
            audit.capture_reserved_before_path(ctx, turn, target, generation)
            seen.add(target)
        except audit.OwnershipConflict:
            raise
        except Exception:
            partial()
            audit.write_uncertainty_markers(ctx, turn, [target])

    def observe(event, args):
        if event == "codex_p4_diff.ready" and args == (call,):
            local.inside = True
            try:
                if data["status"] == "pending":
                    data["status"] = "started"
                    audit.atomic_write_json(path, data)
            finally:
                local.inside = False
            return
        if event not in {"open", "os.rename", "os.remove", "os.truncate", "os.link",
                         "subprocess.Popen", "os.system", "os.spawn", "os.fork", "os.exec", "os.posix_spawn"}:
            return
        if getattr(local, "inside", False) or os.getpid() != pid:
            return
        local.inside = True
        try:
            if event == "open":
                if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                    return
                capture(args[0])
            elif event in {"os.rename", "os.link"}:
                if any(fd != -1 for fd in args[2:]) or os.path.isdir(args[0]):
                    partial()
                    return
                if event == "os.rename":
                    capture(args[0])
                capture(args[1])
            elif event == "os.truncate" or (event == "os.remove" and args[1] == -1):
                capture(args[0])
            elif event == "os.remove":
                partial()
            else:
                partial("child")
                if event == "subprocess.Popen":
                    for target in ubt_outputs(audit, ctx, *args[:2]):
                        capture(target)
        except audit.OwnershipConflict as exc:
            raise PermissionError(str(exc)) from exc
        except Exception:
            partial()
        finally:
            local.inside = False

    sys.addaudithook(observe)
    sys.audit("codex_p4_diff.ready", call)
