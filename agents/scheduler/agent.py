import json
import logging
from datetime import datetime, timedelta, timezone
from db.manager import DatabaseManager
from utils.result_types import ScheduleResult
from utils.cron import next_cron_time, is_valid_cron

logger = logging.getLogger(__name__)


class SchedulerAgent:
    def __init__(self, db: DatabaseManager):
        self._db = db

    def run(self, action: str, **kwargs) -> ScheduleResult:
        if action == "create":
            return self._create_schedule(kwargs)
        elif action == "delete":
            return self._delete_schedule(kwargs["schedule_id"])
        elif action == "list":
            schedules = self._db.list_schedules()
            return ScheduleResult(
                schedule_id="",
                action="list",
                message=f"Found {len(schedules)} active schedule(s)",
            )
        elif action == "check_and_trigger":
            return self._check_and_trigger()
        else:
            raise ValueError(f"Unknown scheduler action: {action!r}")

    def _create_schedule(self, params: dict) -> ScheduleResult:
        schedule_id = params["schedule_id"]
        description = params["description"]
        schedule_type = params.get("schedule_type", "once")
        cron_expression = params.get("cron_expression")

        # Validate cron expression up-front
        if schedule_type == "recurring" and cron_expression:
            if not is_valid_cron(cron_expression):
                return ScheduleResult(
                    schedule_id=schedule_id,
                    action="error",
                    message=f"Invalid cron expression: {cron_expression!r}",
                )

        try:
            self._db.create_schedule(
                schedule_id=schedule_id,
                description=description,
                schedule_type=schedule_type,
                task_template=params.get("task_template", {"description": description}),
                cron_expression=cron_expression,
                run_at=params.get("run_at"),
                interval_seconds=params.get("interval_seconds"),
                max_runs=params.get("max_runs"),
            )
        except Exception as e:
            logger.error(f"Failed to create schedule {schedule_id}: {e}")
            return ScheduleResult(
                schedule_id=schedule_id,
                action="error",
                message=str(e),
            )

        sched = self._db.get_schedule(schedule_id)
        next_run = sched.get("next_run_at") or "" if sched else ""
        logger.info(f"Schedule created: {schedule_id} (type={schedule_type}, next={next_run})")
        return ScheduleResult(
            schedule_id=schedule_id,
            action="created",
            next_run_at=next_run,
            message=f"Schedule created: {description}",
        )

    def _delete_schedule(self, schedule_id: str) -> ScheduleResult:
        self._db.delete_schedule(schedule_id)
        logger.info(f"Schedule deleted: {schedule_id}")
        return ScheduleResult(schedule_id=schedule_id, action="deleted")

    def _check_and_trigger(self) -> ScheduleResult:
        """Called by orchestrator on each poll cycle. Creates tasks from due schedules."""
        due = self._db.get_due_schedules()
        triggered = 0

        for sched in due:
            try:
                template = json.loads(sched["task_template"])
                # Generate a unique task_id for each run
                run_num = sched["run_count"] + 1
                task_id = template.get("task_id") or f"sched_{sched['schedule_id']}"
                if not template.get("task_id") or sched["schedule_type"] == "recurring":
                    task_id = f"{task_id}_{run_num}"    # each run is a task of its own
                template["task_id"] = task_id

                if not self._db.task_exists(task_id):
                    self._db.create_task(
                        task_id=task_id,
                        description=template.get("description", sched["description"]),
                        depends_on=template.get("depends_on", []),
                        spec=template.get("spec"),
                        workspace_path=template.get("workspace_path"),
                        metadata=({"deliver": bool(template["deliver"])}
                                  if "deliver" in template else None),
                    )
                    triggered += 1
                    logger.info(
                        f"Scheduler triggered task {task_id!r} "
                        f"from schedule {sched['schedule_id']!r}"
                    )

                # Compute next run and update schedule
                next_run = self._compute_next_run(sched)
                self._db.update_schedule_after_run(sched["schedule_id"], next_run_at=next_run)

            except Exception as e:
                logger.warning(
                    f"Failed to trigger schedule {sched.get('schedule_id')}: {e}"
                )

        return ScheduleResult(
            schedule_id="",
            action="triggered",
            message=f"Triggered {triggered} scheduled task(s)",
        )

    def _compute_next_run(self, sched: dict):
        """Return next_run_at ISO string, or None for one-shot schedules."""
        schedule_type = sched.get("schedule_type", "once")

        if schedule_type in ("once", "delayed"):
            return None  # One-shot — disable handled by update_schedule_after_run

        # Recurring
        cron_expr = sched.get("cron_expression")
        interval_seconds = sched.get("interval_seconds")

        if cron_expr:
            try:
                return next_cron_time(cron_expr).isoformat()
            except Exception as e:
                logger.warning(f"Could not compute next cron time: {e}")
                return None
        elif interval_seconds:
            return (datetime.now(timezone.utc) + timedelta(seconds=interval_seconds)).isoformat()

        return None
