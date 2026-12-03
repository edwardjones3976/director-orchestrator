"""Lab-only trusted C01 test runner interface: pinned sandbox command, receipt bound to the exact candidate.

The proposal's test file is model-authored code, so it runs only in a disposable
container started by a separately scoped trusted runner (outside the proposal and
the child). This module builds that exact command and accepts only a complete
receipt for these exact candidate bytes; anything else leaves the candidate held.
It starts nothing itself: with no runner configured, the step is held.
"""
from dataclasses import dataclass
import re
from typing import Protocol

from .c01_scoped_proposal import C01_TEST_ARGV, ScopedCandidate, candidate_digest

MAX_OUTPUT_BYTES = 65536
LIMITS = {"memory": "256m", "cpus": "1", "pids": "64", "scratch": "16m", "timeout_seconds": 60}
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


class RunnerHeld(RuntimeError):
    """No trustworthy test receipt exists; the candidate stays held and is not scored."""


@dataclass(frozen=True)
class TestReceipt:
    __test__ = False  # not a pytest class
    candidate_digest: str
    test_argv: tuple[str, ...]
    image_id: str
    status: str
    exit_code: int
    output_sha256: str
    output_bytes: int
    cleaned_up: bool


class TrustedRunner(Protocol):
    def run(self, candidate: ScopedCandidate, *, image_id: str) -> TestReceipt: ...


def sandbox_argv(image_id: str, candidate_dir: str, *, name: str = "c01-pin-check") -> tuple[str, ...]:
    """The exact container command: no network, unprivileged, read-only, bounded, nothing shared."""
    if type(image_id) is not str or not _IMAGE.fullmatch(image_id):
        raise RunnerHeld("sandbox image is not pinned by ID")
    if type(candidate_dir) is not str or not candidate_dir or any(c in candidate_dir for c in ",=\x00\n"):
        raise RunnerHeld("candidate copy path is not a plain directory")
    if type(name) is not str or not re.fullmatch(r"c01-[0-9a-z-]{1,40}", name):
        raise RunnerHeld("container name is not an owned c01 name")
    return (
        "docker", "run", "--rm", "--name", name, "--log-driver", "none", "--pull", "never",
        "--network", "none", "--user", "65534:65534",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
        "--tmpfs", f"/scratch:rw,noexec,nosuid,size={LIMITS['scratch']}",
        "--memory", LIMITS["memory"], "--memory-swap", LIMITS["memory"],
        "--cpus", LIMITS["cpus"], "--pids-limit", LIMITS["pids"],
        "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "HOME=/scratch",
        "--mount", f"type=bind,source={candidate_dir},target=/candidate,readonly",
        "--workdir", "/candidate", "--entrypoint", C01_TEST_ARGV[0],
        image_id, *C01_TEST_ARGV[1:],
    )


def verify_receipt(candidate: ScopedCandidate, image_id: str, receipt) -> TestReceipt:
    """Accept only a complete receipt for these exact bytes, argv and image."""
    digest = candidate_digest(dict(candidate.files))
    if (type(receipt) is not TestReceipt
            or digest != candidate.candidate_digest or receipt.candidate_digest != digest
            or candidate.test_argv != C01_TEST_ARGV or receipt.test_argv != C01_TEST_ARGV
            or receipt.image_id != image_id
            or type(receipt.exit_code) is not int
            or receipt.status != ("passed" if receipt.exit_code == 0 else "failed")
            or type(receipt.output_bytes) is not int or not 0 <= receipt.output_bytes <= MAX_OUTPUT_BYTES
            or type(receipt.output_sha256) is not str or not _HEX64.fullmatch(receipt.output_sha256)
            or receipt.cleaned_up is not True):
        raise RunnerHeld("test receipt is incomplete or not bound to this candidate")
    return receipt


def run_c01_tests(runner: TrustedRunner | None, candidate: ScopedCandidate, *, image_id: str) -> TestReceipt:
    if runner is None:
        raise RunnerHeld("no trusted sandbox runner is configured for this lab")
    sandbox_argv(image_id, "/candidate-copy")  # refuse an unpinned image before the runner sees it
    try:
        receipt = runner.run(candidate, image_id=image_id)
    except Exception as exc:
        raise RunnerHeld("sandbox execution or cleanup did not complete") from exc
    return verify_receipt(candidate, image_id, receipt)
