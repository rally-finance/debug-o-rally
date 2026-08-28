from __future__ import annotations

import os
from pathlib import Path
from string import Template

from models import LinearIssue


APP_ROOT = Path(__file__).resolve().parent
DEFAULT_PROMPT_TEMPLATE_PATH = APP_ROOT / "prompt.example.md"
PROMPT_VARIABLES = frozenset(
    {
        "TARGET_REPO_DIR",
        "ISSUE_ID",
        "ISSUE_IDENTIFIER",
        "ISSUE_TITLE",
        "ISSUE_DESCRIPTION",
        "ISSUE_PRIORITY",
        "ISSUE_LABELS",
        "ISSUE_URL",
    }
)


class PromptTemplateError(ValueError):
    """Raised when the configured prompt template cannot be loaded or rendered."""


def build_investigation_prompt(
    issue: LinearIssue,
    *,
    target_repo_dir: str | Path,
    template_path: str | Path | None = None,
) -> str:
    path = resolve_prompt_template_path(template_path)
    template = _load_template(path)
    values = {
        "TARGET_REPO_DIR": str(Path(target_repo_dir).resolve()),
        "ISSUE_ID": issue.id,
        "ISSUE_IDENTIFIER": issue.identifier,
        "ISSUE_TITLE": issue.title,
        "ISSUE_DESCRIPTION": issue.description or "No description provided.",
        "ISSUE_PRIORITY": "not provided" if issue.priority is None else str(issue.priority),
        "ISSUE_LABELS": ", ".join(issue.labels) if issue.labels else "none provided",
        "ISSUE_URL": issue.url or "not provided",
    }

    try:
        return template.substitute(values)
    except (KeyError, ValueError) as exc:
        raise PromptTemplateError(f"Invalid prompt template {path}: {exc}") from exc


def resolve_prompt_template_path(template_path: str | Path | None = None) -> Path:
    configured = template_path if template_path is not None else os.getenv("PROMPT_TEMPLATE_PATH")
    if configured is None or not str(configured).strip():
        return DEFAULT_PROMPT_TEMPLATE_PATH

    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = APP_ROOT / path
    return path.resolve()


def validate_prompt_template(template_path: str | Path | None = None) -> Path:
    path = resolve_prompt_template_path(template_path)
    template = _load_template(path)
    try:
        template.substitute({name: "validation-value" for name in PROMPT_VARIABLES})
    except (KeyError, ValueError) as exc:
        raise PromptTemplateError(f"Invalid prompt template {path}: {exc}") from exc
    return path


def _load_template(path: Path) -> Template:
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PromptTemplateError(f"Could not read prompt template {path}: {exc}") from exc
    return Template(source)
