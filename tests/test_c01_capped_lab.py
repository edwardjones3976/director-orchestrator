"""Offline ordering checks for the C01 capped lab step (synthetic keys, fake transport/runner/claimer; no I/O)."""
from datetime import timedelta
import hashlib
import json

import pytest
from test_c01_capped_profile import NOW
from test_c01_capped_profile import setup as capped_setup
from test_c01_v3_binding import COMMIT, TREE, admission, build_chain

from director_orchestrator import c01_capped_lab
from director_orchestrator.c01_capped_lab import run_capped_c01_step
from director_orchestrator.c01_capped_profile import CappedAttemptRefused
from director_orchestrator.c01_sandbox_runner import RunnerHeld, TestReceipt
from director_orchestrator.c01_scoped_proposal import C01_TEST_ARGV, ProposalRefused
from director_orchestrator.c01_v3_binding import LabBindingRefused
from director_orchestrator.entitlement_contracts import document_digest
from director_orchestrator.primary_activation_evidence import ActivationIdentity
from director_orchestrator.primary_transports import _bound_research_result
from director_orchestrator.provider_acceptance_v2 import ProviderAcceptanceError, ReviewContext

IMAGE = "sha256:" + "a" * 64
BASE = {"widget.py": "x = 1\n", "test_widget.py": "import unittest\n"}
WORK = {"task_id": "stock", "assignment_id": "a1", "idempotency_key": "k1", "authority_snapshot_digest": "d",
        "correlation": {}, "acceptance_checks": []}


class Runner:
    def __init__(self):
        self.seen = []

    def run(self, candidate, *, image_id):
        self.seen.append(candidate)
        return TestReceipt(candidate.candidate_digest, C01_TEST_ARGV, image_id, "passed", 0, "e" * 64, 10, True)


class Claimer:
    def __init__(self, taken=False):
        self.taken, self.claims = taken, []

    def claim(self, digest):
        self.claims.append(digest)
        return not self.taken


def _caps(enrollment, **change):
    return {"enrollment_digest": document_digest(enrollment.model_dump(mode="json")), "model": "gpt-synthetic",
            "max_total_tokens": 40_000, "max_attempt_microusd": 1_000_000, "settled_upper_microusd": 0,
            "reservation_microusd": 2_000_000, "not_after": (NOW + timedelta(minutes=30)).isoformat()} | change


def step(*, runner=None, claimer=None, outcome=None, cap_change=None, review=True, prior_slots=()):
    capped = capped_setup()
    capped.pop("admission")
    raw = admission(caps=_caps(capped["enrollment"], **(cap_change or {})))
    policy, authorities, _ = build_chain(raw)
    activation = ActivationIdentity(COMMIT, TREE, "p", "c", "postgres:sha256:" + "0" * 64,
                                    "00000000-0000-4000-8000-000000000000", "s", "n")
    context = ReviewContext(activation, "owner/repo", 1, hashlib.sha256(raw).hexdigest(), "f" * 64,
                            int(NOW.timestamp()) - 60, int(NOW.timestamp()) + 600, frozenset({"claude"}))
    sent = []

    def send(packet, *, context):
        sent.append(packet)
        text = outcome if outcome is not None else json.dumps({"files": {"widget.py": "x = 2\n"}})
        return _bound_research_result("openai", WORK, run_reference="resp_synthetic", outcome=text)
    capped["transport"].send = send
    try:
        return run_capped_c01_step(
            policy=policy, authorities=authorities, admission_bytes=raw, prior_slots=list(prior_slots),
            installed_commit=COMMIT, installed_tree=TREE, review_package=b"{}" if review else None,
            review_context=context if review else None, slot_claimer=claimer, **capped, work=WORK,
            work_packet=b"{}", initial_files=BASE, allowed_paths=tuple(BASE), test_argv=C01_TEST_ARGV,
            runner=runner, image_id=IMAGE), sent
    except Exception as exc:
        exc.sent = sent
        raise


def test_missing_runner_and_missing_review_evidence_refuse_before_any_send():
    for kwargs, error in (({}, RunnerHeld), ({"runner": Runner(), "review": False}, LabBindingRefused)):
        with pytest.raises(error) as caught:
            step(**kwargs)
        assert caught.value.sent == []


def test_unverifiable_review_package_fails_the_real_v3_verifier_before_send():
    with pytest.raises(ProviderAcceptanceError) as caught:
        step(runner=Runner(), claimer=Claimer())
    assert caught.value.sent == []


@pytest.fixture
def verified_review(monkeypatch):
    """Downstream ordering only: stand in for a verified package (the real verifier is tested above)."""
    monkeypatch.setattr(c01_capped_lab, "verify_two_party_acceptance", lambda *a, **k: None)


def test_composed_send_stays_disabled_after_every_pre_io_gate(verified_review):
    claimer = Claimer()
    with pytest.raises(LabBindingRefused, match="composed live send disabled") as caught:
        step(runner=Runner(), claimer=claimer)
    assert caught.value.sent == [] and claimer.claims == []


@pytest.mark.parametrize("kwargs, error", [
    ({"claimer": None}, LabBindingRefused),
    ({"cap_change": {"max_total_tokens": 10_000}}, CappedAttemptRefused),
    ({"cap_change": {"enrollment_digest": "sha256:" + "0" * 64}}, CappedAttemptRefused),
    ({"cap_change": {"extra": 1}}, LabBindingRefused),
    ({"claimer": Claimer(taken=True)}, LabBindingRefused),
])
def test_unsigned_caps_and_missing_or_taken_claim_refuse_before_send(verified_review, monkeypatch, kwargs, error):
    monkeypatch.setattr(c01_capped_lab, "COMPOSED_SEND_ENABLED", True)
    args = {"runner": Runner(), "claimer": Claimer()} | kwargs
    with pytest.raises(error) as caught:
        step(**args)
    assert caught.value.sent == []


def test_enabled_composition_decodes_stock_result_and_refuses_bad_output_before_tests(verified_review, monkeypatch):
    monkeypatch.setattr(c01_capped_lab, "COMPOSED_SEND_ENABLED", True)
    runner, claimer = Runner(), Claimer()
    (candidate, receipt), sent = step(runner=runner, claimer=claimer)
    assert len(sent) == 1 and len(claimer.claims) == 1 and receipt.candidate_digest == candidate.candidate_digest
    runner = Runner()
    with pytest.raises(ProposalRefused):
        step(runner=runner, claimer=Claimer(), outcome="Sure! " + json.dumps({"files": {"widget.py": "y\n"}}))
    assert runner.seen == []


def test_entry_point_with_real_journal_and_runner_spends_the_slot_and_refuses_replay(verified_review, monkeypatch,
                                                                                    tmp_path):
    from test_c01_lab_runtime import Docker, make

    from director_orchestrator.c01_lab_runtime import LabSlotJournal
    monkeypatch.setattr(c01_capped_lab, "COMPOSED_SEND_ENABLED", True)
    journal = LabSlotJournal(str(tmp_path / "slot.sqlite3"))
    fake = Docker()
    host_runner = make(tmp_path, fake)
    (candidate, receipt), sent = step(runner=host_runner, claimer=journal)
    assert len(sent) == 1 and len(fake.calls) == 1 and journal.state()[1] == "spent"
    assert receipt.candidate_digest == candidate.candidate_digest and receipt.cleaned_up is True
    with pytest.raises(LabBindingRefused, match="could not be claimed") as caught:
        step(runner=host_runner, claimer=LabSlotJournal(str(tmp_path / "slot.sqlite3")))
    assert caught.value.sent == [] and len(fake.calls) == 1
