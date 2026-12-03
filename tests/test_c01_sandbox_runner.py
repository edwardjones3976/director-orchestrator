"""Offline synthetic checks for the lab-only C01 trusted runner interface (no container is started)."""
from dataclasses import replace

import pytest

from director_orchestrator.c01_sandbox_runner import (
    MAX_OUTPUT_BYTES, RunnerHeld, TestReceipt, run_c01_tests, sandbox_argv,
)
from director_orchestrator.c01_scoped_proposal import C01_TEST_ARGV, materialize

IMAGE = "sha256:" + "a" * 64
CAND = materialize({"widget.py": "x = 1\n", "test_widget.py": "import unittest\n"},
                   ("widget.py", "test_widget.py"), {"files": {"widget.py": "x = 2\n"}}, C01_TEST_ARGV)


def good(**change):
    return replace(TestReceipt(CAND.candidate_digest, C01_TEST_ARGV, IMAGE, "passed", 0, "b" * 64, 120, True), **change)


class FakeRunner:
    def __init__(self, receipt=None, error=None):
        self.receipt, self.error, self.calls = receipt, error, 0

    def run(self, candidate, *, image_id):
        self.calls += 1
        if self.error:
            raise self.error
        return self.receipt


def test_complete_bound_receipt_is_accepted():
    assert run_c01_tests(FakeRunner(good()), CAND, image_id=IMAGE).status == "passed"
    failed = good(status="failed", exit_code=1)
    assert run_c01_tests(FakeRunner(failed), CAND, image_id=IMAGE).status == "failed"


@pytest.mark.parametrize("receipt", [
    good(candidate_digest="sha256:" + "0" * 64),
    good(test_argv=("python", "-c", "pass")),
    good(image_id="sha256:" + "c" * 64),
    good(status="passed", exit_code=1),
    good(status="failed", exit_code=0),
    good(cleaned_up=False),
    good(output_bytes=MAX_OUTPUT_BYTES + 1),
    good(output_sha256="short"),
    None,
    {"status": "passed"},
])
def test_incomplete_or_unbound_receipts_are_held(receipt):
    with pytest.raises(RunnerHeld):
        run_c01_tests(FakeRunner(receipt), CAND, image_id=IMAGE)


def test_missing_backend_runner_error_and_unpinned_image_are_held():
    with pytest.raises(RunnerHeld, match="no trusted sandbox runner"):
        run_c01_tests(None, CAND, image_id=IMAGE)
    with pytest.raises(RunnerHeld):
        run_c01_tests(FakeRunner(error=TimeoutError("cleanup timed out")), CAND, image_id=IMAGE)
    runner = FakeRunner(good())
    with pytest.raises(RunnerHeld):
        run_c01_tests(runner, CAND, image_id="python:3.12")
    assert runner.calls == 0


def test_tampered_candidate_bytes_are_held():
    tampered = replace(CAND, files={**CAND.files, "widget.py": "import os\n"})
    with pytest.raises(RunnerHeld):
        run_c01_tests(FakeRunner(good()), tampered, image_id=IMAGE)


def test_sandbox_command_is_locked_down_and_pinned():
    argv = sandbox_argv(IMAGE, "/tmp/cand-1")
    joined = " ".join(argv)
    for required in ("--pull never", "--network none", "--user 65534:65534", "--cap-drop ALL", "--security-opt no-new-privileges",
                     "--read-only", "--pids-limit 64", "--memory 256m", "target=/candidate,readonly"):
        assert required in joined
    assert "--privileged" not in joined and "docker.sock" not in joined and "--env-file" not in joined
    assert argv[-len(C01_TEST_ARGV):][1:] == C01_TEST_ARGV[1:] and argv[-len(C01_TEST_ARGV)] == IMAGE
    for bad in ("python:3.12", "sha256:XYZ"):
        with pytest.raises(RunnerHeld):
            sandbox_argv(bad, "/tmp/cand-1")
    with pytest.raises(RunnerHeld):
        sandbox_argv(IMAGE, "/tmp/a,source=/var/run/docker.sock")
