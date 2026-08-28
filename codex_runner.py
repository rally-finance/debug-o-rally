from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from models import LinearIssue

RunnerEventCallback = Callable[[str, str], None]
MCP_SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class CodexRunResult:
    run_id: str
    command: list[str]
    returncode: int | None
    timed_out: bool
    stdout: str
    stderr: str
    summary: str
    output_path: Path
    started_at: datetime
    finished_at: datetime
    error: str | None = None
    environment_error: bool = False


@dataclass(frozen=True)
class McpPreflightResult:
    ok: bool
    stdout: str
    stderr: str
    summary: str
    error: str | None = None


def run_codex_investigation(
    issue: LinearIssue,
    prompt: str,
    *,
    run_id: str,
    output_path: str | Path,
    output_dir: str | Path,
    target_repo_dir: str | Path,
    prompt_sha256: str,
    timeout_seconds: int,
    mcp_preflight_timeout_seconds: int = 60,
    required_mcp_servers: Sequence[str] = (),
    command: list[str] | None = None,
    preflight_command: list[str] | None = None,
    on_event: RunnerEventCallback | None = None,
) -> CodexRunResult:
    started_at = datetime.now(timezone.utc)
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    output_file = Path(output_path)
    target_repo = Path(target_repo_dir)
    write_lock = threading.Lock()

    if not output_file.exists() or output_file.stat().st_size == 0:
        initialize_run_file(
            issue,
            prompt,
            run_id=run_id,
            output_path=output_file,
            target_repo_dir=target_repo,
            prompt_sha256=prompt_sha256,
        )

    missing_repo_error = _target_repo_error(target_repo)
    if missing_repo_error is not None:
        _append_live_event(output_file, write_lock, "error", missing_repo_error, on_event)
        finished_at = datetime.now(timezone.utc)
        result = CodexRunResult(
            run_id=run_id,
            command=[],
            returncode=None,
            timed_out=False,
            stdout="",
            stderr="",
            summary="",
            output_path=output_file,
            started_at=started_at,
            finished_at=finished_at,
            error=missing_repo_error,
            environment_error=True,
        )
        finalize_run_file(result, write_lock=write_lock)
        return result

    mcp_servers = normalize_mcp_server_names(required_mcp_servers)
    if mcp_servers:
        preflight = _run_mcp_preflight(
            target_repo,
            required_servers=mcp_servers,
            timeout_seconds=mcp_preflight_timeout_seconds,
            command=preflight_command,
            output_path=output_file,
            write_lock=write_lock,
            on_event=on_event,
        )
        if not preflight.ok:
            error = preflight.error or "MCP preflight failed."
            finished_at = datetime.now(timezone.utc)
            result = CodexRunResult(
                run_id=run_id,
                command=preflight_command or [],
                returncode=None,
                timed_out=False,
                stdout=preflight.stdout,
                stderr=preflight.stderr,
                summary=preflight.summary,
                output_path=output_file,
                started_at=started_at,
                finished_at=finished_at,
                error=error,
                environment_error=True,
            )
            finalize_run_file(result, write_lock=write_lock)
            return result

    with tempfile.NamedTemporaryFile(prefix="codex-last-message-", suffix=".md") as last_message:
        actual_command = command or _codex_command(last_message.name, target_repo)

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        returncode: int | None = None
        timed_out = False
        error: str | None = None

        try:
            process = subprocess.Popen(
                actual_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            error = str(exc)
            _append_live_event(output_file, write_lock, "error", error, on_event)
            process = None

        if process is not None:
            _append_live_event(
                output_file,
                write_lock,
                "status",
                f"Codex process started: {' '.join(actual_command)}",
                on_event,
            )
            _write_prompt_to_stdin(process, prompt, output_file, write_lock, on_event)

            stdout_thread = threading.Thread(
                target=_read_stream,
                args=(process.stdout, "stdout", stdout_parts, output_file, write_lock, on_event),
                daemon=True,
            )
            stderr_thread = threading.Thread(
                target=_read_stream,
                args=(process.stderr, "stderr", stderr_parts, output_file, write_lock, on_event),
                daemon=True,
            )
            stdout_thread.start()
            stderr_thread.start()

            returncode, timed_out = _wait_for_process(
                process,
                timeout_seconds,
                output_file,
                write_lock,
                on_event,
            )
            stdout_thread.join(timeout=5)
            stderr_thread.join(timeout=5)

        summary = _read_text_if_present(Path(last_message.name))

    finished_at = datetime.now(timezone.utc)
    result = CodexRunResult(
        run_id=run_id,
        command=actual_command,
        returncode=returncode,
        timed_out=timed_out,
        stdout="".join(stdout_parts),
        stderr="".join(stderr_parts),
        summary=summary,
        output_path=output_file,
        started_at=started_at,
        finished_at=finished_at,
        error=error,
        environment_error=error is not None,
    )
    finalize_run_file(result, write_lock=write_lock)
    return result


def initialize_run_file(
    issue: LinearIssue,
    prompt: str,
    *,
    run_id: str,
    output_path: str | Path,
    target_repo_dir: str | Path,
    prompt_sha256: str,
) -> None:
    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(timezone.utc)
    labels = ", ".join(issue.labels) if issue.labels else "none"
    output_file.write_text(
        f"""# Codex Investigation: {issue.identifier}

- Run ID: {run_id}
- Issue: {issue.title}
- Issue ID: {issue.id}
- Status: queued
- Queued: {started_at.isoformat()}
- Labels: {labels}
- Target Repo: {Path(target_repo_dir)}
- Prompt SHA256: {prompt_sha256}

## Prompt Sent To Codex (verbatim)

````text
BEGIN PROMPT
{prompt}
END PROMPT
````

## Live Events

````text
[{started_at.isoformat()}] status | Investigation queued by webhook.
""",
        encoding="utf-8",
    )


def finalize_run_file(result: CodexRunResult, *, write_lock: threading.Lock | None = None) -> None:
    status = _status_text(result)
    finished_at = datetime.now(timezone.utc)
    error_section = f"\n## Error\n\n````text\n{result.error}\n````\n" if result.error else ""
    final_text = f"""
[{finished_at.isoformat()}] status | Codex finished with {status}.
````

## Codex Final Message

````text
{result.summary}
````

## stdout

````text
{result.stdout}
````

## stderr

````text
{result.stderr}
````
{error_section}
"""
    _append_text(result.output_path, final_text, write_lock=write_lock)


def append_run_note(output_path: str | Path, message: str) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()
    _append_text(output_path, f"\n## Service Note\n\n- {timestamp}: {message}\n")


def prompt_sha256(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _codex_command(last_message_path: str, target_repo_dir: str | Path) -> list[str]:
    return [
        "codex",
        "--ask-for-approval",
        "never",
        "exec",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--color",
        "never",
        "--ephemeral",
        "--cd",
        str(Path(target_repo_dir)),
        "--output-last-message",
        last_message_path,
        "-",
    ]


def parse_required_mcp_servers(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    return normalize_mcp_server_names(value.split(","))


def normalize_mcp_server_names(names: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_name in names:
        name = raw_name.strip()
        if not name:
            continue
        if not MCP_SERVER_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"Invalid MCP server name: {name!r}")
        if name not in seen:
            normalized.append(name)
            seen.add(name)
    return tuple(normalized)


def _mcp_preflight_prompt(required_servers: Sequence[str]) -> str:
    checks = "\n".join(
        f"{index}. Verify the `{name}` MCP server is authenticated and usable with a lightweight read-only operation."
        for index, name in enumerate(required_servers, start=1)
    )
    return f"""MCP preflight only. Do not investigate the incident yet.

Safety:
- Do not mutate any data.
- Do not deploy anything.
- Do not inspect repository files.

Required checks:
{checks}

If every check works, your final answer must be exactly:
MCP_PREFLIGHT_OK

If any check fails because of OAuth, authentication, authorization, connection, configuration, or missing-tool issues, your final answer must start with:
MCP_PREFLIGHT_FAILED:

Then briefly name the failing server and error.
"""


def _run_mcp_preflight(
    target_repo_dir: Path,
    *,
    required_servers: Sequence[str],
    timeout_seconds: int,
    command: list[str] | None,
    output_path: Path,
    write_lock: threading.Lock,
    on_event: RunnerEventCallback | None,
) -> McpPreflightResult:
    server_list = ", ".join(required_servers)
    _append_live_event(
        output_path,
        write_lock,
        "status",
        f"Starting required MCP preflight for: {server_list}.",
        on_event,
    )
    with tempfile.NamedTemporaryFile(prefix="codex-mcp-preflight-", suffix=".md") as last_message:
        actual_command = command or _codex_command(last_message.name, target_repo_dir)
        try:
            completed = subprocess.run(
                actual_command,
                input=_mcp_preflight_prompt(required_servers),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = _string_or_empty(exc.stdout)
            stderr = _string_or_empty(exc.stderr)
            error = f"MCP preflight timed out after {timeout_seconds} seconds."
            _append_live_event(output_path, write_lock, "error", error, on_event)
            return McpPreflightResult(ok=False, stdout=stdout, stderr=stderr, summary="", error=error)
        except OSError as exc:
            error = f"MCP preflight could not start: {exc}"
            _append_live_event(output_path, write_lock, "error", error, on_event)
            return McpPreflightResult(ok=False, stdout="", stderr="", summary="", error=error)

        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        summary = _read_text_if_present(Path(last_message.name)).strip()

    if completed.returncode != 0:
        error = f"MCP preflight exited with code {completed.returncode}."
        _append_live_event(output_path, write_lock, "error", error, on_event)
        return McpPreflightResult(ok=False, stdout=stdout, stderr=stderr, summary=summary, error=error)

    preflight_error = _mcp_preflight_error_from_summary(summary)
    if preflight_error is None:
        _append_live_event(output_path, write_lock, "status", "Required MCP preflight passed.", on_event)
        return McpPreflightResult(ok=True, stdout=stdout, stderr=stderr, summary=summary)

    _append_live_event(output_path, write_lock, "error", preflight_error, on_event)
    return McpPreflightResult(ok=False, stdout=stdout, stderr=stderr, summary=summary, error=preflight_error)


def _mcp_preflight_error_from_summary(summary: str) -> str | None:
    final_answer = summary.strip()
    if final_answer == "MCP_PREFLIGHT_OK":
        return None

    if final_answer.startswith("MCP_PREFLIGHT_FAILED:"):
        return final_answer.splitlines()[0]

    return "MCP preflight failed or did not return exact MCP_PREFLIGHT_OK."


def _write_prompt_to_stdin(
    process: subprocess.Popen[str],
    prompt: str,
    output_path: Path,
    write_lock: threading.Lock,
    on_event: RunnerEventCallback | None,
) -> None:
    if process.stdin is None:
        return
    try:
        process.stdin.write(prompt)
        process.stdin.close()
    except BrokenPipeError:
        _append_live_event(
            output_path,
            write_lock,
            "stderr",
            "Codex process closed stdin before the prompt was fully written.",
            on_event,
        )


def _read_stream(
    stream: object,
    kind: str,
    parts: list[str],
    output_path: Path,
    write_lock: threading.Lock,
    on_event: RunnerEventCallback | None,
) -> None:
    if stream is None:
        return

    try:
        for line in stream:
            text = str(line)
            parts.append(text)
            _append_live_event(output_path, write_lock, kind, text.rstrip("\n"), on_event)
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()


def _wait_for_process(
    process: subprocess.Popen[str],
    timeout_seconds: int,
    output_path: Path,
    write_lock: threading.Lock,
    on_event: RunnerEventCallback | None,
) -> tuple[int | None, bool]:
    deadline = time.monotonic() + timeout_seconds
    while True:
        returncode = process.poll()
        if returncode is not None:
            return returncode, False

        if time.monotonic() >= deadline:
            _append_live_event(
                output_path,
                write_lock,
                "error",
                f"Codex timed out after {timeout_seconds} seconds. Killing process.",
                on_event,
            )
            process.kill()
            return process.wait(timeout=5), True

        time.sleep(0.2)


def _append_live_event(
    output_path: Path,
    write_lock: threading.Lock,
    kind: str,
    message: str,
    on_event: RunnerEventCallback | None,
) -> None:
    if kind in {"stdout", "stderr"} and not message.strip():
        if on_event is not None:
            on_event(kind, message + ("\n" if message else ""))
        return

    timestamp = datetime.now(timezone.utc).isoformat()
    display_kind = _live_event_label(kind)
    lines = message.splitlines() or [""]
    text = "".join(f"[{timestamp}] {display_kind} | {line}\n" for line in lines)
    _append_text(output_path, text, write_lock=write_lock)
    if on_event is not None:
        on_event(kind, message + ("\n" if kind in {"stdout", "stderr"} else ""))


def _live_event_label(kind: str) -> str:
    if kind == "stdout":
        return "codex-output"
    if kind == "stderr":
        return "codex-log"
    return kind


def _append_text(
    output_path: str | Path,
    text: str,
    *,
    write_lock: threading.Lock | None = None,
) -> None:
    if write_lock is None:
        with Path(output_path).open("a", encoding="utf-8") as file:
            file.write(text)
            file.flush()
        return

    with write_lock:
        with Path(output_path).open("a", encoding="utf-8") as file:
            file.write(text)
            file.flush()


def _status_text(result: CodexRunResult) -> str:
    if result.timed_out:
        return "a timeout"
    if result.error:
        return f"an error: {result.error}"
    return f"exit code {result.returncode}"


def _target_repo_error(target_repo_dir: Path) -> str | None:
    if not target_repo_dir.exists():
        return f"Target repo dir does not exist: {target_repo_dir}"
    if not target_repo_dir.is_dir():
        return f"Target repo path is not a directory: {target_repo_dir}"
    return None


def _read_text_if_present(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _string_or_empty(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value
