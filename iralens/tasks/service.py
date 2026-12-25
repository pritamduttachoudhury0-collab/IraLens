# -*- coding: utf-8 -*-
"""Task lifecycle: clarification, progress snapshots, and explicit continuation."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import uuid
from dataclasses import replace
from typing import Any, Callable, Dict, Optional

from ..errors import InvalidInputError
from ..model import utc_now_iso
from .planner import interpret_task
from .runner import TaskRunner
from .schema import TaskOptions, TaskReport
from .store import TaskStore


class TaskService:
    def __init__(self, runner_factory: Callable[[], TaskRunner], *, store: Optional[TaskStore] = None) -> None:
        self.store = store or TaskStore()
        self.runner_factory = runner_factory
        self._lock = threading.RLock()
        self._active: Dict[str, threading.Event] = {}
        self._requests: Dict[str, str] = {}

    def _key(self, request: str, options: TaskOptions) -> str:
        data = {"request": " ".join(request.split()).casefold(), "context": options.context,
                "requirements": options.requirements, "kind": options.kind, "deliverable": options.deliverable}
        return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def _snapshot(self, task_id: str) -> TaskReport:
        return self.store.load(task_id)

    def _spawn(self, report: TaskReport, options: TaskOptions, event: threading.Event) -> None:
        factory = self.runner_factory
        def work() -> None:
            try:
                factory().run(report, options)
            except Exception as exc:
                report.status = "could_not_verify"
                report.complete = False
                report.verification_status = "failed"
                report.next_actions = ["continue", "accept_partial"]
                report.error = type(exc).__name__
                report.updated_at = utc_now_iso()
                self.store.save(report)
            finally:
                with self._lock:
                    self._active.pop(report.task_id, None)
                    for key, value in list(self._requests.items()):
                        if value == report.task_id:
                            self._requests.pop(key, None)
                event.set()
        threading.Thread(target=work, name="iralens-task", daemon=True).start()

    def task(self, request: str = "", options: Optional[TaskOptions] = None, *, task_id: str = "",
             action: str = "run", answer: str = "", wait: bool = True, planner: Any = None, start: bool = True) -> TaskReport:
        options = options or TaskOptions()
        if not isinstance(request, str):
            raise InvalidInputError("request must be a string")
        action = action or "run"
        if action not in ("run", "status", "continue", "accept_partial"):
            raise InvalidInputError("action must be run, status, continue, or accept_partial")
        if task_id:
            report = self._snapshot(task_id)
            if action == "status":
                return report
            if action == "accept_partial":
                if report.status not in ("partial", "could_not_verify", "accepted_partial"):
                    raise InvalidInputError("only a partial or could_not_verify task can be accepted", hint="use status to inspect the task")
                report.status = "accepted_partial"
                report.complete = False
                report.accepted_partial = True
                report.next_actions = ["continue"]
                report.updated_at = utc_now_iso()
                self.store.save(report)
                return report
            if action == "continue" and report.status == "clarification_needed" and not answer:
                return report
            if action == "continue" and report.status == "complete":
                return report
            if answer and report.plan.question:
                field = report.plan.question.field
                context = {**options.context, **report.plan.entity, field: answer, "clarify": field}
                options = replace(options, context=context)
                report.plan = interpret_task(report.request, options, answer=answer, planner=planner)
                report.plan.question = None if report.plan.question and report.plan.question.field == field else report.plan.question
                report.status = "running" if not report.plan.question else "clarification_needed"
                report.verification_status = "pending" if not report.plan.question else "clarification_needed"
                report.error = ""
                report.next_actions = ["status", "continue", "accept_partial"] if not report.plan.question else ["answer_clarification"]
            elif action == "continue":
                report.status = "running"
                report.verification_status = "pending"
                report.accepted_partial = False
                report.error = ""
            elif action == "run":
                if report.status == "running":
                    return report
                return report
            self.store.save(report)
            if report.plan.question or not start:
                return report
            return self._start(report, options, wait=wait)
        if action != "run":
            raise InvalidInputError("task_id is required for status, continue, or accept_partial")
        plan = interpret_task(request, options, answer=answer, planner=planner)
        key = self._key(request, options)
        with self._lock:
            existing = self._requests.get(key)
            if existing:
                report = self._snapshot(existing)
                if report.status == "running":
                    if wait and options.response_seconds is not None:
                        event = self._active.get(existing)
                        if event:
                            event.wait(options.response_seconds)
                        return self._snapshot(existing)
                    if wait:
                        event = self._active.get(existing)
                        if event:
                            event.wait()
                        return self._snapshot(existing)
                    return report
        task_id = "task-" + uuid.uuid4().hex
        report = TaskReport(task_id=task_id, request=" ".join(request.split()), plan=plan,
                            status="clarification_needed" if plan.question else "running",
                            verification_status="clarification_needed" if plan.question else "pending",
                            created_at=utc_now_iso(), updated_at=utc_now_iso(),
                            progress={"verified": 0, "target": (next((r.target for r in plan.requirements if r.kind == "shipping"), len(plan.requirements) or 1) if plan.kind == "commercial" else len(plan.requirements) or 1)},
                            next_actions=["answer_clarification"] if plan.question else ["status", "continue", "accept_partial"])
        self.store.save(report)
        if plan.question:
            return report
        if not start:
            return report
        with self._lock:
            self._requests[key] = task_id
        return self._start(report, options, wait=wait)

    def _start(self, report: TaskReport, options: TaskOptions, *, wait: bool) -> TaskReport:
        with self._lock:
            event = self._active.get(report.task_id)
            if event is None:
                event = threading.Event()
                self._active[report.task_id] = event
                self._spawn(report, options, event)
        if not wait:
            return copy.deepcopy(report)
        if options.response_seconds is not None:
            event.wait(options.response_seconds)
            return self._snapshot(report.task_id)
        event.wait()
        return self._snapshot(report.task_id)
