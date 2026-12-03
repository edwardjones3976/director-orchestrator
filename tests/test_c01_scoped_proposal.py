"""Offline, synthetic checks for the lab-only C01 proposal seam (no frozen case text, no execution)."""
import pytest

from director_orchestrator.c01_scoped_proposal import (
    C01_TEST_ARGV, MAX_FILE_BYTES, ProposalRefused, candidate_digest, materialize,
)

BASE = {"widget.py": "def f():\n    return 1\n", "test_widget.py": "import unittest\n"}
ALLOWED = ("widget.py", "test_widget.py")


def test_scoped_replacement_builds_exact_candidate():
    cand = materialize(BASE, ALLOWED, {"files": {"widget.py": "def f():\n    return 2\n"}}, C01_TEST_ARGV)
    assert cand.changed == ("widget.py",)
    assert cand.files["test_widget.py"] == BASE["test_widget.py"]
    assert "-    return 1" in cand.patch and "+    return 2" in cand.patch
    assert cand.candidate_digest == candidate_digest(dict(cand.files)) != candidate_digest(BASE)
    assert cand.test_argv == C01_TEST_ARGV
    with pytest.raises(TypeError):
        cand.files["widget.py"] = "x"


@pytest.mark.parametrize("proposal", [
    {"files": {"other.py": "x = 1\n"}},
    {"files": {"../widget.py": "x\n"}},
    {"files": {"sub/widget.py": "x\n"}},
    {"files": {"C:widget.py": "x\n"}},
    {"files": {"widget.py": "x\x00\n"}},
    {"files": {"widget.py": b"x\n"}},
    {"files": {"widget.py": "x" * (MAX_FILE_BYTES + 1)}},
    {"files": {}},
    {"files": dict(BASE)},
    {"files": {"widget.py": "x\n"}, "argv": ["sh", "-c", "id"]},
    ["widget.py"],
])
def test_out_of_scope_or_unchanged_proposals_are_refused(proposal):
    with pytest.raises(ProposalRefused):
        materialize(BASE, ALLOWED, proposal, C01_TEST_ARGV)


def test_test_command_is_frozen_not_model_chosen():
    for argv in (("python", "-c", "print(1)"), C01_TEST_ARGV[:-1], [*C01_TEST_ARGV, "-v"]):
        with pytest.raises(ProposalRefused):
            materialize(BASE, ALLOWED, {"files": {"widget.py": "x\n"}}, argv)


# Proposal decode through the stock normalized Responses result shape (the real _bound_research_result).
def _normalized(outcome, **change):
    import json
    from pathlib import Path
    from director_orchestrator.primary_transports import _bound_research_result
    work = json.loads((Path(__file__).resolve().parents[1] / "docs/schemas/model-work-packet-v1.example.json").read_text())
    result = _bound_research_result("openai", work, run_reference="resp_synthetic", outcome=outcome)
    return result | change, work


def test_decode_accepts_exactly_one_closed_proposal_from_the_stock_result():
    import json
    from director_orchestrator.c01_scoped_proposal import decode_proposal
    result, work = _normalized(json.dumps({"files": {"widget.py": "x = 2\n"}}))
    proposal = decode_proposal(result, work=work)
    assert materialize(BASE, ALLOWED, proposal, C01_TEST_ARGV).changed == ("widget.py",)


@pytest.mark.parametrize("outcome, change", [
    ("Here is the patch: {\"files\": {}}", {}),
    ('{"files": {"widget.py": "a"}, "files": {"widget.py": "b"}}', {}),
    ('{"files": {"widget.py": "x"}, "argv": ["sh"]}', {}),
    ('{"files": ["widget.py"]}', {}),
    ('["widget.py"]', {}),
    ('{"files": {"widget.py": "x"}}', {"provider": "claude"}),
    ('{"files": {"widget.py": "x"}}', {"status": "FAILED"}),
    ('{"files": {"widget.py": "x"}}', {"task_id": "other-task"}),
    ("OVERSIZE", {}),
])
def test_decode_refuses_bad_output_before_any_test_runs(outcome, change):
    from director_orchestrator.c01_scoped_proposal import decode_proposal
    if outcome == "OVERSIZE":
        outcome = '{"files": {"widget.py": "' + "x" * 600000 + '"}}'
    result, work = _normalized(outcome, **change)
    with pytest.raises(ProposalRefused):
        decode_proposal(result, work=work)
