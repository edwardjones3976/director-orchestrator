"""Offline integration test of the C01 lab entry point. Real: the read-only two-party v3 journal and owner
registry, the pinned files on disk, the lab slot journal, the Docker runner class and the metered Responses
transport class. Stand-ins only for the docker CLI, git, the GitHub OIDC JWT check and the HTTP send."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace

import pytest
from test_c01_capped_profile import SECRET, enrollment
from test_c01_journal_acceptance import COMMIT, TREE, build
from test_c01_lab_runtime import Docker

from director_orchestrator import c01_capped_lab
from director_orchestrator.antigravity_team import PrimaryProviderBudgetAuthority
from director_orchestrator.c01_lab_entry import run_c01_lab
from director_orchestrator.c01_lab_runtime import LabSlotJournal
from director_orchestrator.c01_scoped_proposal import candidate_digest
from director_orchestrator.c01_v3_binding import LabBindingRefused
from director_orchestrator.entitlement_contracts import document_digest
from director_orchestrator.primary_transports import OpenAIResponsesPacketTransport, _bound_research_result

IMAGE = "sha256:" + "a" * 64
FILES = {"widget.py": "x = 1\n", "test_widget.py": "import unittest\n"}
CASE = {"schema": "plan20-workload/1", "case": 1, "request": "synthetic stand-in for the frozen case",
        "initial_state": {"repository": {"files": FILES}, "allowed_paths": sorted(FILES)},
        "actions": [{"op": "run_tests", "task_id": "t", "argv": ["python", "-m", "unittest", "discover", "-p", "test_*.py"]}]}
WORK = {"task_id": "stock", "assignment_id": "a1", "idempotency_key": "k1", "authority_snapshot_digest": "d",
        "correlation": {}, "acceptance_checks": []}


def _pin(path, raw):
    path.write_bytes(raw)
    return str(path), hashlib.sha256(raw).hexdigest()


def git(dirty=False):
    def run(argv, **kwargs):
        out = {"status": " M widget.py" if dirty else "", "HEAD": COMMIT, "HEAD^{tree}": TREE}[argv[-1] if argv[-1] != "--untracked-files=no" else "status"]
        return SimpleNamespace(returncode=0, stdout=out + "\n")
    return run


class Lab:
    def __init__(self, tmp_path, monkeypatch, *, live=False):
        self.sent, self.docker = [], Docker()
        now = datetime.now(timezone.utc)
        case_raw = json.dumps(CASE).encode()
        monkeypatch.setattr(c01_capped_lab, "CASE_INPUT_SHA256", hashlib.sha256(case_raw).hexdigest())
        packet = json.dumps(WORK).encode()
        enrolled = enrollment(work_packet_digest="sha256:" + hashlib.sha256(packet).hexdigest(),
                              valid_from=now - timedelta(hours=1), expires_at=now + timedelta(hours=1))
        caps = {"enrollment_digest": document_digest(enrolled.model_dump(mode="json")), "model": "gpt-synthetic",
                "max_total_tokens": 40_000, "max_attempt_microusd": 1_000_000, "reservation_microusd": 2_000_000,
                "not_after": (now + timedelta(minutes=30)).isoformat(), "funding": "owner-tracked"}
        admission = json.dumps({"case": "BASELINE-C01-R1", "providers": ["claude", "openai"], "prior_attempts": 0,
                                "candidate_commit": COMMIT, "candidate_tree": TREE, "caps": caps,
                                "sandbox_image": IMAGE, "case_input_sha256": hashlib.sha256(case_raw).hexdigest(),
                                "case_files_digest": candidate_digest(FILES), "allowed_paths": sorted(FILES)},
                               sort_keys=True).encode()
        journal_path, registry, pin = build(tmp_path, monkeypatch, admission=admission)
        a_path, a_pin = _pin(tmp_path / "admission.json", admission)
        c_path, _ = _pin(tmp_path / "case.json", case_raw)
        w_path, w_pin = _pin(tmp_path / "work.json", packet)
        e_path, e_pin = _pin(tmp_path / "enrollment.json", enrolled.model_dump_json().encode())
        self.slot_path = str(tmp_path / "lab-slot.sqlite3")
        config = {"journal_path": journal_path, "registry_path": registry, "registry_sha256": pin,
                  "admission_path": a_path, "admission_sha256": a_pin, "case_path": c_path,
                  "work_packet_path": w_path, "work_packet_sha256": w_pin, "enrollment_path": e_path,
                  "enrollment_sha256": e_pin, "repository_root": str(tmp_path), "slot_journal_path": self.slot_path,
                  "docker": str(tmp_path / "docker.exe"), "docker_context": "desktop-linux", "image_id": IMAGE,
                  "scratch_root": str(tmp_path), "timeout_seconds": 60, "total_token_limit": 40_000,
                  "budget_usd": 0.5, "fencing_generation": 1, "writer_token_digest": "sha256:" + "f" * 64,
                  "live_enabled": live}
        self.config, self.config_pin = _pin(tmp_path / "lab-config.json", json.dumps(config).encode())
        store = SimpleNamespace(_pool=object(), _owner_authority_secret=SECRET, schema="entitlements")
        self.authority = PrimaryProviderBudgetAuthority(store, primary_schema="lab_primary")

        def send(transport, body, *, context):
            self.sent.append((transport.response_meter.enrollment.model, body))
            return _bound_research_result("openai", WORK, run_reference="resp_synthetic",
                                          outcome=json.dumps({"files": {"widget.py": "x = 2\n"}}))
        monkeypatch.setattr(OpenAIResponsesPacketTransport, "send", send)

    def run(self, *, pin=None, dirty=False, environ=None):
        return run_c01_lab(self.config, pin or self.config_pin, budget_authority=self.authority,
                           pool=self.authority.entitlements._pool,
                           environ={"OPENAI_API_KEY": "synthetic-not-a-key"} if environ is None else environ,
                           git_run=git(dirty), popen=self.docker.popen, control=self.docker.control)


def test_entry_point_runs_one_mocked_request_through_the_real_journal_and_slot(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch, live=True)
    candidate, receipt = lab.run()
    assert len(lab.sent) == 1 and lab.sent[0][0] == "gpt-synthetic" and len(lab.docker.calls) == 1
    assert receipt.candidate_digest == candidate.candidate_digest
    assert LabSlotJournal(lab.slot_path).state()[1] == "spent"
    with pytest.raises(LabBindingRefused, match="could not be claimed"):
        lab.run()  # the one slot is spent: no replay
    assert len(lab.sent) == 1


@pytest.mark.parametrize("change, reason", [
    ({}, "not enabled"),
    ({"pin": "0" * 64}, "differs from its pin"),
    ({"dirty": True}, "not clean"),
    ({"environ": {}}, "no OpenAI key"),
])
def test_entry_point_refuses_before_any_send(tmp_path, monkeypatch, change, reason):
    lab = Lab(tmp_path, monkeypatch, live=False if not change else True)
    with pytest.raises(LabBindingRefused, match=reason):
        lab.run(**change)
    assert lab.sent == [] and lab.docker.calls == [] and LabSlotJournal(lab.slot_path).state() is None
