from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from codex_runner import (
    append_run_note,
    initialize_run_file,
    parse_required_mcp_servers,
    prompt_sha256,
    run_codex_investigation,
)
from linear import build_linear_comment, create_issue_comment
from models import LinearIssue, extract_issue_from_webhook, has_debug_auto_label
from prompts import build_investigation_prompt, validate_prompt_template
from run_registry import RUN_REGISTRY
from webhook_security import (
    WebhookPayloadError,
    WebhookVerificationError,
    parse_json_object,
    verify_linear_signature,
    verify_linear_timestamp,
)


load_dotenv()
RUN_REGISTRY.configure_output_dir(os.getenv("OUTPUT_DIR", "./runs"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
APP_ROOT = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_startup_config()
    RUN_REGISTRY.configure_output_dir(os.getenv("OUTPUT_DIR", "./runs"))
    yield


logger = logging.getLogger("debug-o-rally")
app = FastAPI(title="Debug-o-Rally", version="0.1.0", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"ok": "true"}


@app.get("/runs")
async def list_runs() -> dict[str, list[dict[str, Any]]]:
    return {"runs": RUN_REGISTRY.list_runs()}


@app.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict[str, Any]:
    run = RUN_REGISTRY.get_run(run_id, include_output=True)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run


@app.post("/linear-webhook")
async def linear_webhook(request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
    delivery_id = _delivery_id_from_request(request)
    raw_body = await _read_bounded_body(request)
    try:
        verify_linear_signature(
            raw_body,
            request.headers.get("linear-signature"),
            os.getenv("LINEAR_WEBHOOK_SECRET", ""),
        )
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    try:
        payload = parse_json_object(raw_body)
    except WebhookPayloadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        verify_linear_timestamp(
            payload,
            tolerance_seconds=_positive_int_from_env("LINEAR_TIMESTAMP_TOLERANCE_SECONDS", 60),
        )
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    issue, reason = extract_issue_from_webhook(payload)
    if issue is None:
        logger.info("Skipped webhook: %s", reason)
        return {"ok": True, "skipped": reason}

    if not has_debug_auto_label(issue):
        logger.info(
            "Skipped issue %s: missing debug:auto label",
            issue.identifier,
        )
        return {"ok": True, "skipped": "missing_debug_auto_label"}

    output_dir = os.getenv("OUTPUT_DIR", "./runs")
    decision = RUN_REGISTRY.create_or_get_run(issue, output_dir, delivery_id=delivery_id)
    run = decision.record
    output_path = Path(run.output_path)

    if not decision.started:
        logger.info(
            "Skipped debug:auto investigation run_id=%s issue=%s delivery_id=%s reason=%s",
            run.run_id,
            issue.identifier,
            delivery_id,
            decision.skipped,
        )
        return {
            "ok": True,
            "started": False,
            "skipped": decision.skipped,
            "issue": issue.identifier,
            "run_id": run.run_id,
            "output_path": str(output_path),
        }

    target_repo_dir = _target_repo_dir_from_env()
    prompt = build_investigation_prompt(issue, target_repo_dir=target_repo_dir)
    prompt_hash = prompt_sha256(prompt)
    logger.info(
        "Prompt prepared run_id=%s issue=%s prompt_sha256=%s",
        run.run_id,
        issue.identifier,
        prompt_hash,
    )
    initialize_run_file(
        issue,
        prompt,
        run_id=run.run_id,
        output_path=output_path,
        target_repo_dir=target_repo_dir,
        prompt_sha256=prompt_hash,
    )

    logger.info(
        "Queued debug:auto investigation run_id=%s issue=%s delivery_id=%s prompt_sha256=%s",
        run.run_id,
        issue.identifier,
        delivery_id,
        prompt_hash,
    )
    background_tasks.add_task(
        run_investigation_background,
        run.run_id,
        issue,
        prompt,
        output_path,
        target_repo_dir,
        prompt_hash,
    )
    return {
        "ok": True,
        "started": True,
        "issue": issue.identifier,
        "run_id": run.run_id,
        "output_path": str(output_path),
    }


async def run_investigation_background(
    run_id: str,
    issue: LinearIssue,
    prompt: str,
    output_path: Path,
    target_repo_dir: Path,
    prompt_hash: str,
) -> None:
    timeout_seconds = _int_from_env("CODEX_TIMEOUT_SECONDS", 600)
    mcp_preflight_timeout_seconds = _int_from_env("MCP_PREFLIGHT_TIMEOUT_SECONDS", 60)
    required_mcp_servers = parse_required_mcp_servers(os.getenv("CODEX_REQUIRED_MCP_SERVERS"))
    output_dir = os.getenv("OUTPUT_DIR", "./runs")

    try:
        def on_runner_event(kind: str, message: str) -> None:
            _handle_runner_event(
                run_id,
                issue,
                kind,
                message,
                output_path=output_path,
                target_repo_dir=target_repo_dir,
                prompt_hash=prompt_hash,
            )

        result = await asyncio.to_thread(
            run_codex_investigation,
            issue,
            prompt,
            run_id=run_id,
            output_path=output_path,
            output_dir=output_dir,
            target_repo_dir=target_repo_dir,
            prompt_sha256=prompt_hash,
            timeout_seconds=timeout_seconds,
            mcp_preflight_timeout_seconds=mcp_preflight_timeout_seconds,
            required_mcp_servers=required_mcp_servers,
            on_event=on_runner_event,
        )
        status = _run_status_from_result(result)
        RUN_REGISTRY.finish_run(
            run_id,
            status=status,
            returncode=result.returncode,
            timed_out=result.timed_out,
            error=result.error,
            summary=result.summary,
        )
        logger.info(
            "Codex investigation finished run_id=%s issue=%s status=%s returncode=%s prompt_sha256=%s",
            run_id,
            issue.identifier,
            status,
            result.returncode,
            prompt_hash,
        )

        if _should_skip_linear_comment(result):
            comment_result = "skipped: environment issue"
            RUN_REGISTRY.set_comment_result(run_id, comment_result)
            append_run_note(result.output_path, "Linear comment skipped because the run failed due to local environment/tooling access.")
            logger.error(
                "Skipping Linear comment for environment issue run_id=%s issue=%s prompt_sha256=%s error=%s",
                run_id,
                issue.identifier,
                prompt_hash,
                result.error,
            )
            return

        comment = build_linear_comment(issue, result)
        try:
            comment_result = await create_issue_comment(issue.id, comment)
            RUN_REGISTRY.set_comment_result(run_id, comment_result)
            append_run_note(result.output_path, f"Linear comment {comment_result}.")
            logger.info(
                "Linear comment result run_id=%s issue=%s result=%s",
                run_id,
                issue.identifier,
                comment_result,
            )
        except Exception as exc:
            message = f"Linear comment failed: {exc}"
            RUN_REGISTRY.set_comment_result(run_id, message)
            append_run_note(result.output_path, message)
            logger.exception("Linear comment failed run_id=%s issue=%s", run_id, issue.identifier)
    except Exception as exc:
        RUN_REGISTRY.finish_run(run_id, status="failed", error=str(exc))
        append_run_note(output_path, f"Investigation failed before completion: {exc}")
        logger.exception(
            "Investigation failed run_id=%s issue=%s prompt_sha256=%s",
            run_id,
            issue.identifier,
            prompt_hash,
        )


def _handle_runner_event(
    run_id: str,
    issue: LinearIssue,
    kind: str,
    message: str,
    *,
    output_path: Path | None = None,
    target_repo_dir: Path | None = None,
    prompt_hash: str | None = None,
) -> None:
    if kind == "status" and "Codex process started" in message:
        RUN_REGISTRY.mark_running(run_id)
        logger.info(
            "Codex process started run_id=%s issue=%s prompt_sha256=%s",
            run_id,
            issue.identifier,
            prompt_hash,
        )
    elif kind == "stdout":
        RUN_REGISTRY.append_stdout(run_id, message)
    elif kind == "stderr":
        RUN_REGISTRY.append_stderr(run_id, message)
    elif kind == "error":
        RUN_REGISTRY.append_stderr(run_id, message + "\n")
        logger.warning(
            "Codex runner error run_id=%s issue=%s prompt_sha256=%s error=%s",
            run_id,
            issue.identifier,
            prompt_hash,
            message,
        )


def _run_status_from_result(result: Any) -> str:
    if result.timed_out:
        return "timed_out"
    if result.error:
        return "failed"
    if result.returncode == 0:
        return "succeeded"
    return "failed"


def _should_skip_linear_comment(result: Any) -> bool:
    if getattr(result, "environment_error", False):
        return True
    summary = (getattr(result, "summary", "") or "").strip()
    return summary.startswith("ENVIRONMENT_FAILURE:") or summary.startswith("MCP_PREFLIGHT_FAILED:")


def _delivery_id_from_request(request: Request) -> str | None:
    delivery_id = request.headers.get("linear-delivery")
    if not delivery_id:
        return None
    delivery_id = delivery_id.strip()
    return delivery_id or None


def _target_repo_dir_from_env() -> Path:
    configured = os.getenv("TARGET_REPO_DIR")
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = APP_ROOT / path
    else:
        path = APP_ROOT
    return path.resolve()


async def _read_bounded_body(request: Request) -> bytes:
    max_bytes = _positive_int_from_env("MAX_WEBHOOK_BODY_BYTES", 1_048_576)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=400, detail="webhook payload is too large")
        except ValueError:
            pass

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(status_code=400, detail="webhook payload is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def validate_startup_config() -> None:
    if not os.getenv("LINEAR_WEBHOOK_SECRET", "").strip():
        raise RuntimeError("LINEAR_WEBHOOK_SECRET must be configured")
    validate_prompt_template()
    parse_required_mcp_servers(os.getenv("CODEX_REQUIRED_MCP_SERVERS"))
    _positive_int_from_env("LINEAR_TIMESTAMP_TOLERANCE_SECONDS", 60)
    _positive_int_from_env("MAX_WEBHOOK_BODY_BYTES", 1_048_576)


def _int_from_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning("Invalid integer for %s=%r; using %s", name, value, default)
        return default


def _positive_int_from_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise RuntimeError(f"{name} must be a positive integer")
    return parsed


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=_int_from_env("PORT", 8787), reload=True)
