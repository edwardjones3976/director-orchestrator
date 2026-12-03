"""Lab-only C01 capped OpenAI+Claude profile: one tool-free Responses attempt under exact signed bounds.

Pure pre-I/O admission. The existing owner-signed Responses meter enrollment binds
the account, project, model, tier, tariff and attempt; this adds the C01 lab bounds
(token and cost cap, single attempt, cumulative total under the owner's $20) and
refuses before any request when anything is absent, changed or expired.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
from math import ceil

from .entitlement_contracts import canonical_json_bytes, document_digest
from .primary_transports import OpenAIResponsesPacketTransport
from .response_meter import ResponseMeterEnrollment

COHORT = frozenset({"openai", "claude"})
TOTAL_CAP_MICROUSD = 20_000_000


class CappedAttemptRefused(RuntimeError):
    """The capped attempt is not admitted; no request was made."""


@dataclass(frozen=True)
class CappedAdmission:
    case: str
    enrollment_digest: str
    model: str
    max_total_tokens: int
    max_attempt_microusd: int
    settled_upper_microusd: int | None  # None: the owner tracks cumulative spend
    reservation_microusd: int
    not_after: datetime
    prior_attempts: int


def worst_case_microusd(enrollment: ResponseMeterEnrollment, total_tokens: int) -> int:
    """Every token priced at the dearest signed rate: an upper bound, never an estimate."""
    rate = max(enrollment.input_microusd_per_million, enrollment.cached_input_microusd_per_million,
               enrollment.output_microusd_per_million)
    return ceil(total_tokens * rate / 1_000_000)


def _refuse(condition, reason):
    if not condition:
        raise CappedAttemptRefused(reason)


def admit_capped_attempt(*, enrollment, admission, transport, context, now: datetime, owner_secret: bytes) -> None:
    _refuse(type(enrollment) is ResponseMeterEnrollment and type(admission) is CappedAdmission,
            "capped attempt needs the typed enrollment and admission")
    expected = hmac.new(owner_secret, canonical_json_bytes(enrollment.signing_document()), hashlib.sha256).hexdigest()
    _refuse(hmac.compare_digest(expected, enrollment.owner_signature), "meter enrollment signature invalid")
    digest = document_digest(enrollment.model_dump(mode="json"))
    _refuse(hmac.compare_digest(digest, admission.enrollment_digest)
            and getattr(context, "enrollment_digest", digest) == digest, "enrollment differs from the admitted one")
    _refuse(now.tzinfo is not None and enrollment.valid_from <= now < admission.not_after <= enrollment.expires_at,
            "enrollment or admission is not current")
    _refuse(type(transport) is OpenAIResponsesPacketTransport and transport.response_meter is not None
            and transport.model == enrollment.model == admission.model
            and transport.api_url == enrollment.origin + "/v1/responses",
            "transport is not the enrolled metered Responses route")
    _refuse(admission.prior_attempts == 0, "the single capped attempt was already used; no retries")
    tokens = getattr(context, "total_token_limit", None)
    _refuse(type(tokens) is int and 0 < tokens <= admission.max_total_tokens, "token limit is absent or over the cap")
    try:
        budget = Decimal(str(getattr(context, "budget_usd"))) * 1_000_000
    except (InvalidOperation, AttributeError):
        raise CappedAttemptRefused("attempt budget is absent") from None
    _refuse(budget.is_finite() and 0 < budget <= admission.max_attempt_microusd,
            "attempt budget is outside the admitted cap")
    _refuse(worst_case_microusd(enrollment, tokens) <= min(admission.max_attempt_microusd, budget),
            "worst-case token cost exceeds the attempt cap or the carried budget")
    _refuse(admission.max_attempt_microusd <= admission.reservation_microusd,
            "the verified reservation does not cover the signed attempt cap")
    # Owner-tracked funding carries no numeric total; an older numeric admission keeps its ceiling.
    _refuse(admission.settled_upper_microusd is None
            or (type(admission.settled_upper_microusd) is int and 0 <= admission.settled_upper_microusd
                and admission.settled_upper_microusd + admission.reservation_microusd < TOTAL_CAP_MICROUSD),
            "cumulative spend would not stay under the owner's total")
