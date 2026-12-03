"""Constructive synthetic v3 chain through the real adoption validator (synthetic Ed25519 keys only)."""
import base64
import hashlib
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest

from director_orchestrator.c01_v3_binding import LabBindingRefused, admit_c01_lab, claim_first_slot
from director_orchestrator.provider_acceptance_v2 import IssuerAuthority, ProviderAcceptanceError, canonical
from director_orchestrator.provider_acceptance_v3 import (
    ADOPTION_DOMAIN, ADOPTION_VERSION, REGISTRY_VERSION, implementation_digest,
)

COMMIT, TREE = "1" * 40, "2" * 40


def _key():
    private = Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _anchor(name, public):
    return {"principal": name, "deployment": name + "-dep", "public_key": base64.b64encode(public).decode()}


def admission(**change):
    doc = {"case": "BASELINE-C01-R1", "providers": ["claude", "openai"], "prior_attempts": 0,
           "candidate_commit": COMMIT, "candidate_tree": TREE, "cap_microusd": 1_000_000}
    return json.dumps(doc | change, sort_keys=True).encode()


def build_chain(admission_bytes, *, signer=None):
    """Admission -> registry (names admission) -> owner signature -> generation (names registry)."""
    owner, owner_pub = _key()
    _observer, observer_pub = _key()
    authorities = {role: IssuerAuthority(role, "openai", role + "-p", role + "-d", _key()[1])
                   for role in ("security", "independent_review")}
    authorities["ci"] = IssuerAuthority("ci", "github-actions", "ci-p", "ci-d", _key()[1],
                                        frozenset({"Synthetic check"}), "owner/repo/.github/workflows/ci.yml@refs/heads/main", "4" * 40)
    policy = {"version": REGISTRY_VERSION, "owner_authority": _anchor("owner", owner_pub),
              "observation_authority": _anchor("observer", observer_pub), "revoked_deployments": [],
              "ci_oidc_policy": {"issuer": "synthetic"}, "activation": {"candidate_commit": COMMIT},
              "repository": "owner/repo", "pull_request_number": 1,
              "packet_digest": hashlib.sha256(admission_bytes).hexdigest()}
    doc = {"version": ADOPTION_VERSION, "decision": "ADOPT_TWO_PARTY_V3", "policy_commit": COMMIT,
           "policy_tree": TREE, "implementation_digest": implementation_digest(),
           "registry_digest": hashlib.sha256(canonical({k: v for k, v in policy.items()
                                                       if k != "revoked_deployments"})).hexdigest(),
           "activation": policy["activation"], "repository": "owner/repo", "pull_request_number": 1,
           "packet_digest": policy["packet_digest"]}
    signature = (signer or owner).sign(ADOPTION_DOMAIN + canonical(doc))
    policy["owner_adoption"] = {"document": doc, "signature": base64.b64encode(signature).decode()}
    registry_bytes = canonical(policy)
    generation = {"registry_sha256": hashlib.sha256(registry_bytes).hexdigest()}
    return policy, authorities, generation


def admit(policy, authorities, raw, **change):
    args = dict(policy=policy, authorities=authorities, admission_bytes=raw, prior_slots=[],
                runner_configured=False, installed_commit=COMMIT, installed_tree=TREE) | change
    return admit_c01_lab(**args)


def test_constructible_noncircular_chain_passes_real_validator_and_holds_without_runner():
    raw = admission()
    policy, authorities, generation = build_chain(raw)
    lab = admit(policy, authorities, raw)
    assert lab.admission_sha256 == policy["packet_digest"] and not lab.scored_route_enabled
    assert "no trusted sandbox runner" in lab.hold_reason
    assert generation["registry_sha256"] not in raw.decode()
    assert admit(policy, authorities, raw, runner_configured=True).scored_route_enabled


def test_admission_carrying_the_generation_is_refused_as_a_cycle():
    raw = admission(generation_sha256="3" * 64)
    policy, authorities, _ = build_chain(raw)
    with pytest.raises(LabBindingRefused, match="cycle"):
        admit(policy, authorities, raw)


def test_wrong_signer_or_edited_registry_fails_the_real_validator():
    raw = admission()
    policy, authorities, _ = build_chain(raw, signer=_key()[0])
    with pytest.raises(ProviderAcceptanceError):
        admit(policy, authorities, raw)
    policy, authorities, _ = build_chain(raw)
    with pytest.raises(ProviderAcceptanceError):
        admit(policy | {"packet_digest": "0" * 64}, authorities, raw)


def test_other_admission_stale_candidate_and_wrong_case_are_refused():
    raw = admission()
    policy, authorities, _ = build_chain(raw)
    with pytest.raises(LabBindingRefused, match="does not name"):
        admit(policy, authorities, admission(cap_microusd=2_000_000))
    with pytest.raises(LabBindingRefused, match="stale or changed"):
        admit(policy, authorities, raw, installed_tree="9" * 40)
    for bad in (admission(case="BASELINE-C02-R1"), admission(providers=["openai", "claude", "antigravity"]),
                admission(prior_attempts=1)):
        p, a, _ = build_chain(bad)
        with pytest.raises(LabBindingRefused):
            admit(p, a, bad)


def test_first_slot_and_replay_are_refused():
    raw = admission()
    policy, authorities, _ = build_chain(raw)
    digest = hashlib.sha256(raw).hexdigest()
    with pytest.raises(LabBindingRefused, match="replay"):
        admit(policy, authorities, raw, prior_slots=[{"admission_sha256": digest}])
    with pytest.raises(LabBindingRefused, match="first slot"):
        admit(policy, authorities, raw, prior_slots=[{"admission_sha256": "0" * 64, "state": "orphaned"}])
    claim_first_slot(digest, [])
