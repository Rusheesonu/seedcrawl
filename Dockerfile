FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY seedcrawl ./seedcrawl
# The explainer page serves the benchmark numbers; the raw runs stay out of the image.
COPY bench/results.json ./bench/results.json
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
RUN useradd --system --create-home --uid 10001 seedcrawl
WORKDIR /app
COPY --from=build --chown=seedcrawl /app /app
USER seedcrawl
EXPOSE 8000
CMD ["python", "-m", "seedcrawl.serve"]
