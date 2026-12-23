FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_CACHE_DIR=/tmp/uv-cache \
    HOME=/tmp

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock alembic.ini ./
COPY migrations ./migrations
COPY src ./src

RUN uv sync --frozen --no-dev && \
    rm -rf /tmp/uv-cache && \
    useradd --system --uid 10001 --no-create-home campusly

USER campusly

EXPOSE 8095
CMD ["uv", "run", "--no-sync", "uvicorn", "campusly_ai.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8095"]
