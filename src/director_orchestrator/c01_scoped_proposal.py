"""Lab-only C01 seam: one tool-free proposal becomes a path-scoped candidate, patch and digest.

Pure: nothing here runs, reads or writes outside memory. The capped Responses route
has tools off, so the model only proposes whole-file contents; this module checks
them against the frozen case's allowed paths and builds the exact candidate that a
separate sandboxed step tests. The test argv comes from the frozen case, never the model.
"""
from dataclasses import dataclass
import difflib
import hashlib
import json
import re
from types import MappingProxyType
from typing import Mapping, Sequence

MAX_FILES = 8
MAX_FILE_BYTES = 65536
C01_TEST_ARGV = ("python", "-m", "unittest", "discover", "-p", "test_*.py")
_PLAIN_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


class ProposalRefused(ValueError):
    """The proposal is outside the frozen case's scope; nothing was materialized."""


@dataclass(frozen=True)
class ScopedCandidate:
    files: Mapping[str, str]
    changed: tuple[str, ...]
    patch: str
    candidate_digest: str
    test_argv: tuple[str, ...]


def _text_files(files, what) -> dict[str, str]:
    if not isinstance(files, Mapping) or not 0 < len(files) <= MAX_FILES:
        raise ProposalRefused(f"{what} must be 1 to {MAX_FILES} files")
    for path, text in files.items():
        if type(path) is not str or not _PLAIN_PATH.fullmatch(path) or ".." in path:
            raise ProposalRefused(f"{what} names an unsupported path")
        if type(text) is not str or "\x00" in text or len(text.encode("utf-8")) > MAX_FILE_BYTES:
            raise ProposalRefused(f"{what} content is not bounded text")
    return dict(files)


MAX_OUTCOME_BYTES = MAX_FILES * MAX_FILE_BYTES + 4096


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ProposalRefused("proposal repeats a key")
    return dict(pairs)


def decode_proposal(result: Mapping, *, work: Mapping) -> dict:
    """The stock normalized Responses result carries the model text in `outcome`; it must be exactly
    one JSON object {"files": {path: text}} for this packet, or nothing is executed."""
    if (not isinstance(result, Mapping) or result.get("provider") != "openai" or result.get("status") != "SUCCEEDED"
            or any(result.get(k) != work.get(k) for k in ("task_id", "assignment_id", "idempotency_key"))):
        raise ProposalRefused("result is not this packet's successful OpenAI outcome")
    outcome = result.get("outcome")
    if type(outcome) is not str or len(outcome.encode("utf-8")) > MAX_OUTCOME_BYTES:
        raise ProposalRefused("outcome is not bounded text")
    try:
        proposal = json.loads(outcome, object_pairs_hook=_no_duplicates)
    except ValueError as exc:
        raise ProposalRefused("outcome is not exactly one JSON proposal") from exc
    if not isinstance(proposal, dict) or set(proposal) != {"files"} or not isinstance(proposal["files"], dict):
        raise ProposalRefused("proposal schema is closed: exactly {files: {path: text}}")
    return proposal


def candidate_digest(files: Mapping[str, str]) -> str:
    canonical = json.dumps(dict(sorted(files.items())), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def materialize(initial_files: Mapping[str, str], allowed_paths: Sequence[str], proposal: Mapping,
                test_argv: Sequence[str]) -> ScopedCandidate:
    """Apply whole-file replacements inside the allowed paths only; refuse anything else."""
    base = _text_files(initial_files, "initial state")
    allowed = frozenset(allowed_paths)
    if not allowed or any(type(p) is not str or not _PLAIN_PATH.fullmatch(p) for p in allowed):
        raise ProposalRefused("allowed paths are malformed")
    if tuple(test_argv) != C01_TEST_ARGV:
        raise ProposalRefused("test argv differs from the frozen C01 command")
    if not isinstance(proposal, Mapping) or set(proposal) != {"files"}:
        raise ProposalRefused("proposal must carry exactly one files mapping")
    replacements = _text_files(proposal["files"], "proposal")
    if not set(replacements) <= allowed:
        raise ProposalRefused("proposal touches a path outside the allowed scope")
    changed = tuple(sorted(p for p, text in replacements.items() if base.get(p) != text))
    if not changed:
        raise ProposalRefused("proposal changes nothing")
    files = base | replacements
    patch = "".join(
        line for path in changed for line in difflib.unified_diff(
            base.get(path, "").splitlines(keepends=True), files[path].splitlines(keepends=True),
            fromfile=f"a/{path}" if path in base else "/dev/null", tofile=f"b/{path}"))
    return ScopedCandidate(MappingProxyType(files), changed, patch, candidate_digest(files), C01_TEST_ARGV)
