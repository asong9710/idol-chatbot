FROM ghcr.io/astral-sh/uv:python3.12-trixie-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-install-project

COPY app ./app
COPY data ./data

ARG GIT_SHA=unknown
ARG DEPLOYED_AT=unknown
ENV GIT_SHA=${GIT_SHA} \
    DEPLOYED_AT=${DEPLOYED_AT} \
    PERSISTENT_DIR=/var/lib/idol-chatbot \
    PATH="/app/.venv/bin:$PATH"

RUN groupadd --system --gid 10001 idol \
    && useradd --system --uid 10001 --gid idol --no-create-home idol \
    && mkdir -p /var/lib/idol-chatbot \
    && chown -R idol:idol /app /var/lib/idol-chatbot

USER idol

CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
