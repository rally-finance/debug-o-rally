from __future__ import annotations

from dataclasses import dataclass
from typing import Any


DEBUG_LABEL = "debug:auto"


@dataclass(frozen=True)
class LinearIssue:
    id: str
    identifier: str
    title: str
    description: str | None
    labels: list[str]
    priority: int | None
    url: str | None


def extract_issue_from_webhook(payload: dict[str, Any]) -> tuple[LinearIssue | None, str]:
    """Return a Linear issue from a webhook payload, or a human-readable skip reason."""
    event_type = payload.get("type")
    if event_type != "Issue":
        return None, f"unsupported event type: {event_type!r}"

    data = payload.get("data")
    if not isinstance(data, dict):
        return None, "missing issue data object"

    issue_id = _clean_string(data.get("id"))
    title = _clean_string(data.get("title"))
    if not issue_id or not title:
        return None, "issue data missing required id or title"

    identifier = _clean_string(data.get("identifier")) or issue_id
    description = _clean_string(data.get("description"))
    url = _clean_string(data.get("url"))

    return (
        LinearIssue(
            id=issue_id,
            identifier=identifier,
            title=title,
            description=description,
            labels=_extract_label_names(data.get("labels")),
            priority=_extract_priority(data.get("priority")),
            url=url,
        ),
        "ok",
    )


def has_debug_auto_label(issue: LinearIssue) -> bool:
    return any(label.strip().lower() == DEBUG_LABEL for label in issue.labels)


def _clean_string(value: Any) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


def _extract_priority(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _extract_label_names(labels: Any) -> list[str]:
    if isinstance(labels, list):
        return [_label_name(label) for label in labels if _label_name(label)]

    if isinstance(labels, dict):
        nodes = labels.get("nodes")
        if isinstance(nodes, list):
            return [_label_name(label) for label in nodes if _label_name(label)]

        edges = labels.get("edges")
        if isinstance(edges, list):
            names: list[str] = []
            for edge in edges:
                if isinstance(edge, dict):
                    name = _label_name(edge.get("node"))
                    if name:
                        names.append(name)
            return names

    return []


def _label_name(label: Any) -> str | None:
    if isinstance(label, str):
        return _clean_string(label)
    if isinstance(label, dict):
        return _clean_string(label.get("name"))
    return None
