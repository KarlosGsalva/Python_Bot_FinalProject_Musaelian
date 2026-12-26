FROM ghcr.io/astral-sh/uv:0.13.13-trixie-slim@sha256:30ec12669a921f9bc865bac187cd8fe402d9ef79f88a9d1c2caec8ab41af1705 AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

COPY .python-version pyproject.toml uv.lock ./
COPY services/marketplace/pyproject.toml services/marketplace/pyproject.toml
COPY services/telegram_gateway/pyproject.toml services/telegram_gateway/pyproject.toml
COPY services/notification/pyproject.toml services/notification/pyproject.toml

RUN uv python install "$(cat .python-version)" --no-bin

ENV UV_PYTHON_DOWNLOADS=never

RUN uv sync --locked --package marketplace --no-default-groups --no-editable --no-install-workspace

COPY services/marketplace/src services/marketplace/src

RUN uv sync --locked --package marketplace --no-default-groups --no-editable \
    && rm -rf /opt/python/.lock /opt/python/.temp /opt/python/*/lib/python*/ensurepip \
    && for sp in /opt/python/*/lib/python*/site-packages /opt/venv/lib/python*/site-packages; do \
        rm -rf \
            "$sp"/pip "$sp"/pip-*.dist-info "$sp"/pip-*.egg-info \
            "$sp"/setuptools "$sp"/setuptools-*.dist-info "$sp"/setuptools-*.egg-info \
            "$sp"/pkg_resources "$sp"/_distutils_hack "$sp"/distutils-precedence.pth \
            "$sp"/wheel "$sp"/wheel-*.dist-info "$sp"/wheel-*.egg-info; \
    done \
    && for bd in /opt/python/*/bin /opt/venv/bin; do \
        rm -f \
            "$bd"/pip "$bd"/pip3 "$bd"/pip3.* \
            "$bd"/wheel "$bd"/easy_install "$bd"/easy_install-*; \
    done \
    && chmod -R a+rX,go-w /opt/python /opt/venv

FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS runtime

ENV PATH="/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --system --gid 10001 marketplace \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin marketplace

COPY --from=builder /opt/python /opt/python
COPY --from=builder /opt/venv /opt/venv

WORKDIR /app

COPY services/marketplace/alembic.ini /app/alembic.ini
COPY services/marketplace/migrations /app/migrations

RUN chmod 0644 /app/alembic.ini \
    && chmod -R a+rX,go-w /app/migrations

USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["/opt/venv/bin/python", "-I", "-B", "-c", "import sys, urllib.request; opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); r = opener.open('http://127.0.0.1:8000/readyz', timeout=2); code = r.status; r.close(); sys.exit(0 if code == 200 else 1)"]

CMD ["/opt/venv/bin/python", "-I", "-B", "-m", "uvicorn", "marketplace.http.app:create_runtime_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
