"""HTTP client. Fire-and-forget POST to ingest endpoint.

Never blocks user code. Failures route to outbox for retry.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional, Tuple

import httpx

from ._version import __version__
from .config import get_config
from .errors import AgentCOGSError
from .outbox import OutboxDeliveryError, drain, enqueue, mark_delivered

log = logging.getLogger("agentcogs")

_client: Optional[httpx.Client] = None
_executor: Optional[ThreadPoolExecutor] = None


def _user_agent() -> str:
    return f"agentcogs-python/{__version__}"


def _default_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {get_config().api_key}",
        "User-Agent": _user_agent(),
        "Content-Type": "application/json",
        "X-AgentCOGS-SDK-Version": __version__,
    }


def reset_client() -> None:
    """Close httpx client (e.g. on re-init)."""
    global _client
    if _client is not None:
        try:
            _client.close()
        except Exception:
            pass
        _client = None


def _get_client() -> httpx.Client:
    global _client
    if _client is None:
        cfg = get_config()
        _client = httpx.Client(
            base_url=cfg.endpoint,
            headers=_default_headers(),
            timeout=cfg.timeout_seconds,
        )
    return _client


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        cfg = get_config()
        _executor = ThreadPoolExecutor(
            max_workers=cfg.max_ingest_workers,
            thread_name_prefix="agentcogs-ingest",
        )
    return _executor


def shutdown_executor(wait: bool = True, timeout: float = 10.0) -> None:
    global _executor
    if _executor is not None:
        _executor.shutdown(wait=wait, cancel_futures=not wait)
        _executor = None


def _post(event: Dict[str, Any]) -> None:
    """Synchronous POST. Raises on any failure."""
    cfg = get_config()
    if cfg.offline:
        log.debug("offline mode — event %s skipped", event["run_id"])
        return
    resp = _get_client().post("/v1/ingest", json=event)
    resp.raise_for_status()


def _post_tracked(event: Dict[str, Any]) -> None:
    """POST that maps HTTP errors to OutboxDeliveryError for drain classification."""
    cfg = get_config()
    if cfg.offline:
        log.debug("offline mode — event %s skipped", event["run_id"])
        return
    resp = _get_client().post("/v1/ingest", json=event)
    if resp.status_code >= 400:
        raise OutboxDeliveryError(resp.status_code, resp.text)
    # 2xx: ok


def emit_event_sync(event: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """Synchronous ingest. Returns (accepted, error_message)."""
    cfg = get_config()
    try:
        enqueue(event)
    except Exception as e:
        return False, str(e)
    try:
        _post_tracked(event)
        mark_delivered(
            str(event.get("workspace_id") or cfg.workspace_id or ""),
            event["run_id"],
        )
        try:
            drain(_post_tracked, max_items=20)
        except Exception as e:
            log.debug("outbox drain failed: %s", e)
        return True, None
    except Exception as e:
        return False, str(e)


def emit_event(event: Dict[str, Any]) -> None:
    """Best-effort delivery via thread pool. Always returns quickly."""

    def _work() -> None:
        cfg = get_config()
        try:
            enqueue(event)
        except Exception as e:
            log.warning("outbox write failed (%s)", e)
            return
        try:
            _post_tracked(event)
            mark_delivered(
                str(event.get("workspace_id") or cfg.workspace_id or ""),
                event["run_id"],
            )
            try:
                drain(_post_tracked, max_items=20)
            except Exception as e:
                log.debug("outbox drain failed: %s", e)
        except Exception as e:
            log.warning("ingest failed (%s) — remains queued", e)

    _get_executor().submit(_work)


def fetch_budget(workspace_id: str, customer_id: str) -> Dict[str, Any]:
    """Pre-flight budget check. Fail-open unless budget_mode=closed."""
    cfg = get_config()
    if cfg.offline:
        return {
            "status": "ok",
            "spent_usd": 0.0,
            "budget_usd": None,
            "remaining_usd": float("inf"),
        }
    try:
        resp = _get_client().get(
            "/v1/budget",
            params={"workspace": workspace_id, "customer": customer_id},
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload
    except Exception as e:
        if cfg.budget_mode == "closed":
            raise AgentCOGSError(
                f"Budget check failed and budget_mode=closed: {e}"
            ) from e
        log.warning("budget fetch failed (%s) — failing open", e)
        return {
            "status": "ok",
            "spent_usd": 0.0,
            "budget_usd": None,
            "remaining_usd": float("inf"),
        }


def admit_run(
    customer: str,
    run_id: str,
    estimate_micro: int,
    adjust: bool = False,
) -> Dict[str, Any]:
    resp = _get_client().post(
        "/v1/admissions",
        json={
            "customer": customer,
            "run_id": run_id,
            "estimate_micro": int(estimate_micro),
            "adjust": bool(adjust),
        },
    )
    if resp.status_code >= 500:
        raise AgentCOGSError(f"admission unavailable: {resp.status_code} {resp.text}")
    if resp.status_code >= 400 and resp.status_code not in {409}:
        raise AgentCOGSError(f"admission failed: {resp.status_code} {resp.text}")
    return resp.json()


def renew_run(
    run_id: str,
    fence: int,
    estimate_micro: int,
    phase: Optional[str] = None,
    adjust: bool = False,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "fence": int(fence),
        "estimate_micro": int(estimate_micro),
        "adjust": bool(adjust),
    }
    if phase is not None:
        payload["phase"] = phase
    resp = _get_client().post(f"/v1/admissions/{run_id}/renew", json=payload)
    if resp.status_code >= 400 and resp.status_code not in {409}:
        raise AgentCOGSError(f"renew failed: {resp.status_code} {resp.text}")
    return resp.json()


def release_run(run_id: str, fence: int) -> Dict[str, Any]:
    resp = _get_client().post(
        f"/v1/admissions/{run_id}/release",
        json={"fence": int(fence)},
    )
    if resp.status_code >= 400 and resp.status_code not in {409}:
        raise AgentCOGSError(f"release failed: {resp.status_code} {resp.text}")
    return resp.json()


def mark_uncertain(run_id: str, fence: int) -> Dict[str, Any]:
    resp = _get_client().post(
        f"/v1/admissions/{run_id}/uncertain",
        json={"fence": int(fence)},
    )
    if resp.status_code >= 400 and resp.status_code not in {409}:
        raise AgentCOGSError(f"uncertain failed: {resp.status_code} {resp.text}")
    return resp.json()
