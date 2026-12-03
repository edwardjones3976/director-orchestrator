"""Lab-only C01 capped launcher: exact-generation rollback, the single ACCEPTED v3 review read from
the pinned read-only journal, admission custody, owner-adopted caps, one bound request, the durable
one-time slot, one tool-free proposal, a scoped candidate and a sandboxed receipt.

Every refusal comes before the slot claim and the one priced Responses request. Review evidence is
never taken from the caller: the journal's own verify_record re-checks the stored ACCEPTED challenge
against the current owner-pinned registry. Live dispatch stays off unless the trusted launcher passes
live_enabled=True from protected configuration.
"""
from dataclasses import asdict
from datetime import datetime
import hashlib
import hmac
import json
import re
from typing import Mapping, Protocol

from .c01_capped_profile import CappedAdmission, admit_capped_attempt
from .c01_sandbox_runner import RunnerHeld, run_c01_tests
from .c01_scoped_proposal import candidate_digest, decode_proposal, materialize
from .c01_v3_binding import LabBindingRefused, admit_c01_lab
from .primary_activation_evidence import ActivationIdentity
from .provider_acceptance_v3 import TwoPartyAcceptanceJournal

AUTHOR = "claude"  # the material author of this candidate; it may never be its independent reviewer
REVIEWER = "openai"  # the native Codex reviewer family
CAP_FIELDS = ("enrollment_digest", "model", "max_total_tokens", "max_attempt_microusd",
              "reservation_microusd", "not_after")
_HEX64 = re.compile(r"[0-9a-f]{64}")
CASE_INPUT_SHA256 = "f655ad649ad866bf9c8b95ccacdf448c8a263fb1e76fb020b9a8a30ef7aacc49"  # frozen C01 case file


class SlotClaimer(Protocol):
    def rolled_back(self, generation: str) -> bool: ...

    def claim_unless_rolled_back(self, admission_sha256: str, generation: str) -> bool:
        """In one durable transaction: refuse a rolled-back generation, else claim the lab's single slot."""


def lab_generation(identity, admission_sha256: str) -> str:
    """The exact generation a rollback names, derived from the verified activation identity and the
    owner-adopted admission digest; it is never supplied by the caller."""
    document = {"activation": asdict(identity), "admission_sha256": admission_sha256}
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def adopted_caps(admission_bytes: bytes) -> CappedAdmission:
    """The caps the owner adopted: the admission's own closed caps object. Owner-tracked funding
    (funding = "owner-tracked") has no numeric total; an older numeric admission names its settled total."""
    caps = json.loads(admission_bytes).get("caps")
    owner_tracked = isinstance(caps, dict) and caps.get("funding") == "owner-tracked"
    fields = set(CAP_FIELDS) | ({"funding"} if owner_tracked else {"settled_upper_microusd"})
    if (not isinstance(caps, dict) or set(caps) != fields or type(caps["model"]) is not str
            or any(type(caps[k]) is not int for k in ("max_total_tokens", "max_attempt_microusd",
                                                       "reservation_microusd"))
            or (not owner_tracked and type(caps["settled_upper_microusd"]) is not int)):
        raise LabBindingRefused("the adopted admission does not carry exact signed caps")
    try:
        not_after = datetime.fromisoformat(caps["not_after"])
    except (TypeError, ValueError):
        raise LabBindingRefused("adopted cap expiry is malformed") from None
    return CappedAdmission("BASELINE-C01-R1", caps["enrollment_digest"], caps["model"], caps["max_total_tokens"],
                           caps["max_attempt_microusd"], None if owner_tracked else caps["settled_upper_microusd"],
                           caps["reservation_microusd"], not_after, 0)


def accepted_review(journal, identity):
    """The single ACCEPTED challenge in the pinned read-only two-party journal, re-verified by the journal."""
    if type(journal) is not TwoPartyAcceptanceJournal or journal.read_only is not True:
        raise LabBindingRefused("acceptance must come from the pinned read-only two-party v3 journal")
    if type(identity) is not ActivationIdentity:
        raise LabBindingRefused("the exact activation identity is required")
    _revision, state = journal.load()
    accepted = [s for s in (state or {}).get("stages", []) if isinstance(s, dict) and s.get("stage") == "ACCEPTED"]
    if len(accepted) != 1:
        raise LabBindingRefused("exactly one ACCEPTED challenge is required")
    journal.verify_record(identity, accepted[0])
    policy = journal.policy()
    authorities = journal.authorities(policy)
    authors = set(policy["material_author_providers"])
    if AUTHOR not in authors or authorities["independent_review"].provider != REVIEWER or REVIEWER in authors:
        raise LabBindingRefused("the independent review must be native Codex and never the material author")
    return policy, authorities


def run_capped_c01_step(*, journal, identity, admission_bytes, prior_slots,
                        installed_commit, installed_tree, slot_claimer: SlotClaimer | None, enrollment, transport,
                        context, now: datetime, owner_secret, work: Mapping, work_packet: bytes, initial_files,
                        allowed_paths, test_argv, runner, image_id, live_enabled: bool = False):
    policy, authorities = accepted_review(journal, identity)
    if (identity.candidate_commit, identity.candidate_tree) != (installed_commit, installed_tree):
        raise LabBindingRefused("the installed candidate differs from the accepted one")
    lab = admit_c01_lab(policy=policy, authorities=authorities, admission_bytes=admission_bytes,
                        prior_slots=prior_slots, runner_configured=runner is not None,
                        installed_commit=installed_commit, installed_tree=installed_tree)
    if not lab.scored_route_enabled:
        raise RunnerHeld(lab.hold_reason)
    generation = lab_generation(identity, lab.admission_sha256)
    if (slot_claimer is None or not callable(getattr(slot_claimer, "claim_unless_rolled_back", None))
            or slot_claimer.rolled_back(generation) is not False):
        raise LabBindingRefused("this generation is rolled back or its custody store is missing")
    bound = json.loads(admission_bytes)
    if (bound.get("sandbox_image") != image_id or bound.get("case_input_sha256") != CASE_INPUT_SHA256
            or bound.get("case_files_digest") != candidate_digest(dict(initial_files))
            or bound.get("allowed_paths") != sorted(allowed_paths)):
        raise LabBindingRefused("the admission does not bind this sandbox image and the frozen C01 input")
    if (type(work_packet) is not bytes or not hmac.compare_digest(
            "sha256:" + hashlib.sha256(work_packet).hexdigest(), str(getattr(enrollment, "work_packet_digest", "")))):
        raise LabBindingRefused("the single request differs from the enrolled work packet")
    admit_capped_attempt(enrollment=enrollment, admission=adopted_caps(admission_bytes), transport=transport,
                         context=context, now=now, owner_secret=owner_secret)
    if live_enabled is not True:
        raise LabBindingRefused("live dispatch is not enabled for this lab")
    if slot_claimer.claim_unless_rolled_back(lab.admission_sha256, generation) is not True:
        raise LabBindingRefused("the lab's first slot could not be claimed (rolled back or already taken)")
    try:
        result = transport.send(work_packet, context=context)
    finally:
        # Sent or ambiguous, the one slot is used up; it is never released for a retry.
        mark = getattr(slot_claimer, "mark_spent", None)
        if callable(mark):
            mark(lab.admission_sha256)
    proposal = decode_proposal(result, work=work)
    candidate = materialize(initial_files, allowed_paths, proposal, test_argv)
    return candidate, run_c01_tests(runner, candidate, image_id=image_id)
