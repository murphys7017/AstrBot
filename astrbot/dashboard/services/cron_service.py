import asyncio
import traceback
from datetime import datetime, timezone

from astrbot.core import logger
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.dashboard.asgi_runtime import jsonify, request

from .base import DashboardService, Response, ServiceContext


class CronService(DashboardService):
    def __init__(
        self, context: ServiceContext, core_lifecycle: AstrBotCoreLifecycle
    ) -> None:
        super().__init__(context)
        self.core_lifecycle = core_lifecycle
        self._background_tasks: set[asyncio.Task] = set()

    def _serialize_job(self, job) -> dict:
        data = job.model_dump() if hasattr(job, "model_dump") else job.__dict__
        for k in [
            "created_at",
            "updated_at",
            "last_run_at",
            "next_run_time",
            "interval_anchor_at",
        ]:
            v = data.get(k)
            if isinstance(v, datetime):
                # Attach UTC
                if v.tzinfo is None:
                    v = v.replace(tzinfo=timezone.utc)
                data[k] = v.isoformat()
        # expose note explicitly for UI (prefer payload.note then description)
        payload = data.get("payload") or {}
        data["note"] = payload.get("note") or data.get("description") or ""
        data["run_at"] = payload.get("run_at")
        data["run_once"] = data.get("run_once", False)
        # Execution state is independent of whether the plan remains enabled.
        return data

    async def list_jobs(self):
        try:
            cron_mgr = self.core_lifecycle.cron_manager
            if cron_mgr is None:
                return jsonify(
                    Response().error("Cron manager not initialized").__dict__
                )
            job_type = request.args.get("type")
            jobs = await cron_mgr.list_jobs(job_type)
            data = [self._serialize_job(j) for j in jobs]
            return jsonify(Response().ok(data=data).__dict__)
        except Exception as e:  # noqa: BLE001
            logger.error(traceback.format_exc())
            return jsonify(Response().error(f"Failed to list jobs: {e!s}").__dict__)

    async def create_job(self):
        try:
            cron_mgr = self.core_lifecycle.cron_manager
            if cron_mgr is None:
                return jsonify(
                    Response().error("Cron manager not initialized").__dict__
                )

            payload = await request.json
            if not isinstance(payload, dict):
                return jsonify(Response().error("Invalid payload").__dict__)

            name = payload.get("name") or "active_agent_task"
            cron_expression = payload.get("cron_expression")
            interval_seconds = payload.get("interval_seconds")
            note = payload.get("note") or payload.get("description") or name
            session = str(payload.get("session") or "").strip()
            persona_id = payload.get("persona_id")
            provider_id = payload.get("provider_id")
            timezone = payload.get("timezone")
            enabled = bool(payload.get("enabled", True))
            run_once = bool(payload.get("run_once", False))
            run_at = payload.get("run_at")

            if interval_seconds is not None and (run_once or cron_expression or run_at):
                return jsonify(
                    Response()
                    .error("interval cannot be combined with cron or run_at")
                    .__dict__
                )
            if run_once and not run_at:
                return jsonify(
                    Response().error("run_at is required when run_once=true").__dict__
                )
            if (not run_once) and not cron_expression and interval_seconds is None:
                return jsonify(
                    Response()
                    .error(
                        "cron_expression or interval_seconds is required when run_once=false"
                    )
                    .__dict__
                )
            if run_once and cron_expression:
                cron_expression = None  # ignore cron when run_once specified
            run_at_dt = None
            if run_at:
                try:
                    run_at_dt = datetime.fromisoformat(str(run_at))
                except Exception:
                    return jsonify(
                        Response().error("run_at must be ISO datetime").__dict__
                    )

            job_payload = {
                "session": session,
                "note": note,
                "persona_id": persona_id,
                "provider_id": provider_id,
                "run_at": run_at,
                "origin": "api",
            }

            job = await cron_mgr.add_active_job(
                name=name,
                cron_expression=cron_expression,
                payload=job_payload,
                description=note,
                timezone=timezone,
                enabled=enabled,
                run_once=run_once,
                run_at=run_at_dt,
                interval_seconds=interval_seconds,
            )

            return jsonify(Response().ok(data=self._serialize_job(job)).__dict__)
        except Exception as e:  # noqa: BLE001
            logger.error(traceback.format_exc())
            return jsonify(Response().error(f"Failed to create job: {e!s}").__dict__)

    async def update_job(self, job_id: str):
        try:
            cron_mgr = self.core_lifecycle.cron_manager
            if cron_mgr is None:
                return jsonify(
                    Response().error("Cron manager not initialized").__dict__
                )

            payload = await request.json
            if not isinstance(payload, dict):
                return jsonify(Response().error("Invalid payload").__dict__)

            job = await cron_mgr.db.get_cron_job(job_id)
            if not job:
                return jsonify(Response().error("Job not found").__dict__)

            updates = {}
            if "name" in payload:
                name = str(payload.get("name") or "").strip()
                if not name:
                    return jsonify(Response().error("name cannot be empty").__dict__)
                updates["name"] = name

            if "enabled" in payload:
                updates["enabled"] = bool(payload.get("enabled"))

            if "timezone" in payload:
                timezone = payload.get("timezone")
                updates["timezone"] = str(timezone).strip() or None

            next_run_once = (
                bool(payload.get("run_once"))
                if "run_once" in payload
                else bool(job.run_once)
            )

            if job.job_type == "active_agent":
                patch = (
                    dict(payload["payload"])
                    if isinstance(payload.get("payload"), dict)
                    else {}
                )
                if "session" in payload:
                    patch["session"] = str(payload.get("session") or "").strip() or None
                if "note" in payload:
                    note = str(payload.get("note") or "").strip()
                    if not note:
                        return jsonify(
                            Response().error("note cannot be empty").__dict__
                        )
                    patch["note"] = note
                    updates["description"] = note
                elif "description" in payload:
                    description = str(payload.get("description") or "").strip()
                    if not description:
                        return jsonify(
                            Response().error("description cannot be empty").__dict__
                        )
                    updates["description"] = description
                    patch["note"] = description
                if "run_at" in payload:
                    run_at = payload.get("run_at")
                    if run_at:
                        try:
                            patch["run_at"] = datetime.fromisoformat(
                                str(run_at)
                            ).isoformat()
                        except Exception:
                            return jsonify(
                                Response().error("run_at must be ISO datetime").__dict__
                            )
                    else:
                        patch["run_at"] = None
                if patch:
                    updates["payload_patch"] = patch
                if "run_once" in payload:
                    updates["run_once"] = next_run_once
                if "cron_expression" in payload:
                    updates["cron_expression"] = (
                        str(payload.get("cron_expression") or "").strip() or None
                    )
                if "interval_seconds" in payload:
                    updates["interval_seconds"] = payload["interval_seconds"]

                resulting_run_once = updates.get("run_once", job.run_once)
                resulting_interval = updates.get(
                    "interval_seconds", job.interval_seconds
                )
                resulting_cron = updates.get("cron_expression", job.cron_expression)
                current_payload = job.payload if isinstance(job.payload, dict) else {}
                resulting_run_at = patch.get("run_at", current_payload.get("run_at"))
                if resulting_run_once and (
                    not payload.get("run_at")
                    and "run_at" in payload
                    or "run_at" not in payload
                    and not current_payload.get("run_at")
                ):
                    return jsonify(
                        Response()
                        .error("run_at is required when run_once=true")
                        .__dict__
                    )
                if (
                    not resulting_run_once
                    and resulting_interval is None
                    and not resulting_cron
                ):
                    return jsonify(
                        Response()
                        .error(
                            "cron_expression or interval_seconds is required when run_once=false"
                        )
                        .__dict__
                    )
                if resulting_interval is not None and (
                    resulting_run_once or resulting_cron or resulting_run_at
                ):
                    return jsonify(
                        Response()
                        .error("interval cannot be combined with cron or run_at")
                        .__dict__
                    )
            else:
                if "cron_expression" in payload:
                    cron_expression = str(payload.get("cron_expression") or "").strip()
                    if not cron_expression:
                        return jsonify(
                            Response().error("cron_expression cannot be empty").__dict__
                        )
                    updates["cron_expression"] = cron_expression

                if "description" in payload:
                    description = str(payload.get("description") or "").strip()
                    updates["description"] = description or None

            job = await cron_mgr.update_job(job_id, **updates)
            if not job:
                return jsonify(Response().error("Job not found").__dict__)
            return jsonify(Response().ok(data=self._serialize_job(job)).__dict__)
        except Exception as e:  # noqa: BLE001
            logger.error(traceback.format_exc())
            return jsonify(Response().error(f"Failed to update job: {e!s}").__dict__)

    async def delete_job(self, job_id: str):
        try:
            cron_mgr = self.core_lifecycle.cron_manager
            if cron_mgr is None:
                return jsonify(
                    Response().error("Cron manager not initialized").__dict__
                )
            await cron_mgr.delete_job(job_id)
            return jsonify(Response().ok(message="deleted").__dict__)
        except Exception as e:  # noqa: BLE001
            logger.error(traceback.format_exc())
            return jsonify(Response().error(f"Failed to delete job: {e!s}").__dict__)

    async def run_job_now(self, job_id: str):
        try:
            cron_mgr = self.core_lifecycle.cron_manager
            if cron_mgr is None:
                return jsonify(
                    Response().error("Cron manager not initialized").__dict__
                )
            job = await cron_mgr.db.get_cron_job(job_id)
            if not job:
                return jsonify(Response().error("Job not found").__dict__)
            task = self.create_background_task(
                cron_mgr.run_job_now(job_id),
                name=f"dashboard-cron-{job_id}",
                cancel_on_shutdown=True,
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return jsonify(Response().ok(message="started").__dict__)
        except Exception as e:  # noqa: BLE001
            logger.error(traceback.format_exc())
            return jsonify(Response().error(f"Failed to run job: {e!s}").__dict__)


class CronRoute(CronService):
    """Compatibility constructor for callers of the former route module."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from astrbot.dashboard.api.cron import register_legacy_routes

        register_legacy_routes(self.app, self)
