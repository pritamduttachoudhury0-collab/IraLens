# -*- coding: utf-8 -*-
"""Public task contract: a deliverable, requirements, and auditable evidence."""

from __future__ import annotations

import dataclasses
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from ..search.schema import FilterError


@dataclass(frozen=True)
class TaskOptions:
    max_candidates: int = 15
    max_queries: int = 8
    max_reads: int = 36
    max_seconds: float = 45.0
    response_seconds: Optional[float] = None
    per_lookup_seconds: float = 8.0
    concurrency: int = 6
    max_refresh: int = 2
    cache: bool = True
    refresh: bool = False
    browser: bool = False
    context: Dict[str, Any] = field(default_factory=dict)
    requirements: List[Any] = field(default_factory=list)
    kind: str = ""
    deliverable: str = ""

    def __post_init__(self) -> None:
        for name, low, high in (("max_candidates", 1, 50), ("max_queries", 1, 30),
                                 ("max_reads", 1, 150), ("concurrency", 1, 20),
                                 ("max_refresh", 0, 10)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise FilterError(f"{name} must be an integer between {low} and {high}")
        for name in ("max_seconds", "per_lookup_seconds", "response_seconds"):
            value = getattr(self, name)
            if value is None and name == "response_seconds":
                continue
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0:
                raise FilterError(f"{name} must be a positive finite number")
            if value > 3600:
                raise FilterError(f"{name} must not exceed 3600 seconds")
        for name in ("cache", "refresh", "browser"):
            if not isinstance(getattr(self, name), bool):
                raise FilterError(f"{name} must be a boolean")
        if not isinstance(self.context, dict):
            raise FilterError("context must be an object")
        if not isinstance(self.requirements, (list, tuple)):
            raise FilterError("requirements must be a list")
        object.__setattr__(self, "requirements", list(self.requirements))
        for item in self.requirements:
            if not isinstance(item, (str, dict)) or (isinstance(item, dict) and not str(item.get("text", "")).strip()):
                raise FilterError("each requirement must be text or an object with non-empty 'text'")
            if isinstance(item, dict):
                kind = item.get("kind", "fact")
                if kind not in ("fact", "custom", "date", "entity", "shipping", "candidate_count", "official_route", "release"):
                    raise FilterError("unknown requirement kind")
                target = item.get("target", 1)
                if isinstance(target, bool) or not isinstance(target, int) or not 1 <= target <= 50:
                    raise FilterError("requirement target must be an integer between 1 and 50")
        if not isinstance(self.kind, str) or self.kind not in ("", "research", "commercial", "monitoring", "general"):
            raise FilterError("kind must be research, commercial, monitoring, or general")
        if not isinstance(self.deliverable, str):
            raise FilterError("deliverable must be a string")

    @classmethod
    def build(cls, data: Optional[Dict[str, Any]] = None) -> "TaskOptions":
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise FilterError("task options must be an object")
        unknown = sorted(set(data) - set(cls.__dataclass_fields__))
        if unknown:
            raise FilterError(f"unknown task option(s): {', '.join(unknown)}")
        return cls(**data)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TaskRequirement:
    id: str
    text: str
    kind: str = "fact"
    target: int = 1
    expected: Any = None
    entity: str = ""
    location: str = ""
    date: str = ""
    domain: str = ""
    status: str = "pending"
    evidence_ids: List[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskRequirement":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class TaskQuestion:
    id: str
    field: str
    text: str
    suggestions: List[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TaskPlan:
    kind: str
    deliverable: str
    entity: Dict[str, Any] = field(default_factory=dict)
    requirements: List[TaskRequirement] = field(default_factory=list)
    question: Optional[TaskQuestion] = None
    routes: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "deliverable": self.deliverable, "entity": dict(self.entity),
                "requirements": [r.to_dict() for r in self.requirements],
                "question": self.question.to_dict() if self.question else None,
                "routes": [dict(r) for r in self.routes]}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskPlan":
        question = data.get("question")
        return cls(kind=data.get("kind", "general"), deliverable=data.get("deliverable", ""),
                   entity=dict(data.get("entity") or {}),
                   requirements=[TaskRequirement.from_dict(r) for r in data.get("requirements", [])],
                   question=TaskQuestion(**question) if isinstance(question, dict) else None,
                   routes=list(data.get("routes") or []))


@dataclass
class TaskReport:
    task_id: str
    request: str
    plan: TaskPlan
    status: str = "running"
    complete: bool = False
    verification_status: str = "pending"
    candidates: List[Dict[str, Any]] = field(default_factory=list)
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    routes: List[Dict[str, Any]] = field(default_factory=list)
    progress: Dict[str, Any] = field(default_factory=dict)
    next_actions: List[str] = field(default_factory=list)
    budget: Dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    untrusted: bool = True
    accepted_partial: bool = False
    error: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["plan"] = self.plan.to_dict()
        data["requirements"] = [r.to_dict() for r in self.plan.requirements]
        data["deliverable"] = self.deliverable()
        data["question"] = self.plan.question.to_dict() if self.plan.question else None
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskReport":
        known = set(cls.__dataclass_fields__) - {"plan", "task_id", "request"}
        return cls(task_id=data["task_id"], request=data.get("request", ""),
                   plan=TaskPlan.from_dict(data.get("plan") or {}),
                   **{k: v for k, v in data.items() if k in known})

    def deliverable(self) -> List[Dict[str, Any]]:
        """Only verified items; unverified leads remain separately in candidates."""
        def evidence(ids: List[str]) -> List[Dict[str, Any]]:
            return [{k: item.get(k) for k in ("id", "url", "passage", "source_type", "published_at", "modified_at", "archive_timestamp") if item.get(k)}
                    for item in self.evidence if item.get("id") in ids]
        if self.plan.kind == "commercial":
            import re
            yes_no = bool(re.search(r"\b(does|do|can|did|will|is)\b", self.request, re.IGNORECASE) and
                          not re.search(r"\b(find|list|show|give|identify|recommend)\b", self.request, re.IGNORECASE))
            if yes_no:
                selected = [c for c in self.candidates if c.get("shipping_status") in ("verified", "contradicted")]
                if self.plan.entity.get("company"):
                    company = self.plan.entity["company"].casefold()
                    words = [w for w in re.findall(r"[a-z0-9]+", company) if len(w) > 2 and w not in ("inc", "ltd", "llc", "company", "corporation")]
                    selected = [c for c in selected if company in c.get("name", "").casefold() or company in c.get("domain", "").casefold() or
                                any(word in c.get("name", "").casefold() or word in c.get("domain", "").casefold() for word in words)]
                if selected and {c.get("shipping_status") for c in selected} == {"verified", "contradicted"}:
                    selected = []
                if selected:
                    selected = selected[:1]
            else:
                selected = [c for c in self.candidates if c.get("status") == "verified"]
            return [{**dict(c), **({"answer": "no" if c.get("shipping_status") == "contradicted" else "yes"} if yes_no else {}),
                     "evidence": evidence(c.get("evidence_ids", []))} for c in selected]
        return [{"requirement_id": r.id, "text": r.text, "status": r.status,
                 "evidence_ids": list(r.evidence_ids), "evidence": evidence(r.evidence_ids),
                 "answer": " ".join(item.get("passage", "") for item in evidence(r.evidence_ids))}
                for r in self.plan.requirements if r.status == "verified"]

    def render_text(self) -> str:
        lines = [f"Task: {self.request}", f"Deliverable: {self.plan.deliverable}",
                 f"Status: {self.status} (complete: {'yes' if self.complete else 'no'})"]
        if self.summary:
            lines.append(self.summary)
        if self.plan.question:
            lines.extend(["", f"Clarification: {self.plan.question.text}"])
        if self.progress:
            lines.append(f"Progress: {self.progress.get('verified', 0)}/{self.progress.get('target', 0)} verified")
        if self.verification_status not in ("pending", "verified"):
            lines.append(f"Verification: {self.verification_status}")
        deliverable = self.deliverable()
        if deliverable:
            lines.extend(["", "Verified deliverable:"])
            for item in deliverable:
                if item.get("answer"):
                    lines.append(f"- {item['answer']}")
                elif item.get("name"):
                    lines.append(f"- {item['name']} — {item.get('url', '')}")
        lines.extend(["", "Requirements:"])
        for requirement in self.plan.requirements:
            suffix = f" — {requirement.reason}" if requirement.reason else ""
            lines.append(f"- [{requirement.status}] {requirement.text}{suffix}")
        if self.candidates:
            lines.extend(["", "Candidates (only verified items count):"])
            for item in self.candidates:
                ids = ", ".join(item.get("evidence_ids", []))
                lines.append(f"- [{item.get('status', 'pending')}] {item.get('name', '')} — {item.get('url', '')}"
                             + (f" [{ids}]" if ids else ""))
        if self.evidence:
            lines.extend(["", "Evidence:"])
            for item in self.evidence:
                date = item.get("published_at") or item.get("modified_at") or "date unknown"
                lines.append(f"- [{item['id']}] {item.get('source_type', 'unknown')} {item.get('url', '')} "
                             f"({date}; retrieved {item.get('retrieved_at', 'unknown')}): {item.get('passage', '')}")
        if self.conflicts:
            lines.extend(["", "Conflicts (unresolved unless an original dated document settles them):"])
            for item in self.conflicts:
                lines.append(f"- {item.get('requirement_id', '')}: {item.get('explanation', '')}")
        if self.attempts:
            lines.extend(["", "Checked:"])
            for item in self.attempts:
                lines.append(f"- {item.get('role', '')}: {item.get('url') or item.get('query') or ''} "
                             f"— {item.get('status', '')}")
        if self.next_actions:
            lines.extend(["", "Next: " + ", ".join(self.next_actions)])
        if self.error:
            lines.append(f"Error: {self.error}")
        return "\n".join(lines)
