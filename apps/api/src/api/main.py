import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from api.db import get_engine


class HealthStatus(BaseModel):
    status: Literal["ok"]


class HealthUnavailable(BaseModel):
    status: Literal["unavailable"]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    if get_engine.cache_info().currsize:
        await get_engine().dispose()


app = FastAPI(title="llms.txt platform", lifespan=lifespan)


@app.get(
    "/api/health",
    response_model=HealthStatus,
    responses={503: {"model": HealthUnavailable}},
)
async def health() -> HealthStatus | JSONResponse:
    try:
        # A blackholed database would otherwise hang the request forever,
        # so cap the probe and treat a slow database as unavailable.
        async with asyncio.timeout(5):
            async with get_engine().connect() as conn:
                await conn.execute(text("select 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    return HealthStatus(status="ok")
