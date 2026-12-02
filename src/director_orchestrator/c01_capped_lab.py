"""Lab-only C01 capped step: adoption and custody, exact v3 review evidence, owner-adopted caps,
durable first-slot claim, one tool-free proposal, scoped candidate, sandboxed receipt.

Every refusal comes before the one priced Responses request. The caps are read only from
the owner-adopted admission bytes, never from a caller object. The composed send stays
disabled (COMPOSED_SEND_ENABLED) until a full synthetic v3 review package is proven
through the real verifier; until then the step refuses after every pre-I/O gate passes.
"""
from datetime import datetime
import json
from typing import Mapping, Protocol

from .c01_capped_profile import CappedAdmission, admit_capped_attempt
from .c01_sandbox_runner import RunnerHeld, run_c01_tests
from .c01_scoped_proposal import decode_proposal, materialize
from .c01_v3_binding import LabBindingRefused, admit_c01_lab
from .provider_acceptance_v2 import ReviewContext
from .provider_acceptance_v3 import verify_two_party_acceptance

COMPOSED_SEND_ENABLED = False
CAP_FIELDS = ("enrollment_digest", "model", "max_total_tokens", "max_attempt_microusd",
              "settled_upper_microusd", "reservation_microusd", "not_after")


class SlotClaimer(Protocol):
    def claim(self, admission_sha256: str) -> bool:
        """Atomically record the lab's single slot; False when it is already taken."""


def adopted_caps(admission_bytes: bytes) -> CappedAdmission:
    """The caps the owner adopted: the admission's own closed caps object."""
    caps = json.loads(admission_bytes).get("caps")
    if not isinstance(caps, dict) or set(caps) != set(CAP_FIELDS) or any(
            type(caps[k]) is not int for k in CAP_FIELDS[2:6]) or type(caps["model"]) is not str:
        raise LabBindingRefused("the adopted admission does not carry exact signed caps")
    try:
        not_after = datetime.fromisoformat(caps["not_after"])
    except (TypeError, ValueError):
        raise LabBindingRefused("adopted cap expiry is malformed") from None
    return CappedAdmission("BASELINE-C01-R1", caps["enrollment_digest"], caps["model"], caps["max_total_tokens"],
                           caps["max_attempt_microusd"], caps["settled_upper_microusd"], caps["reservation_microusd"],
                           not_after, 0)


def run_capped_c01_step(*, policy, authorities, admission_bytes, prior_slots, installed_commit, installed_tree,
                        review_package: bytes, review_context: ReviewContext, slot_claimer: SlotClaimer | None,
                        enrollment, transport, context, now: datetime, owner_secret, work: Mapping,
                        work_packet: bytes, initial_files, allowed_paths, test_argv, runner, image_id):
    lab = admit_c01_lab(policy=policy, authorities=authorities, admission_bytes=admission_bytes,
                        prior_slots=prior_slots, runner_configured=runner is not None,
                        installed_commit=installed_commit, installed_tree=installed_tree)
    if not lab.scored_route_enabled:
        raise RunnerHeld(lab.hold_reason)
    if (type(review_context) is not ReviewContext or review_context.packet_digest != lab.admission_sha256
            or type(review_package) is not bytes):
        raise LabBindingRefused("exact v3 review evidence for this admission is missing")
    verify_two_party_acceptance(review_package, expected=review_context, authorities=authorities,
                                now=int(now.timestamp()), policy=policy)
    admit_capped_attempt(enrollment=enrollment, admission=adopted_caps(admission_bytes), transport=transport,
                         context=context, now=now, owner_secret=owner_secret)
    if slot_claimer is None or not callable(getattr(slot_claimer, "claim", None)):
        raise LabBindingRefused("no durable first-slot claim store")
    if not COMPOSED_SEND_ENABLED:
        raise LabBindingRefused("composed live send disabled: v3 review package integration is incomplete")
    if slot_claimer.claim(lab.admission_sha256) is not True:
        raise LabBindingRefused("the lab's first slot could not be claimed")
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
