import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes_analytics import router as analytics_router
from app.api.routes_brands import router as brands_router
from app.api.routes_chat import router as chat_router
from app.api.routes_eval import router as eval_router
from app.api.routes_health import router as health_router
from app.api.routes_ops import router as ops_router, shipments_router
from app.api.routes_webhooks import router as webhooks_router
from app.config import get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging, trace_id_ctx

logger = logging.getLogger("app.main")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    logger.info(
        "Starting %s",
        settings.app_name,
        extra={"extra_data": {"env": settings.app_env, "timezone": settings.delivery_timezone}},
    )
    yield
    logger.info("Shutting down %s", settings.app_name)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        debug=settings.app_debug,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def attach_trace_id(request: Request, call_next):
        req_trace = request.headers.get("X-Trace-Id") or str(uuid.uuid4())
        token = trace_id_ctx.set(req_trace)
        try:
            response = await call_next(request)
            response.headers["X-Trace-Id"] = req_trace
            return response
        finally:
            trace_id_ctx.reset(token)

    register_exception_handlers(app)
    app.include_router(health_router, prefix=settings.api_prefix)
    app.include_router(brands_router, prefix=settings.api_prefix)
    app.include_router(chat_router, prefix=settings.api_prefix)
    app.include_router(ops_router, prefix=settings.api_prefix)
    app.include_router(shipments_router, prefix=settings.api_prefix)
    app.include_router(analytics_router, prefix=settings.api_prefix)
    app.include_router(webhooks_router, prefix=settings.api_prefix)
    if settings.enable_eval_endpoints:
        app.include_router(eval_router)
    return app


app = create_app()
