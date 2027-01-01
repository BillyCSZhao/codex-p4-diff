"""Scoped startup for a single Codex Python tool; never installed into site-packages."""
import os
import sys


def _start():
    ticket = os.environ.pop("CODEX_P4_DIFF_PYTHON_CALL", "")
    if not ticket:
        return
    here = os.path.dirname(os.path.abspath(__file__))
    first, sep, rest = os.environ.get("PYTHONPATH", "").partition(os.pathsep)
    if os.path.normcase(os.path.abspath(first)) != os.path.normcase(here):
        return
    if sep:
        os.environ["PYTHONPATH"] = rest
    else:
        os.environ.pop("PYTHONPATH", None)
    sys.path[:] = [p for p in sys.path if os.path.normcase(p) != os.path.normcase(here)]
    # A project or Python distribution can have its own startup module.
    current = sys.modules.pop("sitecustomize")
    try:
        __import__("sitecustomize")
    except ModuleNotFoundError as exc:
        if exc.name != "sitecustomize":
            raise
    finally:
        sys.modules.setdefault("sitecustomize", current)
    if sys.version_info < (3, 10):
        return
    scripts = os.path.dirname(here)
    sys.path.insert(0, scripts)
    previous = set(sys.modules)
    flag = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        import codex_p4_audit
        import codex_p4_python
        codex_p4_python.install(codex_p4_audit, ticket)
    except Exception:
        # The PostToolUse handler reports a missing startup acknowledgement.
        pass
    finally:
        sys.dont_write_bytecode = flag
        sys.path.remove(scripts)
        for name in set(sys.modules) - previous:
            if name.startswith("codex_p4_"):
                sys.modules.pop(name, None)


_start()
