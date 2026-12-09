"""Append TaskForge stage timing and usage summaries to one Excel workbook."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import fcntl
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from infra.glm_pricing import (
    DEFAULT_CACHED_INPUT_USD_PER_MTOK,
    DEFAULT_INPUT_USD_PER_MTOK,
    DEFAULT_OUTPUT_USD_PER_MTOK,
    GLM_MODEL_ID,
    estimate_usage_cost_usd,
)

TRACKER_ENV = "TASKFORGE_TRACKER_WORKBOOK"
DEFAULT_TRACKER = Path(__file__).resolve().parents[1] / "taskforge-run-tracker.xlsx"
STAGES = tuple("ABCDEFGHIJ")
REQUIRED_FOR_COMPLETION = tuple("ABCDEFGHIJ")
LEDGER_HEADERS = [
    "Task ID", "Task Folder Path", "Run ID", "Stage", "Attempt", "Status",
    "Started UTC", "Finished UTC", "Duration (minutes)", "Cost (USD)",
    "Provider", "Model", "Cost Basis", "Artifact Path", "Details",
]


def tracker_path() -> Path:
    return Path(os.environ.get(TRACKER_ENV, str(DEFAULT_TRACKER))).expanduser().resolve()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def estimate_glm_usage_cost(usage: dict[str, Any]) -> float | None:
    """Estimate GLM-5.3-Flash cost from provider-reported token usage."""
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if not isinstance(input_tokens, (int, float)) or not isinstance(output_tokens, (int, float)):
        return None
    cached = max(0, min(int(usage.get("cache_read_input_tokens", 0) or 0), int(input_tokens)))
    uncached = max(0, int(input_tokens) - cached)
    cache_write = max(0, int(usage.get("cache_creation_input_tokens", 0) or 0))
    return estimate_usage_cost_usd(
        uncached_input_tokens=uncached,
        cached_input_tokens=cached,
        cache_write_tokens=cache_write,
        output_tokens=int(output_tokens),
        input_rate=DEFAULT_INPUT_USD_PER_MTOK,
        cached_input_rate=DEFAULT_CACHED_INPUT_USD_PER_MTOK,
        output_rate=DEFAULT_OUTPUT_USD_PER_MTOK,
    )


def _stage_cost(stage: str, artifact: Path | None) -> tuple[float | None, str, str | None, str | None]:
    if stage in {"A", "E"}:
        return 0.0, "No model call", None, None
    if artifact is None:
        return None, "Unavailable", None, None
    if stage == "I" and artifact.name == "report.json":
        data = _read_json(artifact)
        if isinstance(data, dict):
            incremental = data.get("tracker_incremental_cost_usd")
            if isinstance(incremental, (int, float)):
                return float(incremental), "Incremental Stage I cost; completed solver trials were logged in the prior attempt", "GLM/Z.ai", GLM_MODEL_ID
            cost = data.get("estimated_glm_total_cost_usd")
            if isinstance(cost, (int, float)):
                return float(cost), "TaskForge usage estimate for solver, judge, and revision rounds", "GLM/Z.ai", GLM_MODEL_ID
    if stage == "J" and artifact.name == "report.json":
        data = _read_json(artifact)
        card = data.get("experience_card") if isinstance(data, dict) else None
        cost = card.get("estimated_glm_cost_usd") if isinstance(card, dict) else None
        if isinstance(cost, (int, float)):
            return float(cost), "TaskForge usage estimate for experience-card creation", "GLM/Z.ai", GLM_MODEL_ID
        if isinstance(card, dict) and card.get("status") == "failed":
            return None, "Experience-card usage unavailable", "GLM/Z.ai", GLM_MODEL_ID
    if stage == "H" and artifact.name == "report.json" and artifact.parent.name == "verification":
        return 0.0, "Local Docker package verification; no model call", None, None

    roots = [artifact.parent]
    if stage == "H":
        roots.extend(artifact.parents[:3])
    files: list[Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(path for path in root.glob("*.json") if path not in files)
            if stage == "H":
                files.extend(path for path in root.rglob("*.json") if path not in files)
    payloads = [(path, _read_json(path)) for path in files]

    if stage in "BCDFG":
        cost = 0.0
        found_cost = False
        usage_total = {
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
        }
        found_usage = False
        for _, data in payloads:
            if not isinstance(data, dict):
                continue
            direct = data.get("estimated_glm_cost_usd")
            if isinstance(direct, (int, float)):
                cost += float(direct)
                found_cost = True
            accounting = data.get("glm_accounting")
            if isinstance(accounting, dict):
                direct = accounting.get("estimated_spent_usd")
                if isinstance(direct, (int, float)) and not isinstance(data.get("estimated_glm_cost_usd"), (int, float)):
                    cost += float(direct)
                    found_cost = True
            usage = data.get("usage")
            if isinstance(usage, dict):
                found_usage = True
                for key in usage_total:
                    usage_total[key] += int(usage.get(key, 0) or 0)
        if found_cost:
            return cost, "TaskForge GLM-5.3-Flash usage accounting", "GLM/Z.ai", GLM_MODEL_ID
        if found_usage:
            estimate = estimate_glm_usage_cost(usage_total)
            if estimate is not None:
                return estimate, "GLM-5.3-Flash provider-reported token estimate", "GLM/Z.ai", GLM_MODEL_ID

    if stage == "H":
        values: list[float] = []
        models: list[str] = []
        repair_cost_unknown = False
        for path, data in payloads:
            if not isinstance(data, dict):
                continue
            if path.name in {"provenance.json", "repair-provenance.json"}:
                cost = data.get("estimated_cost_usd")
                if not isinstance(cost, (int, float)):
                    cost = data.get("estimated_glm_cost_usd")
                if not isinstance(cost, (int, float)):
                    accounting = data.get("glm_final_accounting") or data.get("glm_accounting") or {}
                    if isinstance(accounting, dict):
                        cost = accounting.get("total_estimated_spend_usd", accounting.get("estimated_spent_usd"))
                if not isinstance(cost, (int, float)) and path.name == "provenance.json":
                    responses = data.get("agent_responses", [])
                    if isinstance(responses, list):
                        sdk_costs = [item.get("total_cost_usd") for item in responses if isinstance(item, dict) and isinstance(item.get("total_cost_usd"), (int, float))]
                        if sdk_costs:
                            cost = sdk_costs[-1]
                if isinstance(cost, (int, float)):
                    values.append(float(cost))
                    models.append(str(data.get("model_id") or ""))
                elif path.name == "repair-provenance.json":
                    repair_cost_unknown = True
        if values and not repair_cost_unknown:
            return sum(values), "TaskForge usage estimate including generation and bounded repair", "GLM/Z.ai", ", ".join(sorted(set(models)))
    return None, "Usage or rate not available", None, None


class RunTracker:
    """Capture progress events and append completed stage rows to the workbook."""

    def __init__(self, run_id: str, workbook: Path | None = None) -> None:
        self.workbook = workbook or tracker_path()
        self.run_id = run_id
        self._starts: dict[tuple[str, str], str] = {}
        self._attempts: dict[tuple[str, str], int] = {}
        self._task_ids: dict[str, tuple[str, str | None]] = {}
        self._records: list[dict[str, Any]] = []
        self._next_task_number = 1
        self._tracking_error: str | None = None

    def _disable_tracking(self, exc: Exception) -> None:
        """Stop workbook updates for this run without interrupting stage work."""
        if self._tracking_error is not None:
            return
        self._tracking_error = f"{type(exc).__name__}: {exc}"
        try:
            sys.stderr.write(
                f"TaskForge workbook tracking disabled for this run: {self._tracking_error}\n"
            )
            sys.stderr.flush()
        except OSError:
            pass

    def _record_event_safely(self, event: dict[str, Any]) -> None:
        if self._tracking_error is not None:
            return
        try:
            self.event(event)
        except Exception as exc:
            self._disable_tracking(exc)

    @staticmethod
    def _normalized_path(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            return str(Path(value).expanduser().resolve())
        except (OSError, RuntimeError):
            return None

    @classmethod
    def _folder_from_artifact(cls, artifact: Path | None) -> str | None:
        if artifact is None:
            return None
        try:
            for parent in artifact.expanduser().resolve().parents:
                if (parent / "run.json").is_file():
                    return str(parent)
        except (OSError, RuntimeError):
            return None
        return None

    def _existing_task(self, task_folder_path: str | None) -> str | None:
        target = self._normalized_path(task_folder_path)
        if not target or not self.workbook.exists():
            return None
        try:
            from openpyxl import load_workbook
            wb = load_workbook(self.workbook, read_only=True, data_only=True)
            ws = wb["Stage Runs"]
            headers = {cell.value: cell.column for cell in ws[5]}
            folder_col = headers.get("Task Folder Path")
            if folder_col is None:
                wb.close()
                return None
            for row in ws.iter_rows(min_row=6, values_only=True):
                if self._normalized_path(row[folder_col - 1]) == target:
                    task_id = str(row[headers["Task ID"] - 1])
                    wb.close()
                    return task_id
            wb.close()
        except Exception:
            return None
        return None

    def bind_artifact(self, path: str | Path, task_key: str = "single") -> None:
        """Reuse a prior tracker ID when a later standalone stage consumes its artifact."""
        target = Path(path).expanduser().resolve()
        if not self.workbook.exists():
            return
        try:
            from openpyxl import load_workbook
            wb = load_workbook(self.workbook, read_only=True, data_only=True)
            ws = wb["Stage Runs"]
            headers = {cell.value: cell.column for cell in ws[5]}
            task_col = headers["Task ID"] - 1
            artifact_col = headers["Artifact Path"] - 1
            folder_col = headers.get("Task Folder Path")
            for row in ws.iter_rows(min_row=6, values_only=True):
                raw = row[artifact_col]
                if not raw:
                    continue
                try:
                    if Path(str(raw)).expanduser().resolve() == target:
                        stored_path = row[folder_col - 1] if folder_col else None
                        folder_path = self._normalized_path(stored_path) or self._normalized_path(task_key)
                        self._task_ids[task_key] = (str(row[task_col]), folder_path)
                        break
                except OSError:
                    continue
            wb.close()
        except Exception:
            return

    def _task(self, event: dict[str, Any], artifact: Path | None = None) -> tuple[str, str | None, str]:
        key = str(event.get("candidate_id") or event.get("candidate") or "single")
        task_folder_path = self._normalized_path(event.get("candidate_id"))
        if task_folder_path is None:
            task_folder_path = self._folder_from_artifact(artifact)
        if key in self._task_ids:
            task_id, old_folder_path = self._task_ids[key]
            task_folder_path = task_folder_path or old_folder_path
            if task_folder_path and not old_folder_path:
                self._task_ids[key] = (task_id, task_folder_path)
            return task_id, task_folder_path, key
        task_id = self._existing_task(task_folder_path)
        if task_id is None:
            from openpyxl import load_workbook
            wb = load_workbook(self.workbook, read_only=True, data_only=True)
            summary = wb["Task Summary"]
            count = sum(1 for row in summary.iter_rows(min_row=6, min_col=1, max_col=1, values_only=True) if row[0])
            wb.close()
            task_id = f"Task {count + 1:04d}"
        self._task_ids[key] = (task_id, task_folder_path)
        return task_id, task_folder_path, key

    def event(self, event: dict[str, Any]) -> None:
        # Stage handlers emit detailed progress in addition to the runner's
        # authoritative stage boundary events. Keep those in progress logs,
        # but don't turn them into duplicate workbook rows.
        if event.get("tracker_detail") is True:
            return
        stage_name = str(event.get("stage", ""))
        # Stage H and I emit nested events; their top-level reports are authoritative.
        stage = stage_name if stage_name in STAGES else ""
        state = str(event.get("state", ""))
        if not stage:
            return
        artifact = Path(str(event["artifact"])) if event.get("artifact") else None
        cost_artifact = Path(str(event["cost_artifact"])) if event.get("cost_artifact") else artifact
        task_id, task_folder_path, task_key = self._task(event, artifact)
        now = event.get("timestamp") or _utc_now().isoformat()
        key = (task_key, stage)
        if state == "started":
            self._starts[key] = now
            self._attempts[key] = self._attempts.get(key, 0) + 1
            return
        if state not in {"completed", "accepted", "rejected", "failed", "skipped", "campaign_failed"}:
            return
        start = self._starts.pop(key, None)
        if start is None and stage not in {"I", "J"}:
            return
        start = start or now
        if stage == "I" and artifact and artifact.name == "report.json":
            report = _read_json(artifact)
            if isinstance(report, dict) and isinstance(report.get("started_at_utc"), str):
                start = report["started_at_utc"]
        start_dt, end_dt = _parse_time(start), _parse_time(now)
        minutes = max(0.0, (end_dt - start_dt).total_seconds() / 60) if start_dt and end_dt else 0.0
        if stage == "A":
            cost_info = (0.0, "No model call", None, None)
        else:
            cost_info = _stage_cost(stage, cost_artifact)
        cost, basis, provider, model = cost_info
        self._records.append({
            "Task ID": task_id, "Task Folder Path": task_folder_path, "Run ID": self.run_id,
            "Stage": stage, "Attempt": self._attempts.get(key, 1), "Status": "failed" if state == "campaign_failed" else state,
            "Started UTC": start, "Finished UTC": now, "Duration (minutes)": minutes,
            "Cost (USD)": cost, "Provider": provider, "Model": model,
            "Cost Basis": basis, "Artifact Path": str(artifact) if artifact else "",
            "Details": str(event.get("message", "")),
        })
        self.flush()

    def progress_callback(self, downstream: Any = None):
        def callback(value: dict[str, Any]) -> None:
            event = {"timestamp": _utc_now().isoformat(), **value}
            self._record_event_safely(event)
            if downstream:
                downstream(value)
        return callback

    def timed_record(self, stage: str, started_at: datetime, artifact: Path | None,
                     *, status: str = "completed", task_folder_path: str | None = None,
                     details: str = "") -> None:
        now = _utc_now()
        event = {"stage": stage, "candidate": "single"}
        if task_folder_path:
            event["candidate_id"] = task_folder_path
        try:
            task_id, folder_path, _ = self._task(event, artifact)
            cost, basis, provider, model = _stage_cost(stage, artifact)
            self._records.append({
                "Task ID": task_id, "Task Folder Path": folder_path, "Run ID": self.run_id,
                "Stage": stage, "Attempt": 1, "Status": "completed" if status == "completed" else "failed",
                "Started UTC": started_at.astimezone(timezone.utc).isoformat(), "Finished UTC": now.isoformat(),
                "Duration (minutes)": max(0.0, (now - started_at).total_seconds() / 60),
                "Cost (USD)": cost, "Provider": provider, "Model": model, "Cost Basis": basis,
                "Artifact Path": str(artifact) if artifact else "", "Details": details,
            })
            self.flush()
        except Exception as exc:
            self._disable_tracking(exc)

    def flush(self) -> None:
        if not self._records:
            return
        self.workbook.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.workbook.with_name(self.workbook.name + ".lock")
        with lock_path.open("a+b") as lock_file:
            # Serialize the complete read/modify/save transaction across TaskForge
            # processes; locking only the final save could still lose appended rows.
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            from openpyxl import load_workbook
            wb = load_workbook(self.workbook)
            temp_path: Path | None = None
            try:
                ws = wb["Stage Runs"]
                header = {cell.value: cell.column for cell in ws[5]}
                if "Task Folder Path" not in header and "Source Task ID" in header:
                    folder_col = header["Source Task ID"]
                    ws.cell(5, folder_col).value = "Task Folder Path"
                    artifact_col = header.get("Artifact Path")
                    for row_num in range(6, ws.max_row + 1):
                        raw_artifact = ws.cell(row_num, artifact_col).value if artifact_col else None
                        folder = self._folder_from_artifact(Path(str(raw_artifact))) if raw_artifact else None
                        cell = ws.cell(row_num, folder_col, folder)
                        self._link_folder_cell(cell, folder)
                    header["Task Folder Path"] = folder_col
                task_id_col = header["Task ID"]
                folder_col = header["Task Folder Path"]
                existing_task_by_folder: dict[str, str] = {}
                used_task_ids: set[str] = set()
                highest_task_number = 0
                for row_num in range(6, ws.max_row + 1):
                    task_id = ws.cell(row_num, task_id_col).value
                    folder = ws.cell(row_num, folder_col).value
                    if isinstance(task_id, str) and task_id:
                        used_task_ids.add(task_id)
                        if task_id.startswith("Task ") and task_id[5:].isdigit():
                            highest_task_number = max(highest_task_number, int(task_id[5:]))
                        if isinstance(folder, str) and folder:
                            existing_task_by_folder[folder] = task_id
                for record in self._records:
                    folder = record.get("Task Folder Path")
                    proposed_id = str(record["Task ID"])
                    if isinstance(folder, str) and folder in existing_task_by_folder:
                        record["Task ID"] = existing_task_by_folder[folder]
                    elif proposed_id in used_task_ids:
                        highest_task_number += 1
                        while f"Task {highest_task_number:04d}" in used_task_ids:
                            highest_task_number += 1
                        record["Task ID"] = f"Task {highest_task_number:04d}"
                    if isinstance(folder, str) and folder:
                        existing_task_by_folder[folder] = str(record["Task ID"])
                    used_task_ids.add(str(record["Task ID"]))
                    row = ws.max_row + 1
                    for name, value in record.items():
                        ws.cell(row, header[name], value)
                    from openpyxl.styles import Font, Alignment
                    for cell in ws[row]:
                        cell.font = Font(name="Arial", size=10, color="FF333333")
                        cell.alignment = Alignment(vertical="center")
                    ws.cell(row, header["Duration (minutes)"]).number_format = "0.00"
                    ws.cell(row, header["Cost (USD)"]).number_format = "$0.000000"
                    self._link_folder_cell(ws.cell(row, header["Task Folder Path"]), record["Task Folder Path"])
                ws.auto_filter.ref = f"A5:{ws.cell(ws.max_row, ws.max_column).coordinate}"
                ws.freeze_panes = "A6"
                self._refresh_summary(wb)

                fd, temp_name = tempfile.mkstemp(
                    prefix=f".{self.workbook.stem}.", suffix=".tmp.xlsx", dir=self.workbook.parent
                )
                os.close(fd)
                temp_path = Path(temp_name)
                if self.workbook.exists():
                    os.chmod(temp_path, self.workbook.stat().st_mode & 0o777)
                wb.save(temp_path)
                os.replace(temp_path, self.workbook)
                self._records.clear()
            finally:
                wb.close()
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    @staticmethod
    def _link_folder_cell(cell: Any, folder_path: str | None) -> None:
        if not folder_path:
            return
        from openpyxl.styles import Font
        try:
            cell.hyperlink = Path(folder_path).expanduser().resolve().as_uri()
        except (OSError, ValueError):
            return
        cell.font = Font(name="Arial", size=10, color="FF0563C1", underline="single")

    @staticmethod
    def _refresh_summary(wb: Any) -> None:
        runs, summary = wb["Stage Runs"], wb["Task Summary"]
        run_header = {cell.value: cell.column for cell in runs[5]}
        task_col = run_header["Task ID"]
        task_ids: list[str] = []
        for row in range(6, runs.max_row + 1):
            task_id = runs.cell(row, task_col).value
            if isinstance(task_id, str) and task_id not in task_ids:
                task_ids.append(task_id)
        headers = {cell.value: cell.column for cell in summary[5]}
        for row in range(6, summary.max_row + 1):
            for cell in summary[row]:
                cell.value = None
        terminal = {"completed", "accepted", "rejected", "skipped"}
        for row_num, task_id in enumerate(task_ids, start=6):
            records = [
                {runs.cell(5, col).value: runs.cell(r, col).value for col in range(1, runs.max_column + 1)}
                for r in range(6, runs.max_row + 1) if runs.cell(r, task_col).value == task_id
            ]
            summary.cell(row_num, 1, task_id)
            stages: dict[str, list[str]] = {}
            for record in records:
                stages.setdefault(str(record["Stage"]), []).append(str(record["Status"]))
            complete = all(
                stage in stages and any(
                    value in terminal or (stage == "J" and value == "failed")
                    for value in stages[stage]
                )
                for stage in REQUIRED_FOR_COMPLETION
            )
            summary.cell(row_num, headers["Status"], "Completed" if complete else "Not Completed")
            summary.cell(row_num, headers["Total Time (minutes)"], round(sum(float(r["Duration (minutes)"] or 0) for r in records), 2))
            costs = [float(r["Cost (USD)"]) for r in records if isinstance(r["Cost (USD)"], (int, float))]
            all_costs_known = all(isinstance(r["Cost (USD)"], (int, float)) for r in records)
            summary.cell(row_num, headers["Total Cost (USD)"], round(sum(costs), 6) if all_costs_known else None)
            for stage in STAGES:
                selected = [record for record in records if str(record["Stage"]) == stage]
                if not selected:
                    continue
                summary.cell(row_num, headers[f"Stage {stage} Time (minutes)"], round(sum(float(r["Duration (minutes)"] or 0) for r in selected), 2))
                stage_costs = [float(r["Cost (USD)"]) for r in selected if isinstance(r["Cost (USD)"], (int, float))]
                stage_cost_known = all(isinstance(r["Cost (USD)"], (int, float)) for r in selected)
                summary.cell(row_num, headers[f"Stage {stage} Cost (USD)"], round(sum(stage_costs), 6) if stage_cost_known else None)
            from openpyxl.styles import Font, Alignment
            for cell in summary[row_num]:
                cell.font = Font(name="Arial", size=10, color="FF333333")
                cell.alignment = Alignment(vertical="center")
            summary.cell(row_num, headers["Status"]).font = Font(name="Arial", size=10, bold=True, color="FF333333")
            time_cols = (headers["Total Time (minutes)"], *[headers[f"Stage {stage} Time (minutes)"] for stage in STAGES])
            cost_cols = (headers["Total Cost (USD)"], *[headers[f"Stage {stage} Cost (USD)"] for stage in STAGES])
            for col in time_cols:
                summary.cell(row_num, col).number_format = "0.00"
            for col in cost_cols:
                summary.cell(row_num, col).number_format = "$0.00"
        summary.auto_filter.ref = f"A5:{summary.cell(max(5, summary.max_row), summary.max_column).coordinate}"


def new_run_id() -> str:
    return _utc_now().strftime("run-%Y%m%dT%H%M%S-%fZ")
