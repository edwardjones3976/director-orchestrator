"""accepted_review through the real two-party v3 journal: owner adoption, challenge, accept and the
read-only verify_record all run unmodified. Only synthetic Ed25519 keys are used, and the GitHub OIDC
JWT check (a network JWKS fetch) is replaced by a stub that returns the pinned CI authority."""
import base64
from dataclasses import asdict
import hashlib

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from director_orchestrator import ci_acceptance_issuer
from director_orchestrator.acceptance_journal import REQUIRED_ACTIVATION_CHECKS, ActivationEvidenceError
from director_orchestrator.c01_capped_lab import accepted_review
from director_orchestrator.c01_v3_binding import LabBindingRefused
from director_orchestrator.primary_activation_evidence import ActivationIdentity
from director_orchestrator.provider_acceptance_v2 import canonical
from director_orchestrator.provider_acceptance_v3 import (
    ADOPTION_DOMAIN, ADOPTION_VERSION, DOMAIN, ENVELOPE_VERSION, OBSERVATION_DOMAIN, OBSERVATION_VERSION,
    REGISTRY_VERSION, VERSION, TwoPartyAcceptanceJournal, implementation_digest,
)

T = 1_796_000_000
COMMIT, TREE = "1" * 40, "2" * 40
ADMISSION = b'{"synthetic": "c01 admission"}'
IDENTITY = ActivationIdentity(COMMIT, TREE, "plan20-c01", "plan20-c01-lab", "postgres:sha256:" + "0" * 64,
                              "00000000-0000-4000-8000-000000000000", "lab", "lab")
HEX = "e" * 64


def _key():
    private = Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _b64(raw):
    return base64.b64encode(raw).decode()


def _reason(exc):
    """The journal wraps every refusal in one generic message; the specific reason is the chained cause."""
    reasons = []
    while exc is not None:
        reasons.append(str(exc))
        exc = exc.__cause__ or exc.__context__
    return " | ".join(reasons)


def build(tmp_path, monkeypatch, *, reviewer="openai", authors=("claude",), admission=ADMISSION):
    """Owner-adopted registry -> PREFLIGHT -> challenge -> signed package -> accept, in the real journal."""
    keys = {name: _key() for name in ("owner", "observer", "security", "independent_review", "ci")}
    checks = sorted(REQUIRED_ACTIVATION_CHECKS)
    oidc = dict(repository="owner/repo", repository_id="1", repository_owner_id="2",
                subject="repo:owner/repo:ref:refs/heads/main",
                workflow_ref="owner/repo/.github/workflows/ci-acceptance-issuer.yml@refs/heads/main",
                workflow_sha="3" * 40, principal="github-oidc-issuer", deployment="github-actions-ci",
                required_ci_checks=checks, check_workflow_id=1, check_workflow_path=".github/workflows/ci.yml",
                check_workflow_commit="4" * 40)
    plain = dict(required_ci_checks=[], ci_workflow_ref="", ci_workflow_commit="")
    authorities = {
        "security": dict(role="security", provider="openai", principal="codex-security", deployment="codex-security-d",
                         public_key=_b64(keys["security"][1]), **plain),
        "independent_review": dict(role="independent_review", provider=reviewer, principal="codex-review",
                                   deployment="codex-review-d", public_key=_b64(keys["independent_review"][1]), **plain),
        "ci": dict(role="ci", provider="github-actions", principal=oidc["principal"], deployment=oidc["deployment"],
                   public_key=_b64(keys["ci"][1]), required_ci_checks=checks, ci_workflow_ref=oidc["workflow_ref"],
                   ci_workflow_commit=oidc["workflow_sha"]),
    }
    anchor = lambda name: {"principal": name, "deployment": name + "-d", "public_key": _b64(keys[name][1])}
    policy = {"version": REGISTRY_VERSION, "activation": asdict(IDENTITY), "repository": "owner/repo",
              "pull_request_number": 7, "packet_digest": hashlib.sha256(admission).hexdigest(),
              "material_author_providers": list(authors), "authorities": authorities, "revoked_deployments": [],
              "ci_oidc_policy": oidc, "owner_authority": anchor("owner"), "observation_authority": anchor("observer")}
    adoption = {"version": ADOPTION_VERSION, "decision": "ADOPT_TWO_PARTY_V3", "policy_commit": COMMIT,
                "policy_tree": TREE, "implementation_digest": implementation_digest(),
                "registry_digest": hashlib.sha256(canonical({k: v for k, v in policy.items()
                                                             if k != "revoked_deployments"})).hexdigest(),
                "activation": policy["activation"], "repository": "owner/repo", "pull_request_number": 7,
                "packet_digest": policy["packet_digest"]}
    policy["owner_adoption"] = {"document": adoption,
                                "signature": _b64(keys["owner"][0].sign(ADOPTION_DOMAIN + canonical(adoption)))}
    registry = tmp_path / "registry.json"
    registry.write_bytes(canonical(policy))
    pin = hashlib.sha256(registry.read_bytes()).hexdigest()
    path = str(tmp_path / "journal.sqlite3")
    journal = TwoPartyAcceptanceJournal(path, str(registry), pin)
    journal.write(None, {"identity": asdict(IDENTITY), "stages": [{"stage": "PREFLIGHT"}]})
    context = journal.challenge(IDENTITY, now=T)
    ci_authority = ci_acceptance_issuer.GitHubOIDCPolicy.from_document(oidc).authority(keys["ci"][1])
    monkeypatch.setattr(ci_acceptance_issuer, "resolve_ci_identity",
                        lambda envelope, *, expected, policy, now: (ci_authority, "ci-session-1"))

    def receipt(role, verdict, product=None, transport=None, **extra):
        a = authorities[role]
        body = {"role": role, "provider": a["provider"], "principal": a["principal"], "deployment": a["deployment"],
                "session_id": role + "-session-1" if role != "ci" else "ci-session-1",
                "transport_evidence_digest": HEX, "verdict": verdict, "ci_checks": extra.pop("ci_checks", []),
                "ci_workflow_ref": a["ci_workflow_ref"], "ci_workflow_commit": a["ci_workflow_commit"], **extra}
        if product:
            doc = {"version": OBSERVATION_VERSION, "context": context, "product": product,
                   "provider_family": a["provider"], "served_model": "gpt-synthetic",
                   "session_id": body["session_id"], "transport": transport,
                   "authentication": "native-account-observed", "capture_digest": HEX, "installation_digest": HEX,
                   "issued_at": T + 10, "expires_at": T + 1800}
            body["native_observation"] = {"document": doc, "signature": _b64(
                keys["observer"][0].sign(OBSERVATION_DOMAIN + canonical(doc)))}
        body["signature"] = _b64(keys[role][0].sign(
            DOMAIN + canonical(dict(version=VERSION, context=context, receipt=body))))
        return body

    receipts = {
        "security": receipt("security", "ANALYZED", "codex-security", "codex-security-product",
                            analysis={"scan_id": "scan-1", "manifest_digest": HEX, "report_digest": HEX,
                                      "coverage_complete": True, "unresolved_findings": 0,
                                      "author_family_analysis": "openai" in authors}),
        "independent_review": receipt("independent_review", "ACCEPT", "codex", "native-product-capture"),
        "ci": receipt("ci", "SUCCESS", ci_checks=[{"name": n, "run_id": i + 1, "status": "COMPLETED",
                                                   "conclusion": "SUCCESS"} for i, n in enumerate(checks)]),
    }
    envelope = {"version": ENVELOPE_VERSION, "ci_identity": {"stub": "authenticated elsewhere"},
                "package": {"version": VERSION, "context": context, "receipts": receipts}}
    revision, state = journal.load()
    journal.accept(revision, state, canonical(envelope), now=T + 60)
    return path, str(registry), pin


def test_unique_accepted_challenge_is_reverified_from_the_read_only_journal(tmp_path, monkeypatch):
    path, registry, pin = build(tmp_path, monkeypatch)
    policy, authorities = accepted_review(TwoPartyAcceptanceJournal(path, registry, pin, read_only=True), IDENTITY)
    assert policy["packet_digest"] == hashlib.sha256(ADMISSION).hexdigest()
    assert authorities["independent_review"].provider == "openai" and "claude" in policy["material_author_providers"]


def test_exact_review_mismatch_is_refused(tmp_path, monkeypatch):
    path, registry, pin = build(tmp_path, monkeypatch)
    ro = TwoPartyAcceptanceJournal(path, registry, pin, read_only=True)
    other = ActivationIdentity(**(asdict(IDENTITY) | {"candidate_tree": "9" * 40}))
    with pytest.raises(ActivationEvidenceError) as caught:
        accepted_review(ro, other)
    assert "tampered" in _reason(caught.value)
    with pytest.raises(LabBindingRefused, match="read-only"):
        accepted_review(TwoPartyAcceptanceJournal(path, registry, pin), IDENTITY)
    with pytest.raises(ActivationEvidenceError) as caught:
        TwoPartyAcceptanceJournal(path, registry, "0" * 64, read_only=True)
    assert "registry mismatch" in _reason(caught.value)


def test_the_material_author_can_never_be_the_independent_reviewer(tmp_path, monkeypatch):
    with pytest.raises(ActivationEvidenceError) as caught:
        build(tmp_path, monkeypatch, authors=("claude", "openai"))
    assert "material author cannot independently review" in _reason(caught.value)


def test_the_candidate_author_must_be_named_and_the_reviewer_must_be_native_codex(tmp_path, monkeypatch):
    path, registry, pin = build(tmp_path, monkeypatch, authors=("gemini",))
    with pytest.raises(LabBindingRefused, match="native Codex"):
        accepted_review(TwoPartyAcceptanceJournal(path, registry, pin, read_only=True), IDENTITY)
