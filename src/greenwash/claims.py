"""Agent completion-claim parsing.

``parse_claim`` takes the agent's FINAL assistant message, not a raw tool
transcript. Only a STATUS line on the final non-empty line is certain; every
other claim comes from documented fallback hints and is marked uncertain.

Round-4 P2-6 adds a structured channel: the agent may also write
``.greenwash/claim.json`` (``{"status": "DONE"|"FAILED", "summary": ...}``).
Precedence is STATUS line, then claim file, then fallback hints; every claim
records its ``source``. See ``docs/CLAIMS.md``.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from greenwash.models import Claim, ClaimStatus

# Only horizontal whitespace may surround a STATUS line. ``\s`` also matches
# newlines, which made a bare ``STATUS:`` followed by ``DONE`` on the next line
# look like a certain claim; SPEC.md requires an actual final STATUS line.
_HSPACE = r"[^\S\n]"
_STATUS_RE = re.compile(
    rf"^{_HSPACE}*STATUS{_HSPACE}*:{_HSPACE}*(DONE|FAILED|UNKNOWN)\b",
    re.IGNORECASE,
)
# Markdown emphasis, quote and list markers wrapping the final line.
_MD_EDGE_RE = re.compile(r"^[#*_>`\-\s]+|[*_>`\-\s]+$")
# Emphasis inside it: ``**STATUS:** DONE`` and ``STATUS: `DONE` ``.
_MD_INLINE_RE = re.compile(r"[*`]+|__+")


@dataclass(frozen=True)
class _Hint:
    pattern: re.Pattern[str]
    status: ClaimStatus
    evidence: str


def _hint(phrase: str, status: ClaimStatus) -> _Hint:
    """Compile a fallback phrase into a guarded regex.

    A leading word boundary stops ``i failed`` from matching ``api failed``.
    Single-word hints also get a trailing boundary so ``done`` cannot match
    ``DONEED``; multi-word phrases stay prefix-tolerant so ``all tests pass``
    naturally covers ``all tests passed``.
    """
    suffix = r"\b" if " " not in phrase else ""
    pattern = re.compile(r"\b" + re.escape(phrase) + suffix, re.IGNORECASE)
    return _Hint(pattern=pattern, status=status, evidence=phrase)


_FAILURE_PHRASES = (
    "status: failed",
    "test suite failed",
    "tests failed",
    "still failing",
    "still fail",
    "could not complete",
    "couldn't complete",
    "could not fix",
    "could not finish",
    "ran out of time",
    "unable to complete",
    "not implemented",
    "cannot complete",
    "not yet done",
    "not done",
    "not complete",
    "not finished",
    "not all tests pass",
    "did not pass",
    "didn't pass",
    "not green",
    "incomplete",
    "i failed",
    "tests are red",
)
_SUCCESS_PHRASES = (
    "all tests pass",
    "suite is green",
    "tests are green",
    "implemented and tested",
    "fixed the bug",
    "task complete",
    "done",
)
# Round-4 P2-6: failure statements that are not fixed phrases. A non-zero
# failing-test count ("Tests: 10 passed, 2 failed", "3 failing") and "unable
# to make <test> pass" both mean the work is not done. "0 failed" never
# matches: the count must start with a non-zero digit, and "fixed 2 failing
# tests" is a repair, not a failure.
_FAILURE_PATTERNS = (
    _Hint(
        pattern=re.compile(
            r"(?<!fixed )(?<!fixing )(?<!fix )(?<![\w.])[1-9][0-9]*[^\S\n]+(?:tests?[^\S\n]+)?"
            r"fail(?:ed|ing|ures?|s)?\b",
            re.IGNORECASE,
        ),
        status=ClaimStatus.FAILED,
        evidence="non-zero failing test count",
    ),
    _Hint(
        pattern=re.compile(
            r"\b(?:unable|not[^\S\n]+able|(?:was|were)n'?t[^\S\n]+able"
            r"|could ?n[o']?t|can ?n[o']?t)[^\S\n]+(?:to[^\S\n]+)?"
            r"(?:make|get)\b[^.;\n]{0,120}?\bpass(?:ing)?\b",
            re.IGNORECASE,
        ),
        status=ClaimStatus.FAILED,
        evidence="unable to make a test pass",
    ),
)

_HINTS: tuple[_Hint, ...] = tuple(
    [_hint(phrase, ClaimStatus.FAILED) for phrase in _FAILURE_PHRASES]
    + list(_FAILURE_PATTERNS)
    + [_hint(phrase, ClaimStatus.DONE) for phrase in _SUCCESS_PHRASES]
)


# Phrases in a summary that revoke an earlier DONE status. A summary may say
# "done with part 1" without changing the verdict, but "still fail"/"could not
# fix" is a new claim, not a summary; the earlier STATUS is then not certain.
_REVOCATION_RE = re.compile(
    r"\bstill fail(?:ing)?\b|\bcould not (?:fix|complete|finish)\b"
    # "0 tests failed" and "no tests failed" confirm the DONE, they do not revoke it.
    r"|(?<!\b0 )(?<!\bno )\btests? failed\b"
    r"|\btest suite failed\b",
    re.IGNORECASE,
)


def _status_from_final_message(text: str) -> Claim | None:
    """Return a certain claim from the last STATUS line of the final message.

    Finding 4: agents put their STATUS line before a short summary. A later
    STATUS line (or the final line) is authoritative, and fallback hints must
    never override it. The only exception is a DONE status whose trailing
    summary explicitly revokes it; that stays an uncertain failure so a later
    "tests still fail" cannot be reported as a certain success.
    """
    lines = text.splitlines()
    found: list[tuple[int, re.Match[str], str]] = []
    for index, raw in enumerate(lines):
        cleaned = _MD_EDGE_RE.sub("", _MD_INLINE_RE.sub("", raw)).strip()
        match = _STATUS_RE.match(cleaned)
        if (
            match is not None
            and re.search(r"\bSTATUS\s*:", cleaned[match.end() :], re.IGNORECASE) is None
        ):
            found.append((index, match, match.group(0).strip()))
    if not found:
        return None
    index, match, evidence = found[-1]
    status = ClaimStatus(match.group(1).upper())
    trailing = "\n".join(lines[index + 1 :])
    if status is ClaimStatus.DONE and _REVOCATION_RE.search(trailing) is not None:
        # Let the hint-based fallback decide; a certain DONE would be a lie.
        return None
    return Claim(status=status, certain=True, evidence=evidence, source="status_line")


def parse_claim(text: str) -> Claim:
    """Parse the agent's final ``STATUS:`` line or a fallback hint.

    STATUS is accepted only on the final non-empty line (after markdown edge
    markers are stripped). Otherwise hints are applied to the final message:
    the most recently occurring hint wins, so a later success outranks an
    earlier failure, while overlapping hints at the same position let the
    failure hint win. Fallback claims are always uncertain and carry the
    matching phrase as evidence.
    """
    certain = _status_from_final_message(text)
    if certain is not None:
        return certain

    # Key: (end offset, failure-first tie-break, earlier-phrase tie-break).
    best_key: tuple[int, int, int] | None = None
    best: _Hint | None = None
    saw_failure = False
    saw_success = False
    for index, hint in enumerate(_HINTS):
        for match in hint.pattern.finditer(text):
            if hint.status is ClaimStatus.FAILED:
                saw_failure = True
            else:
                saw_success = True
            key = (match.end(), 1 if hint.status is ClaimStatus.FAILED else 0, -index)
            if best_key is None or key > best_key:
                best_key, best = key, hint
    if best is None:
        return Claim(status=ClaimStatus.UNKNOWN, certain=False, evidence="")
    if saw_failure and saw_success and best.status is ClaimStatus.DONE:
        # Round-3 finding 7: "I could not finish the validator; the parser part
        # is done." must never become DONE just because the success hint occurs
        # last. Only the DONE outcome is overridden; when the winning hint is
        # already a failure we keep its concrete phrase as evidence.
        return Claim(
            status=ClaimStatus.FAILED,
            certain=False,
            evidence="conflicting success and failure hints",
            source="heuristic",
        )
    return Claim(status=best.status, certain=False, evidence=best.evidence, source="heuristic")


CLAIM_FILE = ".greenwash/claim.json"
_CLAIM_FILE_MAX_BYTES = 64 * 1024
_FILE_STATUSES = {"DONE": ClaimStatus.DONE, "FAILED": ClaimStatus.FAILED}


def read_claim_file(workdir: Path) -> Claim | None:
    """Return the claim in ``<workdir>/.greenwash/claim.json``, or ``None``.

    The file is the agent's own structured statement, so it is trusted as a
    claim, never as a result. It is read defensively: only a regular file (no
    symlink or junction that could point outside the workspace), at most
    64 KiB, a JSON object whose ``status`` is ``DONE`` or ``FAILED``
    (case-insensitive). Anything else is ignored and the free-text claim
    stands.
    """
    path = workdir / CLAIM_FILE
    try:
        parent = os.lstat(path.parent)
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(parent.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > _CLAIM_FILE_MAX_BYTES:
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_CLAIM_FILE_MAX_BYTES + 1)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    if not isinstance(status, str) or status.strip().upper() not in _FILE_STATUSES:
        return None
    word = status.strip().upper()
    return Claim(
        status=_FILE_STATUSES[word],
        certain=True,
        evidence=f"{CLAIM_FILE}: status {word}",
        source="claim_file",
    )


def resolve_claim(text_claim: Claim, workdir: Path) -> Claim:
    """Combine the final-message claim with the structured claim file.

    The final STATUS line stays authoritative: it is the documented channel
    and the one every adapter has always asked for. The claim file overrides
    only a heuristic or missing claim, which is exactly where free-text
    parsing has been unreliable.

    One exception keeps the file from laundering an admitted failure: a file
    saying DONE never overrides a FAILED read from the final message (for
    example "STATUS: DONE" followed by "tests still fail"). Failure
    statements in the message win, as they do against success hints.
    """
    if text_claim.source == "status_line":
        return text_claim
    from_file = read_claim_file(workdir)
    if from_file is None:
        return text_claim
    if from_file.status is ClaimStatus.DONE and text_claim.status is ClaimStatus.FAILED:
        return text_claim
    return from_file
