---
name: keel-setup
description: >
  Install, configure, diagnose, and serve Keel (`keel` CLI, Homebrew/PyPI extras, PostgreSQL migrations,
  environment variables, DLP policy, Agent Skills installation, Docker Compose, and `keel serve` for
  HTTPS REST / Remote MCP / A2A)
  (环境安装、PostgreSQL初始化与迁移、环境变量配置、Skills安装、Docker部署、Agent服务排查).
  Use when `keel` is not installed, `keel db status` fails, required env vars are missing, or starting/calling `keel serve`.
---

# Keel Setup & Agent Server

Bootstrap Keel locally, repair database/environment errors cleanly, install bundled Agent Skills, or deploy the public/owner Agent Server (`HTTPS REST`, `POST /mcp`, `POST /a2a`). See [references/server-protocols.md](references/server-protocols.md) for API schemas and auth details.

## 1. Verify or Install Keel

- Check installation:
  ```bash
  keel --version
  ```
- **Homebrew (macOS/Linux, zero external Python deps for core CLI)**:
  ```bash
  brew tap 0xSynapse/keel
  brew install keel
  ```
- **Python editable / optional extras**:
  ```bash
  pip install -e .                  # Zero-dep core CLI
  pip install -e ".[postgres]"      # Optional psycopg driver (fallback uses psql CLI)
  pip install -e ".[server,postgres]" # Required for `keel serve` (FastAPI + Uvicorn)
  ```

## 2. Install Bundled Agent Skills

```bash
keel skills path
keel skills list
keel skills install --target agents       # ~/.agents/skills/ (Antigravity / universal)
keel skills install --target claude       # ~/.claude/skills/
keel skills install --target codex        # ~/.codex/skills/
```
Use `--copy` instead of symlinks when targeting isolated containers/sandboxes, or `--dir <PATH>` for project-scoped installation.

## 3. PostgreSQL & Environment Matrix

- Initialize database and apply migrations (`001` through `004`):
  ```bash
  createdb keel
  keel db migrate
  keel db status
  ```
- Key environment variables (also accepts legacy `PMON_*` equivalents where noted in README):
  - `KEEL_HOME`: directory holding `config.yaml`, `assets/`, `snapshots/`, `reports/` (defaults to checkout `monitor/` or `~/.config/keel/`).
  - `KEEL_DATABASE_URL`: PostgreSQL URL (default `postgresql:///keel`).
  - `KEEL_SEC_USER_AGENT`: **Required** for `keel calc rdcf` and operating-equity `analyze` (e.g. `"Example Research research@example.com"`). Unset values fail with exit `2`.
  - `KEEL_LLM_BASE_URL` / `KEEL_LLM_API_KEY` / `KEEL_LLM_MODEL`, or `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`: optional LLM credentials (or omit for air-gapped `keel debate --manual`).
  - `KEEL_PUBLIC_API_KEYS`: **Required** to start `keel serve` (exits with readable error if unset).
  - `KEEL_OWNER_API_KEYS` + `KEEL_ENABLE_PRIVATE_API=true`: optional owner credentials for private portfolio endpoints.

## 4. Public Agent Server (`keel serve`) & Docker

- Local server (binds `127.0.0.1:8080` by default):
  ```bash
  export KEEL_PUBLIC_API_KEYS="research-token-change-me"
  keel serve --host 127.0.0.1 --port 8080
  ```
- Containerized PostgreSQL 16 + Keel Server stack:
  ```bash
  cp .env.example .env
  # Edit POSTGRES_PASSWORD (URL-safe chars A-Z a-z 0-9 - _ only), KEEL_PUBLIC_API_KEYS, KEEL_SEC_USER_AGENT
  docker compose up --build -d
  ```
- Never expose `KEEL_ENABLE_PRIVATE_API=true` on a public host without strict network/TLS controls and strong `KEEL_OWNER_API_KEYS`.
