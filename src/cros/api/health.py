"""Health and readiness endpoints (SPEC 33, SPEC 41).

The distinction matters to the container runtime:

``/health``
    Liveness. Is the process running? Answers even when dependencies are down,
    because restarting the container will not fix a broken database - and a
    restart loop makes an outage harder to diagnose, not easier.

``/ready``
    Readiness. Are Postgres, Redis and object storage actually reachable? A
    failure returns 503 so a load balancer stops routing to this instance.

``/status`` reports the kill switch, which is the first thing to check when the
system appears to be doing nothing.
"""

from __future__ import annotations

from typing import Any

import redis
from fastapi import APIRouter, Response, status

from cros import __version__
from cros.core.config import get_settings
from cros.core.logging import get_logger
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.session import check_connection, session_scope

logger = get_logger(__name__)
router = APIRouter(tags=["operations"])


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness. Never touches a dependency."""
    return {"status": "alive", "version": __version__}


def _check_postgres() -> tuple[bool, str | None]:
    try:
        with session_scope() as session:
            check_connection(session)
    except Exception as exc:
        return False, type(exc).__name__
    return True, None


def _check_redis() -> tuple[bool, str | None]:
    try:
        client = redis.Redis.from_url(get_settings().redis_url, socket_connect_timeout=2)
        client.ping()
        client.close()
    except Exception as exc:
        return False, type(exc).__name__
    return True, None


def _check_storage() -> tuple[bool, str | None]:
    try:
        from cros.infrastructure.storage.s3_storage import S3Storage

        S3Storage().health_check()
    except Exception as exc:
        return False, type(exc).__name__
    return True, None


@router.get("/ready")
def ready(response: Response) -> dict[str, Any]:
    """Readiness. 503 when any dependency is unreachable."""
    checks: dict[str, Any] = {}
    all_ok = True

    for name, check in (
        ("postgres", _check_postgres),
        ("redis", _check_redis),
        ("storage", _check_storage),
    ):
        ok, error = check()
        checks[name] = {"ok": ok, **({"error": error} if error else {})}
        all_ok = all_ok and ok

    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        logger.warning("readiness.degraded", checks=checks)

    return {"ready": all_ok, "checks": checks, "version": __version__}


@router.get("/status")
def system_status() -> dict[str, Any]:
    """Operational status, including the kill switch (SPEC 31).

    Reports no secrets and no campaign data - just whether the system is
    permitted to act.
    """
    settings = get_settings()
    try:
        state = PostgresKillSwitch().state()
        kill_switch: dict[str, Any] = {
            "active": state.active,
            "reason": state.reason,
            "actor": state.actor,
            "changed_at": state.changed_at.isoformat() if state.changed_at else None,
        }
    except Exception as exc:
        # Unknown means blocked, and the status view must say so plainly.
        kill_switch = {"active": None, "error": type(exc).__name__, "effective": "BLOCKED"}

    return {
        "version": __version__,
        "environment": settings.env.value,
        "kill_switch": kill_switch,
        "control_plane": "telegram" if settings.telegram_allowed_user_ids else "unconfigured",
    }
