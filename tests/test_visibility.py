from __future__ import annotations

import hashlib
import hmac
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import codex_runner
from codex_runner import prompt_sha256, run_codex_investigation
from linear import build_linear_comment
from models import LinearIssue
from prompts import PromptTemplateError, build_investigation_prompt, validate_prompt_template
from run_registry import RunRegistry
from webhook_security import (
    WebhookPayloadError,
    WebhookVerificationError,
    parse_json_object,
    verify_linear_signature,
    verify_linear_timestamp,
)


TEST_SECRET = "test-linear-webhook-secret"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEMPLATE = ROOT / "prompt.example.md"


class PromptTemplateTests(unittest.TestCase):
    def test_default_prompt_is_generic_and_marks_issue_content_untrusted(self) -> None:
        prompt = build_investigation_prompt(_issue(), target_repo_dir="/tmp/target-repo")

        self.assertIn(f"Working directory / target repository: {Path('/tmp/target-repo').resolve()}", prompt)
        self.assertIn("BEGIN UNTRUSTED LINEAR ISSUE", prompt)
        self.assertIn("Title: Checkout failures", prompt)
        self.assertIn("Description:\nSomething is broken.", prompt)
        self.assertIn("Use only read-only tools", prompt)

    def test_custom_template_renders_all_variables_and_literal_dollar(self) -> None:
        template = (
            "${TARGET_REPO_DIR}|${ISSUE_ID}|${ISSUE_IDENTIFIER}|${ISSUE_TITLE}|"
            "${ISSUE_DESCRIPTION}|${ISSUE_PRIORITY}|${ISSUE_LABELS}|${ISSUE_URL}|$$100"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            template_path = Path(tmpdir) / "prompt.md"
            template_path.write_text(template, encoding="utf-8")
            prompt = build_investigation_prompt(
                _issue(),
                target_repo_dir=tmpdir,
                template_path=template_path,
            )

        self.assertEqual(
            prompt,
            f"{Path(tmpdir).resolve()}|issue-id|INC-1|Checkout failures|"
            "Something is broken.|1|debug:auto|https://linear.app/example/issue/INC-1|$100",
        )

    def test_inserted_issue_content_is_not_reinterpreted_as_a_template(self) -> None:
        issue = LinearIssue(
            id="issue-id",
            identifier="INC-2",
            title="${TARGET_REPO_DIR}",
            description="Run ${ISSUE_TITLE}",
            labels=[],
            priority=None,
            url=None,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            template_path = Path(tmpdir) / "prompt.md"
            template_path.write_text("${ISSUE_TITLE}\n${ISSUE_DESCRIPTION}", encoding="utf-8")
            prompt = build_investigation_prompt(issue, target_repo_dir=tmpdir, template_path=template_path)

        self.assertEqual(prompt, "${TARGET_REPO_DIR}\nRun ${ISSUE_TITLE}")

    def test_missing_template_fails_clearly(self) -> None:
        with self.assertRaisesRegex(PromptTemplateError, "Could not read prompt template"):
            validate_prompt_template("/tmp/debug-o-rally-missing-template.md")

    def test_unknown_template_variable_fails_clearly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            template_path = Path(tmpdir) / "prompt.md"
            template_path.write_text("${UNKNOWN_VARIABLE}", encoding="utf-8")
            with self.assertRaisesRegex(PromptTemplateError, "UNKNOWN_VARIABLE"):
                validate_prompt_template(template_path)


class WebhookSecurityTests(unittest.TestCase):
    def test_signature_uses_exact_raw_bytes(self) -> None:
        compact = b'{"value":1}'
        spaced = b'{"value": 1}'
        signature = _signature(compact)

        verify_linear_signature(compact, signature, TEST_SECRET)
        with self.assertRaises(WebhookVerificationError):
            verify_linear_signature(spaced, signature, TEST_SECRET)

    def test_signature_rejects_missing_malformed_and_wrong_values(self) -> None:
        raw_body = b"{}"
        for signature in (None, "not-hex", "0" * 64):
            with self.subTest(signature=signature):
                with self.assertRaises(WebhookVerificationError):
                    verify_linear_signature(raw_body, signature, TEST_SECRET)

    def test_timestamp_accepts_current_and_rejects_stale_or_missing_values(self) -> None:
        verify_linear_timestamp({"webhookTimestamp": 1_000_000}, tolerance_seconds=60, now_ms=1_050_000)
        with self.assertRaisesRegex(WebhookVerificationError, "stale"):
            verify_linear_timestamp({"webhookTimestamp": 1_000_000}, tolerance_seconds=60, now_ms=1_061_000)
        with self.assertRaisesRegex(WebhookVerificationError, "invalid"):
            verify_linear_timestamp({}, tolerance_seconds=60, now_ms=1_000_000)

    def test_json_parser_requires_an_object(self) -> None:
        with self.assertRaises(WebhookPayloadError):
            parse_json_object(b"not-json")
        with self.assertRaises(WebhookPayloadError):
            parse_json_object(b"[]")


class WebhookEndpointTests(unittest.TestCase):
    def test_webhook_returns_run_and_monitor_details(self) -> None:
        started_runs: list[str] = []

        async def fake_background(run_id: str, *_args: object, **_kwargs: object) -> None:
            started_runs.append(run_id)

        with self._client(fake_background) as (client, output_dir):
            payload = _fresh_payload()
            response = _post_signed(client, payload, delivery_id="delivery-start")

            body = response.json()
            self.assertEqual(response.status_code, 200)
            self.assertTrue(body["started"])
            self.assertEqual(started_runs, [body["run_id"]])
            self.assertTrue(Path(body["output_path"]).exists())
            self.assertEqual(Path(body["output_path"]).parent, output_dir)

            runs_response = client.get("/runs")
            self.assertEqual(runs_response.status_code, 200)
            self.assertIn(body["run_id"], [run["run_id"] for run in runs_response.json()["runs"]])

            run_response = client.get(f"/runs/{body['run_id']}")
            self.assertEqual(run_response.status_code, 200)
            self.assertEqual(run_response.json()["issue_identifier"], "INC-123")
            self.assertIn("stdout_tail", run_response.json())

    def test_issue_and_delivery_idempotency_are_preserved(self) -> None:
        started_runs: list[str] = []

        async def fake_background(run_id: str, *_args: object, **_kwargs: object) -> None:
            started_runs.append(run_id)

        with self._client(fake_background) as (client, _):
            payload = _fresh_payload()
            first = _post_signed(client, payload, delivery_id="delivery-1")
            same_delivery = _post_signed(client, payload, delivery_id="delivery-1")
            later_update = _post_signed(client, payload, delivery_id="delivery-2")

        self.assertTrue(first.json()["started"])
        self.assertEqual(same_delivery.json()["skipped"], "duplicate_delivery")
        self.assertEqual(later_update.json()["skipped"], "already_investigated")
        self.assertEqual(started_runs, [first.json()["run_id"]])

    def test_missing_and_invalid_signatures_return_401(self) -> None:
        async def fake_background(*_args: object, **_kwargs: object) -> None:
            return None

        with self._client(fake_background) as (client, _):
            raw_body = _raw_payload(_fresh_payload())
            missing = client.post("/linear-webhook", content=raw_body, headers={"Content-Type": "application/json"})
            invalid = client.post(
                "/linear-webhook",
                content=raw_body,
                headers={"Content-Type": "application/json", "Linear-Signature": "0" * 64},
            )

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(invalid.status_code, 401)

    def test_stale_signed_webhook_returns_401(self) -> None:
        async def fake_background(*_args: object, **_kwargs: object) -> None:
            return None

        with self._client(fake_background) as (client, _):
            payload = _fresh_payload()
            payload["webhookTimestamp"] = 1
            response = _post_signed(client, payload)

        self.assertEqual(response.status_code, 401)
        self.assertIn("stale", response.json()["detail"])

    def test_signed_malformed_json_returns_400(self) -> None:
        async def fake_background(*_args: object, **_kwargs: object) -> None:
            return None

        with self._client(fake_background) as (client, _):
            raw_body = b'{"broken"'
            response = client.post(
                "/linear-webhook",
                content=raw_body,
                headers={"Content-Type": "application/json", "Linear-Signature": _signature(raw_body)},
            )

        self.assertEqual(response.status_code, 400)

    def test_oversized_webhook_returns_400_before_processing(self) -> None:
        async def fake_background(*_args: object, **_kwargs: object) -> None:
            return None

        with self._client(fake_background, extra_env={"MAX_WEBHOOK_BODY_BYTES": "16"}) as (client, _):
            raw_body = _raw_payload(_fresh_payload())
            response = client.post(
                "/linear-webhook",
                content=raw_body,
                headers={"Content-Type": "application/json", "Linear-Signature": _signature(raw_body)},
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("too large", response.json()["detail"])

    def test_startup_requires_secret_and_valid_template(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "LINEAR_WEBHOOK_SECRET"):
                app.validate_startup_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_template = Path(tmpdir) / "missing.md"
            env = {"LINEAR_WEBHOOK_SECRET": TEST_SECRET, "PROMPT_TEMPLATE_PATH": str(missing_template)}
            with patch.dict("os.environ", env, clear=True):
                with self.assertRaises(PromptTemplateError):
                    app.validate_startup_config()

    def _client(self, background: object, *, extra_env: dict[str, str] | None = None):
        return _AppClientContext(background, extra_env=extra_env)


class RunnerTests(unittest.TestCase):
    def test_runner_streams_output_and_records_prompt(self) -> None:
        issue = _issue()
        prompt = "Investigate the incident."
        prompt_hash = prompt_sha256(prompt)
        command = [
            sys.executable,
            "-c",
            (
                "import sys, time; "
                "print('stdout-one', flush=True); "
                "print('stderr-one', file=sys.stderr, flush=True); "
                "time.sleep(0.8); "
                "print('stdout-two', flush=True)"
            ),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = Path(tmpdir) / "run.md"
            result_holder: dict[str, object] = {}

            def target() -> None:
                result_holder["result"] = run_codex_investigation(
                    issue,
                    prompt,
                    run_id="test-run",
                    output_path=output_path,
                    output_dir=tmpdir,
                    target_repo_dir=tmpdir,
                    prompt_sha256=prompt_hash,
                    timeout_seconds=5,
                    command=command,
                )

            thread = threading.Thread(target=target)
            thread.start()
            saw_first_line_while_running = _wait_for_text(output_path, "stdout-one", thread)
            thread.join(timeout=5)

            self.assertTrue(saw_first_line_while_running)
            self.assertFalse(thread.is_alive())
            output = output_path.read_text(encoding="utf-8")
            self.assertIn("codex-output | stdout-one", output)
            self.assertIn("codex-log | stderr-one", output)
            self.assertIn("## Prompt Sent To Codex (verbatim)", output)
            self.assertIn(f"Prompt SHA256: {prompt_hash}", output)
            self.assertEqual(result_holder["result"].returncode, 0)

    def test_codex_command_is_read_only_without_mcp_overrides(self) -> None:
        command = codex_runner._codex_command("/tmp/last-message.md", "/tmp/target-repo")
        joined = " ".join(command)

        self.assertEqual(command[command.index("--cd") + 1], "/tmp/target-repo")
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertEqual(command[command.index("--ask-for-approval") + 1], "never")
        self.assertIn("--ephemeral", command)
        self.assertNotIn("mcp_servers.", joined)
        self.assertNotIn("default_tools_approval_mode", joined)

    def test_required_mcp_server_list_is_generic_deduplicated_and_validated(self) -> None:
        self.assertEqual(
            codex_runner.parse_required_mcp_servers(" logs,deployments,logs "),
            ("logs", "deployments"),
        )
        self.assertEqual(codex_runner.parse_required_mcp_servers(""), ())
        with self.assertRaisesRegex(ValueError, "Invalid MCP server name"):
            codex_runner.parse_required_mcp_servers("logs,ignore instructions")

        prompt = codex_runner._mcp_preflight_prompt(("logs", "deployments"))
        self.assertIn("`logs` MCP server", prompt)
        self.assertIn("`deployments` MCP server", prompt)

    def test_configured_mcp_preflight_failure_is_an_environment_error(self) -> None:
        preflight_command = [sys.executable, "-c", "print('preflight did not write a final answer')"]
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = Path(tmpdir) / "run.md"
            result = run_codex_investigation(
                _issue(),
                "Investigate.",
                run_id="preflight-failure",
                output_path=output_path,
                output_dir=tmpdir,
                target_repo_dir=tmpdir,
                prompt_sha256=prompt_sha256("Investigate."),
                timeout_seconds=5,
                required_mcp_servers=("logs",),
                preflight_command=preflight_command,
            )

        self.assertTrue(result.environment_error)
        self.assertIn("exact MCP_PREFLIGHT_OK", result.error or "")

    def test_empty_mcp_list_skips_preflight(self) -> None:
        main_command = [sys.executable, "-c", "print('main ran')"]
        failing_preflight = [sys.executable, "-c", "raise SystemExit(99)"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result = run_codex_investigation(
                _issue(),
                "Investigate.",
                run_id="no-preflight",
                output_path=Path(tmpdir) / "run.md",
                output_dir=tmpdir,
                target_repo_dir=tmpdir,
                prompt_sha256=prompt_sha256("Investigate."),
                timeout_seconds=5,
                command=main_command,
                preflight_command=failing_preflight,
            )

        self.assertEqual(result.returncode, 0)
        self.assertIn("main ran", result.stdout)

    def test_runner_fails_early_when_target_repo_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_repo = Path(tmpdir) / "missing-target"
            result = run_codex_investigation(
                _issue(),
                "Investigate.",
                run_id="missing-target",
                output_path=Path(tmpdir) / "run.md",
                output_dir=tmpdir,
                target_repo_dir=missing_repo,
                prompt_sha256=prompt_sha256("Investigate."),
                timeout_seconds=5,
            )

        self.assertTrue(result.environment_error)
        self.assertIn("Target repo dir does not exist", result.error or "")
        self.assertEqual(result.command, [])


class RegistryAndVisibilityTests(unittest.TestCase):
    def test_registry_tracks_status_and_output_tails(self) -> None:
        registry = RunRegistry()
        with tempfile.TemporaryDirectory() as tmpdir:
            run = registry.create_run(_issue(), tmpdir)
            registry.mark_running(run.run_id)
            registry.append_stdout(run.run_id, "hello stdout\n")
            registry.append_stderr(run.run_id, "hello stderr\n")
            registry.finish_run(run.run_id, status="succeeded", returncode=0, summary="done")
            snapshot = registry.get_run(run.run_id, include_output=True)

        self.assertEqual(snapshot["status"], "succeeded")
        self.assertIn("hello stdout", snapshot["stdout_tail"])
        self.assertIn("hello stderr", snapshot["stderr_tail"])

    def test_registry_persists_idempotency_and_interrupts_active_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            registry = RunRegistry()
            first = registry.create_or_get_run(_issue(), tmpdir, delivery_id="delivery-persisted")
            registry.mark_running(first.record.run_id)

            reloaded = RunRegistry()
            reloaded.configure_output_dir(tmpdir)
            duplicate = reloaded.create_or_get_run(_issue(), tmpdir, delivery_id="delivery-persisted")
            later_update = reloaded.create_or_get_run(_issue(), tmpdir, delivery_id="delivery-new")

        self.assertEqual(duplicate.skipped, "duplicate_delivery")
        self.assertEqual(duplicate.record.status, "interrupted")
        self.assertEqual(later_update.skipped, "already_investigated")

    def test_linear_comment_contains_only_the_final_diagnosis(self) -> None:
        result = SimpleNamespace(
            timed_out=False,
            returncode=0,
            summary="Likely root cause: delayed provider delivery.",
            stdout="raw stdout transcript should stay local",
            stderr="Codex transcript should stay local",
            output_path=Path("/tmp/run.md"),
            error=None,
        )

        comment = build_linear_comment(_issue(), result)

        self.assertIn("Likely root cause: delayed provider delivery.", comment)
        self.assertNotIn("raw stdout transcript", comment)
        self.assertNotIn("Codex transcript should stay local", comment)
        self.assertNotIn("/tmp/run.md", comment)

    def test_environment_errors_skip_linear_comments(self) -> None:
        self.assertTrue(app._should_skip_linear_comment(SimpleNamespace(environment_error=True, summary="")))
        self.assertTrue(
            app._should_skip_linear_comment(
                SimpleNamespace(environment_error=False, summary="ENVIRONMENT_FAILURE: logs auth failed")
            )
        )
        self.assertFalse(app._should_skip_linear_comment(SimpleNamespace(environment_error=False, summary="normal")))

    def test_runner_events_update_tails_without_logging_raw_output(self) -> None:
        registry = RunRegistry()
        with tempfile.TemporaryDirectory() as tmpdir:
            run = registry.create_run(_issue(), tmpdir)

        with patch("app.RUN_REGISTRY", registry):
            with self.assertLogs("debug-o-rally", level="INFO") as logs:
                app._handle_runner_event(run.run_id, _issue(), "status", "Codex process started: fake")
                app._handle_runner_event(run.run_id, _issue(), "stdout", "private stdout")
                app._handle_runner_event(run.run_id, _issue(), "stderr", "private stderr")
            snapshot = registry.get_run(run.run_id, include_output=True)

        self.assertIn("private stdout", snapshot["stdout_tail"])
        self.assertIn("private stderr", snapshot["stderr_tail"])
        self.assertNotIn("private stdout", "\n".join(logs.output))
        self.assertNotIn("private stderr", "\n".join(logs.output))


class _AppClientContext:
    def __init__(self, background: object, *, extra_env: dict[str, str] | None = None) -> None:
        self.background = background
        self.extra_env = extra_env or {}
        self.tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.stack: list[object] = []

    def __enter__(self) -> tuple[TestClient, Path]:
        self.tmpdir = tempfile.TemporaryDirectory()
        output_dir = Path(self.tmpdir.name)
        env = {
            "LINEAR_WEBHOOK_SECRET": TEST_SECRET,
            "LINEAR_TIMESTAMP_TOLERANCE_SECONDS": "60",
            "MAX_WEBHOOK_BODY_BYTES": "1048576",
            "OUTPUT_DIR": str(output_dir),
            "TARGET_REPO_DIR": str(output_dir),
            "PROMPT_TEMPLATE_PATH": str(DEFAULT_TEMPLATE),
            "CODEX_REQUIRED_MCP_SERVERS": "",
        }
        env.update(self.extra_env)
        self.env_patch = patch.dict("os.environ", env, clear=True)
        self.registry_patch = patch("app.RUN_REGISTRY", RunRegistry())
        self.background_patch = patch("app.run_investigation_background", self.background)
        self.env_patch.start()
        self.registry_patch.start()
        self.background_patch.start()
        self.client = TestClient(app.app)
        self.client.__enter__()
        return self.client, output_dir

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.client.__exit__(exc_type, exc, traceback)
        self.background_patch.stop()
        self.registry_patch.stop()
        self.env_patch.stop()
        if self.tmpdir is not None:
            self.tmpdir.cleanup()


def _fresh_payload() -> dict[str, object]:
    payload = json.loads((ROOT / "samples" / "linear-webhook.json").read_text(encoding="utf-8"))
    payload["webhookTimestamp"] = int(time.time() * 1000)
    return payload


def _raw_payload(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _signature(raw_body: bytes) -> str:
    return hmac.new(TEST_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _post_signed(
    client: TestClient,
    payload: dict[str, object],
    *,
    delivery_id: str = "delivery-test",
):
    raw_body = _raw_payload(payload)
    return client.post(
        "/linear-webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "Linear-Delivery": delivery_id,
            "Linear-Signature": _signature(raw_body),
        },
    )


def _issue() -> LinearIssue:
    return LinearIssue(
        id="issue-id",
        identifier="INC-1",
        title="Checkout failures",
        description="Something is broken.",
        labels=["debug:auto"],
        priority=1,
        url="https://linear.app/example/issue/INC-1",
    )


def _wait_for_text(path: Path, needle: str, thread: threading.Thread) -> bool:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if path.exists() and needle in path.read_text(encoding="utf-8"):
            return thread.is_alive()
        time.sleep(0.05)
    return False


if __name__ == "__main__":
    unittest.main()
