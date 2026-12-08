# The web app: FastAPI, the built frontend and nmap for the network view. The Worker deploys with pnpm run deploy.

FROM node:26-alpine AS frontend
WORKDIR /app
# node 25+ no longer bundles corepack; it installs the pnpm that package.json's packageManager names
RUN npm install -g corepack && corepack enable
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
# --ignore-scripts: only vite is needed, workerd's postinstall wants glibc
RUN pnpm install --frozen-lockfile --ignore-scripts
COPY frontend/ frontend/
RUN pnpm build

FROM ghcr.io/astral-sh/uv:python3.14-alpine AS python
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-default-groups --extra server --no-install-project
COPY src/ src/
# Editable install, so app.FRONTEND_DIR (parents[2] of the package) is /app/frontend/dist
RUN uv sync --locked --no-default-groups --extra server

FROM python:3.14-alpine
RUN apk add --no-cache nmap nmap-scripts
WORKDIR /app
COPY --from=python /app/.venv .venv
COPY --from=python /app/src src
COPY --from=frontend /app/frontend/dist frontend/dist
ARG AIC_COMMIT_SHA=""
ENV PATH=/app/.venv/bin:$PATH \
    AIC_COMMIT_SHA=$AIC_COMMIT_SHA \
    AIC_HOST=0.0.0.0 \
    AIC_INSTANCE_PATH=/app/instance
VOLUME /app/instance
EXPOSE 5100
HEALTHCHECK CMD wget -qO- http://127.0.0.1:5100/health || exit 1
# ponytail: runs as root, nmap needs it (or cap_net_raw) to report MACs. Add a user if the network view isn't used.
CMD ["ansibleinventorycmdb"]
