from __future__ import annotations

import logging
import os

import httpx

from codex_runner import CodexRunResult
from models import LinearIssue


LINEAR_GRAPHQL_URL = "https://api.linear.app/graphql"
COMMENT_LIMIT = 12_000

logger = logging.getLogger(__name__)


async def create_issue_comment(issue_id: str, body: str) -> str:
    api_key = os.getenv("LINEAR_API_KEY")
    if not api_key:
        logger.warning("LINEAR_API_KEY is not set; skipping Linear comment for issue %s", issue_id)
        return "skipped: LINEAR_API_KEY is not set"

    query = """
    mutation CommentCreate($input: CommentCreateInput!) {
      commentCreate(input: $input) {
        success
        comment {
          id
          url
        }
      }
    }
    """
    variables = {"input": {"issueId": issue_id, "body": body}}

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            LINEAR_GRAPHQL_URL,
            headers={
                "Authorization": api_key,
                "Content-Type": "application/json",
            },
            json={"query": query, "variables": variables},
        )
        response.raise_for_status()

    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(f"Linear GraphQL error: {payload['errors']}")

    comment = payload.get("data", {}).get("commentCreate", {})
    if not comment.get("success"):
        raise RuntimeError(f"Linear commentCreate did not succeed: {payload}")

    comment_data = comment.get("comment", {})
    logger.info("Posted Linear comment %s for issue %s", comment_data.get("id"), issue_id)
    return f"posted: {comment_data.get('url') or comment_data.get('id')}"


def build_linear_comment(issue: LinearIssue, result: CodexRunResult) -> str:
    status = _status_text(result)
    diagnosis = _diagnosis_text(result)

    body = f"""Automated debug investigation for `{issue.identifier}` finished with {status}.

Diagnosis:

{diagnosis}
"""
    return _truncate(body, COMMENT_LIMIT)


def _status_text(result: CodexRunResult) -> str:
    if result.timed_out:
        return "a timeout"
    if result.returncode == 0:
        return "success"
    return f"exit code {result.returncode}"


def _diagnosis_text(result: CodexRunResult) -> str:
    summary = result.summary.strip()
    if summary:
        return summary

    if result.timed_out:
        return "Codex timed out before producing a final diagnosis."

    if result.error:
        return f"Codex failed before producing a final diagnosis: {result.error}"

    return "Codex finished without producing a final diagnosis."


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value

    suffix = "\n\n[Diagnosis truncated. See the local run output file for the full transcript.]"
    return value[: limit - len(suffix)].rstrip() + suffix
