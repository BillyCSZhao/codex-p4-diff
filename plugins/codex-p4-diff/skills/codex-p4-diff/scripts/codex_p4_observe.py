"""Windows per-tool MSBuild file logs, cross-checked against NTFS changes.

No machine-wide collection. Only a writer's own logs can nominate paths.
The USN journal verifies changes by file ID; it cannot tell us the writer.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time

import codex_p4_diff as bridge
from codex_p4_diff import io_path, ordinary_path

LIMIT = 512
MAX_JOURNAL = 16 * 1024 * 1024
MAX_BASE = 384 * 1024 * 1024
CREATE, DELETE, RENAME = 0x100, 0x200, 0x3000
DATA = 7 | CREATE | DELETE | RENAME
_REPLAY = object()


class Journal:
    def __init__(self, root):
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.CreateFileW.restype = ctypes.c_void_p
        # The unprivileged API uses a directory handle, not a raw disk handle.
        self.handle = ctypes.c_void_p(self.k.CreateFileW(str(root), 0, 7, None, 3, 0x02000000, None))
        if self.handle.value == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.k.CloseHandle(self.handle)

    def control(self, code, payload=b"", size=128):
        buf = ctypes.create_string_buffer(size)
        used = ctypes.c_ulong()
        if not self.k.DeviceIoControl(self.handle, code, payload, len(payload), buf, size,
                                      ctypes.byref(used), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return buf.raw[:used.value]

    def cursor(self):
        return struct.unpack_from("<Qqq", self.control(0x900F4))

    def events(self, start, ids, parents):
        guid, low, end = self.cursor()
        pos = start[2]
        if guid != start[0] or not low <= pos <= end or end - pos > MAX_JOURNAL:
            raise ValueError("journal gap")
        while pos < end:
            data = self.control(0x903AB, struct.pack("<qIIQQQHH", pos, DATA, 0, 0, 0, guid, 2, 3), 65536)
            nxt, = struct.unpack_from("<q", data)
            if nxt <= pos:
                raise ValueError("journal stalled")
            i = 8
            while i < len(data):
                length, major = struct.unpack_from("<IH", data, i)
                if major not in (2, 3) or length < (60 if major == 2 else 76) or i + length > len(data):
                    raise ValueError("invalid USN record")
                n = 8 if major == 2 else 16
                fid = int.from_bytes(data[i+8:i+8+n], "little")
                parent = int.from_bytes(data[i+8+n:i+8+2*n], "little")
                if fid in ids or parent in parents:
                    usn, _, reason = struct.unpack_from("<qqI", data, i+8+2*n)
                    if usn < end:
                        yield fid, parent, usn, reason & DATA
                i += length
            pos = nxt


def tracker():
    if os.name == "nt":
        for var in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            if not os.environ.get(var):
                continue
            vs = Path(os.environ[var]) / "Microsoft Visual Studio"
            for edition in ("Community", "Professional", "Enterprise", "BuildTools"):
                folder = vs / "2022" / edition / "MSBuild/Current/Bin/amd64"
                if all((folder / name).is_file() for name in ("Tracker.exe", "FileTracker64.dll")):
                    return folder


def enabled(ctx):
    try:
        return os.name == "nt" and json.loads(io_path(ctx.state_root / "observe-writes.json").read_bytes()
                                              ).get("enabled") is True
    except (OSError, ValueError, AttributeError):
        return False


def eligible(ctx, event):
    if event.get("tool_name") != "Bash" or not event.get("turn_id") or not event.get("tool_use_id"):
        return False
    args = event.get("tool_input") or {}
    if (not isinstance(args.get("command"), str) or not args["command"].strip()
            or set(args) - {"command", "cwd", "workdir", "shell", "timeout", "timeout_ms"}
            or Path(str(args.get("shell") or "")).stem.lower() not in ("", "pwsh", "powershell")
            or not enabled(ctx)):
        return False
    from codex_p4_python import report_command
    return args["command"] not in (report_command(ctx, event["turn_id"], "prepare"),
                                   report_command(ctx, event["turn_id"], "check"))


def ticket(ctx, event):
    key = [ctx.session_id, event.get("turn_id"), event.get("agent_id"), event.get("tool_use_id")]
    return io_path(ctx.state_root / "observed-tools" / hashlib.sha256(json.dumps(key).encode()).hexdigest(), reserve=160)


def git(ctx, *args):
    return bridge.run_command([ctx.git_exe, "-C", str(ctx.history_root), *args], timeout_seconds=12).stdout


def candidates(ctx):
    # Stay proportional to known history and current opens, never walk an Unreal checkout.
    tree = git(ctx, "ls-tree", "-rz", "HEAD")
    files = {}
    for raw in tree.split(b"\0"):
        if raw:
            meta, path = raw.split(b"\t", 1)
            if meta.startswith(b"100"):
                files[path.decode("utf-8")] = meta.split()[2].decode()
    p4 = ctx.p4
    if p4.get("p4Exe") and p4.get("client") and Path(p4.get("clientRoot") or "") == ctx.project_root:
        prefix = "//" + p4["client"] + "/"
        rows = bridge.p4_tagged(p4["p4Exe"], ["opened", "-m", "4096"], cwd=ctx.project_root,
                                client=p4["client"], port=p4.get("p4Port"), user=p4.get("p4User"), check=False)
        for row in rows:
            name = row.get("clientFile", "")
            if name.startswith(prefix):
                files.setdefault(name[len(prefix):], "")
    return files


def stamp(st):
    return st.st_ino, st.st_size, st.st_mtime_ns


def baseline(audit, ctx, turn):
    folder = audit.turn_root(ctx, turn) / "observed-base"
    index = io_path(folder / "index.json")
    if index.exists():
        return
    with audit.project_lock(folder, lock_name="build.lock", wait_seconds=25):
        if index.exists():
            return
        with Journal(ctx.project_root) as journal:
            start = journal.cursor()
        files, total = {}, 0
        # One pack per turn for local bytes that differ from Git.
        pack = bytearray()
        deadline = time.monotonic() + 15
        for rel, oid in candidates(ctx).items():
            if total >= MAX_BASE or time.monotonic() >= deadline or len(files) >= 10000:
                break
            try:
                path = ctx.project_root / rel
                if (not path.is_relative_to(ctx.project_root) or ".." in path.parts
                        or ".git" in (part.lower() for part in Path(rel).parts)):
                    continue
                file = io_path(path)
                st = file.stat()
                if st.st_size > min(audit.capture_limit(path), MAX_BASE - total) or st.st_nlink != 1:
                    continue
                if Path(ordinary_path(str(file.resolve()))) != path or not file.is_file():
                    continue
                data = file.read_bytes()
                if stamp(st) != stamp(file.stat()) or len(data) != st.st_size:
                    continue
                total += len(data)
                digest = audit.sha256_bytes(data)
                # Reuse Git only when its actual bytes match the live workspace.
                offset = len(pack)
                if not oid or hashlib.new("sha1" if len(oid) == 40 else "sha256",
                        b"blob %d\0" % len(data) + data).hexdigest() != oid:
                    pack.extend(data)
                    oid = ""
                files[rel.casefold()] = [rel, st.st_ino, digest, oid, offset, len(data)]
            except (OSError, ValueError):
                continue
        if pack:
            audit.atomic_write_bytes(folder / "originals.bin", pack)
        audit.atomic_write_json(index, {"start": start, "files": files})


def before_bytes(audit, ctx, turn, rel, entry):
    _, _, digest, oid, offset, size = entry
    if not re.fullmatch("[0-9a-f]{64}", digest) or (oid and not re.fullmatch("[0-9a-f]{40,64}", oid)):
        raise ValueError("invalid baseline")
    root = audit.turn_root(ctx, turn)
    if oid:
        data = git(ctx, "cat-file", "blob", oid)
    else:
        if not 0 <= size <= MAX_BASE or not 0 <= offset <= MAX_BASE:
            raise ValueError("invalid snapshot range")
        with io_path(root / "observed-base" / "originals.bin").open("rb") as pack:
            pack.seek(offset)
            data = pack.read(size)
    if audit.sha256_bytes(data) != digest:
        raise ValueError("baseline changed")
    name = audit.sha256_bytes(rel.encode()) + ".bin"
    # Separate from pre-tool reservations. A late observation must never overwrite an older snapshot.
    path = root / "observed-blobs" / name
    audit.atomic_write_bytes(path, data)
    return dict(exists=True, size=len(data), sha256=digest, binary=audit.is_probably_binary(data),
                captured=True, snapshotPath=str(path))


def run_tracked(directory, tracker_exe, shell, encoded):
    # MSBuild omits long paths from its tlogs. FTK2009 reports accesses, including
    # reads, so the collector must still require a matching NTFS change.
    folder = io_path(Path(directory), reserve=100)
    tracker_path = Path(tracker_exe)
    args = [tracker_path, "/d", tracker_path.with_name("FileTracker64.dll"),
            "/i", directory, "/m", "/e", "/c", shell, "-NoLogo", "-NoProfile",
            "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded]
    seen = set()
    with subprocess.Popen(args, stderr=subprocess.PIPE) as process:
        for line in iter(lambda: process.stderr.readline(131072), b""):
            if line.startswith(b"FileTracker : error FTK2009:"):
                try:
                    match = re.search(r"(?:\\\\\?\\)?[A-Za-z]:\\.+", line.decode("utf-8").rstrip())
                    if match:
                        path = ordinary_path(match[0])
                        if path not in seen and len(seen) <= LIMIT:
                            with (folder / "long.access.1.tlog").open("a", encoding="utf-16") as log:
                                log.write(path + "\n")
                            seen.add(path)
                        if path in seen:
                            continue
                except (ValueError, OSError):
                    pass
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()
    try:
        project = json.loads((folder / "ticket.json").read_bytes())["project"]
        with Journal(project) as journal:
            (folder / "end.json").write_text(json.dumps(journal.cursor()), encoding="ascii")
    except (ValueError, OSError, KeyError, struct.error):
        pass  # The collector reports the gap without changing the command's exit code.
    return process.returncode


def wrap(folder, ms, command):
    def quote(s):
        if any(ch in str(s) for ch in "\u2018\u2019\u201a\u201b\x00"):
            raise ValueError("unsupported PowerShell delimiters")
        return "'" + str(s).replace("'", "''") + "'"
    if len(command.encode("utf-16le")) > 21000:
        raise ValueError("too long for a nested Windows command line")
    # Keep the command visible to the host. PowerShell handles quoting only after approval.
    return ("& " + quote(sys.executable) + " -B -E -s " + quote(Path(__file__).resolve())
            + " --run " + quote(ordinary_path(str(folder))) + " " + quote(ms / "Tracker.exe") + " "
            + "([Diagnostics.Process]::GetCurrentProcess().MainModule.FileName) "
            + "([Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(" + quote(command) + ")))\n"
            + "$trackerExit = $LASTEXITCODE\n"
            + "[IO.File]::WriteAllText(" + quote(ordinary_path(str(folder / "done"))) + ", [string]$trackerExit)\n"
            + "exit $trackerExit")


def begin(audit, ctx, event, command):
    ms = tracker()
    if not ms:
        raise OSError("MSBuild Tracker unavailable")
    turn = event["_codexP4DiffAuditTurnId"]
    baseline(audit, ctx, turn)
    folder = ticket(ctx, event)
    updated = wrap(folder, ms, command)
    with Journal(ctx.project_root) as journal:
        cursor = journal.cursor()
    folder.mkdir(parents=True)
    audit.atomic_write_json(folder/"ticket.json", dict(turn=turn, project=str(ctx.project_root), start=cursor, time=time.time(),
                            original=audit.sha256_bytes(event["tool_input"]["command"].encode()),
                            updated=audit.sha256_bytes(updated.encode())))
    pending = audit.turn_root(ctx, turn) / "observed-base" / (folder.name + ".pending")
    audit.atomic_write_json(pending, {k: event.get(k) for k in ("turn_id", "agent_id", "tool_use_id")})
    return updated


def running(ctx, event):
    if os.name != "nt" or event.get("tool_name") != "Bash" or not event.get("tool_use_id"):
        return False
    folder = ticket(ctx, event)
    return (folder / "ticket.json").is_file() and not (folder / "done").is_file()


def flush(audit, ctx, turn, *, stopping=False):
    # PostToolUse can arrive when a command yields, before its descendants finish.
    if os.name != "nt" or not turn:
        return
    folder = io_path(audit.turn_root(ctx, turn) / "observed-base", reserve=80)
    if not folder.is_dir() or audit.path_is_link_like(folder):
        return
    for pending in folder.glob("*.pending"):
        try:
            if audit.path_is_link_like(pending):
                raise ValueError("unexpected link")
            data = json.loads(pending.read_bytes())
            event = {k: data[k] for k in ("turn_id", "agent_id", "tool_use_id")}
            path = ticket(ctx, event)
            if pending.stem != path.name or audit.path_is_link_like(path):
                raise ValueError("invalid ticket")
            meta = json.loads((path / "ticket.json").read_bytes())
            if meta["turn"] != turn:
                raise ValueError("different turn")
            if (path / "done").is_file():
                audit.finish_tool(ctx, dict(event, tool_name="Bash", hook_event_name="PostToolUse",
                                            tool_input={}, _observedReplay=_REPLAY))
                continue
            if not stopping:
                continue
        except (KeyError, ValueError, OSError, TypeError):
            pass
        audit.record_coverage_warnings(ctx, audit.load_session(ctx), turn, {}, ["observed-tool-incomplete"])


def logged_paths(audit, ctx, folder, warnings=None):
    if warnings is None:
        warnings = []
    root = ctx.project_root
    paths = {}
    logged = False
    for log in folder.glob("*.tlog"):
        if audit.path_is_link_like(log):
            warnings.append("observed-link-skipped")
            continue
        logged = True
        if log.name != "long.access.1.tlog" and not re.search(r"\.(write|delete)\.\d+\.tlog$", log.name, re.I):
            continue
        try:
            if log.stat().st_size > 16 * 1024 * 1024:
                warnings.append("observed-log-limit")
                continue
            with log.open(encoding="utf-16") as stream:
                for raw in stream:
                    line = ordinary_path(raw.rstrip("\r\n"))
                    if not line.casefold().startswith((str(root) + os.sep).casefold()):
                        continue
                    rel = Path(line).relative_to(root).as_posix()
                    if rel.casefold() in paths:
                        continue
                    if len(paths) >= LIMIT:
                        warnings.append("observed-log-limit")
                        return paths
                    path = audit.declared_shell_output(ctx, rel)
                    if path:
                        resolved = Path(ordinary_path(str(io_path(path).resolve())))
                        if resolved.is_relative_to(root) and not audit.is_ignored_path(ctx, resolved):
                            paths[rel.casefold()] = resolved
        except (OSError, ValueError):
            warnings.append("observed-log-unavailable")
    if not logged:
        raise ValueError("missing tracking logs")
    return paths


def cleanup_call(audit, folder):
    # Never recurse through a log directory or remove anything except this call's own files.
    if audit.path_is_link_like(folder):
        return
    for file in folder.iterdir():
        if file.name in {"ticket.json", "done", "end.json"} or file.suffix.lower() == ".tlog":
            if file.is_file() and not audit.path_is_link_like(file):
                file.unlink()
    folder.rmdir()


def collect(audit, ctx, event, warnings):
    """Return {path: (proven before or None, final SHA or None)}, or None for unwrapped calls."""
    if os.name != "nt" or event.get("tool_name") != "Bash" or not event.get("tool_use_id"):
        return None
    folder = ticket(ctx, event)
    if not folder.is_dir() or audit.path_is_link_like(folder):
        return None
    results = {}
    turn = None
    try:
        meta = json.loads((folder/"ticket.json").read_bytes())
        turn = meta["turn"]
        command = event["tool_input"].get("command", "")
        if (event.get("_observedReplay") is not _REPLAY
                and audit.sha256_bytes(command.encode()) not in (meta["original"], meta["updated"])):
            raise ValueError("different command")
        event["_observerTurn"] = turn
        paths = logged_paths(audit, ctx, folder, warnings)
        if not paths:
            return {}
        base = json.loads(io_path(audit.turn_root(ctx, turn)/"observed-base"/"index.json").read_bytes())
        manifest = audit.load_before_manifest(ctx, turn)["files"]
        ids, targets, parents = set(), {}, {}
        for key, path in paths.items():
            entry = base["files"].get(key)
            file = io_path(path)
            st = file.stat() if file.is_file() else None
            if st and st.st_nlink != 1:
                warnings.append("observed-link-skipped")
                continue
            if entry:
                ids.add(entry[1])
                if not st:
                    path = ctx.project_root / entry[0]
            if st:
                ids.add(st.st_ino)
                parents[path] = io_path(path.parent).stat().st_ino
            targets[path] = (entry, st)
        earlier, later = set(), set()
        # A removal of another *known* original cannot be the replaced destination.
        originals = {entry[1] for entry, st in targets.values() if entry and not st}
        moved = set()
        during, displaced, arrivals = {}, {}, {}
        try:
            with Journal(ctx.project_root) as journal:
                end = json.loads((folder / "end.json").read_bytes())
                start = base["start"]
                if end[0] != meta["start"][0] or end[2] < meta["start"][2]:
                    raise ValueError("changed journal")
                if start[0] != end[0] or start[2] < end[1] or end[2] - start[2] > MAX_JOURNAL:
                    # An old turn can still prove fresh creations within this tool.
                    start = meta["start"]
                    earlier.update(row[1] for row, _ in targets.values() if row)
                    warnings.append("observed-journal-gap")
                for fid, parent, usn, reasons in journal.events(start, ids, set(parents.values())):
                    if usn >= end[2]:
                        later.add(fid)
                        continue
                    if usn < meta["start"][2]:
                        if fid in ids:
                            earlier.add(fid)
                    else:
                        if reasons & (DELETE | 0x1000):
                            if fid not in originals or fid in earlier or fid in moved:
                                displaced.setdefault(parent, set()).add(fid)
                            if reasons & 0x1000:
                                moved.add(fid)
                        if fid in ids:
                            during[fid] = during.get(fid, 0) | reasons
                            if reasons & (CREATE | 0x2000):
                                # Unprivileged USN masks names. A prior removal in
                                # the destination directory could be a replacement.
                                arrivals.setdefault((fid, parent), not (displaced.get(parent, set()) - {fid}))
        except (OSError, ValueError, struct.error):
            warnings.append("observed-journal-gap")
            earlier = ids
            during.clear()
        for path, (entry, st) in targets.items():
            rel = audit.relative_path(ctx, path)
            known = audit.manifest_file_key(manifest, rel) is not None
            file = io_path(path)
            flags = during.get(st.st_ino, 0) if st else 0
            previous = during.get(entry[1], 0) if entry else 0
            if (st and st.st_ino in later) or (entry and entry[1] in later):
                warnings.append("observed-unconfirmed")
                event.setdefault("_observedLatePaths", set()).add(rel)
                results[path] = None, None
                continue
            if not known and not (flags or previous):
                # An open for write isn't proof of a change. A missing path may also
                # have been a temporary file created and removed within the process.
                warnings.append("observed-unconfirmed")
                continue
            before = None
            if not known:
                if entry and entry[1] not in earlier and previous:
                    before = before_bytes(audit, ctx, turn, rel, entry)
                elif (not entry and st and flags & (CREATE | 0x2000)
                      and arrivals.get((st.st_ino, parents[path])) and st.st_ino not in earlier):
                    before = dict(exists=False, size=0, sha256=None, binary=False,
                                  captured=True, snapshotPath=None)
                if before:
                    before.update(path=rel, recordedAt=audit.utc_now(), recordedEpoch=meta["time"],
                                  observedBaseline=True)
            try:
                digest = audit.sha256_file(file) if st else None
                if st and stamp(file.stat()) != stamp(st):
                    raise OSError("changed during capture")
            except OSError:
                warnings.append("observed-unconfirmed")
                continue
            results[path] = before, digest
    except Exception:
        warnings.append("observed-log-unavailable")
    finally:
        try:
            cleanup_call(audit, folder)
            if turn:
                pending = audit.turn_root(ctx, turn) / "observed-base" / (folder.name + ".pending")
                io_path(pending).unlink(missing_ok=True)
        except OSError:
            warnings.append("observed-cleanup-pending")
    return results


def release_base(audit, ctx, turn):
    folder = io_path(audit.turn_root(ctx, turn)/"observed-base", reserve=80)
    try:
        if not folder.is_dir() or audit.path_is_link_like(folder):
            return
        for f in folder.iterdir():
            if f.name in {"index.json", "build.lock", "originals.bin"}:
                if f.is_file() and not audit.path_is_link_like(f):
                    f.unlink()
        folder.rmdir()
    except OSError:
        pass  # A concurrent observation may still hold the baseline.


def main():
    import argparse
    import codex_p4_audit as audit
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--enable", action="store_true")
    mode.add_argument("--disable", action="store_true")
    mode.add_argument("--status", action="store_true")
    args = parser.parse_args()
    project, context = bridge.resolve_project_p4_context(args.workspace.resolve())
    bridge.inspect_history_repo(context, project)
    path = io_path(bridge.storage_paths(context, project)["state"] / "observe-writes.json")
    ms = tracker()
    available = False
    if ms:
        try:
            with Journal(project) as journal:
                journal.cursor()
                list(journal.events(journal.cursor(), set(), set()))
            available = True
        except (OSError, ValueError, struct.error):
            pass
    if args.enable and not available:
        parser.error("Requires Windows, Visual Studio 2022 x64 MSBuild Tracker and a readable NTFS change journal")
    if args.enable or args.disable:
        audit.atomic_write_json(path, {"enabled": args.enable})
    active = path.is_file() and json.loads(path.read_bytes()).get("enabled") is True
    print(json.dumps(dict(project=str(project), enabled=active, available=available,
                          tracker=str(ms) if ms else None, config=str(path)), ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) == 6 and sys.argv[1] == "--run":
        raise SystemExit(run_tracked(*sys.argv[2:]))
    main()
