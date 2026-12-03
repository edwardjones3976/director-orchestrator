"""Lab-only trusted C01 runtime: the host-side sandbox runner and the one-time slot journal.

The runner is the only component that starts the pinned container. It is bound to one
pinned image and one named local Docker context, drops inherited DOCKER_* settings,
re-validates candidate names and sizes at the host-copy boundary, starts an owned,
uniquely named container with no log spool, and bounds output while it is produced.
On timeout or overflow it kills the client; in every case it force-removes the owned
container and proves it is gone before any receipt. Unverified cleanup is held; the
reservation is already spent, so a held run is never replayed. The journal is a
standalone lab-owned SQLite slot, never a substitute for the main database or v3.
"""
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from time import monotonic

from .c01_sandbox_runner import C01_TEST_ARGV, LIMITS, MAX_OUTPUT_BYTES, RunnerHeld, TestReceipt, sandbox_argv
from .c01_scoped_proposal import ProposalRefused, _text_files, candidate_digest

_DOCKER_FAILURE = range(125, 128)  # docker run itself failed; the tests never ran
_CONTEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class DockerSandboxRunner:
    def __init__(self, *, docker: str, context: str, image_id: str, scratch_root: str,
                 timeout_seconds: float = LIMITS["timeout_seconds"], popen=subprocess.Popen, control=subprocess.run):
        if not os.path.isabs(docker) or not os.path.isabs(scratch_root):
            raise RunnerHeld("runner needs absolute docker and scratch paths")
        if type(context) is not str or not _CONTEXT.fullmatch(context):
            raise RunnerHeld("runner needs one named local Docker context")
        sandbox_argv(image_id, "/pin-check")
        self.docker, self.context, self.image_id, self.scratch_root = docker, context, image_id, scratch_root
        self.timeout_seconds, self._popen, self._control = timeout_seconds, popen, control

    def _cli(self, *args):
        return [self.docker, "--context", self.context, *args]

    @staticmethod
    def _env():
        # Inherited DOCKER_HOST/DOCKER_CONTEXT/DOCKER_CONFIG and friends cannot redirect the runner.
        return {k: v for k, v in os.environ.items() if not k.upper().startswith("DOCKER_")}

    def _removed(self, name) -> bool:
        """Force-remove the owned container, then prove it no longer exists."""
        try:
            self._control(self._cli("rm", "--force", name), capture_output=True, timeout=30,
                          shell=False, check=False, env=self._env())
            probe = self._control(self._cli("container", "inspect", name), capture_output=True, timeout=30,
                                  shell=False, check=False, env=self._env())
        except (OSError, subprocess.SubprocessError):
            return False
        said = (probe.stdout or b"") + (probe.stderr or b"")
        return probe.returncode != 0 and b"no such" in said.lower()

    def run(self, candidate, *, image_id):
        if image_id != self.image_id:
            raise RunnerHeld("runner is bound to one pinned image")
        try:
            files = _text_files(candidate.files, "candidate")
        except ProposalRefused as exc:
            raise RunnerHeld("candidate names or sizes are unsafe at the host copy") from exc
        if candidate_digest(files) != candidate.candidate_digest:
            raise RunnerHeld("candidate bytes differ from their digest")
        name = "c01-" + secrets.token_hex(8)
        copy = Path(tempfile.mkdtemp(prefix="c01-cand-", dir=self.scratch_root))
        output, overflow, code, finished, started = bytearray(), threading.Event(), None, False, False
        try:
            for file_name, text in files.items():
                target = copy / file_name
                if target.parent != copy:
                    raise RunnerHeld("candidate path escapes the copy")
                target.write_bytes(text.encode("utf-8"))
            argv = self._cli(*sandbox_argv(image_id, str(copy), name=name)[1:])
            proc = self._popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=False, env=self._env())
            started = True

            def pump():
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        return
                    if len(output) + len(chunk) > MAX_OUTPUT_BYTES:
                        overflow.set()
                        return
                    output.extend(chunk)
            reader = threading.Thread(target=pump, daemon=True)
            reader.start()
            end = monotonic() + self.timeout_seconds
            while reader.is_alive() and not overflow.is_set() and monotonic() < end:
                reader.join(0.02)
            finished = not reader.is_alive() and not overflow.is_set()
            if not finished:
                proc.kill()
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                code = None
        finally:
            removed = self._removed(name) if started else True
            shutil.rmtree(copy, ignore_errors=True)
        if not removed or copy.exists():
            raise RunnerHeld("container or copy removal is not verified; held, never replayed")
        if overflow.is_set():
            raise RunnerHeld("sandbox output exceeded its bound")
        if not finished:
            raise RunnerHeld("sandbox timed out")
        if type(code) is not int or code < 0 or code in _DOCKER_FAILURE:
            raise RunnerHeld("the container did not run the tests")
        return TestReceipt(candidate.candidate_digest, C01_TEST_ARGV, image_id, "passed" if code == 0 else "failed",
                           code, sha256(bytes(output)).hexdigest(), len(output), True)


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS lab_slot (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
    " admission_sha256 TEXT NOT NULL CHECK (length(admission_sha256) = 64),"
    " state TEXT NOT NULL CHECK (state IN ('reserved', 'spent')))",
    "CREATE TRIGGER IF NOT EXISTS lab_slot_never_released BEFORE DELETE ON lab_slot"
    " BEGIN SELECT RAISE(ABORT, 'lab slot is never released'); END",
    "CREATE TRIGGER IF NOT EXISTS lab_slot_forward_only BEFORE UPDATE ON lab_slot"
    " WHEN NOT (OLD.state = 'reserved' AND NEW.state = 'spent' AND NEW.admission_sha256 = OLD.admission_sha256"
    " AND NEW.singleton = OLD.singleton)"
    " BEGIN SELECT RAISE(ABORT, 'lab slot only moves reserved to spent'); END",
    "CREATE TABLE IF NOT EXISTS lab_rollback (generation TEXT PRIMARY KEY CHECK (length(generation) = 64),"
    " rolled_back_at REAL NOT NULL)",
    "CREATE TRIGGER IF NOT EXISTS lab_rollback_kept BEFORE DELETE ON lab_rollback"
    " BEGIN SELECT RAISE(ABORT, 'a rollback is permanent'); END",
    "CREATE TRIGGER IF NOT EXISTS lab_rollback_fixed BEFORE UPDATE ON lab_rollback"
    " BEGIN SELECT RAISE(ABORT, 'a rollback is permanent'); END",
)
_GENERATION = re.compile(r"[0-9a-f]{64}")


class LabSlotJournal:
    """One durable slot: claim is atomic (single-row primary key), never released, forward-only."""

    def __init__(self, path: str):
        self.path = str(path)
        with closing(self._connect()) as db:
            for statement in _SCHEMA:
                db.execute(statement)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5, isolation_level=None)

    def claim(self, admission_sha256: str) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO lab_slot (singleton, admission_sha256, state) VALUES (1, ?, 'reserved')",
                           (admission_sha256,))
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK")
                return False
            db.execute("COMMIT")
            return True

    def mark_spent(self, admission_sha256: str) -> None:
        with closing(self._connect()) as db:
            changed = db.execute("UPDATE lab_slot SET state = 'spent' WHERE singleton = 1 AND admission_sha256 = ?"
                                 " AND state = 'reserved'", (admission_sha256,)).rowcount
        if changed != 1 and self.state() != (admission_sha256, "spent"):
            raise RunnerHeld("lab slot is not this admission's reservation")

    def rollback(self, generation: str) -> None:
        """Stop new admissions for this exact generation. Idempotent; it deletes no evidence and
        does not pretend to undo an attempt already in flight (that slot stays reserved or spent)."""
        if type(generation) is not str or not _GENERATION.fullmatch(generation):
            raise RunnerHeld("rollback needs an exact 64-hex generation digest")
        with closing(self._connect()) as db:
            db.execute("INSERT OR IGNORE INTO lab_rollback (generation, rolled_back_at) VALUES (?, ?)",
                       (generation, time.time()))

    def claim_unless_rolled_back(self, admission_sha256: str, generation: str) -> bool:
        """Claim the single slot only if this exact generation is not rolled back, in one durable
        transaction: a rollback committed before the claim always prevents it."""
        if type(generation) is not str or not _GENERATION.fullmatch(generation):
            raise RunnerHeld("claim needs an exact 64-hex generation digest")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM lab_rollback WHERE generation = ?", (generation,)).fetchone() is not None:
                db.execute("ROLLBACK")
                return False
            try:
                db.execute("INSERT INTO lab_slot (singleton, admission_sha256, state) VALUES (1, ?, 'reserved')",
                           (admission_sha256,))
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK")
                return False
            db.execute("COMMIT")
            return True

    def rolled_back(self, generation: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM lab_rollback WHERE generation = ?", (generation,)).fetchone() is not None

    def state(self):
        with closing(self._connect()) as db:
            return db.execute("SELECT admission_sha256, state FROM lab_slot WHERE singleton = 1").fetchone()
