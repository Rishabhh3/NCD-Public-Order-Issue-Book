from fastapi import FastAPI

app = FastAPI(title="NCD Public Issue Order Book")


@app.get("/healthz")
async def healthz():
    # Liveness: the process is up. Does not touch the database.
    return {"status": "ok"}
