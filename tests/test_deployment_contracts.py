# [[OpenAI Codex | GPT-6 | 2026-09-27 | 19:38 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 17:09 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 16:49 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 11:54 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 10:03 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 | 2026-09-26 | 22:05 UTC | BEGIN]]
# [[Claude Code | Claude Opus 5.5 | 2026-09-23 | 06:34 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 Astra | 2026-09-13 | 16:58 UTC | BEGIN]]
# [[Claude Code | Claude Opus 5 | 2026-09-13 | 04:27 UTC | BEGIN]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-13 | 03:50 UTC | BEGIN]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-13 | 02:45 UTC | BEGIN]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-12 | 22:36 UTC | BEGIN]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-12 | 14:05 UTC | BEGIN]]
# [[Gemini Antigravity | Gemini 3.1 Pro (High) | 2026-09-12 | 12:24 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 Astra | 2026-09-10 | 18:04 UTC | BEGIN]]
# [[Claude Cowork | Claude Opus 5 | 2026-09-10 | 03:25 UTC | BEGIN]]
# [[Claude Cowork | Claude Opus 5 | 2026-09-09 | 23:10 UTC | BEGIN]]
# [[OpenAI Codex | GPT-6 | 2026-09-08 | 00:20 UTC | BEGIN]]
# [[Claude | Claude Opus 5 | 2026-09-02 | 04:15 UTC | BEGIN]]
# [[OpenAI Codex | GPT-5.6 | 2026-08-31 | 23:18 UTC | BEGIN]]
# [[OpenAI Codex | GPT-5.6 | 2026-08-25 | 10:06 UTC | BEGIN]]
# [[Codex | GPT-5.6 | 2026-08-23 | 20:19 UTC | BEGIN]]
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from director_orchestrator.documentation import read_document
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# Bounds of the WINDIAG node_timeout grammar in scripts/run-tests-parallel.py.
_WINDIAG_MS_MAX = 3_600_000
_WINDIAG_LENGTH_MAX = 1 << 30
_WINDIAG_CODE_MAX = 0xFFFFFFFF


def _node_timeout_note(code, spawn_seconds, wait_seconds, drain_seconds, stdout, stderr):
    """One fixed scalar line: never argv, input, output text or messages."""
    alive = code is None
    if alive or type(code) is not int or not 0 <= code <= _WINDIAG_CODE_MAX:
        code = -1

    def milliseconds(seconds):
        if type(seconds) not in (int, float) or not math.isfinite(seconds):
            return 0
        return min(_WINDIAG_MS_MAX, max(0, round(seconds * 1000)))

    spawn, wait, drain = map(milliseconds, (spawn_seconds, wait_seconds, drain_seconds))
    out, err = (min(_WINDIAG_LENGTH_MAX, len(text or "")) for text in (stdout, stderr))
    return (f"WINDIAG node_timeout alive={int(alive)} code={code} spawn_ms={spawn} wait_ms={wait} "
            f"drain_ms={drain} out={out} err={err}")


def _run_status_process(argv, *, input_text, timeout):
    """subprocess.run(input=, text UTF-8, capture_output, timeout, check=True).

    Popen/communicate keep CPython 3.12 run() semantics: on TimeoutExpired
    the child is killed, then drained with communicate() on Windows (wait()
    elsewhere), and the original exception is re-raised with only a fixed
    scalar note added. The child is polled inside the handler, after the
    deadline has already elapsed, so alive= is the state when observed,
    not exactly at the deadline.
    """
    started = time.monotonic()
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8") as process:
        spawned = time.monotonic()
        try:
            stdout, stderr = process.communicate(input_text, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            observed = time.monotonic()
            code = process.poll()
            process.kill()
            if os.name == "nt":
                error.stdout, error.stderr = process.communicate()
            else:
                process.wait()
            error.add_note(_node_timeout_note(code, spawned - started, observed - spawned,
                                              time.monotonic() - observed, error.stdout, error.stderr))
            raise
        except BaseException:
            process.kill()
            raise
        code = process.poll()
        if code:
            raise subprocess.CalledProcessError(code, process.args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(process.args, code, stdout, stderr)


class DeploymentContractTests(unittest.TestCase):
    def _run_status_sequence(self, responses):
        workflow = json.loads(
            read_document(ROOT / "n8n/workflows/director-status.json")
        )
        code = next(node for node in workflow["nodes"] if node["name"] == "Diff Readiness")
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required to execute the stored n8n status code")
        result = _run_status_process(
            [node, "-e", """
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const run = new Function('items', '$getWorkflowStaticData', input.code);
const store = {};
const outputs = input.responses.map(json => run([{json}], () => store));
process.stdout.write(JSON.stringify({outputs, store}));
"""],
            input_text=json.dumps({"code": code["parameters"]["jsCode"], "responses": responses}),
            # The script itself runs in milliseconds; the budget only covers a
            # Node cold start, which exceeded 10 s on loaded hosted Windows shards.
            timeout=60,
        )
        return json.loads(result.stdout)

    def _status_response(self, **providers):
        return {"statusCode": 200, "body": {
            "providers": {name: providers.get(name, True) for name in (
                "slack", "openai_director", "cursor", "claude", "gemini", "grok", "perplexity"
            )},
            "parallel_dispatch": {"enabled": False, "kill_switch_open": True},
            "langgraph_primary": {"ambiguous_effect_count": 0},
        }}

    def test_status_executes_provider_changes_and_suppresses_unchanged_health(self):
        healthy = self._status_response()
        down = self._status_response(gemini=False)
        result = self._run_status_sequence([healthy, healthy, down, down, healthy])
        initial, quiet, changed, still_down, recovered = result["outputs"]
        self.assertEqual(len(initial), 1)
        self.assertEqual(quiet, [])
        self.assertEqual(still_down, [])
        self.assertEqual(changed[0]["json"]["changed"], ["provider_gemini_ready"])
        self.assertIn("true → false", changed[0]["json"]["text"])
        self.assertIn("false → true", recovered[0]["json"]["text"])
        watched = json.loads(result["store"]["lastWatched"])
        self.assertEqual(sum(key.startswith("provider_") for key in watched), 7)

    def test_status_executes_transport_http_and_repeated_ambiguity_alarms(self):
        ambiguous = self._status_response()
        ambiguous["body"]["langgraph_primary"]["ambiguous_effect_count"] = 1
        stopped = self._status_response()
        stopped["body"]["parallel_dispatch"]["kill_switch_open"] = False
        stopped["body"]["parallel_dispatch"]["enabled"] = True
        responses = [{"error": "connection refused"}, {"statusCode": 503},
                     ambiguous, ambiguous, stopped]
        result = self._run_status_sequence(responses)
        for index, output in enumerate(result["outputs"]):
            if index in (1, 3):
                self.assertEqual(output, [])
                continue
            with self.subTest(response=index):
                self.assertEqual(len(output), 1)
                self.assertIs(output[0]["json"]["alarm"], True)
        self.assertIn("unreachable", result["outputs"][0][0]["json"]["text"])
        self.assertIn("ambiguous effects", result["outputs"][2][0]["json"]["text"])
        self.assertIn("kill switch engaged while parallel dispatch is enabled", result["outputs"][4][0]["json"]["text"])

    def test_status_treats_engaged_kill_switch_as_expected_while_parallel_dispatch_is_disabled(self):
        healthy = self._status_response()
        engaged = self._status_response()
        engaged["body"]["parallel_dispatch"]["kill_switch_open"] = False
        engaged_enabled = self._status_response()
        engaged_enabled["body"]["parallel_dispatch"]["kill_switch_open"] = False
        engaged_enabled["body"]["parallel_dispatch"]["enabled"] = True

        result = self._run_status_sequence([healthy, engaged, engaged, engaged, engaged_enabled])
        initial, changed, quiet1, quiet2, alarmed = result["outputs"]

        self.assertEqual(len(initial), 1)
        self.assertEqual(len(changed), 1)
        self.assertIs(changed[0]["json"]["alarm"], False)
        self.assertEqual(changed[0]["json"]["changed"], ["parallel_dispatch_kill_switch_open"])
        self.assertEqual(quiet1, [])
        self.assertEqual(quiet2, [])
        self.assertEqual(len(alarmed), 1)
        self.assertIs(alarmed[0]["json"]["alarm"], True)
        self.assertIn("kill switch engaged while parallel dispatch is enabled", alarmed[0]["json"]["text"])

        watched = json.loads(result["store"]["lastWatched"])
        self.assertIn("parallel_dispatch_enabled", watched)

    def test_status_only_emits_fixed_boolean_provider_fields(self):
        response = self._status_response(gemini="sensitive-test-value", grok={"key": "sensitive-test-value"})
        response["body"]["providers"]["api_key"] = "sensitive-test-value"
        response["body"]["credentials"] = {"token": "sensitive-test-value"}
        result = self._run_status_sequence([response])
        self.assertNotIn("sensitive-test-value", json.dumps(result))
        self.assertNotIn("api_key", json.dumps(result))
        watched = json.loads(result["store"]["lastWatched"])
        self.assertIsNone(watched["provider_gemini_ready"])
        self.assertIsNone(watched["provider_grok_ready"])
        self.assertIs(watched["provider_openai_director_ready"], True)

    def test_status_lease_loss_recovery_and_timestamp_updates(self):
        import copy
        healthy = self._status_response()
        healthy['body']['langgraph_primary'].update(new_intake_requested=True, writer_lease_ready=True, intake_lease_last_renewal_at='2026-09-13T13:40:00+00:00')
        tick = copy.deepcopy(healthy)
        tick['body']['langgraph_primary']['intake_lease_last_renewal_at'] = '2026-09-13T13:40:10+00:00'
        lost = copy.deepcopy(tick)
        lost['body']['langgraph_primary']['writer_lease_ready'] = False
        lost['body']['langgraph_primary']['lease_renewal_failure_category'] = 'intake_renewal_failed'
        outputs = self._run_status_sequence([healthy, tick, lost, lost, tick])['outputs']
        self.assertEqual(outputs[1], [])
        self.assertEqual(outputs[3], [])
        self.assertTrue(outputs[2][0]['json']['alarm'])
        self.assertIn('13:40:10', outputs[2][0]['json']['text'])
        self.assertFalse(outputs[4][0]['json']['alarm'])
        self.assertIn('provider_gemini_configured', outputs[0][0]['json']['text'])
        lost['body']['langgraph_primary']['intake_lease_last_renewal_at'] = 'secret-token'
        lost['body']['langgraph_primary']['lease_renewal_failure_category'] = 'secret-token'
        self.assertNotIn('secret-token', json.dumps(self._run_status_sequence([lost])))

    def test_status_connects_schedule_health_diff_and_slack_without_other_routes(self):
        workflow = json.loads(
            read_document(ROOT / "n8n/workflows/director-status.json")
        )
        names = ["Every 5 minutes", "Read Health", "Diff Readiness", "Post Status"]
        self.assertEqual({node["name"] for node in workflow["nodes"]}, set(names))
        self.assertEqual(workflow["connections"], {
            source: {"main": [[{"node": target, "type": "main", "index": 0}]]}
            for source, target in zip(names, names[1:])
        })
        health = next(node for node in workflow["nodes"] if node["name"] == "Read Health")
        self.assertEqual(health["parameters"]["url"], "http://orchestrator:8080/health")
        self.assertEqual(health["onError"], "continueRegularOutput")
        self.assertTrue(health["parameters"]["options"]["response"]["response"]["fullResponse"])

    def test_default_primary_postgres_is_dedicated_healthy_and_default_off(self):
        compose = read_document(ROOT / "docker-compose.yml")
        environment = read_document(ROOT / ".env.example")
        primary_db = compose.split("  langgraph-primary-db:\n", 1)[1].split(
            "\n  slackbot:", 1
        )[0]
        orchestrator = compose.split("  orchestrator:\n", 1)[1].split(
            "\n  langgraph-primary-db:", 1
        )[0]
        n8n_db = compose.split("  n8n-db:\n", 1)[1].split("\n  n8n:", 1)[0]

        self.assertIn("postgres:17-alpine@sha256:", primary_db)
        self.assertIn("POSTGRES_USER: director_primary", primary_db)
        self.assertIn("POSTGRES_DB: director_primary", primary_db)
        self.assertIn(
            "POSTGRES_PASSWORD: ${LANGGRAPH_PRIMARY_POSTGRES_PASSWORD}", primary_db
        )
        self.assertIn(
            "langgraph-primary-db-data:/var/lib/postgresql/data", primary_db
        )
        self.assertIn("pg_isready -U director_primary -d director_primary", primary_db)
        self.assertIn("langgraph-primary-db:\n        condition: service_healthy", orchestrator)
        self.assertIn("LANGGRAPH_PRIMARY_POSTGRES_DSN:", orchestrator)
        self.assertIn("?sslmode=disable", orchestrator)
        self.assertNotIn("n8n-db-data", primary_db)
        self.assertNotIn("langgraph-primary-db-data", n8n_db)

        self.assertIn("LANGGRAPH_PRIMARY_ENABLED=false", environment)
        self.assertIn("LANGGRAPH_PRIMARY_NEW_INTAKE_ENABLED=false", environment)
        self.assertIn("ALLOW_PAID_RUNS=false", environment)
        self.assertIn(
            "LANGGRAPH_PRIMARY_POSTGRES_SCHEMA=director_primary_v1", environment
        )
        self.assertIn(
            "LANGGRAPH_PRIMARY_CHECKPOINT_NAMESPACE=default-director-primary-v1",
            environment,
        )
        self.assertIn("LANGGRAPH_PRIMARY_POSTGRES_DSN=\n", environment)
        self.assertIn(
            "LANGGRAPH_PRIMARY_OWNER_TOKEN=REPLACE_WITH_DISTINCT_RANDOM_SECRET",
            environment,
        )
        self.assertIn(
            "LANGGRAPH_PRIMARY_POSTGRES_PASSWORD=REPLACE_WITH_DISTINCT_RANDOM_SECRET",
            environment,
        )
        self.assertIn(
            "LANGGRAPH_PRIMARY_ALLOW_INSECURE_LOCAL_POSTGRES=false", environment
        )

    def test_default_primary_backup_and_restore_are_bounded_to_its_service(self):
        readme = read_document(ROOT / "README.html")
        section = readme.split(
            "### Default LangGraph-primary database (inactive by default)", 1
        )[1].split("\n## Slack app setup", 1)[0]

        self.assertIn("LANGGRAPH_PRIMARY_ENABLED=false", section)
        self.assertIn("LANGGRAPH_PRIMARY_NEW_INTAKE_ENABLED=false", section)
        self.assertIn("fail-closed staging and backup surface", section)
        self.assertIn("sslmode=verify-full", section)
        self.assertIn("pg_dump", section)
        self.assertIn("pg_restore", section)
        self.assertIn("--clean --if-exists", section)
        self.assertIn("--exit-on-error --single-transaction", section)
        self.assertIn("stop orchestrator slackbot", section)
        self.assertIn("langgraph-primary-db:/tmp/$backupName", section)
        self.assertNotIn("n8n-db:/tmp/$backupName", section)
        self.assertIn("never commit them", section)

    def test_readme_local_postgres_exception_matches_shipped_compose(self):
        readme = read_document(ROOT / "README.html")
        compose = read_document(ROOT / "docker-compose.yml")
        environment = read_document(ROOT / ".env.example")
        orchestrator = compose.split("  orchestrator:\n", 1)[1].split(
            "\n  langgraph-primary-db:", 1
        )[0]
        section = readme.split(
            "### Default LangGraph-primary database (inactive by default)", 1
        )[1].split("\n## Slack app setup", 1)[0]

        # The shipped defaults are the contract the prose must describe: the
        # closed .env value plus the orchestrator-only Compose override for the
        # exact local service hostname.
        self.assertIn(
            'LANGGRAPH_PRIMARY_ALLOW_INSECURE_LOCAL_POSTGRES: "true"', orchestrator
        )
        self.assertIn(
            "LANGGRAPH_PRIMARY_ALLOW_INSECURE_LOCAL_POSTGRES=false", environment
        )
        self.assertIn(
            'overrides it to `"true"` for the orchestrator service', section
        )
        self.assertIn("LANGGRAPH_PRIMARY_ALLOW_INSECURE_LOCAL_POSTGRES=false", section)
        self.assertIn("langgraph-primary-db", section)
        self.assertIn("container-only exception", section)
        self.assertNotIn(
            "unencrypted container-network transport\nwhile "
            "`LANGGRAPH_PRIMARY_ALLOW_INSECURE_LOCAL_POSTGRES=false`",
            section,
        )

    def test_n8n_forwards_the_authenticated_caller_header(self):
        workflow = json.loads(
            read_document(ROOT / "n8n" / "workflows" / "director-intake.json")
        )
        self.assertEqual(workflow["id"], "directorIntake")
        request_node = next(node for node in workflow["nodes"] if node["name"] == "Create Director Task")
        headers = request_node["parameters"]["headerParameters"]["parameters"]
        authorization = next(item["value"] for item in headers if item["name"] == "Authorization")
        attestation_headers = {
            item["name"]: item["value"]
            for item in headers
            if item["name"].startswith("X-Director-Intake-")
        }

        self.assertEqual(authorization, "={{ $json.headers.authorization }}")
        self.assertEqual(
            attestation_headers,
            {
                "X-Director-Intake-Issued-At": (
                    "={{ $json.headers['x-director-intake-issued-at'] }}"
                ),
                "X-Director-Intake-Nonce": (
                    "={{ $json.headers['x-director-intake-nonce'] }}"
                ),
                "X-Director-Intake-Signature": (
                    "={{ $json.headers['x-director-intake-signature'] }}"
                ),
            },
        )
        self.assertEqual(request_node["parameters"]["url"], "http://orchestrator:8080/v1/intake")
        self.assertNotIn("ORCHESTRATOR_SHARED_SECRET", json.dumps(workflow))

    def test_n8n_intake_limits_completed_execution_retention(self):
        workflow = json.loads(
            read_document(ROOT / "n8n" / "workflows" / "director-intake.json")
        )
        # n8n can persist incoming headers/body initially and defer physical
        # pruning. These settings control completion cleanup, not zero storage.
        settings = workflow["settings"]
        self.assertEqual(settings["saveDataErrorExecution"], "none")
        self.assertEqual(settings["saveDataSuccessExecution"], "none")
        self.assertIs(settings["saveManualExecutions"], False)
        self.assertIs(settings["saveExecutionProgress"], False)

    def _intake_workflow(self):
        return json.loads(
            read_document(ROOT / "n8n" / "workflows" / "director-intake.json")
        )

    def _intake_node(self, name):
        return next(node for node in self._intake_workflow()["nodes"] if node["name"] == name)

    def test_n8n_preserves_intake_body_and_refuses_redirects(self):
        request = self._intake_node("Create Director Task")
        self.assertEqual(request["parameters"]["method"], "POST")
        self.assertEqual(
            request["parameters"]["body"], "={{ JSON.stringify($json.body ?? $json) }}"
        )
        self.assertFalse(request.get("retryOnFail", False))
        self.assertFalse(request.get("continueOnFail", False))
        # A redirect would resend the caller's Authorization header to another host.
        self.assertIs(
            request["parameters"]["options"]["redirect"]["redirect"]["followRedirects"],
            False,
        )

    def test_n8n_relay_decides_before_its_caller_stops_waiting(self):
        # slack_bot._forward posts with httpx timeout=20. A relay that waits
        # longer than its caller cannot classify the outcome for anyone: the
        # gateway has already given up and recorded an unconfirmed delivery.
        request = self._intake_node("Create Director Task")
        self.assertLess(request["parameters"]["options"]["timeout"], 20_000)

    def test_n8n_accepts_only_an_exact_202_from_the_orchestrator(self):
        # The intake contract is 202. Any other 2xx is a contract violation and
        # must not be relayed to the gateway as an acceptance.
        request = self._intake_node("Create Director Task")
        self.assertIs(
            request["parameters"]["options"]["response"]["response"]["fullResponse"], True
        )
        gate = self._intake_node("Exactly 202")
        self.assertEqual(gate["type"], "n8n-nodes-base.if")
        self.assertIn(
            "$json.statusCode === 202",
            json.dumps(gate["parameters"]["conditions"]),
        )
        accepted = self._intake_node("Accepted")
        self.assertEqual(accepted["parameters"]["options"]["responseCode"], 202)
        # Body only. fullResponse also carries the upstream response headers.
        self.assertEqual(
            accepted["parameters"]["responseBody"], "={{ JSON.stringify($json.body) }}"
        )
        unexpected = self._intake_node("Unexpected Upstream Success")
        self.assertEqual(unexpected["parameters"]["options"]["responseCode"], 502)

    def test_n8n_reports_a_definite_refusal_and_stays_silent_on_ambiguity(self):
        # The invariant this replaces asserted onError == "stopWorkflow", which
        # stopped on *every* failure. That is right for an ambiguous delivery and
        # wrong for a definite refusal: a 401 or 422 means no task was created and
        # the gateway can be told so, whereas a timeout or dropped socket means the
        # task may exist and no claim about it is safe. The workflow now separates
        # the two rather than treating every failure as unknowable.
        workflow = self._intake_workflow()
        request = self._intake_node("Create Director Task")
        self.assertEqual(request.get("onError"), "continueErrorOutput")

        classifier = self._intake_node("Definite Upstream Refusal")
        condition = json.dumps(classifier["parameters"]["conditions"])
        self.assertIn("$json.error?.statusCode", condition)

        failed = self._intake_node("Intake Failed")
        self.assertEqual(failed["parameters"]["options"]["responseCode"], 502)
        self.assertIn("upstream_status", failed["parameters"]["responseBody"])

        # The ambiguous branch must terminate without a Respond node, so the
        # webhook answers n8n's standard 200 message -- body text undocumented,
        # so only the absence of a Respond node is asserted -- and the gateway
        # records an unconfirmed
        # delivery rather than a fabricated success or failure.
        stop = self._intake_node("Ambiguous Delivery - Stop")
        self.assertEqual(stop["type"], "n8n-nodes-base.noOp")
        self.assertNotIn("Ambiguous Delivery - Stop", workflow["connections"])

    def test_n8n_treats_a_5xx_as_unproven_because_intake_is_reserved_first(self):
        # A-19'' P1. The relay once classified every 400-599 as a definite
        # refusal. That is false for 5xx: primary intake is reserved before
        # later operations can fail (primary_coordinator.reserve path), and
        # main.py wraps those exceptions as 503 -- so a task can already exist
        # behind one. Reporting "no task was created" there loses a live task.
        # This asserts the boundary numerically, not by matching prose.
        classifier = self._intake_node("Definite Upstream Refusal")
        condition = json.dumps(classifier["parameters"]["conditions"])

        bounds = [int(n) for n in re.findall(r"statusCode\s*<=\s*(\d{3})", condition)]
        self.assertEqual(len(bounds), 1, "expected exactly one upper bound")
        self.assertLess(
            bounds[0],
            500,
            "5xx must not be classified as a definite refusal; a task may exist",
        )
        self.assertNotIn("599", condition)

        # And the operator-facing text must not contradict the classifier.
        notes = json.dumps(self._intake_node("Intake Failed").get("notes", ""))
        self.assertNotIn("503", notes)

    def test_n8n_intake_relays_no_response_body_on_failure(self):
        # Only the upstream status code may cross back through the webhook.
        for name in ("Intake Failed", "Unexpected Upstream Success"):
            body = self._intake_node(name)["parameters"]["responseBody"]
            self.assertNotIn("$json.body", body)
            self.assertNotIn("headers", body)

    def test_compose_does_not_expose_the_orchestrator_secret_to_n8n(self):
        compose = read_document(ROOT / "docker-compose.yml")
        n8n_section = compose.split("  n8n:\n", 1)[1].split("\nvolumes:", 1)[0]

        self.assertIn("env_file: ${DIRECTOR_ENV_FILE:-.env}", compose)
        self.assertNotIn("ORCHESTRATOR_SHARED_SECRET", n8n_section)
        self.assertIn('N8N_BLOCK_ENV_ACCESS_IN_NODE: "true"', compose)
        self.assertIn("postgres:17-alpine@sha256:", compose)
        self.assertIn("n8n:latest@sha256:", compose)

        dockerfile = read_document(ROOT / "Dockerfile")
        self.assertIn("FROM python:3.12-slim@sha256:", dockerfile)

    def test_gateway_runs_the_verified_runtime_image(self):
        compose = read_document(ROOT / "docker-compose.yml")
        orchestrator = compose.split("  orchestrator:\n", 1)[1].split(
            "\n  langgraph-primary-db:", 1
        )[0]
        slackbot = compose.split("  slackbot:\n", 1)[1].split("\n  n8n-db:", 1)[0]

        def image_line(section):
            return next(line for line in section.splitlines() if line.startswith("    image: "))

        self.assertEqual(image_line(slackbot), image_line(orchestrator))
        self.assertIn("    pull_policy: never", slackbot)
        # Only the labelled orchestrator build may produce the shared runtime tag.
        self.assertNotIn("build:", slackbot)

    # [[Codex | GPT-5.6 | 2026-08-23 08:31 UTC | BEGIN]]
    def test_slack_bridge_keeps_provider_key_in_orchestrator_only(self):
        compose = read_document(ROOT / "docker-compose.yml")
        slackbot_section = compose.split("  slackbot:\n", 1)[1].split(
            "\n  n8n-db:", 1
        )[0]

        self.assertIn("CHATGPT_BRIDGE_ENABLED", slackbot_section)
        self.assertIn("CHATGPT_BRIDGE_CHANNEL_IDS", slackbot_section)
        self.assertNotIn("OPENAI_API_KEY", slackbot_section)

    def test_isolated_launcher_clears_every_slack_bridge_interpolation(self):
        launcher = read_document(ROOT / "scripts" / "windows-isolated-live-validation.ps1")
        compose = read_document(ROOT / "docker-compose.yml")
        slackbot_section = compose.split("  slackbot:\n", 1)[1].split(
            "\n  n8n-db:", 1
        )[0]
        names = {
            line.split(":", 1)[0].strip()
            for line in slackbot_section.splitlines()
            if "CHATGPT_BRIDGE_" in line and ":" in line
        }

        self.assertEqual(
            names,
            {
                "CHATGPT_BRIDGE_ENABLED",
                "CHATGPT_BRIDGE_SLACK_USER_ID",
                "CHATGPT_BRIDGE_CHANNEL_IDS",
                "CHATGPT_BRIDGE_MAX_PROMPT_CHARS",
            },
        )
        for name in names:
            self.assertIn(f'"{name}"', launcher)
    # [[Codex | GPT-5.6 | 2026-08-23 08:31 UTC | END]]

    def test_pull_requests_have_cross_platform_ci(self):
        workflow = read_document(ROOT / ".github" / "workflows" / "ci.yml")
        recovery = read_document(ROOT / ".github" / "workflows" / "recovery-soak.yml")

        self.assertIn("pull_request:", workflow)
        self.assertEqual(
            workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0].strip(),
            "pull_request:\n  push:\n    branches:\n      - main\n      - plan20-c01-lab",
        )
        self.assertIn(
            "group: ci-${{ github.event.pull_request.number || github.run_id }}",
            workflow,
        )
        self.assertIn(
            "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
            workflow,
        )
        self.assertIn("ubuntu-latest", workflow)
        self.assertIn("windows-latest", workflow)
        self.assertEqual(3, workflow.count("python scripts/run-tests-parallel.py\n"))
        self.assertIn("DIRECTOR_TEST_SHARDS: ${{ vars.DIRECTOR_TEST_SHARDS || matrix.shards }}", workflow)
        jobs = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)", workflow.split("\njobs:\n", 1)[1], re.MULTILINE | re.DOTALL))
        expected_names = {
            "contribution-attribution": "Contribution attribution",
            "python": "Python 3.12 (${{ matrix.os }})",
            "containers": "Compose and container build",
            "secret-hygiene": "Secret hygiene",
            "recovery-probe": "Cross-process recovery probe",
        }
        self.assertEqual(set(expected_names) | {"changes", "scope"}, set(jobs))
        for job, name in expected_names.items():
            self.assertIn(f"    name: {name}\n", jobs[job])
            if job in {"containers", "recovery-probe"}:
                self.assertIn("    needs: [changes, scope]\n", jobs[job])
                self.assertRegex(jobs[job], r"(?m)^    if: \$\{\{ always\(\) && !cancelled\(\) \}\}$")
                steps = re.split(r"(?m)^      - ", jobs[job].split("    steps:\n", 1)[1])[1:]
                self.assertGreater(len(steps), 1)
                self.assertIn("name: Docs-only no-op\n", steps[0])
                self.assertIn(
                    "if: ${{ github.event_name == 'pull_request' && needs.changes.outputs.docs_only == 'true' }}",
                    steps[0],
                )
                self.assertIn(
                    f'echo "docs-only: {name} not applicable; succeeded as a no-op"',
                    steps[0],
                )
                for step in steps[1:]:
                    self.assertRegex(
                        step,
                        r"(?m)^        if: .*github.event_name != 'pull_request'"
                        r" \|\| needs.changes.outputs.docs_only != 'true'",
                    )
                if job == "containers":
                    self.assertIn("if: always() && runner.environment == 'self-hosted' &&", steps[-1])
            elif job == "python":
                self.assertIn("    needs: scope\n", jobs[job])
                self.assertRegex(jobs[job], r"(?m)^    if: \$\{\{ always\(\) && !cancelled\(\) \}\}$")
            else:
                self.assertNotRegex(jobs[job], r"(?m)^    (if|needs):")
        for system in ("Linux", "Windows"):
            self.assertIn(
                f"      - name: Stop disposable PostgreSQL (self-hosted {system}, test lane)\n"
                f"        if: always() && runner.environment == 'self-hosted' && runner.os == '{system}'"
                " && env.DIRECTOR_CI_PG_LANE != ''\n",
                jobs["python"],
            )
        self.assertIn("    name: CI scope\n", jobs["scope"])
        self.assertIn('echo "docs_only=false"', jobs["changes"])
        self.assertIn('python scripts/run-tests-parallel.py --docs-only "$BASE_SHA" "$HEAD_SHA"', jobs["changes"])
        self.assertIn("docker compose --env-file .env.example config --quiet", workflow)
        self.assertNotIn(
            "PYTHONPATH: src\n      SQLITE_PATH: ${{ runner.temp }}/recovery-bootstrap.sqlite3",
            workflow,
        )
        self.assertNotIn(
            "PYTHONPATH: src\n      SQLITE_PATH: ${{ runner.temp }}/recovery-bootstrap.sqlite3",
            recovery,
        )

    def _health_activation(self, *, capabilities=None, adapters=None, bridge_challenge=None, ready=None):
        """A stand-in activation. `ready` is the set of lanes the activation
        service currently reports provider_ready(lane, live=True) for; None
        models a deployment without an activation service (nothing is live)."""
        from unittest.mock import MagicMock

        activation = MagicMock()
        activation.live_dependencies = MagicMock()
        activation.live_dependencies.capabilities = capabilities or {}
        activation.live_dependencies.adapters = adapters or {}
        activation.live_dependencies.bridge_challenge = bridge_challenge
        if ready is None:
            activation.provider_activation = None
        else:
            activation.provider_activation = MagicMock()
            activation.provider_activation.provider_ready = (
                lambda provider_id, *, live: live and provider_id in ready
            )
        return activation

    @staticmethod
    def _main_module():
        # Resolve through sys.modules, exactly as mock.patch does. Other test
        # modules pop director_orchestrator.main to re-import it against a
        # temporary database; `from director_orchestrator import main` would
        # hand back the stale package attribute (a store whose temp directory
        # is gone) while patch() re-imports a fresh module.
        import importlib

        return importlib.import_module("director_orchestrator.main")

    def _health(self, activation, settings=None):
        from fastapi.testclient import TestClient
        from unittest.mock import patch

        main_module = self._main_module()
        with patch("director_orchestrator.main.primary_default_activation", activation), \
             patch("director_orchestrator.main.settings", settings or main_module.settings):
            response = TestClient(main_module.app).get("/health")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_health_endpoint_host_bridge_startup_challenge_and_configured(self):
        from dataclasses import replace

        bridged = replace(
            self._main_module().settings,
            langgraph_primary_host_bridge_endpoint="https://localhost/v1/host-provider/dispatch",
            langgraph_primary_host_bridge_secret="s" * 40,
        )
        # Live branch, challenge failed or not attempted: configured comes from
        # settings, the startup challenge is not claimed.
        data = self._health(self._health_activation(bridge_challenge=None), bridged)
        self.assertEqual(data["host_bridge"], {"configured": True, "startup_challenge_ok": False})
        # Live branch, challenge evidence present.
        data = self._health(self._health_activation(bridge_challenge=object()), bridged)
        self.assertEqual(data["host_bridge"], {"configured": True, "startup_challenge_ok": True})
        # Fallback branches (no activation; activation without live dependencies):
        # configured still follows settings, the challenge is never claimed.
        data = self._health(None, bridged)
        self.assertEqual(data["host_bridge"], {"configured": True, "startup_challenge_ok": False})
        activation = self._health_activation()
        activation.live_dependencies = None
        data = self._health(activation, bridged)
        self.assertEqual(data["host_bridge"], {"configured": True, "startup_challenge_ok": False})
        data = self._health(None)
        self.assertEqual(data["host_bridge"], {"configured": False, "startup_challenge_ok": False})
        for value in data["host_bridge"].values():
            self.assertIsInstance(value, bool)

    def test_health_endpoint_providers_lanes(self):
        from director_orchestrator.primary_transports import PrimaryProviderCapability, PRIMARY_PROVIDER_LANES

        def capability(provider, executable, authenticated):
            return PrimaryProviderCapability(
                provider_id=provider, backend_identity=provider, transport_kind="test",
                executable_observed=executable, authenticated_observed=authenticated,
            )

        capabilities = {
            "claude": capability("claude", True, False),
            "openai": capability("openai", True, True),
            "antigravity": capability("antigravity", False, False),
        }
        # antigravity is dispatched through a composed (team) adapter although
        # no local executable was observed; claude is installed and callable
        # but outside the composed adapter set (not a required provider).
        capabilities["claude"] = capability("claude", True, True)
        adapters = {"openai": object(), "antigravity": object(), "cursor": object()}
        activation = self._health_activation(
            capabilities=capabilities, adapters=adapters, ready={"openai", "antigravity"}
        )
        data = self._health(activation)
        lanes = data["providers"]["lanes"]
        self.assertEqual(set(lanes), set(PRIMARY_PROVIDER_LANES))
        for lane in lanes.values():
            self.assertEqual(set(lane), {"configured", "live_ready"})
            for value in lane.values():
                self.assertIsInstance(value, bool)
        self.assertEqual(lanes["claude"], {"configured": True, "live_ready": False})
        self.assertEqual(lanes["openai"], {"configured": True, "live_ready": True})
        self.assertEqual(lanes["antigravity"], {"configured": True, "live_ready": True})
        # routed, but the activation service does not currently report it live
        self.assertEqual(lanes["cursor"], {"configured": True, "live_ready": False})
        self.assertEqual(lanes["github-copilot"], {"configured": False, "live_ready": False})

        # Without an activation service nothing is live, whatever is routed.
        lanes = self._health(self._health_activation(capabilities=capabilities, adapters=adapters))["providers"]["lanes"]
        self.assertEqual(lanes["openai"], {"configured": True, "live_ready": False})
        self.assertEqual(lanes["antigravity"], {"configured": True, "live_ready": False})

        for activation in (None, self._health_activation()):
            if activation is not None:
                activation.live_dependencies = None
            lanes = self._health(activation)["providers"]["lanes"]
            self.assertEqual(set(lanes), set(PRIMARY_PROVIDER_LANES))
            for lane in lanes.values():
                self.assertEqual(lane, {"configured": False, "live_ready": False})


class StatusProcessObservationTests(unittest.TestCase):
    """The status helper keeps run() behaviour; only a timeout gains a note."""

    NOTE = re.compile(r"WINDIAG node_timeout alive=([01]) code=(-1|[0-9]+) spawn_ms=([0-9]+) "
                      r"wait_ms=([0-9]+) drain_ms=([0-9]+) out=([0-9]+) err=([0-9]+)")

    def test_success_round_trips_utf8_text(self):
        child = ("import sys; sys.stdin.reconfigure(encoding='utf-8'); sys.stdout.reconfigure(encoding='utf-8'); "
                 "sys.stdout.write(sys.stdin.read()[::-1])")
        argv = [sys.executable, "-c", child]
        result = _run_status_process(argv, input_text="true → false", timeout=10)
        self.assertEqual((result.args, result.returncode, result.stdout, result.stderr),
                         (argv, 0, "eslaf → eurt", ""))

    def test_nonzero_exit_keeps_called_process_error_output_without_note(self):
        argv = [sys.executable, "-c",
                "import sys; sys.stdout.write(sys.stdin.read().upper()); sys.stderr.write('e'); sys.exit(3)"]
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            _run_status_process(argv, input_text="ok", timeout=10)
        error = caught.exception
        self.assertEqual((error.returncode, error.cmd, error.output, error.stderr), (3, argv, "OK", "e"))
        self.assertFalse(getattr(error, "__notes__", None))

    def test_timeout_kills_drains_and_reraises_original_with_one_scalar_note(self):
        argv = [sys.executable, "-c",
                "import sys,time; sys.stdout.write('private-output'); sys.stdout.flush(); time.sleep(60)",
                "sk-private-argv"]
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            _run_status_process(argv, input_text="private-input", timeout=1)
        self.assertLess(time.monotonic() - started, 30, "timed-out child was not killed")
        error = caught.exception
        self.assertEqual((error.cmd, error.timeout), (argv, 1))
        [note] = error.__notes__
        fields = self.NOTE.fullmatch(note)
        self.assertIsNotNone(fields, note)
        self.assertEqual((fields[1], fields[2]), ("1", "-1"), "a sleeping child is still alive when polled")
        self.assertGreaterEqual(int(fields[4]), 900)
        self.assertEqual((int(fields[6]), int(fields[7])), (len(error.stdout or ""), len(error.stderr or "")))
        for private in ("private", "sk-", sys.executable):
            self.assertNotIn(private, note)

    def test_other_failures_kill_the_child_and_propagate_unchanged(self):
        argv = [sys.executable, "-c", "import time; time.sleep(60)"]
        failure = RuntimeError("injected")
        started = time.monotonic()
        with patch.object(subprocess.Popen, "communicate", side_effect=failure), \
                self.assertRaises(RuntimeError) as caught:
            _run_status_process(argv, input_text="", timeout=10)
        self.assertIs(caught.exception, failure)
        self.assertFalse(getattr(failure, "__notes__", None))
        self.assertLess(time.monotonic() - started, 30, "child was not killed on a non-timeout failure")

    def test_note_fields_are_bounded_and_unknown_codes_use_the_sentinel(self):
        self.assertEqual(_node_timeout_note(None, -1.0, 10.0004, float("inf"), "abc", None),
                         "WINDIAG node_timeout alive=1 code=-1 spawn_ms=0 wait_ms=10000 drain_ms=0 out=3 err=0")
        self.assertEqual(_node_timeout_note(1, 0.012, 1e9, 0.002, "x" * 5, b"yy"),
                         "WINDIAG node_timeout alive=0 code=1 spawn_ms=12 wait_ms=3600000 drain_ms=2 out=5 err=2")
        for code in (-9, 2**32, True, "1"):
            with self.subTest(code=code):
                self.assertIn(" alive=0 code=-1 ", _node_timeout_note(code, 0, 0, 0, None, None))


if __name__ == "__main__":
    unittest.main()
# [[Codex | GPT-5.6 | 2026-08-23 | 20:19 UTC | END]]
# [[OpenAI Codex | GPT-5.6 | 2026-08-25 | 10:06 UTC | END]]
# [[OpenAI Codex | GPT-5.6 | 2026-08-31 | 23:18 UTC | END]]
# [[Claude | Claude Opus 5 | 2026-09-02 | 04:15 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-08 | 00:20 UTC | END]]
# [[Claude Cowork | Claude Opus 5 | 2026-09-09 | 23:10 UTC | END]]
# [[Claude Cowork | Claude Opus 5 | 2026-09-10 | 03:25 UTC | END]]
# [[OpenAI Codex | GPT-6 Astra | 2026-09-10 | 18:04 UTC | END]]
# [[Gemini Antigravity | Gemini 3.1 Pro (High) | 2026-09-12 | 12:24 UTC | END]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-12 | 14:05 UTC | END]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-12 | 22:36 UTC | END]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-13 | 02:45 UTC | END]]
# [[Gemini Antigravity | gemini-3.1-pro-high | 2026-09-13 | 03:50 UTC | END]]
# [[Claude Code | Claude Opus 5 | 2026-09-13 | 04:27 UTC | END]]
# [[OpenAI Codex | GPT-6 Astra | 2026-09-13 | 16:58 UTC | END]]
# [[Claude Code | Claude Opus 5.5 | 2026-09-23 | 06:34 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-26 | 22:05 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 10:03 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 11:54 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 16:49 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 17:09 UTC | END]]
# [[OpenAI Codex | GPT-6 | 2026-09-27 | 19:38 UTC | END]]
