FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY migrations ./migrations

RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
# One process per instance on purpose: in-process metrics (declines, latency)
# then add up simply across instances. PORT is set by Render/Railway/Koyeb.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log --backlog 4096 --timeout-keep-alive 30"]
