"""Lab-only C01 entry point: the one bounded command that runs the capped C01 step.

Every input comes from a SHA-256-pinned lab configuration and the files it pins: the read-only two-party
v3 journal and its owner registry, the owner-adopted admission, the frozen C01 case (initial files, allowed
paths and the run_tests argv come from the case itself), the single work packet and the signed meter
enrollment. The installed commit and tree are read from git in the repository root, which must be clean.
The real metered Responses transport, the Docker runner and the lab slot journal are built here and bound
to that admission before any paid send. Live dispatch is off unless the pinned configuration says
live_enabled: true. The OpenAI key comes from the environment and the meter authority from the caller's
database handle; neither is ever read from the configuration file.
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import subprocess
from time import monotonic

from . import c01_capped_lab
from .c01_lab_runtime import DockerSandboxRunner, LabSlotJournal
from .c01_v3_binding import LabBindingRefused
from .entitlement_contracts import document_digest
from .langgraph_runtime import ProviderAdapterContext
from .primary_activation_evidence import ActivationIdentity
from .primary_transports import OpenAIResponsesPacketTransport
from .provider_acceptance_v3 import TwoPartyAcceptanceJournal
from .response_meter import EnrolledResponseMeter, ResponseMeterEnrollment

CONFIG_FIELDS = frozenset({
    "journal_path", "registry_path", "registry_sha256", "admission_path", "admission_sha256", "case_path",
    "work_packet_path", "work_packet_sha256", "enrollment_path", "enrollment_sha256", "repository_root",
    "slot_journal_path", "docker", "docker_context", "image_id", "scratch_root", "timeout_seconds",
    "total_token_limit", "budget_usd", "fencing_generation", "writer_token_digest", "live_enabled"})
MAX_PINNED_BYTES = 1_048_576


def _pinned(path, digest) -> bytes:
    with open(path, "rb") as handle:
        raw = handle.read(MAX_PINNED_BYTES + 1)
    if len(raw) > MAX_PINNED_BYTES or not isinstance(digest, str) or sha256(raw).hexdigest() != digest:
        raise LabBindingRefused("a pinned lab input differs from its pin: " + os.path.basename(str(path)))
    return raw


def installed_revision(root: str, run=subprocess.run) -> tuple[str, str]:
    """The commit and tree actually checked out, from git; a modified tracked file refuses."""
    def git(*args):
        done = run(["git", "-C", root, *args], capture_output=True, text=True, timeout=30, shell=False, check=False)
        if done.returncode != 0:
            raise LabBindingRefused("the installed revision is unreadable")
        return done.stdout.strip()
    if git("status", "--porcelain", "--untracked-files=no"):
        raise LabBindingRefused("the installed checkout is not clean")
    return git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")


def run_c01_lab(config_path: str, config_sha256: str, *, budget_authority, pool, environ=os.environ,
                git_run=subprocess.run, popen=subprocess.Popen, control=subprocess.run):
    cfg = json.loads(_pinned(config_path, config_sha256))
    if not isinstance(cfg, dict) or set(cfg) != CONFIG_FIELDS:
        raise LabBindingRefused("the lab configuration is not the closed C01 shape")
    journal = TwoPartyAcceptanceJournal(cfg["journal_path"], cfg["registry_path"], cfg["registry_sha256"],
                                        read_only=True)
    identity = ActivationIdentity(**journal.policy()["activation"])
    admission = _pinned(cfg["admission_path"], cfg["admission_sha256"])
    case = json.loads(_pinned(cfg["case_path"], c01_capped_lab.CASE_INPUT_SHA256))
    run_tests = [a for a in case.get("actions", []) if isinstance(a, dict) and a.get("op") == "run_tests"]
    if len(run_tests) != 1:
        raise LabBindingRefused("the frozen case must name exactly one run_tests action")
    work_packet = _pinned(cfg["work_packet_path"], cfg["work_packet_sha256"])
    work = json.loads(work_packet)
    enrollment = ResponseMeterEnrollment.model_validate_json(_pinned(cfg["enrollment_path"], cfg["enrollment_sha256"]))
    commit, tree = installed_revision(cfg["repository_root"], git_run)
    key = environ.get("OPENAI_API_KEY", "")
    if not key:
        raise LabBindingRefused("no OpenAI key in the lab environment")
    transport = OpenAIResponsesPacketTransport(
        api_key=key, model=enrollment.model,
        response_meter=EnrolledResponseMeter(enrollment=enrollment, authority=budget_authority, pool=pool))
    context = ProviderAdapterContext(
        task_id=work["task_id"], assignment_id=work["assignment_id"], idempotency_key=work["idempotency_key"],
        work_packet_digest="sha256:" + sha256(work_packet).hexdigest(), writer_token_digest=cfg["writer_token_digest"],
        timeout_seconds=cfg["timeout_seconds"], budget_usd=cfg["budget_usd"], max_hops=1, max_revisions=0,
        allowed_tools=(), allowed_external_effects=(), fencing_generation=cfg["fencing_generation"],
        total_token_limit=cfg["total_token_limit"], deadline=monotonic() + cfg["timeout_seconds"],
        enrollment_digest=document_digest(enrollment.model_dump(mode="json")))
    runner = DockerSandboxRunner(docker=cfg["docker"], context=cfg["docker_context"], image_id=cfg["image_id"],
                                 scratch_root=cfg["scratch_root"], popen=popen, control=control)
    state = case["initial_state"]
    return c01_capped_lab.run_capped_c01_step(
        journal=journal, identity=identity, admission_bytes=admission, prior_slots=[], installed_commit=commit,
        installed_tree=tree, slot_claimer=LabSlotJournal(cfg["slot_journal_path"]), enrollment=enrollment,
        transport=transport, context=context, now=datetime.now(timezone.utc),
        owner_secret=budget_authority.entitlements._owner_authority_secret, work=work, work_packet=work_packet,
        initial_files=state["repository"]["files"], allowed_paths=tuple(state["allowed_paths"]),
        test_argv=tuple(run_tests[0]["argv"]), runner=runner, image_id=cfg["image_id"],
        live_enabled=cfg["live_enabled"] is True)
