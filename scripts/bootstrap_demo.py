#!/usr/bin/env python3
"""Zero-secret 1-command bootstrapper for Campusly AI Engine demos (local OR cloud server).

Because `.local/`, `.env`, and `*.pem` are intentionally gitignored, any teammate or fresh
server that clones the four sibling repositories runs this single tracked script with ONLY
`CAMPUSLY_AI_LLM_API_KEY` set. It automatically generates:

  1. All 3 fresh Ed25519 keypairs (Messaging, Core -> AI, AI -> Core) with strict 0600/0644 perms.
  2. Clean `.env` files for Core, AI Engine, and Frontend using random generated secrets for
     every unused/local service variable (only the LLM API key is real).
  3. A self-contained deploy bundle under `campusly-ai-engine/.local/demo-deploy/`:
       - `compose.cams-demo.yml` (Core + Postgres + Redis on shared Docker network)
       - `compose.ai-demo.yml`   (AI Engine prod compose wired via pure Docker DNS)
       - `Caddyfile` + `compose.caddy-demo.yml` (when `--public-url` is provided for server deploy)
       - `up.sh`         — boots all 4 services in exact dependency order + waits for readiness
       - `reset-demo.sh` — runs `scripts/seed_demo.py --reset` with the exact generated DB URLs
       - `down.sh`       — cleanly stops all demo containers

Local laptop usage:
    CAMPUSLY_AI_LLM_API_KEY="sk-..." uv run python scripts/bootstrap_demo.py
    bash .local/demo-deploy/up.sh
    bash .local/demo-deploy/reset-demo.sh

Cloud server usage (IP or domain — automatic HTTPS via Caddy when `https://` domain is used):
    CAMPUSLY_AI_LLM_API_KEY="sk-..." uv run python scripts/bootstrap_demo.py \\
        --public-url https://demo.example.com
    bash .local/demo-deploy/up.sh
    bash .local/demo-deploy/reset-demo.sh --mode daytime --demo-date 2026-12-24
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

MESSAGING_KID = "local-cams-k1"
CORE_TO_AI_KID = "core-local-k1"
AI_TO_CORE_KID = "ai-local-k1"
APP_ID = "campusly"
MESSAGING_ISSUER = "campusly-core-local"
CORE_ISSUER = "campusly-core"
AI_ISSUER = "campusly-ai"
CORE_PROJECT = "campusly-demo-core"
AI_PROJECT = "campusly-demo-ai"
MESSAGING_PROJECT = "campusly-messaging-cams-local"
DEFAULT_CORE_PORT = 8001
DEFAULT_CORE_DB_PORT = 55433
DEFAULT_CORE_REDIS_PORT = 56379
DEFAULT_AI_PORT = 8095
DEFAULT_AI_DB_PORT = 55432
MESSAGING_STARTED_MARKER = "messaging.started"


def _write_secure(path: Path, data: bytes | str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode("utf-8") if isinstance(data, str) else data
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.fchmod(fd, mode)
        os.write(fd, raw)
    finally:
        os.close(fd)


def _read_dotenv_value(path: Path, key: str) -> str | None:
    if not path.exists():
        return None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return None


def _resolve_repo_dir(workspace: Path, explicit: str | None, candidates: tuple[str, ...]) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_dir():
            raise SystemExit(f"error: repository directory not found: {p}")
        return p
    for name in candidates:
        p = (workspace / name).resolve()
        if p.is_dir():
            return p
    joined = ", ".join(candidates)
    raise SystemExit(
        f"error: could not find sibling repo ({joined}) under {workspace}. "
        "Pass the explicit path flag or clone all 4 repos side-by-side."
    )


def _generate_ed25519_pem_pair(
    private_out: Path,
    public_pem_out: Path,
    *,
    rotate: bool,
) -> None:
    if private_out.exists() and public_pem_out.exists() and not rotate:
        print(f"[keys] Reusing existing keypair: {private_out.name}")
        return
    key = Ed25519PrivateKey.generate()
    priv_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    _write_secure(private_out, priv_pem, 0o600)
    _write_secure(public_pem_out, pub_pem, 0o644)
    print(f"[keys] Generated Ed25519 keypair -> {private_out} / {public_pem_out}")


def _generate_messaging_keypair(
    private_out: Path,
    public_json_out: Path,
    *,
    kid: str,
    rotate: bool,
) -> None:
    if private_out.exists() and public_json_out.exists() and not rotate:
        print(f"[keys] Reusing existing Messaging keypair: {private_out.name}")
        return
    key = Ed25519PrivateKey.generate()
    priv_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    raw_pub = key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    keyring = {kid: base64.b64encode(raw_pub).decode("ascii")}
    _write_secure(private_out, priv_pem, 0o600)
    _write_secure(public_json_out, json.dumps(keyring, indent=2) + "\n", 0o644)
    print(f"[keys] Generated Messaging Ed25519 keyring ({kid}) -> {public_json_out}")


def _parse_public_url(raw: str | None) -> tuple[str | None, str | None, str | None]:
    """Return (origin, ws_origin, caddy_site_addr) or (None, None, None) for local mode."""
    if not raw:
        return None, None, None
    cleaned = raw.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SystemExit(
            f"error: --public-url must be a valid http:// or https:// URL (got {raw!r})"
        )
    origin = f"{parsed.scheme}://{parsed.netloc}"
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    ws_origin = f"{ws_scheme}://{parsed.netloc}"
    caddy_site = parsed.netloc if parsed.scheme == "https" else f"http://{parsed.netloc}"
    return origin, ws_origin, caddy_site


def _render_core_env(
    *,
    pg_user: str,
    pg_password: str,
    pg_db: str,
    secret_key: str,
    allowed_origins: str,
    messaging_public_http: str,
    messaging_public_ws: str,
) -> str:
    return f"""# Auto-generated by campusly-ai-engine/scripts/bootstrap_demo.py (gitignored)
POSTGRES_USER={pg_user}
POSTGRES_PASSWORD={pg_password}
POSTGRES_DB={pg_db}
POSTGRES_HOST=localhost
POSTGRES_PORT=5432

SECRET_KEY={secret_key}
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=60
REFRESH_TOKEN_EXPIRE_DAYS=7

APP_NAME="Campusly"
APP_VERSION=0.1.0
DEBUG=False
ENVIRONMENT=local
WRITING_ENABLED=false
WRITING_POST_BODY_MIN_CHARS=30
WRITING_POST_BODY_MAX_CHARS=10000
WRITING_COMMENT_MIN_CHARS=10
WRITING_COMMENT_MAX_CHARS=2000
ALLOWED_ORIGINS={allowed_origins}
ALLOWED_ORIGIN_REGEX=

PROJECT_NAME=cams-demo
REGISTRY=
FRONTEND_IMAGE=ghcr.io/chandra-deb/cams-frontend:latest
BACKEND_IMAGE=cams-demo-backend:local
STAGING_FRONTEND_IMAGE=ghcr.io/chandra-deb/cams-frontend:staging
STAGING_BACKEND_IMAGE=ghcr.io/chandra-deb/cams-backend:staging

REDIS_HOST=localhost
REDIS_PORT=6379
STAGING_REDIS_DB=1

STAGING_POSTGRES_DB=camps_staging
STAGING_POSTGRES_USER=demo_staging
STAGING_POSTGRES_PASSWORD={secrets.token_hex(16)}

PUBLIC_DOMAIN=demo.local
ACME_EMAIL=admin@demo.local
STAGING_BASIC_AUTH_USER=staging
STAGING_BASIC_AUTH_HASH=disabled

ADMIN_EMAIL=admin@nuist.edu.cn
ADMIN_PASSWORD=AdminDemo{secrets.token_hex(6)}!
ADMIN_NAME="Demo Administrator"

# Unused notification providers (safe random placeholders — disabled for demo)
EMAIL_PROVIDER=smtp
SENDCLOUD_API_USER=unused_demo_user
SENDCLOUD_API_KEY=unused_{secrets.token_hex(8)}
SENDCLOUD_FROM_EMAIL=noreply@demo.local
SENDCLOUD_FROM_NAME=Campusly
RESEND_API_KEY=re_unused_{secrets.token_hex(8)}
RESEND_FROM_EMAIL=noreply@demo.local
RESEND_DAILY_LIMIT=10
SMTP_HOST=127.0.0.1
SMTP_PORT=2525
SMTP_USER=unused@demo.local
SMTP_PASSWORD=unused_{secrets.token_hex(8)}
SMTP_FROM_EMAIL=noreply@demo.local
SMTP_FROM_NAME=Campusly
EMAIL_LOGO_URL=

EMAIL_VERIFICATION_EXPIRE_MINUTES=10
REQUIRE_EMAIL_VERIFICATION_FOR_LOGIN=False
SEND_VERIFICATION_EMAIL_ON_REGISTER=False

SMS_ENABLED=False
TEXTBEE_API_KEY=unused_{secrets.token_hex(8)}
TEAM_REGISTRATION_ENABLED=False
TEAM_MEMBERSHIP_GRACE_MINUTES=30
TEAM_CANDIDATE_SEARCH_PER_MINUTE=30
TEAM_CANDIDATE_SEARCH_PER_HOUR=300

WEBPUSHR_ENABLED=false
WEBPUSHR_KEY=unused_{secrets.token_hex(8)}
WEBPUSHR_AUTH_TOKEN=unused_{secrets.token_hex(8)}
WEBPUSHR_BASE_URL=https://api.webpushr.com/v1
WEBPUSHR_USER_ID_ATTRIBUTE=cams_user_id
WEBPUSHR_SEND_INTERVAL_SEC=1.0
WEBPUSHR_MAX_RETRIES=3
WEBPUSHR_RETRY_BASE_DELAY_SEC=2.0
WEBPUSHR_QUEUE_MAXSIZE=1000
WEBPUSHR_SHUTDOWN_DRAIN_SEC=5.0

# Messaging Engine Integration
MESSAGING_ENABLED=true
MESSAGING_APP_ID={APP_ID}
MESSAGING_TOKEN_ISSUER={MESSAGING_ISSUER}
MESSAGING_SERVICE_SUB=cams-core
MESSAGING_ENGINE_HTTP_URL=http://messaging-api:8090
MESSAGING_PUBLIC_HTTP_URL={messaging_public_http}
MESSAGING_PUBLIC_WS_URL={messaging_public_ws}
MESSAGING_SIGNING_KID={MESSAGING_KID}
MESSAGING_SIGNING_KEY_HOST_PATH=./.local/messaging/signing.pem
MESSAGING_HUMAN_TOKEN_TTL_SECONDS=600
MESSAGING_SERVICE_TOKEN_TTL_SECONDS=60
MESSAGING_AGENT_TOKEN_TTL_SECONDS=600
MESSAGING_HUMAN_SCOPES="join send history leave discover invites:write invites:read members:read"

# AI Engine Integration (real bidirectional Ed25519 auth)
AI_ENGINE_ENABLED=true
AI_ENGINE_HTTP_URL=http://ai-api:8095
AI_CORE_JWT_ISSUER={CORE_ISSUER}
AI_CORE_SIGNING_KID={CORE_TO_AI_KID}
AI_CORE_TOKEN_TTL_SECONDS=120
AI_TOOLS_JWT_ISSUER={AI_ISSUER}
"""


def _render_ai_host_env(
    *,
    ai_pg_user: str,
    ai_pg_password: str,
    ai_pg_db: str,
    ai_db_port: int,
    core_port: int,
    llm_base_url: str,
    llm_api_key: str,
    llm_model: str,
) -> str:
    return f"""# Auto-generated by scripts/bootstrap_demo.py (gitignored)
CAMPUSLY_AI_DATABASE_URL=postgresql+asyncpg://{ai_pg_user}:{ai_pg_password}@127.0.0.1:{ai_db_port}/{ai_pg_db}
CAMPUSLY_AI_CORE_BASE_URL=http://127.0.0.1:{core_port}
CAMPUSLY_AI_MESSAGING_BASE_URL=http://127.0.0.1:28094

CAMPUSLY_AI_CORE_JWT_ISSUER={CORE_ISSUER}
CAMPUSLY_AI_CORE_JWT_PUBLIC_KEYS_DIR=./.local/keys/core-pub

CAMPUSLY_AI_AI_JWT_PRIVATE_KEY_PATH=./.local/keys/ai-private.pem
CAMPUSLY_AI_AI_JWT_KID={AI_TO_CORE_KID}
CAMPUSLY_AI_AI_JWT_ISSUER={AI_ISSUER}

CAMPUSLY_AI_LLM_BASE_URL={llm_base_url}
CAMPUSLY_AI_LLM_API_KEY={llm_api_key}
CAMPUSLY_AI_LLM_MODEL={llm_model}

CAMPUSLY_AI_INTAKE_TRANSPORT=f8
CAMPUSLY_AI_F8_START_MODE=join_floor
CAMPUSLY_AI_F8_LEASE_LIMIT=10
CAMPUSLY_AI_F8_VISIBILITY_MS=30000
CAMPUSLY_AI_POLL_INTERVAL_SECONDS=1.5
CAMPUSLY_AI_COALESCE_COMPLETE_SECONDS=0.8
CAMPUSLY_AI_COALESCE_SECONDS=4.0
CAMPUSLY_AI_LEASE_SECONDS=60
CAMPUSLY_AI_MAX_ATTEMPTS=5
CAMPUSLY_AI_RECENT_MESSAGES=30
CAMPUSLY_AI_RUN_WALL_CLOCK_SECONDS=45
CAMPUSLY_AI_QUESTION_RUNS_PER_HOUR=120
CAMPUSLY_AI_PORT=8095
"""


def _render_ai_prod_env(
    *,
    ai_pg_user: str,
    ai_pg_password: str,
    ai_pg_db: str,
    core_pub_dir: Path,
    ai_priv_file: Path,
    ai_port: int,
    llm_base_url: str,
    llm_api_key: str,
    llm_model: str,
) -> str:
    return f"""# Auto-generated by scripts/bootstrap_demo.py for compose.prod.yaml (gitignored)
POSTGRES_USER={ai_pg_user}
POSTGRES_PASSWORD={ai_pg_password}
POSTGRES_DB={ai_pg_db}
CAMPUSLY_AI_HOST_PORT={ai_port}
CAMPUSLY_AI_CORE_BASE_URL=http://cams-api:8000
CAMPUSLY_AI_MESSAGING_BASE_URL=http://messaging-api:8090
CAMPUSLY_AI_CORE_JWT_ISSUER={CORE_ISSUER}
CAMPUSLY_AI_CORE_PUB_DIR={core_pub_dir}
CAMPUSLY_AI_PRIVATE_KEY_FILE={ai_priv_file}
CAMPUSLY_AI_AI_JWT_KID={AI_TO_CORE_KID}
CAMPUSLY_AI_AI_JWT_ISSUER={AI_ISSUER}
CAMPUSLY_AI_LLM_BASE_URL={llm_base_url}
CAMPUSLY_AI_LLM_API_KEY={llm_api_key}
CAMPUSLY_AI_LLM_MODEL={llm_model}
"""


def _render_compose_cams_demo(
    *,
    core_port: int,
    core_db_port: int,
    core_redis_port: int,
    core_priv_key: Path,
    ai_pub_dir: Path,
) -> str:
    return f"""# Auto-generated by scripts/bootstrap_demo.py (gitignored)
services:
  db:
    ports:
      - "127.0.0.1:{core_db_port}:5432"

  redis:
    ports:
      - "127.0.0.1:{core_redis_port}:6379"

  backend:
    build: .
    image: cams-demo-backend:local
    ports:
      - "127.0.0.1:{core_port}:8000"
    environment:
      - ENVIRONMENT=local
      - MESSAGING_ENABLED=true
      - MESSAGING_ENGINE_HTTP_URL=http://messaging-api:8090
      - MESSAGING_SIGNING_KID={MESSAGING_KID}
      - MESSAGING_SIGNING_KEY_FILE=/run/secrets/messaging-signing.pem
      - AI_ENGINE_ENABLED=true
      - AI_ENGINE_HTTP_URL=http://ai-api:8095
      - AI_CORE_JWT_ISSUER={CORE_ISSUER}
      - AI_CORE_SIGNING_KID={CORE_TO_AI_KID}
      - AI_CORE_SIGNING_KEY_FILE=/run/secrets/ai-core-private.pem
      - AI_TOOLS_JWT_ISSUER={AI_ISSUER}
      - AI_TOOLS_PUBLIC_KEYS_DIR=/run/secrets/ai-tools-pub
      - NO_PROXY=localhost,127.0.0.1,db,redis,.local,messaging-api,ai-api,cams-api
      - no_proxy=localhost,127.0.0.1,db,redis,.local,messaging-api,ai-api,cams-api
    volumes:
      - ./.local/messaging/signing.pem:/run/secrets/messaging-signing.pem:ro
      - {core_priv_key}:/run/secrets/ai-core-private.pem:ro
      - {ai_pub_dir}:/run/secrets/ai-tools-pub:ro
    networks:
      cams_network: {{}}
      messaging_local_net:
        aliases:
          - cams-api
    command: >-
      sh -c "python -m app.migrations upgrade &&
      exec uvicorn app.main:app --host 0.0.0.0 --port 8000"

volumes:
  postgres_data:
    name: {CORE_PROJECT}_postgres_data
  redis_data:
    name: {CORE_PROJECT}_redis_data

networks:
  messaging_local_net:
    external: true
    name: campusly-messaging-cams-api
"""


def _render_compose_ai_demo(*, ai_db_port: int) -> str:
    return f"""# Auto-generated by scripts/bootstrap_demo.py (gitignored)
services:
  db:
    ports:
      - "127.0.0.1:{ai_db_port}:5432"

  api:
    environment:
      NO_PROXY: localhost,127.0.0.1,db,messaging-api,cams-api,ai-api
      no_proxy: localhost,127.0.0.1,db,messaging-api,cams-api,ai-api
    networks:
      default:
        aliases:
          - ai-api
      messaging_net:
        aliases:
          - ai-api

  worker:
    environment:
      NO_PROXY: localhost,127.0.0.1,db,messaging-api,cams-api,ai-api
      no_proxy: localhost,127.0.0.1,db,messaging-api,cams-api,ai-api
      CAMPUSLY_AI_F8_START_MODE: join_floor
      CAMPUSLY_AI_F8_LEASE_LIMIT: "10"
      CAMPUSLY_AI_F8_VISIBILITY_MS: "30000"
      CAMPUSLY_AI_POLL_INTERVAL_SECONDS: "1.5"
      CAMPUSLY_AI_COALESCE_COMPLETE_SECONDS: "0.8"
      CAMPUSLY_AI_COALESCE_SECONDS: "4.0"
      CAMPUSLY_AI_LEASE_SECONDS: "60"
      CAMPUSLY_AI_MAX_ATTEMPTS: "5"
      CAMPUSLY_AI_RECENT_MESSAGES: "30"
      CAMPUSLY_AI_RUN_WALL_CLOCK_SECONDS: "45"
      CAMPUSLY_AI_QUESTION_RUNS_PER_HOUR: "120"
    networks:
      default: {{}}
      messaging_net: {{}}

networks:
  messaging_net:
    external: true
    name: campusly-messaging-cams-api
"""


def _render_caddyfile(*, caddy_site: str, core_port: int) -> str:
    return f"""{caddy_site} {{
    encode gzip zstd

    # 1. Campusly Core REST API (keeps /api prefix)
    handle /api/* {{
        reverse_proxy 127.0.0.1:{core_port}
    }}

    # 2. Messaging Engine HTTP API (/messaging/v1/... -> /v1/...)
    handle_path /messaging/* {{
        reverse_proxy 127.0.0.1:28094
    }}

    # 3. Messaging Engine Edge WebSocket (/messaging-ws/v1/ws -> /v1/ws)
    handle_path /messaging-ws/* {{
        reverse_proxy 127.0.0.1:28096
    }}

    # 4. Built Campusly Frontend H5 SPA
    handle {{
        root * /srv/h5
        try_files {{path}} /index.html
        file_server
    }}
}}
"""


def _render_compose_caddy_demo(*, caddyfile: Path, h5_dist_dir: Path) -> str:
    return f"""# Auto-generated by scripts/bootstrap_demo.py (gitignored)
services:
  caddy:
    image: caddy:2
    restart: unless-stopped
    network_mode: host
    volumes:
      - {caddyfile}:/etc/caddy/Caddyfile:ro
      - {h5_dist_dir}:/srv/h5:ro
      - campusly_demo_caddy_data:/data
      - campusly_demo_caddy_config:/config

volumes:
  campusly_demo_caddy_data:
  campusly_demo_caddy_config:
"""


def _render_up_sh(
    *,
    ai_repo: Path,
    core_repo: Path,
    msg_repo: Path,
    fe_repo: Path,
    deploy_dir: Path,
    core_port: int,
    core_db_port: int,
    core_redis_port: int,
    ai_port: int,
    ai_db_port: int,
    cors_origins: str,
    public_origin: str | None,
) -> str:
    messaging_public_key = core_repo / ".local" / "messaging" / "public.json"
    marker_file = deploy_dir / MESSAGING_STARTED_MARKER
    fe_server_block = ""
    if public_origin:
        fe_server_block = f"""
echo "==> [4/4] Building Campusly-Frontend static H5 bundle and starting Caddy proxy..."
(
  cd "{fe_repo}"
  npm install
  npm run build:h5
)
docker compose -p campusly-demo-proxy \\
  -f "{deploy_dir / "compose.caddy-demo.yml"}" up -d --force-recreate
echo ""
echo "========================================================================"
echo "SERVER DEMO STACK IS LIVE AT: {public_origin}"
echo "Next step (seed/reset spotless demo database):"
echo "  bash \\"{deploy_dir / "reset-demo.sh"}\\" --mode daytime"
echo "========================================================================"
"""
    else:
        fe_server_block = f"""
echo "==> [4/4] Installing Frontend dependencies (if needed)..."
if [ ! -d "{fe_repo}/node_modules/markdown-it" ]; then
  (cd "{fe_repo}" && npm install)
fi
echo ""
echo "========================================================================"
echo "LOCAL DEMO BACKEND STACK IS LIVE!"
echo "  Core API       : http://127.0.0.1:{core_port}"
echo "  Messaging API  : http://127.0.0.1:28094"
echo "  AI Engine API  : http://127.0.0.1:{ai_port}"
echo "  Core Postgres  : 127.0.0.1:{core_db_port}"
echo "  Core Redis     : 127.0.0.1:{core_redis_port}"
echo ""
echo "Next steps:"
echo "  1. Seed spotless demo DB : bash \\"{deploy_dir / "reset-demo.sh"}\\""
echo "  2. Start Frontend H5 UI  : cd \\"{fe_repo}\\""
echo "     npm run dev:h5 -- --host 127.0.0.1 --port 5173 --strictPort"
echo "  3. Open in browser       : http://127.0.0.1:5173/"
echo "========================================================================"
"""

    return f"""#!/usr/bin/env bash
set -euo pipefail

echo "==> [0/4] Preflight: checking demo ports and existing Docker stacks..."
(
  cd "{ai_repo}"
  uv run python scripts/verify_demo_stack.py --preflight \\
    --core-port {core_port} \\
    --core-db-port {core_db_port} \\
    --core-redis-port {core_redis_port} \\
    --ai-port {ai_port} \\
    --ai-db-port {ai_db_port} \\
    --messaging-public-key "{messaging_public_key}"
)

echo "==> [1/4] Starting campusly-messaging-engine (Schema v6 / F8)..."
(
  cd "{msg_repo}"
  CORS_ALLOWED_ORIGINS="{cors_origins}" \\
  WS_ALLOWED_ORIGINS="{cors_origins}" \\
  scripts/local_cams_up.sh --public-keys "{messaging_public_key}"
)
touch "{marker_file}"

echo "==> [2/4] Starting Campusly-Core (db, redis, backend on 127.0.0.1:{core_port})..."
(
  cd "{core_repo}"
  docker compose -p {CORE_PROJECT} \\
    -f docker-compose.yml \\
    -f "{deploy_dir / "compose.cams-demo.yml"}" \\
    up -d --build db redis backend
)

echo "    Waiting for Campusly-Core health..."
for _ in $(seq 1 45); do
  if curl -fsS --max-time 2 "http://127.0.0.1:{core_port}/docs" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS --max-time 3 "http://127.0.0.1:{core_port}/docs" >/dev/null

echo "==> [3/4] Starting campusly-ai-engine production stack (db, migrate, api, worker)..."
(
  cd "{ai_repo}"
  docker compose -p {AI_PROJECT} \\
    --env-file "{deploy_dir / "ai-prod.env"}" \\
    -f compose.prod.yaml \\
    -f "{deploy_dir / "compose.ai-demo.yml"}" \\
    up -d --build
)

echo "    Waiting for campusly-ai-engine /readyz..."
for _ in $(seq 1 45); do
  if curl -fsS --max-time 2 "http://127.0.0.1:{ai_port}/readyz" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS --max-time 3 "http://127.0.0.1:{ai_port}/readyz" && echo ""

echo "==> Verifying live demo stack..."
(
  cd "{ai_repo}"
  uv run python scripts/verify_demo_stack.py \\
    --core-port {core_port} \\
    --core-db-port {core_db_port} \\
    --core-redis-port {core_redis_port} \\
    --ai-port {ai_port} \\
    --ai-db-port {ai_db_port}
)
{fe_server_block}"""


def _render_down_sh(*, ai_repo: Path, core_repo: Path, msg_repo: Path, deploy_dir: Path) -> str:
    marker_file = deploy_dir / MESSAGING_STARTED_MARKER
    return f"""#!/usr/bin/env bash
set -euo pipefail

if [ -f "{deploy_dir / "compose.caddy-demo.yml"}" ]; then
  docker compose -p campusly-demo-proxy -f "{deploy_dir / "compose.caddy-demo.yml"}" down || true
fi
(
  cd "{ai_repo}"
  docker compose -p {AI_PROJECT} \\
    --env-file "{deploy_dir / "ai-prod.env"}" \\
    -f compose.prod.yaml \\
    -f "{deploy_dir / "compose.ai-demo.yml"}" \\
    down || true
)
(
  cd "{core_repo}"
  docker compose -p {CORE_PROJECT} \\
    -f docker-compose.yml \\
    -f "{deploy_dir / "compose.cams-demo.yml"}" \\
    down || true
)
if [ -f "{marker_file}" ]; then
  (
    cd "{msg_repo}"
    scripts/local_cams_down.sh || true
  )
  rm -f "{marker_file}"
else
  echo "Skipping messaging stack teardown (not started by bootstrap)."
fi
echo "Stopped all Campusly demo stack containers started by bootstrap."
"""


def _render_reset_demo_sh(
    *,
    ai_repo: Path,
    core_port: int,
    core_redis_port: int,
    cams_db_url: str,
    ai_db_url: str,
) -> str:
    return f"""#!/usr/bin/env bash
# Wipe & deterministically re-seed the spotless Campusly AI Engine demo database.
# Pass extra flags to seed_demo.py, e.g.:
#   bash .local/demo-deploy/reset-demo.sh --mode daytime --demo-date 2026-12-24
set -euo pipefail

cd "{ai_repo}"
NO_PROXY=localhost,127.0.0.1 uv run python scripts/seed_demo.py \\
  --reset \\
  --cams-api-url "http://127.0.0.1:{core_port}/api" \\
  --cams-db-url "{cams_db_url}" \\
  --ai-db-url "{ai_db_url}" \\
  --messaging-db-container "{MESSAGING_PROJECT}-db-1" \\
  --redis-url "redis://127.0.0.1:{core_redis_port}/0" \\
  "$@"
"""


def _parse_args() -> argparse.Namespace:
    ai_repo_default = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description=(
            "Generate fresh Ed25519 keys, random local/server .env files, and Docker/Caddy "
            "deployment scripts so any teammate or cloud server can reproduce the full live demo."
        )
    )
    parser.add_argument(
        "--workspace",
        default=str(ai_repo_default.parent),
        help="Parent folder holding the 4 sibling repositories.",
    )
    parser.add_argument("--core-repo", default=None, help="Explicit path to Campusly-Core / CAMS.")
    parser.add_argument(
        "--messaging-repo", default=None, help="Explicit path to campusly-messaging-engine."
    )
    parser.add_argument(
        "--frontend-repo", default=None, help="Explicit path to Campusly-Frontend / cams-h5."
    )
    parser.add_argument(
        "--public-url",
        default=None,
        help=(
            "Public server URL for single-origin Caddy deployment "
            "(e.g. https://demo.example.com or http://203.0.113.10). "
            "Omit for local laptop mode (http://127.0.0.1:5173)."
        ),
    )
    parser.add_argument(
        "--core-port",
        type=int,
        default=DEFAULT_CORE_PORT,
        help=f"Loopback host port for Campusly-Core backend (default: {DEFAULT_CORE_PORT}).",
    )
    parser.add_argument(
        "--core-db-port",
        type=int,
        default=DEFAULT_CORE_DB_PORT,
        help=(
            "Loopback host port for the demo Core PostgreSQL container "
            f"(default: {DEFAULT_CORE_DB_PORT})."
        ),
    )
    parser.add_argument(
        "--core-redis-port",
        type=int,
        default=DEFAULT_CORE_REDIS_PORT,
        help=(
            "Loopback host port for the demo Core Redis container "
            f"(default: {DEFAULT_CORE_REDIS_PORT})."
        ),
    )
    parser.add_argument(
        "--ai-port",
        type=int,
        default=DEFAULT_AI_PORT,
        help=f"Loopback host port for the AI Engine API (default: {DEFAULT_AI_PORT}).",
    )
    parser.add_argument(
        "--ai-db-port",
        type=int,
        default=DEFAULT_AI_DB_PORT,
        help=(
            "Loopback host port for the AI Engine PostgreSQL container "
            f"(default: {DEFAULT_AI_DB_PORT})."
        ),
    )
    parser.add_argument(
        "--llm-api-key",
        default=os.environ.get("CAMPUSLY_AI_LLM_API_KEY"),
        help="Real LLM API key (or set CAMPUSLY_AI_LLM_API_KEY env var).",
    )
    parser.add_argument(
        "--llm-base-url",
        default=os.environ.get(
            "CAMPUSLY_AI_LLM_BASE_URL", "https://opencode.ai/inference/go/openai/v1"
        ),
        help="OpenAI-compatible LLM base URL.",
    )
    parser.add_argument(
        "--llm-model",
        default=os.environ.get("CAMPUSLY_AI_LLM_MODEL", "deepseek-v4.1-flash"),
        help="LLM model name (default: deepseek-v4.1-flash).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing .env files (by default existing .env files are preserved).",
    )
    parser.add_argument(
        "--rotate-keys",
        action="store_true",
        help="Regenerate Ed25519 keypairs even if keys already exist.",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    workspace = Path(args.workspace).expanduser().resolve()
    ai_repo = Path(__file__).resolve().parents[1]
    core_repo = _resolve_repo_dir(workspace, args.core_repo, ("Campusly-Core", "CAMS"))
    msg_repo = _resolve_repo_dir(
        workspace, args.messaging_repo, ("campusly-messaging-engine", "campusly-messaging")
    )
    fe_repo = _resolve_repo_dir(workspace, args.frontend_repo, ("Campusly-Frontend", "cams-h5"))

    llm_api_key = (
        args.llm_api_key or _read_dotenv_value(ai_repo / ".env", "CAMPUSLY_AI_LLM_API_KEY") or ""
    ).strip()
    if not llm_api_key:
        raise SystemExit(
            "error: missing LLM API key. Pass --llm-api-key <key> or set "
            "CAMPUSLY_AI_LLM_API_KEY=<key> in your environment."
        )

    public_origin, ws_origin, caddy_site = _parse_public_url(args.public_url)

    # 1. Generate all 3 Ed25519 keypairs into gitignored `.local/` directories
    msg_priv = core_repo / ".local" / "messaging" / "signing.pem"
    msg_pub_json = core_repo / ".local" / "messaging" / "public.json"
    core_priv = ai_repo / ".local" / "keys" / "core-private.pem"
    core_pub_dir = ai_repo / ".local" / "keys" / "core-pub"
    core_pub_pem = core_pub_dir / f"{CORE_TO_AI_KID}.pem"
    ai_priv = ai_repo / ".local" / "keys" / "ai-private.pem"
    ai_pub_dir = ai_repo / ".local" / "keys" / "ai-pub"
    ai_pub_pem = ai_pub_dir / f"{AI_TO_CORE_KID}.pem"

    _generate_messaging_keypair(msg_priv, msg_pub_json, kid=MESSAGING_KID, rotate=args.rotate_keys)
    _generate_ed25519_pem_pair(core_priv, core_pub_pem, rotate=args.rotate_keys)
    _generate_ed25519_pem_pair(ai_priv, ai_pub_pem, rotate=args.rotate_keys)

    # 2. Resolve DB credentials (reuse existing Core .env credentials if preserving it)
    core_env_path = core_repo / ".env"
    if core_env_path.exists() and not args.force:
        pg_user = _read_dotenv_value(core_env_path, "POSTGRES_USER") or "campusly_core"
        pg_password = _read_dotenv_value(core_env_path, "POSTGRES_PASSWORD") or secrets.token_hex(
            16
        )
        pg_db = _read_dotenv_value(core_env_path, "POSTGRES_DB") or "camps_db"
        print(f"[env] Preserving existing {core_env_path} (pass --force to overwrite).")
    else:
        pg_user = "campusly_core"
        pg_password = secrets.token_hex(16)
        pg_db = "camps_db"
        if public_origin and ws_origin:
            allowed_origins = f"{public_origin},http://127.0.0.1:5173,http://localhost:5173"
            msg_pub_http = f"{public_origin}/messaging"
            msg_pub_ws = f"{ws_origin}/messaging-ws/v1/ws"
        else:
            allowed_origins = (
                f"http://127.0.0.1:5173,http://localhost:5173,http://127.0.0.1:{args.core_port}"
            )
            msg_pub_http = "http://127.0.0.1:28094"
            msg_pub_ws = "ws://127.0.0.1:28096/v1/ws"

        _write_secure(
            core_env_path,
            _render_core_env(
                pg_user=pg_user,
                pg_password=pg_password,
                pg_db=pg_db,
                secret_key=secrets.token_urlsafe(32),
                allowed_origins=allowed_origins,
                messaging_public_http=msg_pub_http,
                messaging_public_ws=msg_pub_ws,
            ),
            0o600,
        )
        print(f"[env] Wrote {core_env_path}")

    # 3. AI Engine host `.env` & production container `ai-prod.env`
    deploy_dir = ai_repo / ".local" / "demo-deploy"
    deploy_dir.mkdir(parents=True, exist_ok=True)
    ai_prod_env_path = deploy_dir / "ai-prod.env"
    ai_env_path = ai_repo / ".env"

    if ai_prod_env_path.exists() and not args.force:
        ai_pg_user = _read_dotenv_value(ai_prod_env_path, "POSTGRES_USER") or "campusly_ai"
        ai_pg_password = _read_dotenv_value(ai_prod_env_path, "POSTGRES_PASSWORD") or (
            secrets.token_hex(16)
        )
        ai_pg_db = _read_dotenv_value(ai_prod_env_path, "POSTGRES_DB") or "campusly_ai"
    else:
        ai_pg_user = "campusly_ai"
        ai_pg_password = secrets.token_hex(16)
        ai_pg_db = "campusly_ai"

    _write_secure(
        ai_prod_env_path,
        _render_ai_prod_env(
            ai_pg_user=ai_pg_user,
            ai_pg_password=ai_pg_password,
            ai_pg_db=ai_pg_db,
            core_pub_dir=core_pub_dir,
            ai_priv_file=ai_priv,
            ai_port=args.ai_port,
            llm_base_url=args.llm_base_url,
            llm_api_key=llm_api_key,
            llm_model=args.llm_model,
        ),
        0o600,
    )
    print(f"[env] Wrote {ai_prod_env_path}")

    if not ai_env_path.exists() or args.force:
        _write_secure(
            ai_env_path,
            _render_ai_host_env(
                ai_pg_user=ai_pg_user,
                ai_pg_password=ai_pg_password,
                ai_pg_db=ai_pg_db,
                ai_db_port=args.ai_db_port,
                core_port=args.core_port,
                llm_base_url=args.llm_base_url,
                llm_api_key=llm_api_key,
                llm_model=args.llm_model,
            ),
            0o600,
        )
        print(f"[env] Wrote {ai_env_path}")
    else:
        print(f"[env] Preserving existing {ai_env_path} (pass --force to overwrite).")

    # 4. Frontend `.env.*.local`
    fe_api_base = "/api" if public_origin else f"http://127.0.0.1:{args.core_port}/api"
    fe_env_body = (
        "# Auto-generated by campusly-ai-engine/scripts/bootstrap_demo.py (gitignored)\n"
        "VITE_CHAT_DATA_SOURCE=api\n"
        f"VITE_API_BASE_URL={fe_api_base}\n"
    )
    for fname in (".env.development.local", ".env.production.local"):
        fe_env_file = fe_repo / fname
        if not fe_env_file.exists() or args.force or public_origin:
            _write_secure(fe_env_file, fe_env_body, 0o644)
            print(f"[env] Wrote {fe_env_file}")

    # 5. Docker Compose overrides, Caddy proxy (server mode), and 1-command helper scripts
    _write_secure(
        deploy_dir / "compose.cams-demo.yml",
        _render_compose_cams_demo(
            core_port=args.core_port,
            core_db_port=args.core_db_port,
            core_redis_port=args.core_redis_port,
            core_priv_key=core_priv,
            ai_pub_dir=ai_pub_dir,
        ),
        0o644,
    )
    _write_secure(
        deploy_dir / "compose.ai-demo.yml",
        _render_compose_ai_demo(ai_db_port=args.ai_db_port),
        0o644,
    )

    if public_origin and caddy_site:
        caddyfile = deploy_dir / "Caddyfile"
        _write_secure(
            caddyfile,
            _render_caddyfile(caddy_site=caddy_site, core_port=args.core_port),
            0o644,
        )
        _write_secure(
            deploy_dir / "compose.caddy-demo.yml",
            _render_compose_caddy_demo(
                caddyfile=caddyfile,
                h5_dist_dir=fe_repo / "dist" / "build" / "h5",
            ),
            0o644,
        )
        print(f"[proxy] Wrote server Caddyfile & compose.caddy-demo.yml for {public_origin}")

    cors_origins = (
        f"{public_origin},http://127.0.0.1:5173,http://localhost:5173"
        if public_origin
        else "http://127.0.0.1:5173,http://localhost:5173"
    )
    _write_secure(
        deploy_dir / "up.sh",
        _render_up_sh(
            ai_repo=ai_repo,
            core_repo=core_repo,
            msg_repo=msg_repo,
            fe_repo=fe_repo,
            deploy_dir=deploy_dir,
            core_port=args.core_port,
            core_db_port=args.core_db_port,
            core_redis_port=args.core_redis_port,
            ai_port=args.ai_port,
            ai_db_port=args.ai_db_port,
            cors_origins=cors_origins,
            public_origin=public_origin,
        ),
        0o755,
    )
    _write_secure(
        deploy_dir / "down.sh",
        _render_down_sh(
            ai_repo=ai_repo,
            core_repo=core_repo,
            msg_repo=msg_repo,
            deploy_dir=deploy_dir,
        ),
        0o755,
    )

    cams_db_url = f"postgresql://{pg_user}:{pg_password}@127.0.0.1:{args.core_db_port}/{pg_db}"
    ai_db_url = f"postgresql://{ai_pg_user}:{ai_pg_password}@127.0.0.1:{args.ai_db_port}/{ai_pg_db}"
    _write_secure(
        deploy_dir / "reset-demo.sh",
        _render_reset_demo_sh(
            ai_repo=ai_repo,
            core_port=args.core_port,
            core_redis_port=args.core_redis_port,
            cams_db_url=cams_db_url,
            ai_db_url=ai_db_url,
        ),
        0o700,
    )

    print("\n" + "=" * 72)
    print("BOOTSTRAP COMPLETE — ZERO SECRETS COMMITTED TO GIT")
    print("=" * 72)
    print(
        f"Mode          : {'SERVER (' + public_origin + ')' if public_origin else 'LOCAL LAPTOP'}"
    )
    print(
        f"Host ports    : core={args.core_port} core-db={args.core_db_port} "
        f"core-redis={args.core_redis_port} ai={args.ai_port} ai-db={args.ai_db_port}"
    )
    print(f"Deploy bundle : {deploy_dir}")
    print("Start stack   : bash .local/demo-deploy/up.sh")
    print(
        "Reset/seed DB : bash .local/demo-deploy/reset-demo.sh"
        + (" --mode daytime" if public_origin else "")
    )
    print("Stop stack    : bash .local/demo-deploy/down.sh")
    print("=" * 72)


if __name__ == "__main__":
    main()
