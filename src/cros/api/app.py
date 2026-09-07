"""FastAPI application (SPEC 33, SPEC 41).

Deliberately minimal, and it stays that way: the endpoints are operational -
liveness, readiness, a redacted status view - plus one read-only page that adds
up what has been spent and what has come back. Every decision that *matters*
still goes through Telegram, where a human is on the other end (SPEC 4).
Nothing here changes any state.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from cros import __version__
from cros.api.dashboard import router as dashboard_router
from cros.api.health import router as health_router
from cros.core.config import get_settings
from cros.core.correlation import correlation_scope, new_correlation_id
from cros.core.logging import configure_logging, get_logger
from cros.infrastructure.postgres.session import dispose_engine

logger = get_logger(__name__)

CORRELATION_HEADER = "X-Correlation-ID"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    logger.info("api.startup", env=settings.env.value, version=__version__)
    try:
        yield
    finally:
        dispose_engine()
        logger.info("api.shutdown")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Content Rewards OS",
        version=__version__,
        description="Operational surface. The control plane is Telegram.",
        lifespan=lifespan,
        # Interactive docs off in production: a schema browser is an
        # unnecessary invitation on a service that should be private.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    @app.middleware("http")
    async def correlation_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Propagate or mint a correlation id and time every request."""
        incoming = request.headers.get(CORRELATION_HEADER)
        started = time.perf_counter()
        with correlation_scope(incoming or new_correlation_id()) as correlation_id:
            response = await call_next(request)
            duration_ms = int((time.perf_counter() - started) * 1000)
            response.headers[CORRELATION_HEADER] = correlation_id
            logger.info(
                "http.request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=duration_ms,
            )
            return response

    app.include_router(health_router)
    # Loopback only, like everything else this app serves - the compose file
    # binds it to 127.0.0.1. This page carries advertiser names and amounts,
    # so if the service is ever published wider it needs auth before it needs
    # anything else. Said in dashboard.py too, because that is where somebody
    # reading the page's code will be.
    app.include_router(dashboard_router)
    return app


app = create_app()
