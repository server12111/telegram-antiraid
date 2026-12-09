FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
WORKDIR /opt/antiraid
ENV DATA_DIR=/app/data UV_NO_CACHE=1
RUN groupadd --gid 10001 antiraid && useradd --uid 10001 --gid 10001 --no-create-home antiraid \
    && install -d -m 0700 -o antiraid -g antiraid /app/data
COPY pyproject.toml uv.lock ./
RUN UV_PROJECT_ENVIRONMENT=/usr/local uv sync --locked --no-dev --no-install-project
COPY app ./app
RUN UV_PROJECT_ENVIRONMENT=/usr/local uv sync --locked --no-dev --no-editable \
    && /usr/local/bin/python -I -B -m app.container_start /usr/local/bin/python -I -B -m app --help > /dev/null
WORKDIR /
ENTRYPOINT ["/usr/local/bin/python", "-I", "-u", "-B", "-m", "app.container_start"]
CMD ["/usr/local/bin/python", "-I", "-u", "-B", "-m", "app"]
