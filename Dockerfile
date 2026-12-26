# syntax=docker/dockerfile:1

# Picks out the compiled chain ABI. artifacts/ is git-ignored and may be absent, which a plain
# COPY cannot express. Only that folder reaches the image below.
FROM python:3.12-slim AS abi
WORKDIR /ctx
COPY . .
RUN mkdir -p artifacts

FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md constraints.txt ./
COPY singulr ./singulr
COPY static ./static
COPY orchestrator ./orchestrator
COPY --from=abi /ctx/artifacts ./artifacts

RUN pip install --upgrade pip \
    && pip install -c constraints.txt .

# The app runs as its own user. /app itself is writable for the default SQLite database.
RUN useradd --system --create-home --uid 10001 singulr \
    && chown singulr /app
USER singulr

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "singulr.main:app", "--host", "0.0.0.0", "--port", "8000"]
