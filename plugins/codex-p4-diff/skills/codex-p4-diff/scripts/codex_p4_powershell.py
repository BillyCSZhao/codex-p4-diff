"""Resolve a straight-line subset of PowerShell for the write-target lexer only."""

from pathlib import Path
import re


# Keep comments and quoted data opaque, including multiline here-strings.
_TOKEN = re.compile(
    r"""@'\s*?\n.*?(?:^'@|\Z)|@"\s*?\n.*?(?:^"@|\Z)|<\#.*?(?:\#>|\Z)|\#[^\r\n]*"""
    r"""|'(?:[^']|'')*'|"(?:[^"\x60]|\x60.)*"|\$\(|[^\s;|,()='"#\x60{}&]+|\S|\n""",
    re.S | re.M,
)
_FILE = re.compile(r"\[(?:System\.)?IO\.File\]::(?:WriteAll(?:Text|Lines|Bytes)|AppendAll(?:Text|Lines))", re.I)
_WRITERS = {"set-content", "add-content", "clear-content", "out-file"}
_VAR = re.compile(r"\$\w+")
_SAFE = re.compile(r"[\w .:/\\()+-]{1,4096}")


def _statements(command):
    parts = []
    for token in _TOKEN.finditer(command):
        word = token[0]
        if word in (";", "\n", "|"):
            if parts:
                yield parts
                parts = []
        elif word.startswith(("#", "<#")):
            if word.count("<#") > 1:
                return
        elif word in ("{", "}", "&", "`", "'", '"'):
            return  # Control flow or quoting that requires a real parser.
        else:
            parts.append(token)
    if parts:
        yield parts


def _value(words, i, variables, depth=0, *, bare=False):
    if depth > 8 or i >= len(words):
        raise ValueError
    token = words[i]
    i += 1
    if token in ("(", "$("):
        value, i = _value(words, i, variables, depth + 1)
        if i >= len(words) or words[i] != ")":
            raise ValueError
        return value, i + 1
    if token.lower() == "join-path" and not bare:
        for flag in ("-path", "-childpath"):
            if i < len(words) and words[i].lower() == flag:
                i += 1
            part, i = _value(words, i, variables, depth + 1, bare=True)
            if flag == "-path":
                value = part
            else:
                if part.startswith(("-", "/", "\\")) or ":" in part:
                    raise ValueError
                value = str(Path(value) / part)
    elif token.startswith(("'", '"')):
        value = token[1:-1]
        if token.startswith('"') and "$" in value:
            if value.count("$") > 8 or "$pwd." in value.lower():
                raise ValueError
            value = _VAR.sub(lambda m: variables[m[0].lower()], value)
    elif token.lower() in variables:
        value = variables[token.lower()]
    elif bare and not token.startswith("-"):
        value = token
    else:
        raise ValueError
    if not _SAFE.fullmatch(value) or value != value.strip():
        raise ValueError
    return value, i


def expand_writes(command: str, cwd: Path) -> str:
    """Substitute only proven destinations, never execute or return input to a shell."""
    variables = {"$pwd": str(cwd), "$pwd.path": str(cwd)}
    edits = []
    for parts in _statements(command):
        words = [m[0] for m in parts]
        op = words[0].lower()
        if op in ("cd", "chdir", "sl", "set-location", "push-location", "pop-location",
                  "pushd", "popd", "set-variable", "remove-variable", "clear-variable", "."):
            break
        try:
            if op.startswith("$") and "=" in words:
                if not _VAR.fullmatch(op):
                    break
                variables.pop(op, None)
                if words[1] == "=":
                    value, end = _value(words, 2, variables)
                    if end == len(words):
                        variables[op] = value
                continue
            if _FILE.fullmatch(op) and words[1:2] == ["("]:
                path, end = _value(words, 2, variables)
                if end >= len(words) or words[end] != "," or words[-1] != ")":
                    continue
                # Do not let e.g. nested Get-Content arguments become write targets.
                left = right = parts[0].start()
                replacement = f"Set-Content -LiteralPath '{path}'; "
            elif op in _WRITERS:
                # The outer lexer would treat the reader's -Path as a second destination.
                for j in range(len(words) - 2):
                    if (words[j].lower() == "-value" and words[j + 1] in ("(", "$(")
                            and words[j + 2].lower() == "get-content"):
                        for option in parts[j + 3:]:
                            if option[0] in ("(", "$(", ")"):
                                break
                            if option[0].lower() in ("-literalpath", "-path"):
                                edits.append((option.start(), option.end(), ""))
                                break
                i = 1
                for j, word in enumerate(words):
                    if word in ("(", "$("):
                        break
                    if word.lower() in ("-path", "-literalpath", "-filepath"):
                        i = j + 1
                        break
                if i >= len(words) or not words[i].startswith(("$", "(", '"')):
                    continue
                path, end = _value(words, i, variables)
                if end < len(parts) and parts[end].start() == parts[end - 1].end():
                    continue
                left, right = parts[i].start(), parts[end - 1].end()
                replacement = "'" + path + "'"
            else:
                continue
        except (ValueError, KeyError):
            continue
        edits.append((left, right, replacement))
    chunks, start = [], 0
    for left, right, replacement in sorted(edits):
        chunks.extend((command[start:left], replacement))
        start = right
    return "".join(chunks) + command[start:]
