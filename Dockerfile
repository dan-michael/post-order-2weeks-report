FROM python:3.12-slim

# uv 설치 (공식 distroless 바이너리)
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# 의존성 먼저 설치 (Docker layer 캐시 활용)
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-install-project --no-dev

# 소스 복사
COPY src/ ./src/
COPY config/ ./config/

# 프로젝트 자체 설치
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev

ENTRYPOINT ["monitoring"]
CMD ["--help"]
