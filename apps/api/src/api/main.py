import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from api import sites, tasks
from api.config import Settings
from api.db import get_engine
from api.ratelimit import FixedWindowCounter, MissingHeaderSignal, RateLimitMiddleware


class RateLimitSkips(BaseModel):
    absent: int
    malformed: int


class HealthStatus(BaseModel):
    status: Literal["ok"]
    rate_limit_skips: RateLimitSkips


class HealthUnavailable(BaseModel):
    status: Literal["unavailable"]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Built here, not at import: an import-time Settings() would freeze config
    # before the environment (or a test) could set it.
    settings = Settings()
    app.state.probe_semaphore = asyncio.Semaphore(settings.probe_concurrency)
    # The rate limiter reads these off app.state per request. The window is a
    # fixed hour and the clock is monotonic so a wall-clock jump cannot widen it.
    app.state.rate_limit_counter = FixedWindowCounter(
        limit=settings.rate_limit_per_hour,
        window_s=3600,
        max_keys=settings.rate_limit_max_keys,
        clock=time.monotonic,
    )
    app.state.rate_limit_skips = MissingHeaderSignal()
    # Open the queue connector so the endpoints can defer jobs over the async
    # path. The API process never uses the sync defer path.
    async with tasks.app.open_async():
        yield
    if get_engine.cache_info().currsize:
        await get_engine().dispose()


app = FastAPI(title="llms.txt platform", lifespan=lifespan)
app.add_middleware(RateLimitMiddleware)
app.include_router(sites.router)


@app.exception_handler(RequestValidationError)
async def on_invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # A malformed or missing body would otherwise return FastAPI's own
    # {"detail": [...]} shape. Fold it into the ApiError contract every other
    # rejection uses so callers only ever parse one error shape.
    error = sites.ApiError(
        reason="invalid_url",
        message="request body must be a JSON object with a url string",
    )
    return JSONResponse(status_code=422, content=error.model_dump())


@app.get(
    "/api/health",
    response_model=HealthStatus,
    responses={503: {"model": HealthUnavailable}},
)
async def health(request: Request) -> HealthStatus | JSONResponse:
    try:
        # A blackholed database would otherwise hang the request forever,
        # so cap the probe and treat a slow database as unavailable.
        async with asyncio.timeout(5):
            async with get_engine().connect() as conn:
                await conn.execute(text("select 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    # Surface how often a write arrived without a usable client address. A
    # climbing count points at a proxy that stopped setting the header. Zeros
    # when the limiter never started, so the field is always present.
    skips = getattr(request.app.state, "rate_limit_skips", None)
    return HealthStatus(
        status="ok",
        rate_limit_skips=RateLimitSkips(
            absent=getattr(skips, "absent", 0),
            malformed=getattr(skips, "malformed", 0),
        ),
    )
