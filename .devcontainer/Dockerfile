FROM mcr.microsoft.com/devcontainers/python:3.13

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

USER root

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        gettext \
        libmagic1 \
        libpq-dev \
        libssl-dev \
        libyaml-dev \
        nodejs \
        pdftk \
        postgresql-client \
        unixodbc-dev \
        zlib1g-dev \
        ripgrep \
    && rm -rf /var/lib/apt/lists/*

COPY rdrf/pyproject.toml rdrf/uv.lock /opt/trrf/
COPY rdrf/clients /opt/trrf/clients/

WORKDIR /opt/trrf
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
ENV UV_LINK_MODE=copy
RUN uv sync --locked --no-install-project --all-extras

ENV PATH="/opt/venv/bin:${PATH}"

USER vscode
