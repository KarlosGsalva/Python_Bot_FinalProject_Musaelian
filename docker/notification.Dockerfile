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

RUN uv sync --locked --package notification --no-default-groups --no-editable --no-install-workspace

COPY services/notification/src services/notification/src

RUN uv sync --locked --package notification --no-default-groups --no-editable \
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

RUN groupadd --system --gid 10001 notification \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin notification

COPY --from=builder /opt/python /opt/python
COPY --from=builder /opt/venv /opt/venv

WORKDIR /app

COPY services/notification/alembic.ini /app/alembic.ini
COPY services/notification/migrations /app/migrations

RUN chmod 0755 /app \
    && chmod 0644 /app/alembic.ini \
    && chmod -R a+rX,go-w /app/migrations

USER 10001:10001

CMD ["/opt/venv/bin/python", "-I", "-B", "-m", "notification"]
