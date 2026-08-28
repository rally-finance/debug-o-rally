from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from models import LinearIssue


MAX_RUNS = 100
TAIL_LIMIT_CHARS = 20_000
INDEX_FILENAME = "index.json"
ACTIVE_STATUSES = {"queued", "running"}


@dataclass
class RunRecord:
    run_id: str
    issue_id: str
    issue_identifier: str
    title: str
    status: str
    output_path: str
    started_at: datetime
    labels: list[str] = field(default_factory=list)
    priority: int | None = None
    url: str | None = None
    delivery_id: str | None = None
    finished_at: datetime | None = None
    returncode: int | None = None
    timed_out: bool = False
    error: str | None = None
    comment_result: str | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""
    summary: str = ""

    def to_dict(self, *, include_output: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "run_id": self.run_id,
            "issue_id": self.issue_id,
            "issue_identifier": self.issue_identifier,
            "title": self.title,
            "labels": self.labels,
            "priority": self.priority,
            "url": self.url,
            "delivery_id": self.delivery_id,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "output_path": self.output_path,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "error": self.error,
            "comment_result": self.comment_result,
        }
        if include_output:
            data["stdout_tail"] = self.stdout_tail
            data["stderr_tail"] = self.stderr_tail
            data["summary"] = self.summary
        return data

    def to_index_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "issue_id": self.issue_id,
            "issue_identifier": self.issue_identifier,
            "title": self.title,
            "labels": self.labels,
            "priority": self.priority,
            "url": self.url,
            "delivery_id": self.delivery_id,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "output_path": self.output_path,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "error": self.error,
            "comment_result": self.comment_result,
        }


@dataclass(frozen=True)
class RunStartDecision:
    record: RunRecord
    skipped: str | None = None

    @property
    def started(self) -> bool:
        return self.skipped is None


class RunRegistry:
    def __init__(self, *, max_runs: int = MAX_RUNS) -> None:
        self._max_runs = max_runs
        self._lock = Lock()
        self._runs: dict[str, RunRecord] = {}
        self._order: list[str] = []
        self._issue_index: dict[str, str] = {}
        self._delivery_index: dict[str, str] = {}
        self._output_dir: Path | None = None
        self._index_path: Path | None = None

    def configure_output_dir(self, output_dir: str | Path) -> None:
        with self._lock:
            self._ensure_loaded_locked(output_dir)

    def create_run(self, issue: LinearIssue, output_dir: str | Path) -> RunRecord:
        return self.create_or_get_run(issue, output_dir).record

    def create_or_get_run(
        self,
        issue: LinearIssue,
        output_dir: str | Path,
        *,
        delivery_id: str | None = None,
    ) -> RunStartDecision:
        with self._lock:
            self._ensure_loaded_locked(output_dir)

            if delivery_id:
                existing_delivery_run_id = self._delivery_index.get(delivery_id)
                if existing_delivery_run_id:
                    record = self._runs.get(existing_delivery_run_id)
                    if record is not None:
                        return RunStartDecision(record=record, skipped="duplicate_delivery")

            existing_issue_run_id = self._issue_index.get(issue.id)
            if existing_issue_run_id:
                record = self._runs.get(existing_issue_run_id)
                if record is not None:
                    return RunStartDecision(record=record, skipped="already_investigated")

            record = self._new_run_locked(issue, output_dir, delivery_id)
            self._runs[record.run_id] = record
            self._order.append(record.run_id)
            self._issue_index[issue.id] = record.run_id
            if delivery_id:
                self._delivery_index[delivery_id] = record.run_id
            self._persist_locked()
            return RunStartDecision(record=record)

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            run_ids = list(reversed(self._order))[: self._max_runs]
            return [self._runs[run_id].to_dict() for run_id in run_ids]

    def get_run(self, run_id: str, *, include_output: bool = False) -> dict[str, Any] | None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                return None
            return record.to_dict(include_output=include_output)

    def mark_running(self, run_id: str) -> None:
        self._update(run_id, status="running")

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        returncode: int | None = None,
        timed_out: bool = False,
        error: str | None = None,
        summary: str | None = None,
    ) -> None:
        self._update(
            run_id,
            status=status,
            returncode=returncode,
            timed_out=timed_out,
            error=error,
            summary=summary,
            finished_at=datetime.now(timezone.utc),
        )

    def set_comment_result(self, run_id: str, comment_result: str) -> None:
        self._update(run_id, comment_result=comment_result)

    def append_stdout(self, run_id: str, text: str) -> None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is not None:
                record.stdout_tail = _append_tail(record.stdout_tail, text)

    def append_stderr(self, run_id: str, text: str) -> None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is not None:
                record.stderr_tail = _append_tail(record.stderr_tail, text)

    def _new_run_locked(
        self,
        issue: LinearIssue,
        output_dir: str | Path,
        delivery_id: str | None,
    ) -> RunRecord:
        run_id = uuid.uuid4().hex[:12]
        started_at = datetime.now(timezone.utc)
        output_path = self._build_output_path(issue.identifier, output_dir, started_at)
        return RunRecord(
            run_id=run_id,
            issue_id=issue.id,
            issue_identifier=issue.identifier,
            title=issue.title,
            labels=issue.labels,
            priority=issue.priority,
            url=issue.url,
            delivery_id=delivery_id,
            status="queued",
            output_path=str(output_path),
            started_at=started_at,
        )

    def _update(self, run_id: str, **changes: Any) -> None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                return
            for key, value in changes.items():
                if value is not None:
                    setattr(record, key, value)
            self._persist_locked()

    def _build_output_path(
        self,
        issue_identifier: str,
        output_dir: str | Path,
        started_at: datetime,
    ) -> Path:
        output_root = Path(output_dir)
        output_root.mkdir(parents=True, exist_ok=True)
        timestamp = started_at.strftime("%Y%m%dT%H%M%SZ")
        base_path = output_root / f"{safe_filename(issue_identifier)}-{timestamp}.md"
        if not base_path.exists():
            return base_path

        suffix = 2
        while True:
            candidate = output_root / f"{safe_filename(issue_identifier)}-{timestamp}-{suffix}.md"
            if not candidate.exists():
                return candidate
            suffix += 1

    def _ensure_loaded_locked(self, output_dir: str | Path) -> None:
        output_root = Path(output_dir)
        index_path = output_root / INDEX_FILENAME
        if self._index_path == index_path:
            return

        output_root.mkdir(parents=True, exist_ok=True)
        self._output_dir = output_root
        self._index_path = index_path
        self._runs = {}
        self._order = []
        self._issue_index = {}
        self._delivery_index = {}
        self._load_index_locked()

    def _load_index_locked(self) -> None:
        if self._index_path is None or not self._index_path.exists():
            return

        try:
            payload = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return

        runs = payload.get("runs", [])
        if not isinstance(runs, list):
            return

        changed = False
        for run_data in runs:
            if not isinstance(run_data, dict):
                continue
            record = _record_from_index_dict(run_data)
            if record is None:
                continue
            if record.status in ACTIVE_STATUSES:
                record.status = "interrupted"
                record.finished_at = datetime.now(timezone.utc)
                record.error = record.error or "Process interrupted by app restart."
                changed = True

            self._runs[record.run_id] = record
            self._order.append(record.run_id)
            self._issue_index[record.issue_id] = record.run_id
            if record.delivery_id:
                self._delivery_index[record.delivery_id] = record.run_id

        if changed:
            self._persist_locked()

    def _persist_locked(self) -> None:
        if self._index_path is None:
            return

        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "runs": [self._runs[run_id].to_index_dict() for run_id in self._order],
            "issue_index": self._issue_index,
            "delivery_index": self._delivery_index,
        }
        tmp_path = self._index_path.with_name(f".{self._index_path.name}.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(self._index_path)


def safe_filename(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip())
    value = value.strip(".-")
    return value or "linear-issue"


def _append_tail(current: str, text: str) -> str:
    return (current + text)[-TAIL_LIMIT_CHARS:]


def _record_from_index_dict(data: dict[str, Any]) -> RunRecord | None:
    run_id = _clean_string(data.get("run_id"))
    issue_id = _clean_string(data.get("issue_id"))
    issue_identifier = _clean_string(data.get("issue_identifier"))
    title = _clean_string(data.get("title"))
    status = _clean_string(data.get("status"))
    output_path = _clean_string(data.get("output_path"))
    started_at = _datetime_from_iso(data.get("started_at"))
    if not all([run_id, issue_id, issue_identifier, title, status, output_path, started_at]):
        return None

    labels = data.get("labels")
    return RunRecord(
        run_id=run_id,
        issue_id=issue_id,
        issue_identifier=issue_identifier,
        title=title,
        status=status,
        output_path=output_path,
        started_at=started_at,
        labels=[label for label in labels if isinstance(label, str)] if isinstance(labels, list) else [],
        priority=data.get("priority") if isinstance(data.get("priority"), int) else None,
        url=_clean_string(data.get("url")),
        delivery_id=_clean_string(data.get("delivery_id")),
        finished_at=_datetime_from_iso(data.get("finished_at")),
        returncode=data.get("returncode") if isinstance(data.get("returncode"), int) else None,
        timed_out=data.get("timed_out") if isinstance(data.get("timed_out"), bool) else False,
        error=_clean_string(data.get("error")),
        comment_result=_clean_string(data.get("comment_result")),
    )


def _clean_string(value: Any) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


def _datetime_from_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


RUN_REGISTRY = RunRegistry()
