import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app import db


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(db.connect_forever())
    yield
    task.cancel()
    await db.close()


app = FastAPI(title="NCD Public Issue Order Book", lifespan=lifespan)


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
