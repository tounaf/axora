
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system app && \
    useradd --system --gid app --home-dir /app app

COPY requirements.txt .
RUN python -m pip install --upgrade pip && \
    python -m pip install -r requirements.txt

COPY --chown=app:app src/ ./src/
COPY --chown=app:app alembic.ini alembic/ ./

ENV PYTHONPATH=/app/src

USER app

EXPOSE 8000

CMD ["uvicorn", "axora.main:app", "--host", "0.0.0.0", "--port", "8000"]
