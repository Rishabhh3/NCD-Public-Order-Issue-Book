import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

from app import db, errors, metrics
from app.logging_setup import setup_logging
from app.middleware import RequestContextMiddleware
from app.routes import applications, clients, issues

setup_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(db.connect_forever())
    yield
    task.cancel()
    await db.close()


app = FastAPI(title="NCD Public Issue Order Book", lifespan=lifespan)
errors.install(app)
app.add_middleware(RequestContextMiddleware, on_finish=metrics.observe_request)
app.include_router(clients.router)
app.include_router(issues.router)
app.include_router(applications.router)


@app.get("/healthz")
async def healthz():
    # Liveness: the process is up. Does not touch the database.
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    # Readiness: fails closed (503) whenever the database is unreachable.
    if await db.check():
        return {"status": "ready"}
    return JSONResponse({"status": "not_ready"}, status_code=503)


@app.get("/metrics")
async def prometheus_metrics():
    return PlainTextResponse(await metrics.render(), media_type="text/plain; version=0.0.4")
