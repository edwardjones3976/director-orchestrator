"""Offline ordering checks for the C01 capped launcher: synthetic keys, a real lab slot/rollback journal,
a fake transport and docker CLI; nothing is sent anywhere. The pinned v3 journal read itself is exercised
through the real validators in test_c01_journal_acceptance.py; here it is stood in so ordering can be checked."""
from datetime import timedelta
import hashlib
import json
import sqlite3

import pytest
from test_c01_capped_profile import NOW, enrollment
from test_c01_capped_profile import setup as capped_setup
from test_c01_lab_runtime import Docker, make
from test_c01_v3_binding import COMMIT, TREE, admission, build_chain

from director_orchestrator import c01_capped_lab
from director_orchestrator.c01_capped_lab import lab_generation, run_capped_c01_step
from director_orchestrator.c01_capped_profile import CappedAttemptRefused
from director_orchestrator.c01_lab_runtime import LabSlotJournal
from director_orchestrator.c01_sandbox_runner import RunnerHeld
from director_orchestrator.c01_capped_lab import CASE_INPUT_SHA256
from director_orchestrator.c01_scoped_proposal import C01_TEST_ARGV, ProposalRefused, candidate_digest
from director_orchestrator.c01_v3_binding import LabBindingRefused
from director_orchestrator.entitlement_contracts import document_digest
from director_orchestrator.primary_activation_evidence import ActivationIdentity
from director_orchestrator.primary_transports import _bound_research_result

IMAGE = "sha256:" + "a" * 64
GEN = "7" * 64
BASE = {"widget.py": "x = 1\n", "test_widget.py": "import unittest\n"}
WORK = {"task_id": "stock", "assignment_id": "a1", "idempotency_key": "k1", "authority_snapshot_digest": "d",
        "correlation": {}, "acceptance_checks": []}
PACKET = b'{"synthetic": "single C01 work packet"}'
IDENTITY = ActivationIdentity(COMMIT, TREE, "p", "c", "postgres:sha256:" + "0" * 64,
                              "00000000-0000-4000-8000-000000000000", "s", "n")


class Run:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path, self.slots = tmp_path, LabSlotJournal(str(tmp_path / "lab-slot.sqlite3"))
        self.docker, self.sent, self.review = Docker(), [], {}

        def review(journal, identity):
            assert journal == "pinned-journal" and identity == IDENTITY
            return self.review["policy"], self.review["authorities"]
        monkeypatch.setattr(c01_capped_lab, "accepted_review", review)

    def step(self, *, live=True, caps=None, numeric=None, packet=PACKET, outcome=None,
             runner=True, tree=TREE, bind=None):
        capped = capped_setup()
        capped.pop("admission")
        capped["enrollment"] = enrollment(work_packet_digest="sha256:" + hashlib.sha256(PACKET).hexdigest())
        signed = {"enrollment_digest": document_digest(capped["enrollment"].model_dump(mode="json")),
                  "model": "gpt-synthetic", "max_total_tokens": 40_000, "max_attempt_microusd": 1_000_000,
                  "reservation_microusd": 2_000_000, "not_after": (NOW + timedelta(minutes=30)).isoformat(),
                  "funding": "owner-tracked"} | (caps or {})
        if numeric is not None:
            signed.pop("funding")
            signed["settled_upper_microusd"] = numeric
        raw = admission(caps=signed, **({"sandbox_image": IMAGE, "case_input_sha256": CASE_INPUT_SHA256,
                                         "case_files_digest": candidate_digest(BASE),
                                         "allowed_paths": sorted(BASE)} | (bind or {})))
        self.raw = raw
        self.review["policy"], self.review["authorities"], _ = build_chain(raw)

        def send(body, *, context):
            self.sent.append(body)
            text = outcome if outcome is not None else json.dumps({"files": {"widget.py": "x = 2\n"}})
            return _bound_research_result("openai", WORK, run_reference="resp_synthetic", outcome=text)
        capped["transport"].send = send
        return run_capped_c01_step(
            journal="pinned-journal", identity=IDENTITY,
            admission_bytes=raw, prior_slots=[], installed_commit=COMMIT, installed_tree=tree,
            slot_claimer=self.slots, **capped, work=WORK, work_packet=packet, initial_files=BASE,
            allowed_paths=tuple(BASE), test_argv=C01_TEST_ARGV, runner=make(self.tmp_path, self.docker) if runner else None,
            image_id=IMAGE, live_enabled=live)


@pytest.fixture
def run(tmp_path, monkeypatch):
    return Run(tmp_path, monkeypatch)


def test_accepted_step_claims_once_sends_once_and_returns_a_bound_receipt(run):
    candidate, receipt = run.step()
    assert len(run.sent) == 1 and run.sent[0] == PACKET and len(run.docker.calls) == 1
    assert receipt.candidate_digest == candidate.candidate_digest and receipt.cleaned_up is True
    assert run.slots.state()[1] == "spent"


def test_live_dispatch_is_off_unless_explicitly_enabled(run):
    with pytest.raises(LabBindingRefused, match="not enabled"):
        run.step(live=False)
    assert run.sent == [] and run.slots.state() is None


def test_replay_is_refused_without_a_second_send(run):
    run.step()
    with pytest.raises(LabBindingRefused, match="could not be claimed"):
        run.step()
    assert len(run.sent) == 1 and len(run.docker.calls) == 1


@pytest.mark.parametrize("kwargs, error", [
    ({"caps": {"max_total_tokens": 10_000}}, CappedAttemptRefused),
    ({"caps": {"enrollment_digest": "sha256:" + "0" * 64}}, CappedAttemptRefused),
    ({"caps": {"reservation_microusd": 500_000}}, CappedAttemptRefused),
    ({"caps": {"extra": 1}}, LabBindingRefused),
    ({"caps": {"funding": "uncapped"}}, LabBindingRefused),
    ({"numeric": 19_000_000}, CappedAttemptRefused),
    ({"packet": b'{"synthetic": "a different request"}'}, LabBindingRefused),
    ({"runner": False}, RunnerHeld),
    ({"tree": "9" * 40}, LabBindingRefused),
    ({"bind": {"sandbox_image": "sha256:" + "b" * 64}}, LabBindingRefused),
    ({"bind": {"case_input_sha256": "0" * 64}}, LabBindingRefused),
    ({"bind": {"case_files_digest": "sha256:" + "0" * 64}}, LabBindingRefused),
])
def test_every_refusal_comes_before_the_claim_and_the_send(run, kwargs, error):
    with pytest.raises(error):
        run.step(**kwargs)
    assert run.sent == [] and run.slots.state() is None and run.docker.calls == []


def test_metering_under_owner_tracking_keeps_signed_ceilings_and_old_numeric_ceiling(run, tmp_path, monkeypatch):
    # Owner-tracked: no numeric total, but the signed attempt cap and covering reservation still bind.
    run.step(caps={"reservation_microusd": 90_000_000})
    assert len(run.sent) == 1
    # An older numeric admission keeps the numeric ceiling and passes while under it.
    (tmp_path / "numeric").mkdir()
    numeric = Run(tmp_path / "numeric", monkeypatch)
    numeric.step(numeric=1_000_000)
    assert len(numeric.sent) == 1


def _generation(run):
    return lab_generation(IDENTITY, hashlib.sha256(run.raw).hexdigest())


def test_rollback_stops_new_admissions_for_that_exact_generation_only(run):
    with pytest.raises(LabBindingRefused, match="not enabled"):
        run.step(live=False)  # claims nothing; records this exact admission
    run.slots.rollback(_generation(run))
    run.slots.rollback(_generation(run))  # idempotent
    with pytest.raises(LabBindingRefused, match="rolled back"):
        run.step()
    assert run.sent == [] and run.slots.state() is None
    run.step(caps={"max_attempt_microusd": 900_000})  # a different exact admission is a different generation
    assert len(run.sent) == 1


def test_a_rollback_committed_before_the_claim_prevents_it(run, monkeypatch):
    real = c01_capped_lab.admit_capped_attempt

    def admit_then_rollback(**kwargs):
        real(**kwargs)
        run.slots.rollback(_generation(run))  # commits after the early check, before the claim transaction
    monkeypatch.setattr(c01_capped_lab, "admit_capped_attempt", admit_then_rollback)
    with pytest.raises(LabBindingRefused, match="rolled back"):
        run.step()
    assert run.sent == [] and run.slots.state() is None and run.docker.calls == []


def test_rollback_keeps_evidence_and_does_not_undo_an_attempt_in_flight(run):
    run.step()
    run.slots.rollback(_generation(run))
    assert run.slots.state()[1] == "spent" and run.slots.rolled_back(_generation(run))
    with sqlite3.connect(run.slots.path) as db, pytest.raises(sqlite3.DatabaseError):
        db.execute("DELETE FROM lab_rollback")
    with pytest.raises(RunnerHeld):
        run.slots.rollback("short")


def test_bad_model_output_never_reaches_the_runner(run):
    with pytest.raises(ProposalRefused):
        run.step(outcome="Sure! " + json.dumps({"files": {"widget.py": "y\n"}}))
    assert len(run.sent) == 1 and run.docker.calls == [] and run.slots.state()[1] == "spent"
