"""Hold the readiness register to what it cites (docs/READINESS.md).

    python3 scripts/readiness_check.py [PROJECT_ROOT]

Each check is a way the register once said more than it could back:

- every repository file the register cites in backticks (under ``docs/``,
  ``scripts/``, ``tests/``, ``src/`` or ``.github/``) exists;
- every ``round N`` of mutation testing it cites is recorded in the mutation
  document it cites, as a ``Round N`` heading or an ``N:`` table row;
- the release log (section 5) has a row for the version in ``pyproject.toml``,
  so a release cannot be cut without recording its gate status;
- the "Last reviewed ... at release X" line of the header does not cite a
  release older than the newest row of the release log, so a release cannot be
  logged while the header still says the register was reviewed at the one before;
- the release log is ordered by date, newest first, and no row says "pending tag"
  for a version whose tag exists in the local repository (``git tag``).

Exit 0 when the register holds, 1 and one line per problem on stderr when not,
2 when git cannot be asked (missing, timed out, not a repository) or the repository
has no tag at all (a shallow clone), since the stale check could not fire. Git is asked
only when a row says "pending tag". It uses only the standard library.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

REGISTER = Path("docs") / "READINESS.md"
_CITED = re.compile(r"`((?:docs|scripts|tests|src|\.github)/[^`\s]+)`")
_ROUND = re.compile(r"\bround (\d+)\b", re.IGNORECASE)
_MUTATION_DOC = re.compile(r"docs/audits/[\w.-]*mutation[\w.-]*\.md")
_REVIEWED = re.compile(r"^Last reviewed:.*$", re.MULTILINE)
_REVIEWED_AT = re.compile(r"\bat release v?(\d+(?:\.\d+)*)")
_LOG_ROW = re.compile(r"^\|[^|\n]*\|\s*v(\d+(?:\.\d+)*)\s*\|", re.MULTILINE)
_LOG_ROWS = re.compile(r"^\|([^|\n]*)\|\s*v(\d+(?:\.\d+)*)\s*\|(.*)$", re.MULTILINE)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PENDING_TAG = re.compile(r"pending tag", re.IGNORECASE)
_GIT_TIMEOUT_SECONDS = 10
_LOG_HEADING = re.compile(r"^#+ .*release log", re.IGNORECASE | re.MULTILINE)
# Characters that make a citation a pattern or a template, not a path.
_NOT_A_PATH = set("*<>{}[]")


def _cited_files(text: str) -> list[str]:
    paths = []
    for cited in _CITED.findall(text):
        path = cited.split("::", 1)[0].rstrip(".,;:)")
        if not _NOT_A_PATH.intersection(path) and Path(path).suffix:
            paths.append(path)
    return sorted(set(paths))


def _release_log(text: str) -> str | None:
    heading = _LOG_HEADING.search(text)
    if not heading:
        return None
    rest = text[heading.end() :]
    following = re.search(r"^#+ ", rest, re.MULTILINE)
    return rest[: following.start()] if following else rest


def check(root: Path) -> list[str]:
    """The problems found in the register of the project at ``root``."""
    text = (root / REGISTER).read_text(encoding="utf-8")
    problems = []
    for path in _cited_files(text):
        if not (root / path).is_file():
            problems.append(f"{REGISTER} cites {path}, which does not exist")
    problems.extend(_missing_rounds(root, text))
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    log = _release_log(text)
    if log is None:
        problems.append(f"{REGISTER} has no release log section")
    elif not re.search(rf"^\|[^|\n]*\|\s*v{re.escape(version)}\s*\|", log, re.MULTILINE):
        problems.append(f"the release log of {REGISTER} has no row for v{version} (pyproject.toml)")
    if log is not None:
        problems.extend(_stale_header(text, log))
        problems.extend(_log_order(log))
        problems.extend(_stale_pending(root, log))
    return problems


def _log_order(log: str) -> list[str]:
    """Dates must not increase going down the log (newest first)."""
    problems = []
    previous: tuple[str, str] | None = None
    for cell, version, _rest in _LOG_ROWS.findall(log):
        date = cell.strip()
        if not _DATE.fullmatch(date):
            problems.append(
                f"the release log of {REGISTER} has no YYYY-MM-DD date on row v{version}"
            )
            continue
        if previous and date > previous[0]:
            problems.append(
                f"the release log of {REGISTER} is out of date order: v{version} ({date}) "
                f"is listed after v{previous[1]} ({previous[0]}), newest first expected"
            )
        previous = (date, version)
    return problems


def _local_tags(root: Path) -> set[str]:
    """The tags of the repository at ``root``; raises when git cannot say."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "tag", "--list"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"git is not available to list tags: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"git tag timed out after {_GIT_TIMEOUT_SECONDS} s") from error
    if done.returncode != 0:
        raise RuntimeError(
            f"git tag failed in {root} (exit {done.returncode}): {done.stderr.strip()}"
        )
    return set(done.stdout.split())


def _stale_pending(root: Path, log: str) -> list[str]:
    """A row that still says "pending tag" for a version already tagged is stale."""
    pending = [v for _cell, v, rest in _LOG_ROWS.findall(log) if _PENDING_TAG.search(rest)]
    if not pending:
        return []
    tags = _local_tags(root)
    if not tags:
        raise RuntimeError(
            f"the repository at {root} has no tag at all while the release log has "
            f'"pending tag" rows; a shallow clone hides tags (fetch with full depth or tags)'
        )
    return [
        f'the release log of {REGISTER} says "pending tag" on row v{version}, '
        f"but the tag v{version} exists"
        for version in pending
        if f"v{version}" in tags
    ]


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _stale_header(text: str, log: str) -> list[str]:
    """The header's review line must cite the newest release of the log."""
    reviewed = _REVIEWED.search(text)
    rows = _LOG_ROW.findall(log)
    if not reviewed or not rows:
        return []
    cited = _REVIEWED_AT.search(reviewed.group(0))
    if not cited:
        return [f'the "Last reviewed" line in the header of {REGISTER} cites no "at release X"']
    latest = max(rows, key=_version_key)
    if _version_key(cited.group(1)) < _version_key(latest):
        return [
            f"the header of {REGISTER} says it was last reviewed at release {cited.group(1)}, "
            f"older than the latest release log row v{latest}"
        ]
    return []


def _missing_rounds(root: Path, text: str) -> list[str]:
    problems = []
    for line in text.splitlines():
        docs = [d for d in _MUTATION_DOC.findall(line) if (root / d).is_file()]
        if not docs:
            continue
        recorded = "\n".join((root / d).read_text(encoding="utf-8") for d in docs)
        for number in _ROUND.findall(line):
            found = re.search(
                rf"^(?:#+ +Round {number}\b|\|\s*{number}:)", recorded, re.MULTILINE | re.IGNORECASE
            )
            if not found:
                names = ", ".join(docs)
                problems.append(
                    f"{REGISTER} cites mutation round {number}, which {names} does not record"
                )
    return problems


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        print("readiness_check: usage: readiness_check.py [PROJECT_ROOT]", file=sys.stderr)
        return 2
    root = Path(argv[0]) if argv else Path(__file__).resolve().parents[1]
    try:
        problems = check(root)
    except RuntimeError as error:
        print(f"readiness_check: {error}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"readiness_check: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
