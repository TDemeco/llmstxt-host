FROM ghcr.io/astral-sh/uv:0.11.29-python3.13-trixie-slim
WORKDIR /repo
COPY pyproject.toml uv.lock ./
COPY apps/api/pyproject.toml apps/api/
COPY poc/pyproject.toml poc/
RUN uv sync --frozen --package llmstxt-api --no-dev --no-install-workspace
COPY apps/api apps/api
RUN uv sync --frozen --package llmstxt-api --no-dev
ENV PATH="/repo/.venv/bin:$PATH"
# Some uv images ship uv as the entrypoint, which would mangle compose
# commands like ["migrate"] into "uv migrate". Pin it empty.
ENTRYPOINT []
