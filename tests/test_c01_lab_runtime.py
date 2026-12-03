"""Synthetic host-side checks for the trusted runner and the one-time slot journal (no Docker, no network)."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
from types import MappingProxyType, SimpleNamespace

import pytest

from director_orchestrator.c01_lab_runtime import DockerSandboxRunner, LabSlotJournal
from director_orchestrator.c01_sandbox_runner import RunnerHeld, run_c01_tests
from director_orchestrator.c01_scoped_proposal import C01_TEST_ARGV, ScopedCandidate, candidate_digest, materialize

IMAGE = "sha256:" + "a" * 64
CAND = materialize({"widget.py": "x = 1\n", "test_widget.py": "import unittest\n"},
                   ("widget.py", "test_widget.py"), {"files": {"widget.py": "x = 2\n"}}, C01_TEST_ARGV)


class Stream:
    def __init__(self, data, block):
        self.data, self.block, self.killed = data, block, threading.Event()

    def read(self, n):
        if self.data:
            chunk, self.data = self.data[:n], self.data[n:]
            return chunk
        if self.block:
            self.killed.wait(5)
        return b""


class Proc:
    def __init__(self, stream, code):
        self.stdout, self.code, self.killed = stream, code, False

    def kill(self):
        self.killed = True
        self.stdout.killed.set()

    def wait(self, timeout=None):
        return -9 if self.killed else self.code


class Docker:
    """Fake docker CLI: popen for the run, control for rm/inspect."""

    def __init__(self, data=b"OK\n", code=0, block=False, gone=True):
        self.data, self.code, self.block, self.gone = data, code, block, gone
        self.calls, self.controls, self.seen, self.proc = [], [], None, None

    def popen(self, argv, **kwargs):
        source = next(a for a in argv if a.startswith("type=bind,")).split(",")[1].split("=", 1)[1]
        self.seen = {p.name: p.read_text() for p in Path(source).iterdir()}
        self.calls.append((argv, kwargs))
        self.proc = Proc(Stream(self.data, self.block), self.code)
        return self.proc

    def control(self, argv, **kwargs):
        self.controls.append((argv, kwargs))
        if "inspect" in argv:
            return SimpleNamespace(returncode=1 if self.gone else 0, stdout=b"",
                                   stderr=b"Error: No such container: x" if self.gone else b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")


def make(tmp_path, docker, timeout=60):
    return DockerSandboxRunner(docker=str(tmp_path / "docker.exe"), context="desktop-linux", image_id=IMAGE,
                               scratch_root=str(tmp_path), timeout_seconds=timeout,
                               popen=docker.popen, control=docker.control)


def _scratch(tmp_path):
    return [p.name for p in tmp_path.iterdir() if p.name.startswith("c01-cand-")]


def test_owned_named_container_bound_context_and_verified_removal(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://redirect.invalid:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "elsewhere")
    docker = Docker()
    receipt = run_c01_tests(make(tmp_path, docker), CAND, image_id=IMAGE)
    (argv, kwargs), = docker.calls
    assert argv[:4] == [str(tmp_path / "docker.exe"), "--context", "desktop-linux", "run"]
    name = argv[argv.index("--name") + 1]
    assert name.startswith("c01-") and argv[argv.index("--log-driver") + 1] == "none"
    assert argv[argv.index("--pull") + 1] == "never" and kwargs["shell"] is False
    assert not any(k.upper().startswith("DOCKER_") for k in kwargs["env"])
    assert [c[0][3:] for c in docker.controls] == [["rm", "--force", name], ["container", "inspect", name]]
    assert all(c[0][1:3] == ["--context", "desktop-linux"] for c in docker.controls)
    assert docker.seen == dict(CAND.files) and _scratch(tmp_path) == []
    assert receipt.status == "passed" and receipt.output_bytes == 3


@pytest.mark.parametrize("docker, timeout, killed", [
    (Docker(data=b"x" * 70000), 60, True),
    (Docker(data=b"", block=True), 0.2, True),
    (Docker(gone=False), 60, False),
    (Docker(code=125), 60, False),
    (Docker(code=127), 60, False),
])
def test_overflow_timeout_unverified_removal_and_docker_failure_are_held(tmp_path, docker, timeout, killed):
    with pytest.raises(RunnerHeld):
        run_c01_tests(make(tmp_path, docker, timeout), CAND, image_id=IMAGE)
    assert docker.proc.killed is killed
    assert any("inspect" in c[0] for c in docker.controls) and _scratch(tmp_path) == []


def test_failed_tests_still_produce_a_receipt(tmp_path):
    assert run_c01_tests(make(tmp_path, Docker(code=1)), CAND, image_id=IMAGE).status == "failed"


def test_other_image_unsafe_names_and_tampered_bytes_never_start_a_container(tmp_path):
    docker = Docker()
    runner = make(tmp_path, docker)
    with pytest.raises(RunnerHeld):
        run_c01_tests(runner, CAND, image_id="sha256:" + "b" * 64)
    for files in ({"../escape.py": "x\n"}, {"sub/x.py": "x\n"}, {"x.py": "y" * 70000}):
        unsafe = ScopedCandidate(MappingProxyType(files), tuple(files), "", candidate_digest(files), C01_TEST_ARGV)
        with pytest.raises(RunnerHeld):
            run_c01_tests(runner, unsafe, image_id=IMAGE)
    tampered = ScopedCandidate(MappingProxyType({**CAND.files, "widget.py": "evil\n"}), CAND.changed, CAND.patch,
                               CAND.candidate_digest, C01_TEST_ARGV)
    with pytest.raises(RunnerHeld):
        run_c01_tests(runner, tampered, image_id=IMAGE)
    assert docker.calls == [] and _scratch(tmp_path) == []


def test_runner_configuration_is_pinned(tmp_path):
    for kwargs in ({"docker": "docker"}, {"scratch_root": "rel"}, {"context": "bad context"},
                   {"image_id": "python:3.12"}):
        args = dict(docker=str(tmp_path / "d.exe"), context="desktop-linux", image_id=IMAGE,
                    scratch_root=str(tmp_path)) | kwargs
        with pytest.raises(RunnerHeld):
            DockerSandboxRunner(**args)


A, B = "1" * 64, "2" * 64


def test_slot_claim_is_once_survives_restart_and_never_releases(tmp_path):
    path = tmp_path / "lab-slot.sqlite3"
    journal = LabSlotJournal(path)
    assert journal.claim(A) is True and journal.claim(A) is False and journal.claim(B) is False
    assert LabSlotJournal(path).claim(A) is False and LabSlotJournal(path).state() == (A, "reserved")
    with pytest.raises(RunnerHeld):
        journal.mark_spent(B)
    journal.mark_spent(A)
    journal.mark_spent(A)
    assert LabSlotJournal(path).state() == (A, "spent")
    with sqlite3.connect(path) as db, pytest.raises(sqlite3.DatabaseError):
        db.execute("DELETE FROM lab_slot")
    with sqlite3.connect(path) as db, pytest.raises(sqlite3.DatabaseError):
        db.execute("UPDATE lab_slot SET state = 'reserved'")


def test_concurrent_claims_have_exactly_one_winner(tmp_path):
    path = tmp_path / "race.sqlite3"
    LabSlotJournal(path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda d: LabSlotJournal(path).claim(d), [str(i) * 64 for i in range(8)]))
    assert results.count(True) == 1
