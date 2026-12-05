"""History oracle: invoke then ok/fail/info; timeouts stay indeterminate."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Outcome = Literal["committed", "rejected", "indeterminate", "duplicate", "partial"]


@dataclass
class Op:
    name: str
    status: Literal["invoke", "ok", "fail", "info"] = "invoke"
    outcome: Outcome | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Oracle:
    shadow_micro: int = 0
    ops: list[Op] = field(default_factory=list)

    def invoke(self, name: str, **detail) -> Op:
        op = Op(name=name, status="invoke", detail=dict(detail))
        self.ops.append(op)
        return op

    def resolve(self, op: Op, outcome: Outcome, *, fact_micro: int | None = None) -> None:
        op.outcome = outcome
        if outcome == "committed" and fact_micro is not None:
            self.shadow_micro = fact_micro
            op.status = "ok"
        elif outcome == "partial":
            op.status = "info"
        elif outcome == "indeterminate":
            op.status = "info"
        elif outcome == "rejected":
            op.status = "fail"
        elif outcome == "duplicate":
            op.status = "ok"

    def report(self) -> list[dict]:
        return [
            {
                "name": op.name,
                "status": op.status,
                "outcome": op.outcome,
                "shadow_micro": self.shadow_micro,
            }
            for op in self.ops
        ]
