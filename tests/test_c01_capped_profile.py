"""Offline synthetic checks for the C01 capped attempt admission (synthetic key and signature; no request)."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from types import SimpleNamespace

import pytest

from director_orchestrator.c01_capped_profile import (
    CappedAdmission, CappedAttemptRefused, admit_capped_attempt, worst_case_microusd,
)
from director_orchestrator.entitlement_contracts import canonical_json_bytes, document_digest
from director_orchestrator.primary_transports import OpenAIResponsesPacketTransport
from director_orchestrator.response_meter import ResponseMeterEnrollment

SECRET = b"synthetic-owner-secret-for-offline-tests"
NOW = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)


def enrollment(**change):
    doc = dict(schema_version="responses-meter-enrollment/v1", authority_digest="a" * 64,
               attempt_digest="sha256:" + "b" * 64, project_id="plan20-lab", task_id="stock", assignment_id="a1",
               work_packet_digest="sha256:" + "c" * 64, credential_digest="d" * 64, organization_id="org-synthetic",
               api_project_id="proj-synthetic", model="gpt-synthetic", service_tier="default",
               origin="https://api.openai.com", tariff_id="tariff-1", input_microusd_per_million=2_000_000,
               cached_input_microusd_per_million=500_000, output_microusd_per_million=8_000_000,
               valid_from=NOW - timedelta(hours=1), expires_at=NOW + timedelta(hours=1), owner_signature="0" * 64)
    doc.update(change)
    unsigned = ResponseMeterEnrollment(**doc)
    signature = hmac.new(SECRET, canonical_json_bytes(unsigned.signing_document()), hashlib.sha256).hexdigest()
    return unsigned.model_copy(update={"owner_signature": signature})


def setup(**admission_change):
    e = enrollment()
    admission = CappedAdmission("BASELINE-C01-R1", document_digest(e.model_dump(mode="json")), "gpt-synthetic",
                                40_000, 1_000_000, 0, 2_000_000, NOW + timedelta(minutes=30), 0)
    transport = OpenAIResponsesPacketTransport(api_key="synthetic-not-a-key", model="gpt-synthetic",
                                               response_meter=object())
    context = SimpleNamespace(total_token_limit=40_000, budget_usd=0.5)
    return dict(enrollment=e, admission=replace(admission, **admission_change), transport=transport,
                context=context, now=NOW, owner_secret=SECRET)


def test_exact_capped_attempt_is_admitted():
    args = setup()
    admit_capped_attempt(**args)
    assert worst_case_microusd(args["enrollment"], 40_000) == 320_000


@pytest.mark.parametrize("mutate", [
    lambda a: a.update(owner_secret=b"other"),
    lambda a: a.update(enrollment=a["enrollment"].model_copy(update={"model": "gpt-other"})),
    lambda a: a.update(now=NOW + timedelta(hours=2)),
    lambda a: a.update(now=NOW.replace(tzinfo=None)),
    lambda a: a.update(admission=replace(a["admission"], not_after=NOW + timedelta(hours=3))),
    lambda a: a.update(admission=replace(a["admission"], prior_attempts=1)),
    lambda a: a.update(admission=replace(a["admission"], max_total_tokens=10_000)),
    lambda a: a.update(admission=replace(a["admission"], max_attempt_microusd=300_000)),
    lambda a: a.update(admission=replace(a["admission"], settled_upper_microusd=18_000_000)),
    lambda a: a.update(admission=replace(a["admission"], enrollment_digest="sha256:" + "0" * 64)),
    lambda a: a.update(context=SimpleNamespace(total_token_limit=None, budget_usd=0.5)),
    lambda a: a.update(context=SimpleNamespace(total_token_limit=40_000)),
    lambda a: a.update(context=SimpleNamespace(total_token_limit=40_000, budget_usd=5)),
    # C2 finding: 40,000 tokens at the dearest rate is 320,000 microUSD, above a 0.25 USD carried budget.
    lambda a: a.update(context=SimpleNamespace(total_token_limit=40_000, budget_usd=0.25)),
    lambda a: a.update(context=SimpleNamespace(total_token_limit=40_000, budget_usd=0.5, enrollment_digest="x")),
    lambda a: a.update(transport=OpenAIResponsesPacketTransport(api_key="k", model="gpt-synthetic")),
    lambda a: a.update(transport=OpenAIResponsesPacketTransport(api_key="k", model="gpt-synthetic",
                                                                response_meter=object(), api_url="http://x/v1/responses")),
])
def test_absent_changed_or_expired_authority_is_refused_before_io(mutate):
    args = setup()
    mutate(args)
    with pytest.raises(CappedAttemptRefused):
        admit_capped_attempt(**args)
