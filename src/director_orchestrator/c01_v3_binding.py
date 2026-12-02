"""Lab-only C01 binding to the owner's v3 adoption, first-slot custody and replay refusal.

One-way chain, no cycle: the admission bytes name the case, cohort, candidate and caps
but never the generation or registry; the owner-signed v3 registry's packet_digest
names the admission; the generation manifest names the registry. Adoption is checked
by the real provider_acceptance_v3.validate_adoption. Nothing here starts, signs or
reads anything outside memory; the scored route stays off without a trusted runner.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
from typing import Any, Mapping, Sequence

from .provider_acceptance_v3 import validate_adoption

CASE = "BASELINE-C01-R1"
COHORT = ("claude", "openai")
# Any of these inside the admission would make the adoption chain circular.
CYCLE_FIELDS = frozenset({"generation_sha256", "generation_manifest_sha256", "registry_sha256",
                          "registry_digest", "owner_adoption", "policy_digest"})
MAX_ADMISSION_BYTES = 16384


class LabBindingRefused(ValueError):
    """The C01 lab is not admitted; nothing was started."""


@dataclass(frozen=True)
class AdmittedLab:
    admission_sha256: str
    candidate_commit: str
    candidate_tree: str
    scored_route_enabled: bool
    hold_reason: str


def _admission(admission_bytes: bytes) -> dict[str, Any]:
    if type(admission_bytes) is not bytes or not 0 < len(admission_bytes) <= MAX_ADMISSION_BYTES:
        raise LabBindingRefused("admission bytes are absent or unbounded")
    try:
        doc = json.loads(admission_bytes)
    except ValueError:
        raise LabBindingRefused("admission is not JSON") from None
    if not isinstance(doc, dict) or CYCLE_FIELDS & set(doc):
        raise LabBindingRefused("admission must not name the generation or registry (cycle)")
    if (doc.get("case") != CASE or doc.get("providers") != list(COHORT) or doc.get("prior_attempts") != 0
            or any(type(doc.get(k)) is not str or len(doc[k]) != 40 for k in ("candidate_commit", "candidate_tree"))):
        raise LabBindingRefused("admission does not bind the C01 case, two-family cohort, candidate and first slot")
    return doc


def claim_first_slot(admission_sha256: str, prior_slots: Sequence[Mapping[str, Any]]) -> None:
    """The lab runs once: any prior slot (active, orphaned or this same admission) refuses."""
    if any(hmac.compare_digest(str(row.get("admission_sha256", "")), admission_sha256) for row in prior_slots):
        raise LabBindingRefused("this admission was already used (replay)")
    if prior_slots:
        raise LabBindingRefused("the lab's first slot is already taken")


def admit_c01_lab(*, policy: Mapping[str, Any], authorities, admission_bytes: bytes,
                  prior_slots: Sequence[Mapping[str, Any]], runner_configured: bool,
                  installed_commit: str, installed_tree: str) -> AdmittedLab:
    validate_adoption(policy, authorities)
    admission_sha256 = hashlib.sha256(admission_bytes).hexdigest() if type(admission_bytes) is bytes else ""
    doc = _admission(admission_bytes)
    if not hmac.compare_digest(str(policy.get("packet_digest", "")), admission_sha256):
        raise LabBindingRefused("the owner-adopted registry does not name this admission")
    if (doc["candidate_commit"], doc["candidate_tree"]) != (installed_commit, installed_tree):
        raise LabBindingRefused("installed candidate differs from the admitted one (stale or changed)")
    claim_first_slot(admission_sha256, prior_slots)
    return AdmittedLab(admission_sha256, doc["candidate_commit"], doc["candidate_tree"],
                       scored_route_enabled=bool(runner_configured) is True,
                       hold_reason="" if runner_configured else "no trusted sandbox runner: scored route off")
