FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/app/data PATH="/app/.venv/bin:$PATH"
RUN groupadd --gid 10001 antiraid && useradd --uid 10001 --gid 10001 --no-create-home antiraid \
    && install -d -m 0700 -o antiraid -g antiraid /app/data
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY app ./app
USER 10001:10001
CMD ["python", "-m", "app"]
