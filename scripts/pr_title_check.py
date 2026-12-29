"""Check that a pull request title starts with a conventional commit prefix.

    PR_TITLE='fix(journal): close the window' python3 scripts/pr_title_check.py

The title comes from the environment, never from the command line or a shell
expansion, so a title with quotes or a ``$(...)`` cannot run anything. Exit 0
when the title is accepted, 1 when it is not, 2 when no title was given. It
uses only the standard library: the workflow runs it with the runner's own
``python3``.
"""

from __future__ import annotations

import os
import re
import sys

TYPES = ("feat", "fix", "test", "docs", "refactor", "chore", "build", "ci", "perf", "revert")
MAX_LENGTH = 100
_TITLE = re.compile(rf"(?:{'|'.join(TYPES)})(?:\([a-z0-9._/-]+\))?!?: \S.*")


def problem(title: str) -> str | None:
    """Why ``title`` is refused, or None when it is accepted."""
    if len(title) > MAX_LENGTH:
        return f"the title is {len(title)} characters long, at most {MAX_LENGTH} are allowed"
    if not _TITLE.fullmatch(title):
        return (
            "the title must be a conventional commit: "
            f"<{'|'.join(TYPES)}>[(scope)][!]: <summary>, "
            "for example 'fix(journal): close the window'"
        )
    return None


def main(environ: dict[str, str]) -> int:
    title = environ.get("PR_TITLE")
    if title is None:
        print("pr_title_check: set PR_TITLE to the pull request title", file=sys.stderr)
        return 2
    reason = problem(title)
    if reason:
        print(f"pr_title_check: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
