"""FastAPI application (SPEC 33, SPEC 41).

Deliberately minimal, and it stays that way: the endpoints are operational -
liveness, readiness, a redacted status view - plus two pages. One adds up what
has been spent and what has come back; the other is the campaign board, where
the decisions are taken.

**The board is a transport, not a second control plane.** Every decision still
belongs to :mod:`cros.control.service` and is taken through it (SPEC 4) - the
board mints its buttons there, presses them there, and is refused there. What
changed when it was added is where the operator stands, not who decides.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from cros import __version__
from cros.api.account import router as account_router
from cros.api.accounts import router as accounts_router
from cros.api.agent_api import router as agent_router
from cros.api.auth import gate as auth_gate
from cros.api.auth import router as auth_router
from cros.api.board import router as board_router
from cros.api.clips import router as clips_router
from cros.api.dashboard import router as dashboard_router
from cros.api.health import router as health_router
from cros.api.make import router as make_router
from cros.api.montage import router as montage_router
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
    # Same wiring `worker` and `control` do at start-up, imported here for the
    # same reason: `ControlPlane.present` asks the ethical gate whether a
    # campaign has a releasable finding (`TaskEthicalReleaser.releasable`),
    # and unwired that call raises "No ethical gate is configured" - which
    # `_clearance_prompts` swallows on purpose, so the failure was a button
    # that silently never drew rather than an error anyone saw. Every campaign
    # the local model deferred on was released only from the CLI as a result.
    from cros.infrastructure.providers.wiring import configure_providers_from_settings

    configure_providers_from_settings(settings)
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
        description="Operational surface: health, the dashboard, and the board.",
        lifespan=lifespan,
        # Interactive docs off in production: a schema browser is an
        # unnecessary invitation on a service that should be private.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    # Registered first so it sits *inside* the correlation middleware below:
    # a refused or redirected request is still timed and logged with its id.
    # See ``cros.api.auth`` for who may reach what, and why loopback is not
    # trusted.
    app.middleware("http")(auth_gate)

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
    app.include_router(auth_router)
    # Advertiser names and amounts: behind the sign-in gate above, like every
    # page from here down.
    app.include_router(dashboard_router)
    # **The one part of this app that changes state**, and the exception to the
    # sentence at the top of this file. The campaign board is a third transport
    # in front of the control plane - the phone and the CLI are the others - and
    # it decides nothing on its own: every button it draws was minted by
    # ``ControlPlane`` and is pressed back through it, with the same tokens, the
    # same gates and the same audit trail. Its mutating routes want a header the
    # page is served with, because loopback stops a stranger and does not stop
    # the operator's own browser being aimed at us by somebody else's tab.
    app.include_router(board_router)
    # Source footage and every step from it to a clip. It decides nothing
    # either - each button queues the worker's own pipeline step by name - but
    # it does *start* work, so its mutating routes want the same header the
    # board's do. See its module docstring for what it deliberately cannot do.
    app.include_router(montage_router)
    # The clip queue, the same transport one page further on: a browser can
    # play a video the phone had to be sent.
    app.include_router(clips_router)
    # Read-only: what AccountStore holds, nothing this page can change. See
    # its own module docstring for why there is no "Connect" button here.
    app.include_router(accounts_router)
    # A maker's PC: its key, made once and shown once, and whether it is
    # connected. Its presses carry the board's header like every other press.
    app.include_router(account_router)
    # The routes the program on a maker's PC calls, with its PC key rather
    # than a cookie: outside the sign-in gate, each one checks the key itself.
    app.include_router(agent_router)
    # Make a video: one line per campaign and one button. Its press carries
    # the board's header and queues the pipeline by name.
    app.include_router(make_router)
    return app


app = create_app()
