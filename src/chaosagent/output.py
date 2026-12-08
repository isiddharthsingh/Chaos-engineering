"""Writing a result to the file an operator asked for with ``--output``.

By the time there is something to write, the work it describes is done: a run
has its verdict, a plan has cost a model call. A path that cannot be written
must therefore be an error message, never a traceback that takes the result
(and the run's exit code) down with it.
"""

from __future__ import annotations

import sys
from pathlib import Path


def write_text_file(path: Path, text: str) -> str | None:
    """Write ``text`` to ``path``. None on success, else why it failed."""
    try:
        path.write_text(text)
    except OSError as exc:
        return f"could not write {path}: {exc.strerror or exc}"
    return None


def write_report(path: Path, text: str, *, what: str = "report") -> bool:
    """Write a run's ``--output`` file and say so; on failure say why on stderr
    and return False. The report itself has already been printed."""
    problem = write_text_file(path, text)
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return False
    print(f"{what} written to {path}")
    return True
