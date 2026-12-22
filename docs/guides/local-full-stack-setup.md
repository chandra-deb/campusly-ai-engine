# Local Full-Stack Setup & Run Guide (All 4 Repositories)

This guide walks you through cloning, configuring, provisioning, and running the complete **Campusly Group AI Assistant** stack on a new machine from scratch:

1. **`campusly-messaging`** — Go Messaging Engine (Schema v6 / F8 durable event consumption + WebSocket live edge)
2. **`CAMS`** — Campusly Core API (auth, users, `/api/messaging/*`, Ed25519 human/service token issuer)
3. **`campusly-ai-engine`** — Python AI Engine (`demo-core` AI-tools stub, Core→AI API, F8 durable consumer & DeepSeek worker)
4. **`cams-h5`** — Vue/uni-app H5 frontend (live API + WebSocket chat with rich assistant reply cards)

---

## 0. Before Switching Machines: Push Checklist (Run on Your Original Machine)

Before cloning on a new device, make sure the required branches are pushed to GitHub:

| Repository | Local Directory | Branch to Use | Notes |
| --- | --- | --- | --- |
| `campusly-messaging-engine` | `campusly-messaging` | `main` (at/after tag `f8-verified`, commit `f8afdf5`) | Must include Schema v6 / F8 (`/v1/subscriptions*`) |
| `CAMS` | `CAMS` | `grp-core-assistant` (at/after `d843b07`) | Includes `docker-compose.messaging.yml`, keyring CLI, and messaging migrations |
| `campusly-ai-engine` | `campusly-ai-engine` | `grp-ai-engine` (at/after `51e2450`) | Commit/push any local WIP edits you want on the new machine |
| `cams-h5` | `cams-h5` | `grp-h5-assistant` (at/after `a1c8927`) | Includes live `message.metadata` parsing and `@assistant` agent mentions |

Quick push check on your original machine:

```bash
for repo in campusly-messaging CAMS campusly-ai-engine cams-h5; do
  echo "=== $repo ==="
  git -C ~/Projects/$repo status -sb
done
```

---

## 1. Prerequisites on the New Machine

Install the following before starting:

- **Git** (configured with SSH or HTTPS access to `github.com/chandra-deb/*`)
- **Docker Engine + Docker Compose v2** (`docker compose version`)
- **Go 1.25+** (`go version`) — needed by `campusly-messaging/scripts/local_cams_up.sh` to build the static Linux binary `.local/image/messaging` (`CGO_ENABLED=0 GOOS=linux`, which also cross-compiles cleanly on macOS)
- **Python 3.12 or 3.13** (`campusly-ai-engine` requires `>=3.12,<3.14`) and **`uv`** (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- **Node.js 20+ & npm** (`node -v`, `npm -v`) — for `cams-h5`
- **Standard CLI utilities**: `curl`, `openssl`, `python3`
- **LLM API key**: OpenCode Go API key (for `deepseek-v4.1-flash` via `https://opencode.ai/inference/go/openai/v1`), or any OpenAI-compatible provider key

---

## 2. Architecture, Trust Keys & Port Map

### Services & Ports

| Service | Host Address | Where It Runs | Purpose |
| --- | --- | --- | --- |
| **`cams-h5` (Vite H5)** | `http://127.0.0.1:5173` | Host (`npm run dev:h5`) | Browser UI (live API + WS mode) |
| **`CAMS` Core API** | `http://127.0.0.1:8000` | Docker (`CAMS`) | Login, users, `/api/messaging/*`, Swagger `/docs` |
| `CAMS` Postgres / Redis | `127.0.0.1:5432` / `6379` | Docker (`CAMS`) | CAMS database (`camps_db`) & Redis |
| **`campusly-messaging` API** | `http://127.0.0.1:28094` | Docker (`campusly-messaging-cams-local`) | Schema v6 HTTP API + F8 `/v1/subscriptions*` |
| `campusly-messaging` Worker ops | `http://127.0.0.1:28095` | Docker (`campusly-messaging-cams-local`) | Outbox worker `/readyz` & `/metrics` |
| **`campusly-messaging` WS Edge** | `ws://127.0.0.1:28096/v1/ws` | Docker (`campusly-messaging-cams-local`) | Real-time WebSocket stream for H5 |
| `campusly-messaging` Edge ops | `http://127.0.0.1:28097` | Docker (`campusly-messaging-cams-local`) | Edge `/readyz` & `/metrics` |
| **`campusly-ai-engine` Postgres** | `127.0.0.1:55432` | Docker (`campusly-ai-engine`) | Engine DB (`campusly_ai` + `campusly_ai_test`) |
| **`campusly-ai-engine` API** | `http://127.0.0.1:8095` | Host (`python -m campusly_ai api`) | Core→AI internal API (`PUT/DELETE /v1/groups/{id}`) |
| **`campusly-ai-engine` Demo Core** | `http://127.0.0.1:8096` | Host (`python -m campusly_ai demo-core`) | Local `/ai-tools/v1/*` stub with seeded activities |
| **`campusly-ai-engine` Worker** | *(no listening port)* | Host (`python -m campusly_ai worker`) | F8 durable consumer + run queue + DeepSeek calls |

### How the 3 Ed25519 Keypairs Fit Together

1. **Messaging Signing Key (`kid: local-cams-k1`)**
   - Private key: `CAMS/.local/messaging/signing.pem` (`0600`)
   - Public keyring: `CAMS/.local/messaging/public.json` (`0644`, standard Base64 raw 32-byte pubkey)
   - Used by:
     - **`campusly-messaging`** mounts `public.json` (verifies `messaging+jwt` tokens from humans, services, and agents).
     - **`CAMS`** mounts `signing.pem` read-only at `/run/secrets/messaging-signing.pem` to mint `human` and `service` tokens.
     - **`campusly-ai-engine` worker** reads `signing.pem` via `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` to mint local `kind=agent` tokens (`events:consume history send members:read`) until CAMS implements `mint_agent_token` in M3.
2. **Core → AI Key (`kid: core-local-k1`)**
   - Private key: `campusly-ai-engine/.local/keys/core-private.pem` (used by local provisioning script)
   - Public key: `campusly-ai-engine/.local/keys/core-pub/core-local-k1.pem` (loaded by `campusly-ai-engine api` to verify `PUT/DELETE /v1/groups/{id}`)
3. **AI → Core Key (`kid: ai-local-k1`)**
   - Private key: `campusly-ai-engine/.local/keys/ai-private.pem` (used by `campusly-ai-engine worker` to sign `/ai-tools/v1/*` calls)
   - Public key: `campusly-ai-engine/.local/keys/ai-public.pem` (for future real Core verification)

---

## 3. Step 1 — Clone All 4 Repositories Side-by-Side

Keeping all four repositories under one parent folder (for example `~/Projects`) lets the default relative paths work cleanly:

```bash
export WORKSPACE="$HOME/Projects"
mkdir -p "$WORKSPACE"
cd "$WORKSPACE"

# 1. Messaging Engine (Schema v6 / F8 on main)
git clone git@github.com:chandra-deb/campusly-messaging-engine.git campusly-messaging

# 2. CAMS Core backend
git clone -b grp-core-assistant git@github.com:chandra-deb/Campusly-Core.git CAMS

# 3. Campusly AI Engine
git clone -b grp-ai-engine git@github.com:chandra-deb/campusly-ai-engine.git campusly-ai-engine

# 4. CAMS H5 Frontend
git clone -b grp-h5-assistant git@github.com:chandra-deb/Campusly-Frontend.git cams-h5
```

> **Using HTTPS instead of SSH?** Replace `git@github.com:chandra-deb/` with `https://github.com/chandra-deb/`.
>
> **Verify `campusly-messaging` has F8:**
> ```bash
> git -C "$WORKSPACE/campusly-messaging" log -n 1 --oneline
> # Should be at or after: f8afdf5 Merge F8: Schema v6 durable member-scoped event consumption
> ```

---

## 4. Step 2 — Configure `CAMS` & Generate Messaging Signing Keys

### 4.1 Create `CAMS/.env`

```bash
cd "$WORKSPACE/CAMS"
cp .env.example .env
```

Edit `CAMS/.env` and verify these values:

```env
# Database (used by docker-compose.yml)
POSTGRES_USER=chandra
POSTGRES_PASSWORD=localdevpassword
POSTGRES_DB=camps_db
POSTGRES_HOST=localhost
POSTGRES_PORT=5432

# Docker image registry mirror:
# Leave BLANK outside China to use standard Docker Hub; keep docker.1ms.run/ if inside China.
REGISTRY=

# Allow newly registered local test accounts to log in immediately without email verification
REQUIRE_EMAIL_VERIFICATION_FOR_LOGIN=False
SEND_VERIFICATION_EMAIL_ON_REGISTER=False

# CORS allowlist (must allow the Vite H5 origin)
ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8000,http://127.0.0.1:5173,http://localhost:5173

# Messaging key binding (must match the keyring generated below)
MESSAGING_SIGNING_KID=local-cams-k1
MESSAGING_SIGNING_KEY_HOST_PATH=./.local/messaging/signing.pem
```

> **Watch out for `MESSAGING_SIGNING_KID` / `MESSAGING_SIGNING_KEY_HOST_PATH`:**
> `CAMS/docker-compose.messaging.yml` interpolates both from `CAMS/.env` (falling back to `local-cams-k1` and `./.local/messaging/signing.pem`). Make sure the `kid` and file path in `CAMS/.env`, `campusly-messaging`'s `public.json`, and `campusly-ai-engine/.env` all match `local-cams-k1`.

### 4.2 Generate the Ed25519 Keypair (`signing.pem` + `public.json`)

Build the CAMS backend image once and run its keyring generator (no host Python virtualenv required for CAMS):

```bash
cd "$WORKSPACE/CAMS"
mkdir -p .local/messaging

docker compose -f docker-compose.yml -f docker-compose.override.yml build backend

docker compose -f docker-compose.yml -f docker-compose.override.yml run --rm --no-deps backend \
  python -m app.messaging.keyring generate \
  --kid local-cams-k1 \
  --private-out /app/.local/messaging/signing.pem \
  --public-json /app/.local/messaging/public.json
```

Verify both files exist with proper permissions:

```bash
ls -la "$WORKSPACE/CAMS/.local/messaging"
# signing.pem  (-rw------- / 0600)
# public.json  (-rw-r--r-- / 0644)
```

---

## 5. Step 3 — Build & Start `campusly-messaging` (Schema v6 / F8)

> **Startup order matters:** Always start `campusly-messaging` **before** `CAMS`, because `campusly-messaging` creates the shared Docker bridge network `campusly-messaging-cams-api` that `CAMS/docker-compose.messaging.yml` attaches to.

```bash
cd "$WORKSPACE/campusly-messaging"

# If Go 1.25 is only in your Go toolchain cache and not on PATH:
# export PATH="$HOME/go/pkg/mod/golang.org/toolchain@v0.0.1-go1.25.0.linux-amd64/bin:$PATH"

scripts/local_cams_up.sh \
  --rebuild \
  --public-keys "$WORKSPACE/CAMS/.local/messaging/public.json"
```

What this script does automatically:

1. Compiles `.local/image/messaging` (`CGO_ENABLED=0 GOOS=linux go build -trimpath -o .local/image/messaging ./cmd/messaging`).
2. Creates `.local/cams-local/dev.env` (`0600`) with random Postgres & Redis passwords (reused on subsequent runs).
3. Runs Compose project `campusly-messaging-cams-local` (`db`, `redis`, `migrate` applying Schema v6, `api`, `worker`, `edge`).
4. Waits until `/readyz` returns `200 OK` on ports `28094` (API), `28095` (Worker ops), and `28097` (Edge ops).

Verify:

```bash
curl -fsS http://127.0.0.1:28094/readyz && echo ""
```

---

## 6. Step 4 — Start `CAMS` Core API & Create Local Test Accounts

### 6.1 Start CAMS (`db`, `redis`, `backend`)

```bash
cd "$WORKSPACE/CAMS"

docker compose \
  -f docker-compose.yml \
  -f docker-compose.override.yml \
  -f docker-compose.messaging.yml \
  up --build -d db redis backend
```

> Starting `db redis backend` runs Alembic migrations automatically on startup (`python -m app.migrations upgrade`) and launches Uvicorn on `http://127.0.0.1:8000` with `MESSAGING_ENABLED=true` connected to Messaging at `http://messaging-api:8090`.

Wait a few seconds, then verify:

```bash
curl -fsSI http://127.0.0.1:8000/docs | head -n 5
```

### 6.2 Register Local Test Accounts (Fresh Database)

If this is a brand-new CAMS database, register one **leader** account and one or more **student** accounts via `/api/auth/register` (default university domain is `@nuist.edu.cn`, password requires 8–72 chars with at least 1 letter and 1 digit, valid departments: `CST`, `IET`, `AI`, `EIE`, `OTHERS`):

```bash
# 1. Register a Leader account
curl -fsS -X POST http://127.0.0.1:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{
    "email": "leader@nuist.edu.cn",
    "password": "Password123!",
    "name": "Demo Leader",
    "student_id": "20260001",
    "department": "CST",
    "year": 3
  }' && echo ""

# 2. Register a Student account
curl -fsS -X POST http://127.0.0.1:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{
    "email": "student@nuist.edu.cn",
    "password": "Password123!",
    "name": "Demo Student",
    "student_id": "20260002",
    "department": "CST",
    "year": 2
  }' && echo ""
```

List the active user UUIDs (you'll use these in Step 7):

```bash
cd "$WORKSPACE/CAMS"
docker compose exec -T db sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT id, name, email FROM users WHERE is_active = true ORDER BY created_at ASC;"'
```

---

## 7. Step 5 — Set Up `campusly-ai-engine` (DB, Migrations, Keys & `.env`)

### 7.1 Install Dependencies, Start Postgres & Run Migrations

```bash
cd "$WORKSPACE/campusly-ai-engine"

# Install Python 3.12/3.13 deps via uv
uv sync

# Start dedicated AI Engine PostgreSQL (127.0.0.1:55432)
docker compose up -d --wait db

# Apply Alembic migrations
uv run alembic upgrade head
```

> If your machine only has Python 3.14 installed, pin 3.12 with `uv python install 3.12 && uv sync --python 3.12`.

### 7.2 Generate Core↔AI Ed25519 Keypairs

```bash
cd "$WORKSPACE/campusly-ai-engine"
mkdir -p .local/keys/core-pub

uv run python - <<'PY'
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

base = Path(".local/keys")
for name, priv_out, pub_out in [
    ("ai", base / "ai-private.pem", base / "ai-public.pem"),
    ("core", base / "core-private.pem", base / "core-pub" / "core-local-k1.pem"),
]:
    if priv_out.exists():
        print(f"{name} key already exists — skipping")
        continue
    key = Ed25519PrivateKey.generate()
    priv_out.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    priv_out.chmod(0o600)
    pub_out.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    print(f"Generated {name} keypair: {priv_out} / {pub_out}")
PY
```

### 7.3 Create `campusly-ai-engine/.env`

```bash
cd "$WORKSPACE/campusly-ai-engine"
cp .env.example .env
```

Edit `campusly-ai-engine/.env` so it contains your LLM API key and enables the local dev Messaging agent credential minter (pointing to the `signing.pem` generated in Step 2):

```env
# Database (matches compose.yaml)
CAMPUSLY_AI_DATABASE_URL=postgresql+asyncpg://campusly_ai:campusly_ai@127.0.0.1:55432/campusly_ai

# Downstream services
CAMPUSLY_AI_CORE_BASE_URL=http://127.0.0.1:8096
CAMPUSLY_AI_MESSAGING_BASE_URL=http://127.0.0.1:28094

# Core -> AI Ed25519 verification keys (<kid>.pem files)
CAMPUSLY_AI_CORE_JWT_ISSUER=campusly-core
CAMPUSLY_AI_CORE_JWT_PUBLIC_KEYS_DIR=./.local/keys/core-pub

# AI -> Core Ed25519 signing key
CAMPUSLY_AI_AI_JWT_PRIVATE_KEY_PATH=./.local/keys/ai-private.pem
CAMPUSLY_AI_AI_JWT_KID=ai-local-k1
CAMPUSLY_AI_AI_JWT_ISSUER=campusly-ai

# OpenCode Go -> DeepSeek V4.1 Flash (replace with your real API key)
CAMPUSLY_AI_LLM_BASE_URL=https://opencode.ai/inference/go/openai/v1
CAMPUSLY_AI_LLM_API_KEY=<YOUR_OPENCODE_GO_API_KEY>
CAMPUSLY_AI_LLM_MODEL=deepseek-v4.1-flash

# Intake transport: Messaging Schema v6 F8 durable subscriptions
CAMPUSLY_AI_INTAKE_TRANSPORT=f8
CAMPUSLY_AI_F8_START_MODE=join_floor
CAMPUSLY_AI_F8_LEASE_LIMIT=10
CAMPUSLY_AI_F8_VISIBILITY_MS=30000
CAMPUSLY_AI_POLL_INTERVAL_SECONDS=1.5

# FastAPI listen port
CAMPUSLY_AI_PORT=8095

# Local dev Ed25519 agent credential minter (required until CAMS implements mint_agent_token)
CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH=../CAMS/.local/messaging/signing.pem
CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KID=local-cams-k1
CAMPUSLY_AI_DEV_MESSAGING_APP_ID=campusly
CAMPUSLY_AI_DEV_MESSAGING_ISSUER=campusly-core-local
```

> **Optional check:** Verify the AI Engine automated tests pass before running live services:
> ```bash
> uv run pytest -v
> CAMPUSLY_AI_LIVE_LLM=1 uv run pytest tests/agents/test_gateway.py -m live -v
> ```

---

## 8. Step 6 — Start `demo-core` & `api`, Then Provision the Live Demo Groups

Start `demo-core` (Terminal 1) and `api` (Terminal 2):

```bash
# Terminal 1 — Demo Core AI-tools stub (port 8096)
cd "$WORKSPACE/campusly-ai-engine"
uv run python -m campusly_ai demo-core --port 8096 --config .local/demo-core.json
```

```bash
# Terminal 2 — AI Engine internal API (port 8095)
cd "$WORKSPACE/campusly-ai-engine"
uv run python -m campusly_ai api
```

> `--config .local/demo-core.json` is optional on first boot (if the file does not exist yet, `demo-core` starts empty and accepts `POST /demo/groups`). The provisioning script below populates `demo-core` live **and** writes `.local/demo-core.json` so restarting `demo-core` later automatically reloads your groups and user display names.

### Provision Two Live Groups (`Code Sprint 2026` & `CESS Members`)

Set `LEADER_EMAIL` to your leader account's email (defaults to `leader@nuist.edu.cn`; every other active non-system user in CAMS is automatically added as a student member!) and run the idempotent provisioning script:

```bash
cd "$WORKSPACE/campusly-ai-engine"
LEADER_EMAIL="leader@nuist.edu.cn" uv run python - <<'PY'
import json, os, subprocess, uuid
from datetime import UTC, datetime
from pathlib import Path
import httpx, jwt
from campusly_ai.auth.ai_tokens import load_ed25519_private_key
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.auth.dev_messaging_tokens import DevMessagingTokenMinter

CAMS_DIR = Path("../CAMS").resolve()
LEADER_EMAIL = os.environ.get("LEADER_EMAIL", "leader@nuist.edu.cn").strip().lower()
AGENT_SUB = "org-cess-assistant"

# 1. Fetch active users from CAMS Postgres
rows_raw = subprocess.check_output(
    [
        "docker", "compose", "exec", "-T", "db", "sh", "-c",
        'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F "|"',
    ],
    cwd=CAMS_DIR,
    input=(
        "SELECT id, email, name FROM users "
        "WHERE is_active = true AND email NOT LIKE '%@cli.internal' "
        "ORDER BY created_at ASC;\n"
    ),
    text=True,
).strip()

users = []
for line in rows_raw.splitlines():
    if not line.strip():
        continue
    uid, email, name = line.split("|", 2)
    users.append((uid, name, email))
if not users:
    raise SystemExit("No active users found in CAMS DB. Register at least 2 accounts first (Step 4.2).")

leader = next((u for u in users if u[2].lower() == LEADER_EMAIL), users[0])
students = [u for u in users if u[0] != leader[0]]
if not students:
    raise SystemExit(f"Found only 1 user ({leader[2]}). Register a second (student) account too.")

leader_id, leader_name, leader_email = leader
print(f"Leader:  {leader_name} <{leader_email}> ({leader_id})")
for sid, sname, semail in students:
    print(f"Student: {sname} <{semail}> ({sid})")

# 2. Mint Messaging service token + Core -> AI token
msg_key = load_ed25519_private_key(CAMS_DIR / ".local/messaging/signing.pem")
minter = DevMessagingTokenMinter(
    private_key=msg_key,
    kid="local-cams-k1",
    app_id="campusly",
    issuer="campusly-core-local",
)
svc_tok, _ = minter.mint_service_token()

core_key = load_ed25519_private_key(Path(".local/keys/core-private.pem"))
iat = int(datetime.now(UTC).timestamp())
core_jwt = jwt.encode(
    {
        "iss": "campusly-core",
        "aud": CORE_TO_AI_AUDIENCE,
        "iat": iat,
        "exp": iat + 300,
        "scope": "groups:write",
        "actor_id": "local-seed",
    },
    core_key,
    algorithm="EdDSA",
    headers={"kid": "core-local-k1"},
)

specs = [
    {
        "group_id": "grp-code-sprint",
        "client_key": "live-demo-code-sprint-v1",
        "name": "Code Sprint 2026",
        "description": "Official Q&A group for Code Sprint 2026 (AI assistant enabled)",
        "activity_ids": [101],
    },
    {
        "group_id": "grp-cess-members",
        "client_key": "live-demo-cess-members-v1",
        "name": "CESS Members",
        "description": "CESS organization chat covering Code Sprint 2026 & Finals (AI assistant enabled)",
        "activity_ids": [101, 102],
    },
]

members_seed = [
    {"kind": "human", "sub": leader_id, "role": "manager"},
    *[{"kind": "human", "sub": sid, "role": "member"} for sid, _, _ in students],
    {"kind": "agent", "sub": AGENT_SUB, "role": "member"},
]

demo_cfg = {
    "groups": [],
    "names": {uid: uname for uid, uname, _ in users},
}

with httpx.Client(timeout=15.0) as client:
    for spec in specs:
        prov_body = {
            "kind": "group",
            "visibility": "private",
            "admission": "managed",
            "client_key": spec["client_key"],
            "members": members_seed,
        }
        # 2a. Provision conversation in Messaging Engine (idempotent via client_key)
        r = client.post(
            "http://127.0.0.1:28094/v1/conversations",
            headers={"Authorization": f"Bearer {svc_tok}"},
            json=prov_body,
        )
        r.raise_for_status()
        conv_id = r.json()["id"]
        print(f"Provisioned '{spec['name']}' -> conversation_id={conv_id}")

        # 2b. Mirror into CAMS messaging_groups so cams-h5 shows group title/description
        def q(val: str) -> str:
            return val.replace("'", "''")

        sql = (
            "INSERT INTO messaging_groups ("
            "id, conversation_id, creator_user_id, client_key, engine_client_key, "
            "name, description, provision_body, status"
            f") VALUES ('{uuid.uuid4()}', '{conv_id}', '{leader_id}', "
            f"'{q(spec['client_key'])}', '{q(spec['client_key'])}', "
            f"'{q(spec['name'])}', '{q(spec['description'])}', "
            f"'{q(json.dumps(prov_body))}'::jsonb, 'active'"
            ") ON CONFLICT (conversation_id) DO NOTHING;\n"
        )
        subprocess.run(
            [
                "docker", "compose", "exec", "-T", "db", "sh", "-c",
                'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
            ],
            cwd=CAMS_DIR,
            input=sql.encode(),
            check=True,
        )

        # 2c. Seed demo-core (live + persisted JSON)
        group_payload = {
            "group_id": spec["group_id"],
            "org_id": "org-cess",
            "conversation_id": conv_id,
            "leaders": [{"sub": leader_id, "name": leader_name}],
            "activity_ids": spec["activity_ids"],
        }
        client.post("http://127.0.0.1:8096/demo/groups", json=group_payload).raise_for_status()
        demo_cfg["groups"].append(group_payload)

        # 2d. Register group with AI Engine
        client.put(
            f"http://127.0.0.1:8095/v1/groups/{spec['group_id']}",
            headers={"Authorization": f"Bearer {core_jwt}"},
            json={
                "org_id": "org-cess",
                "conversation_id": conv_id,
                "agent_sub": AGENT_SUB,
                "agent_joined_seq": 0,
                "mode": "auto",
            },
        ).raise_for_status()
        print(f"Registered {spec['group_id']} with demo-core & ai-engine.")

Path(".local/demo-core.json").write_text(json.dumps(demo_cfg, indent=2) + "\n", encoding="utf-8")
print("Saved .local/demo-core.json (restart demo-core with --config .local/demo-core.json to pick up student names too).")
PY
```

> **Tip:** Restart Terminal 1 (`demo-core`) once after saving `.local/demo-core.json` so it also loads all student display names from `names`.

---

## 9. Step 7 — Start the AI Engine F8 Worker

In **Terminal 3**:

```bash
cd "$WORKSPACE/campusly-ai-engine"
uv run python -m campusly_ai worker
```

Within ~1.5 seconds, the worker automatically registers a single multi-room F8 durable subscription (`principal: "agent:org-cess-assistant"`, `scope_kind: "member"`) on `http://127.0.0.1:28094/v1/subscriptions` covering **both** `Code Sprint 2026` and `CESS Members`.

### Optional CLI End-to-End Smoke Test (Before Opening the Browser)

Verify the F8 subscription and send one live test question:

```bash
cd "$WORKSPACE/campusly-ai-engine"
uv run python - <<'PY'
import json, time
from pathlib import Path
import httpx
from campusly_ai.auth.ai_tokens import load_ed25519_private_key
from campusly_ai.auth.dev_messaging_tokens import DevMessagingTokenMinter

cfg = json.loads(Path(".local/demo-core.json").read_text())
conv_id = cfg["groups"][0]["conversation_id"]
leader_id = cfg["groups"][0]["leaders"][0]["sub"]
student_id = next(uid for uid in cfg["names"] if uid != leader_id)

msg_key = load_ed25519_private_key(Path("../CAMS/.local/messaging/signing.pem"))
minter = DevMessagingTokenMinter(
    private_key=msg_key,
    kid="local-cams-k1",
    app_id="campusly",
    issuer="campusly-core-local",
)
agent_tok, _ = minter.mint_agent_token("org-cess-assistant")
student_tok, _ = minter.mint_human_token(student_id)

with httpx.Client(timeout=15.0) as client:
    subs = client.get(
        "http://127.0.0.1:28094/v1/subscriptions",
        headers={"Authorization": f"Bearer {agent_tok}"},
    )
    subs.raise_for_status()
    print("Active F8 subscriptions:", json.dumps(subs.json(), indent=2))

    sent = client.post(
        f"http://127.0.0.1:28094/v1/conversations/{conv_id}/messages",
        headers={"Authorization": f"Bearer {student_tok}"},
        json={
            "client_key": f"smoke-test-{int(time.time())}",
            "text": "Do we need a laptop for Code Sprint 2026, and where is the venue?",
        },
    )
    sent.raise_for_status()
    q = sent.json()
    print(f"Sent student question seq={q['seq']}: {q['text']}")

    deadline = time.time() + 30.0
    while time.time() < deadline:
        hist = client.get(
            f"http://127.0.0.1:28094/v1/conversations/{conv_id}/messages",
            headers={"Authorization": f"Bearer {student_tok}"},
            params={"after": q["seq"], "limit": 10},
        )
        hist.raise_for_status()
        replies = [m for m in hist.json()["messages"] if m["sender"].startswith("agent:")]
        if replies:
            print("Live DeepSeek F8 reply:")
            print(json.dumps(replies[0], indent=2))
            break
        time.sleep(1.0)
    else:
        raise SystemExit("Timed out waiting for AI reply — check worker terminal logs.")
PY
```

---

## 10. Step 8 — Configure & Start `cams-h5` (Live API Mode)

In **Terminal 4**:

```bash
cd "$WORKSPACE/cams-h5"
npm install
```

Create `cams-h5/.env.development.local`:

```bash
cat <<'EOF' > "$WORKSPACE/cams-h5/.env.development.local"
VITE_CHAT_DATA_SOURCE=api
VITE_API_BASE_URL=http://127.0.0.1:8000/api
EOF
```

Start Vite pinned to `127.0.0.1:5173` (required for exact-origin CORS and WebSocket checks in `campusly-messaging`):

```bash
cd "$WORKSPACE/cams-h5"
VITE_CHAT_DATA_SOURCE=api npm run dev:h5 -- --host 127.0.0.1 --port 5173 --strictPort
```

### Health Check All 5 Services

```bash
for url in \
  http://127.0.0.1:28094/readyz \
  http://127.0.0.1:8000/docs \
  http://127.0.0.1:8096/healthz \
  http://127.0.0.1:8095/healthz \
  http://127.0.0.1:5173/
do
  code=$(curl -s -o /dev/null -w "%{http_code}" "$url")
  printf '%s  %s\n' "$code" "$url"
done
```

Open **`http://127.0.0.1:5173/`** in your browser and log in as either:
- **Student:** `student@nuist.edu.cn` / `Password123!`
- **Leader (in an incognito/second browser profile):** `leader@nuist.edu.cn` / `Password123!`

---

## 11. Manual Test Scenarios in `cams-h5`

Seeded demo activities inside `demo-core`:
- **`#101 Code Sprint 2026`** (`org-cess`): Engineering Hall B201, Dec 26 09:00–17:00 UTC, bring laptop with Python 3.12+, teams 2–4, 2 innovation stamps, registration closes Dec 24 23:59.
- **`#102 Code Sprint Finals`** (`org-cess`): Main Auditorium A101, Dec 28 14:00–17:30 UTC, individual audience check-in, 1 innovation stamp.
- **`#201 Debate Cup`** (`org-debate`, *different org*): Humanities Building C305, Dec 29 13:00–18:00 UTC, registration closes Dec 25 23:59.

Try these live in chat:

1. **Grounded Answer Card (`Answer` + source pill):** In `Code Sprint 2026`, ask *"What is the team size limit and how many stamps do we get?"* Also type `@` to test `@assistant` in the mention picker.
2. **Personal Status Privacy (`Your status`):** Ask *"Am I registered for Code Sprint?"* → redirects to the personal activity bar instead of leaking status in group chat.
3. **Other-Student Decline (`Private`):** Ask *"Is Rahim registered?"* → declines politely.
4. **Cross-Org Public Lookup (`Public details`):** Ask *"When does Debate Cup registration close?"* → answers Dec 25 23:59 from public details only and appends *"For anything else, ask its organizers."*
5. **Escalation → Leader Learning → Same-Org Cross-Group Sharing:**
   - As **Student** in `Code Sprint 2026`, ask *"Can we submit our project in Java?"* → gets `Passed on` (check `http://127.0.0.1:8096/demo/notifications`).
   - As **Leader** in `Code Sprint 2026`, reply *"Java is fine for Code Sprint!"* → silently remembered (no bot reply noise).
   - Switch to **`CESS Members`** (sibling group in `org-cess`) and ask *"Can we use Java for Code Sprint?"* → answered from same-org knowledge.
6. **Multi-Activity Question:** In `CESS Members`, ask *"Where is the venue?"* → answers both activities or renders `Which activity?` suggestion chips.
7. **Chatter Suppression & Pause/Resume:** Send *"ok"* / *"thanks"* → silent; as Leader send `@assistant pause for 1 hour` and `@assistant resume`.

---

## 12. Daily Restart & Clean Teardown

### Quick Restart (After Reboot — Already Configured)

```bash
export WORKSPACE="$HOME/Projects"

# 1. Start Messaging Schema v6 (creates shared bridge network)
cd "$WORKSPACE/campusly-messaging"
scripts/local_cams_up.sh --public-keys "$WORKSPACE/CAMS/.local/messaging/public.json"

# 2. Start CAMS backend
cd "$WORKSPACE/CAMS"
docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.messaging.yml up -d db redis backend

# 3. Start AI Engine Postgres
cd "$WORKSPACE/campusly-ai-engine"
docker compose up -d --wait db

# 4. In 4 terminals (or tmux):
#   Terminal 1 (campusly-ai-engine): uv run python -m campusly_ai demo-core --port 8096 --config .local/demo-core.json
#   Terminal 2 (campusly-ai-engine): uv run python -m campusly_ai api
#   Terminal 3 (campusly-ai-engine): uv run python -m campusly_ai worker
#   Terminal 4 (cams-h5):            VITE_CHAT_DATA_SOURCE=api npm run dev:h5 -- --host 127.0.0.1 --port 5173 --strictPort
```

### Clean Teardown (Reverse Order!)

Always stop `CAMS` **before** tearing down `campusly-messaging` so Docker can cleanly remove the shared bridge network `campusly-messaging-cams-api`:

```bash
export WORKSPACE="$HOME/Projects"

# Stop Terminals 1–4 with Ctrl+C, then:

# 1. Stop AI Engine DB
cd "$WORKSPACE/campusly-ai-engine"
docker compose down

# 2. Detach & stop CAMS
cd "$WORKSPACE/CAMS"
docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.messaging.yml down

# 3. Stop Messaging stack (add --volumes to wipe messaging DB data)
cd "$WORKSPACE/campusly-messaging"
scripts/local_cams_down.sh
```

---

## 13. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `network campusly-messaging-cams-api declared as external, but could not be found` | Started `CAMS` before `campusly-messaging` | Run `campusly-messaging/scripts/local_cams_up.sh` first, then `CAMS` |
| `401 unauthorized` on Messaging HTTP or WS | `kid` or key mismatch between `CAMS/.env`, `public.json`, and `campusly-ai-engine/.env` | Confirm all three use `local-cams-k1` and the same `signing.pem`/`public.json`; re-run `local_cams_up.sh --public-keys ...` |
| Browser CORS or WebSocket rejected by Messaging | Opened H5 on a non-allowlisted host/port (e.g., LAN IP or `:5174`) | Use `http://127.0.0.1:5173` or `http://localhost:5173` (or export `CORS_ALLOWED_ORIGINS` / `WS_ALLOWED_ORIGINS` before `local_cams_up.sh`) |
| Worker logs `404 group_not_found` from `demo-core` | `demo-core` restarted without `--config .local/demo-core.json` | Restart `demo-core` with `--config .local/demo-core.json` or re-run the Step 6 provisioning script |
| `local_cams_up.sh` refuses `--reset` ("Docker volume already exists") | Existing Postgres volume still holds old passwords | Run `scripts/local_cams_down.sh --volumes` first, then `local_cams_up.sh --reset` |
| CAMS Docker pulls fail or hang on `docker.1ms.run/` | China registry mirror unreachable from your network | Set `REGISTRY=` (blank) in `CAMS/.env` |
| `npm install` in `cams-h5` fails fetching `@campusly/messaging-sdk` | Git HTTPS access to `github.com/chandra-deb/campusly-messaging-engine` failed | Ensure GitHub credentials/network are configured (e.g., `gh auth setup-git` or git credential helper) |
| `uv sync` fails on Python 3.14 | `pyproject.toml` pins `>=3.12,<3.14` | Run `uv python install 3.12 && uv sync --python 3.12` |
