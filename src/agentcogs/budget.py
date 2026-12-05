"""The agentcogs.run() context manager — the SDK's entire public surface."""
import json
import logging
import random
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, Iterator, Optional

from ._shekel_compat import budget as shekel_budget, normalize_summary, normalize_summary_data
from .client import (
    admit_run,
    emit_event,
    emit_event_sync,
    fetch_budget,
    mark_uncertain,
    release_run,
    renew_run,
)
from .config import get_config
from .context import resolve_customer, resolve_workflow
from .errors import (
    AgentCOGSError,
    ConfigurationError,
    CustomerBudgetBusyError,
    CustomerBudgetExceededError,
)
from .localstore import ledger_home, record_calls
from .provider_watch import pop as pop_watch, priced_calls, push as push_watch, snapshot

log = logging.getLogger("agentcogs")

_MAX_METADATA_KEYS = 100
_MAX_METADATA_BYTES = 16_384
_BUSY_SLEEPS = (0.05, 0.1, 0.2)


def _cap_metadata(metadata: Optional[dict]) -> dict:
    if not metadata:
        return {}
    capped = dict(list(metadata.items())[:_MAX_METADATA_KEYS])
    if len(capped) < len(metadata):
        log.debug("metadata truncated to %d keys", _MAX_METADATA_KEYS)
    while capped and len(json.dumps(capped, default=str)) > _MAX_METADATA_BYTES:
        capped.pop(next(iter(capped)))
    if len(capped) < len(metadata):
        log.debug("metadata size capped to %d bytes", _MAX_METADATA_BYTES)
    return capped


def _usd_to_micro(value) -> int:
    if value is None:
        return 0
    return int(round(float(value) * 1_000_000))


@dataclass
class IngestStatus:
    accepted: bool
    duplicate: bool = False
    error: Optional[str] = None


class RunContext:
    """Handle returned from agentcogs.run()."""

    def __init__(
        self,
        shekel_ctx: object,
        run_id: str,
        customer_id: str,
        workflow_id: str,
    ):
        self._shekel = shekel_ctx
        self.run_id = run_id
        self.customer_id = customer_id
        self.workflow_id = workflow_id
        self._event: Optional[dict] = None
        self._fence: Optional[int] = None
        self._estimate_micro: int = 0

    def summary_data(self) -> dict:
        return self._shekel.summary_data()  # type: ignore[attr-defined]

    def wait_for_ingest(self, timeout: float = 5.0) -> IngestStatus:
        """Block until event is POSTed (onboarding/tests). Uses sync ingest."""
        if self._event is None:
            return IngestStatus(accepted=False, error="no event built yet")
        ok, err = emit_event_sync(self._event)
        return IngestStatus(accepted=ok, error=err)

    def __getattr__(self, name: str):
        return getattr(self._shekel, name)


def _admit_with_busy_retries(
    *,
    customer: str,
    run_id: str,
    estimate_micro: int,
    enforce: bool,
    budget_body: dict,
) -> dict:
    attempt = 0
    while True:
        try:
            body = admit_run(customer, run_id, estimate_micro)
        except AgentCOGSError:
            if enforce:
                raise
            return {"decision": "ok", "fence": 0, "enforce": False}
        decision = body.get("decision", "ok")
        if decision == "busy" and enforce:
            if attempt >= len(_BUSY_SLEEPS):
                raise CustomerBudgetBusyError(
                    customer_id=customer,
                    spent_usd=float(budget_body.get("spent_usd") or 0),
                    budget_usd=float(budget_body.get("budget_usd") or 0),
                )
            delay = _BUSY_SLEEPS[attempt] + random.uniform(0, 0.02)
            time.sleep(delay)
            attempt += 1
            continue
        if decision == "exceeded" and enforce:
            raise CustomerBudgetExceededError(
                customer_id=customer,
                spent_usd=float(budget_body.get("spent_usd") or 0),
                budget_usd=float(budget_body.get("budget_usd") or 0),
            )
        return body


@contextmanager
def run(
    customer_id: Optional[str] = None,
    workflow_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    metadata: Optional[dict] = None,
    price_per_1k_tokens: Optional[Dict[str, float]] = None,
) -> Iterator[RunContext]:
    """Wrap any block of LLM-using code with per-customer cost tracking.

    customer_id may be omitted if agentcogs.set_customer() was called for this context.
    workflow_id defaults to set_workflow() context value, else "default".
    """
    cfg = get_config()
    ws_id = workspace_id or cfg.workspace_id
    if not ws_id and not cfg.offline:
        raise ConfigurationError(
            "workspace_id required: pass workspace_id= or set in init()"
        )

    resolved_customer = resolve_customer(customer_id)
    if not resolved_customer:
        raise ConfigurationError(
            "customer_id required: pass customer_id= to run() or call "
            "set_customer() in middleware before agent code. "
            "See docs/concepts/customer-id.md"
        )
    resolved_workflow = resolve_workflow(workflow_id)

    run_id = str(uuid.uuid4())

    b = fetch_budget(ws_id or "offline", resolved_customer)
    enforce_present = "enforce" in b
    if b.get("status") == "exceeded" and (not enforce_present or b.get("enforce") is True):
        raise CustomerBudgetExceededError(
            customer_id=resolved_customer,
            spent_usd=b["spent_usd"],
            budget_usd=b["budget_usd"],
        )

    enforce = bool(b.get("enforce")) if enforce_present else False
    estimate_micro = _usd_to_micro(b.get("hold_usd"))
    fence: Optional[int] = None
    admitted = False

    if not cfg.offline:
        admit_body = _admit_with_busy_retries(
            customer=resolved_customer,
            run_id=run_id,
            estimate_micro=estimate_micro,
            enforce=enforce,
            budget_body=b,
        )
        fence = int(admit_body.get("fence") or 0) or None
        if admit_body.get("decision") in {"ok", "warn"} and fence:
            admitted = True
            try:
                renewed = renew_run(
                    run_id, fence, estimate_micro, phase="executing"
                )
                fence = int(renewed.get("fence") or fence)
            except Exception:
                log.debug("executing renew failed", exc_info=True)

    remaining = b.get("remaining_usd")
    max_usd = float(remaining) if remaining and remaining != float("inf") else None

    status = "completed"
    error_msg: Optional[str] = None
    timed_out = False

    kwargs: dict = {"name": resolved_customer}
    if max_usd is not None:
        kwargs["max_usd"] = max_usd
    if price_per_1k_tokens is not None:
        kwargs["price_per_1k_tokens"] = price_per_1k_tokens

    run_ctx: Optional[RunContext] = None
    priced = None

    with shekel_budget(**kwargs) as ctx:
        watch = push_watch()
        try:
            try:
                run_ctx = RunContext(ctx, run_id, resolved_customer, resolved_workflow)
                run_ctx._fence = fence
                run_ctx._estimate_micro = estimate_micro
                yield run_ctx
            except CustomerBudgetExceededError:
                status = "budget_exceeded"
                raise
            except TimeoutError:
                timed_out = True
                status = "error"
                error_msg = "timeout"
                raise
            except Exception as e:
                status = "error"
                error_msg = str(e)[:500]
                raise
            finally:
                try:
                    summary = normalize_summary_data(ctx.summary_data())
                    event = {
                        "run_id": run_id,
                        "customer_id": resolved_customer,
                        "workflow_id": resolved_workflow,
                        "workspace_id": ws_id,
                        "ts": int(time.time()),
                        "status": status,
                        "total_usd": float(summary.get("total_cost") or 0),
                        "models": normalize_summary(summary.get("by_model", {})),
                        "node_costs": getattr(ctx, "node_costs", {}),
                        "metadata": _cap_metadata(metadata),
                        "error": error_msg,
                    }
                    priced = priced_calls(snapshot())
                    if priced is not None:
                        event["calls"] = priced["calls"]
                        event["book_id"] = priced["book_id"]
                        event["total_usd"] = priced["total_usd"]
                        event["models"] = priced["models"]
                    if fence is not None:
                        event["fence"] = fence
                    if run_ctx is not None:
                        run_ctx._event = event
                    emit_event(event)
                    home = ledger_home()
                    if cfg.offline and home is not None and status == "completed" and priced is not None:
                        record_calls(
                            home,
                            run_id=run_id,
                            customer_id=resolved_customer,
                            workflow=resolved_workflow,
                            calls=priced["calls"],
                        )
                except ValueError:
                    raise
                except Exception as e:
                    log.warning("telemetry failed", exc_info=True)
                    cb = cfg.on_telemetry_error
                    if cb is not None:
                        try:
                            cb(e)
                        except Exception:
                            pass
        finally:
            pop_watch(watch)
            if admitted and fence is not None and not cfg.offline:
                try:
                    if priced is not None:
                        pass  # ingest settles
                    elif timed_out:
                        mark_uncertain(run_id, fence)
                    else:
                        release_run(run_id, fence)
                except Exception:
                    log.debug("admission cleanup failed", exc_info=True)
