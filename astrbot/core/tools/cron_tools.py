from datetime import datetime
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.cron.manager import CronJobSchedulingError
from astrbot.core.platform.message_type import MessageType
from astrbot.core.tools.registry import builtin_tool

_CRON_TOOL_CONFIG = {
    "provider_settings.proactive_capability.add_cron_tools": True,
}


def _extract_job_session(job: Any) -> str | None:
    payload = getattr(job, "payload", None)
    if not isinstance(payload, dict):
        return None
    session = payload.get("session")
    return str(session) if session is not None else None


def _extract_job_sender(job: Any) -> str | None:
    payload = getattr(job, "payload", None)
    if not isinstance(payload, dict):
        return None
    sender_id = payload.get("sender_id")
    return str(sender_id) if sender_id is not None else None


def _job_belongs_to_current_sender(
    job: Any, current_umo: str, current_sender_id: str
) -> bool:
    return (
        _extract_job_session(job) == current_umo
        and _extract_job_sender(job) == current_sender_id
    )


def _job_ownership_error(
    job: Any,
    *,
    job_id: str,
    action: str,
    current_umo: str,
    is_group: bool,
) -> str:
    if _extract_job_session(job) != current_umo:
        return f"error: you can only {action} future tasks in the current umo."
    if not _extract_job_sender(job):
        return (
            f"error: cron job {job_id} has no chat member as its creator "
            "(it was created outside this chat, e.g. from the dashboard), "
            f"so you cannot {action} it here."
        )
    if is_group:
        return (
            f"error: cron job {job_id} was created by another member of this group chat, "
            f"so you cannot {action} it. Only the member who created it can {action} it; "
            "tell the user to ask that member."
        )
    return (
        f"error: cron job {job_id} was not created by you, so you cannot {action} it. "
        "Only whoever created it can manage it."
    )


def _parse_run_at(run_at: Any) -> datetime | None:
    if run_at in (None, ""):
        return None
    return datetime.fromisoformat(str(run_at))


@builtin_tool(config=_CRON_TOOL_CONFIG)
@dataclass
class FutureTaskTool(FunctionTool[AstrAgentContext]):
    name: str = "future_task"
    description: str = (
        "Manage your future tasks. "
        "Use action='create' to schedule a recurring cron task or one-time run_at task. "
        "Use action='edit' to update an existing task. "
        "Use action='list' to inspect existing tasks. "
        "Use action='delete' to remove a task by job_id."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "edit", "delete", "list"],
                    "description": "Action to perform. 'list' takes no parameters. 'delete' requires only 'job_id'. 'edit' requires 'job_id' plus the fields to change.",
                },
                "name": {
                    "type": "string",
                    "description": "Optional task label.",
                },
                "cron_expression": {
                    "type": "string",
                    "description": "Cron expression for a recurring schedule, e.g. '0 8 * * *' or '0 23 * * mon-fri'. Prefer named weekdays like 'mon-fri' or 'sat,sun' over numeric ranges like '1-5'.",
                },
                "interval_seconds": {
                    "type": ["integer", "null"],
                    "description": "Fixed interval in seconds, as a positive whole-minute value (for example 3600 for every hour). Mutually exclusive with cron_expression and run_once. For action=edit, send null when switching back to a Cron or one-time schedule.",
                },
                "note": {
                    "type": "string",
                    "description": "Detailed instructions for your future agent to execute when it wakes.",
                },
                "run_once": {
                    "type": "boolean",
                    "description": "Run only once and delete after execution. Use with run_at.",
                },
                "run_at": {
                    "type": "string",
                    "description": "ISO datetime for one-time execution, e.g. 2026-02-02T08:00:00+08:00.",
                },
                "job_id": {
                    "type": "string",
                    "description": "Task ID. Required for 'delete' and 'edit'.",
                },
            },
            "required": ["action"],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        cron_mgr = context.context.context.cron_manager
        if cron_mgr is None:
            return "error: cron manager is not available."

        action = str(kwargs.get("action") or "").strip().lower()
        if action == "create":
            cron_expression = kwargs.get("cron_expression")
            run_at = kwargs.get("run_at")
            run_once = bool(kwargs.get("run_once", False))
            note = str(kwargs.get("note", "")).strip()
            name = str(kwargs.get("name") or "").strip() or "active_agent_task"

            if not note:
                return "error: note is required when action=create."
            if run_once and not run_at:
                return "error: run_at is required when run_once=true."
            interval_seconds = kwargs.get("interval_seconds")
            if interval_seconds is not None and (run_once or cron_expression):
                return "error: interval_seconds cannot be combined with cron_expression or run_once."
            if (not run_once) and not cron_expression and interval_seconds is None:
                return "error: cron_expression or interval_seconds is required when run_once=false."
            if run_once and cron_expression:
                cron_expression = None
            try:
                run_at_dt = _parse_run_at(run_at)
            except Exception:
                return "error: run_at must be ISO datetime, e.g., 2026-02-02T08:00:00+08:00"

            payload = {
                "session": ""
                if getattr(context.context.event, "targetless", False) is True
                else context.context.event.unified_msg_origin,
                "sender_id": context.context.event.get_sender_id(),
                "note": note,
                "origin": "tool",
            }

            try:
                job = await cron_mgr.add_active_job(
                    name=name,
                    cron_expression=str(cron_expression) if cron_expression else None,
                    payload=payload,
                    description=note,
                    run_once=run_once,
                    run_at=run_at_dt,
                    interval_seconds=interval_seconds,
                )
            except CronJobSchedulingError:
                return "error: failed to schedule task due to invalid configuration."
            next_run = job.next_run_time or run_at_dt
            suffix = (
                f"one-time at {next_run}"
                if run_once
                else f"every {interval_seconds} seconds (next {next_run})"
                if interval_seconds is not None
                else f"expression '{cron_expression}' (next {next_run})"
            )
            return f"Scheduled future task {job.job_id} ({job.name}) {suffix}."

        current_umo = context.context.event.unified_msg_origin
        current_sender_id = str(context.context.event.get_sender_id())
        if action == "edit":
            job_id = kwargs.get("job_id")
            if not job_id:
                return "error: job_id is required when action=edit."
            if not any(
                key in kwargs
                for key in (
                    "name",
                    "note",
                    "run_once",
                    "cron_expression",
                    "run_at",
                    "interval_seconds",
                )
            ):
                return "error: no editable fields were provided."

            job = await cron_mgr.db.get_cron_job(str(job_id))
            if not job:
                return f"error: cron job {job_id} not found."
            if not _job_belongs_to_current_sender(job, current_umo, current_sender_id):
                return _job_ownership_error(
                    job,
                    job_id=str(job_id),
                    action="edit",
                    current_umo=current_umo,
                    is_group=(
                        context.context.event.get_message_type()
                        == MessageType.GROUP_MESSAGE
                    ),
                )

            updates: dict[str, Any] = {}
            patch: dict[str, Any] = {}
            if "name" in kwargs:
                name = str(kwargs.get("name") or "").strip()
                if not name:
                    return "error: name cannot be empty when action=edit."
                updates["name"] = name

            if "note" in kwargs:
                note = str(kwargs.get("note") or "").strip()
                if not note:
                    return "error: note cannot be empty when action=edit."
                patch["note"] = note
                updates["description"] = note

            if "run_at" in kwargs:
                try:
                    run_at_dt = _parse_run_at(kwargs["run_at"])
                except (ValueError, TypeError):
                    return "error: run_at must be ISO datetime, e.g., 2026-02-02T08:00:00+08:00"
                patch["run_at"] = run_at_dt.isoformat() if run_at_dt else None
            if patch:
                updates["payload_patch"] = patch
            if "run_once" in kwargs:
                updates["run_once"] = bool(kwargs["run_once"])
            if "cron_expression" in kwargs:
                updates["cron_expression"] = (
                    str(kwargs.get("cron_expression") or "").strip() or None
                )
            if "interval_seconds" in kwargs:
                updates["interval_seconds"] = kwargs["interval_seconds"]
            resulting_once = updates.get("run_once", job.run_once)
            resulting_interval = updates.get(
                "interval_seconds", getattr(job, "interval_seconds", None)
            )
            resulting_cron = updates.get("cron_expression", job.cron_expression)
            resulting_run_at = patch.get(
                "run_at",
                job.payload.get("run_at") if isinstance(job.payload, dict) else None,
            )
            if resulting_once and not resulting_run_at:
                return "error: run_at is required when run_once=true."
            if not resulting_once and resulting_interval is None and not resulting_cron:
                return "error: cron_expression or interval_seconds is required when run_once=false."
            if resulting_interval is not None and (
                resulting_once or resulting_cron or resulting_run_at
            ):
                return "error: interval_seconds cannot be combined with cron_expression or run_at."

            try:
                job = await cron_mgr.update_job(str(job_id), **updates)
            except CronJobSchedulingError:
                return "error: failed to update task due to invalid configuration."
            if not job:
                return f"error: cron job {job_id} not found."
            return f"Updated future task {job.job_id} ({job.name})."

        if action == "delete":
            job_id = kwargs.get("job_id")
            if not job_id:
                return "error: job_id is required when action=delete."
            job = await cron_mgr.db.get_cron_job(str(job_id))
            if not job:
                return f"error: cron job {job_id} not found."
            if not _job_belongs_to_current_sender(job, current_umo, current_sender_id):
                return _job_ownership_error(
                    job,
                    job_id=str(job_id),
                    action="delete",
                    current_umo=current_umo,
                    is_group=(
                        context.context.event.get_message_type()
                        == MessageType.GROUP_MESSAGE
                    ),
                )
            await cron_mgr.delete_job(str(job_id))
            return f"Deleted cron job {job_id}."

        if action == "list":
            all_jobs = await cron_mgr.list_jobs()
            jobs = [
                job
                for job in all_jobs
                if _job_belongs_to_current_sender(job, current_umo, current_sender_id)
            ]
            hidden_jobs = any(
                _extract_job_session(job) == current_umo
                and not _job_belongs_to_current_sender(
                    job, current_umo, current_sender_id
                )
                for job in all_jobs
            )
            hidden_note = (
                "\n\nNote: tasks in this chat that were not created by you are not "
                "listed here, and can only be edited or deleted by whoever created them."
                if hidden_jobs
                else ""
            )
            if not jobs:
                return "No future tasks found for this session." + hidden_note
            lines = []
            for j in jobs:
                lines.append(
                    f"{j.job_id} | {j.name} | {j.job_type} | "
                    f"interval_seconds={getattr(j, 'interval_seconds', None)} | "
                    f"run_once={getattr(j, 'run_once', False)} | enabled={j.enabled} | next={j.next_run_time}"
                )
            return "\n".join(lines) + hidden_note

        return "error: action must be one of create, edit, delete, or list."


__all__ = [
    "FutureTaskTool",
]
