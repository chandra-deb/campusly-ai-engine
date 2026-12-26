# Local Full-Stack Setup & Run Guide (All 4 Repositories)

This guide runs the complete **Campusly Group AI Assistant** stack from source:

1. **`campusly-messaging`** — Go Messaging Engine (Schema v6 / F8 durable event consumption + WebSocket edge)
2. **`CAMS`** — Campusly Core API (`/api/auth/*`, `/api/messaging/*`, `/ai-tools/v1/*`, Ed25519 token minter/verifiers)
3. **`campusly-ai-engine`** — Python AI Engine (F8 durable consumer, run worker, Core→AI API, production `compose.prod.yaml`)
4. **`cams-h5`** — Vue/uni-app H5 frontend (live REST + WebSocket chat, Leader Panel, @assistant cards, DM Draft reply)

`demo-core` and `DevMessagingTokenMinter` are **not** part of the live path: Core is the real
`/ai-tools/v1/*` implementation and mints agent credentials through
`POST /ai-tools/v1/agents/{sub}/credential`.

---

## 1. Prerequisites

- **Docker Engine + Docker Compose v2** (`docker compose version`)
- **Python 3.12 or 3.13 + `uv`** (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- **Node.js 20+ & npm** (`node -v`, `npm -v`)
- **Go 1.25+** only when rebuilding `campusly-messaging` or running its live F8 410 test
- **OpenCode Go API key** for live LLM replies (`https://opencode.ai/inference/go/openai/v1`)
- Standard CLI utilities: `curl`, `openssl`, `python3`

---

## 2. Architecture, Port Map & Trust Keys

### Services & ports

| Service | Host Address | Runs In | Purpose |
| --- | --- | --- | --- |
| **`cams-h5` (Vite H5)** | `http://127.0.0.1:5173` | Host (`npm run dev:h5`) | Browser UI (live API + WS mode) |
| **`CAMS` Core API** | `http://127.0.0.1:8000` | Docker (`cams` project) | Auth, users, `/api/messaging/*`, `/ai-tools/v1/*`, Swagger `/docs` |
| `CAMS` Postgres / Redis | `127.0.0.1:5432` / `6379` | Docker (`cams`) | CAMS database (`camps_db`) / Redis |
| **`campusly-messaging` API** | `http://127.0.0.1:28094` | Docker (`campusly-messaging-cams-local`) | Schema v6 HTTP API + F8 `/v1/subscriptions*` |
| `campusly-messaging` Worker ops | `http://127.0.0.1:28095` | Docker | Outbox worker `/readyz` & `/metrics` |
| `campusly-messaging` WS Edge | `ws://127.0.0.1:28096/v1/ws` | Docker | WebSocket stream for H5 |
| `campusly-messaging` Edge ops | `http://127.0.0.1:28097` | Docker | Edge `/readyz` & `/metrics` |
| **`campusly-ai-engine` prod compose** | `http://127.0.0.1:8095` | Docker (`compose.prod.yaml`) | API (`/readyz`, `/metrics`), worker, dedicated Postgres |
| **Shared Docker network** | `campusly-messaging-cams-api` | Docker | CAMS ↔ Messaging (`messaging-api:8090`) and CAMS ↔ AI (`ai-api:8095`) |

### How the 3 Ed25519 keypairs fit together

1. **Messaging signing key** (`kid: local-cams-k2` in this local setup):
   - Private key: `CAMS/.local/messaging/signing.pem` (0600; mounted read-only into CAMS backend/worker)
   - Public keyring: `CAMS/.local/messaging/public.json` (standard Base64 raw 32-byte public key; mounted into Messaging API)
   - CAMS mints `human`, `service`, and `agent` (`events:consume`) messaging JWTs; AI Engine never holds this key
     (`CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` is **unset** and no dev minter is used).
2. **Core → AI signing key** (`kid: core-local-k1`):
   - Private key: `campusly-ai-engine/.local/keys/core-private.pem` mounted into CAMS
   - Public key: `campusly-ai-engine/.local/keys/core-pub/core-local-k1.pem` mounted into AI Engine
3. **AI → Core signing key** (`kid: ai-local-k1`):
   - Private key: `campusly-ai-engine/.local/keys/ai-private.pem` mounted into AI Engine
   - Public key: `campusly-ai-engine/.local/keys/ai-pub/ai-local-k1.pem` (copy of `ai-public.pem`) mounted into CAMS

> **Proxy note:** if your shell/Docker environment sets `HTTP_PROXY`/`HTTPS_PROXY`, add `ai-api` to
> `NO_PROXY` for CAMS (`NO_PROXY=localhost,127.0.0.1,db,redis,.local,messaging-api,ai-api`).
> Otherwise CAMS's outbound calls to `http://ai-api:8095` go through the proxy and return `502`.

---

## 3. Clone & Check Branch Baselines

Keep all four repositories side-by-side under `~/Projects` (default relative paths assume this):

| Repository | Local directory | Branch / minimum revision |
| --- | --- | --- |
| `campusly-messaging` | `campusly-messaging` | `development` at/after `f8-verified` (`f8afdf5`) |
| `CAMS` (`Campusly-Core`) | `CAMS` | `development` at/after `0a72f360` (M4a) + `528bbca1` (local worker compose fix) |
| `campusly-ai-engine` | `campusly-ai-engine` | `development` at/after `m4a-verified` (`caed7f9`) + M4b Dockerfile/evidence baseline |
| `cams-h5` (`Campusly-Frontend`) | `cams-h5` | `development`/M4b branch at/after `7e08fc4` (DM Draft reply wiring) |

```bash
export WORKSPACE="$HOME/Projects"
for repo in campusly-messaging CAMS campusly-ai-engine cams-h5; do
  echo "=== $repo ==="
  git -C "$WORKSPACE/$repo" status -sb
done
```

---

## 4. Configure `CAMS` & Generate Keys

### 4.1 CAMS `.env`

```bash
cd "$WORKSPACE/CAMS"
cp .env.example .env
```

Required local values in `CAMS/.env`:

```env
POSTGRES_USER=chandra
POSTGRES_PASSWORD=localdevpassword
POSTGRES_DB=camps_db
POSTGRES_HOST=localhost
POSTGRES_PORT=5432

REQUIRE_EMAIL_VERIFICATION_FOR_LOGIN=False
SEND_VERIFICATION_EMAIL_ON_REGISTER=False

ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8000,http://127.0.0.1:5173,http://localhost:5173

MESSAGING_ENABLED=true
MESSAGING_SIGNING_KID=local-cams-k2
MESSAGING_SIGNING_KEY_HOST_PATH=./.local/messaging/signing.pem
NO_PROXY=localhost,127.0.0.1,db,redis,.local,messaging-api,ai-api
```

### 4.2 Messaging signing keypair

```bash
cd "$WORKSPACE/CAMS"
mkdir -p .local/messaging
uv run python -m app.messaging.keyring generate \
  --kid local-cams-k2 \
  --private-out .local/messaging/signing.pem \
  --public-json .local/messaging/public.json
ls -la .local/messaging   # signing.pem 0600, public.json 0644
```

### 4.3 Core ↔ AI Engine keypairs

```bash
cd "$WORKSPACE/campusly-ai-engine"
mkdir -p .local/keys/core-pub .local/keys/ai-pub
uv run python - <<'PY'
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

base = Path(".local/keys")
for name, priv_out, pub_out in [
    ("ai", base / "ai-private.pem", base / "ai-pub" / "ai-local-k1.pem"),
    ("core", base / "core-private.pem", base / "core-pub" / "core-local-k1.pem"),
]:
    if priv_out.exists():
        print(f"{name} key already exists — skipping")
        continue
    key = Ed25519PrivateKey.generate()
    priv_out.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    priv_out.chmod(0o600)
    pub_out.write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    print(f"Generated {name} keypair: {priv_out} / {pub_out}")
PY
```

---

## 5. Start `campusly-messaging` (Schema v6 / F8)

Start Messaging **before** CAMS: its local compose creates the shared network
`campusly-messaging-cams-api` that CAMS joins.

```bash
cd "$WORKSPACE/campusly-messaging"
scripts/local_cams_up.sh --public-keys "$WORKSPACE/CAMS/.local/messaging/public.json"
curl -fsS http://127.0.0.1:28094/readyz && echo ""
```

The helper compiles `.local/image/messaging` if needed, reuses `.local/cams-local/dev.env`,
starts `db`, `redis`, `migrate`, `api`, `worker`, `edge`, and waits for `/readyz` on ports
28094/28095/28097.

---

## 6. Start `CAMS` Core with Messaging + AI Integration

Create a local override for `CAMS` so containers bypass any host HTTP proxy for the internal
AI Engine alias (`NO_PROXY` must include `ai-api`; add `ai-imap` only if needed):

```bash
cat > "$WORKSPACE/CAMS/.local/compose.proxy.yml" <<'YAML'
services:
  backend:
    environment:
      NO_PROXY: localhost,127.0.0.1,db,redis,.local,messaging-api,ai-api
      no_proxy: localhost,127.0.0.1,db,redis,.local,messaging-api,ai-api
YAML
```

Start `db`, `redis`, and `backend` (migrations run automatically on startup):

```bash
cd "$WORKSPACE/CAMS"
AI_ENGINE_COMPOSE_HTTP_URL=http://ai-api:8095 \
docker compose \
  -f docker-compose.yml \
  -f docker-compose.override.yml \
  -f docker-compose.messaging.yml \
  -f docker-compose.ai.yml \
  -f .local/compose.proxy.yml \
  up -d --build db redis backend
```

`docker-compose.ai.yml` sets `AI_ENGINE_ENABLED=true`, mounts `core-private.pem` into
`/run/secrets/ai-core-private.pem`, and mounts `.local/keys/ai-pub` into
`/run/secrets/ai-tools-pub`. Verify startup logs include both:

```bash
docker logs cams-backend-1 --tail 30 2>&1 | grep -E 'Messaging Ed25519|AI Engine Ed25519|Application startup complete'
```

---

## 7. Start `campusly-ai-engine` Production Containers (`compose.prod.yaml`)

Build the non-root production image (runs as uid `10001`, no dev messaging minter):

```bash
cd "$WORKSPACE/campusly-ai-engine"
docker build -t campusly-ai-engine:m4b .
```

Create a small local override so the prod API/worker can reach Core at
`host.docker.internal:8000`, join the Messaging network alias `ai-api`, and let CAMS reach
the API at `http://ai-api:8095`. Save it under `.local/` (gitignored):

```bash
cat > "$WORKSPACE/campusly-ai-engine/.local/compose.local-cams.yml" <<'YAML'
services:
  migrate:
    image: campusly-ai-engine:m4b
  api:
    image: campusly-ai-engine:m4b
    extra_hosts:
      - "host.docker.internal:host-gateway"
    networks:
      default:
        aliases:
          - ai-api
      messaging_net:
        aliases:
          - ai-api
  worker:
    image: campusly-ai-engine:m4b
    extra_hosts:
      - "host.docker.internal:host-gateway"
    networks:
      default: {}
      messaging_net: {}
networks:
  messaging_net:
    external: true
    name: campusly-messaging-cams-api
YAML
```

Create `.local/e2e.env` (0600; never commit) with the required prod compose variables:

```env
POSTGRES_USER=campusly_ai
POSTGRES_PASSWORD=change-me-local-only
POSTGRES_DB=campusly_ai
CAMPUSLY_AI_CORE_BASE_URL=http://host.docker.internal:8000
CAMPUSLY_AI_MESSAGING_BASE_URL=http://messaging-api:8090
CAMPUSLY_AI_CORE_JWT_ISSUER=campusly-core
CAMPUSLY_AI_CORE_PUB_DIR=/home/youruser/Projects/campusly-ai-engine/.local/keys/core-pub
CAMPUSLY_AI_PRIVATE_KEY_FILE=/home/youruser/Projects/campusly-ai-engine/.local/keys/ai-private.pem
CAMPUSLY_AI_AI_JWT_KID=ai-local-k1
CAMPUSLY_AI_AI_JWT_ISSUER=campusly-ai
CAMPUSLY_AI_LLM_BASE_URL=https://opencode.ai/inference/go/openai/v1
CAMPUSLY_AI_LLM_API_KEY=<YOUR_OPENCODE_GO_API_KEY>
CAMPUSLY_AI_LLM_MODEL=deepseek-v4.1-flash
```

```bash
cd "$WORKSPACE/campusly-ai-engine"
docker compose -p m4b-e2e-ai \
  --env-file .local/e2e.env \
  -f compose.prod.yaml \
  -f .local/compose.local-cams.yml \
  up -d
```

Verify containers, migrations, non-root user, and observability:

```bash
curl -fsS http://127.0.0.1:8095/readyz && echo ""
curl -fsS http://127.0.0.1:8095/metrics | head
docker exec m4b-e2e-ai-api-1 id                       # uid=10001(campusly)
docker exec m4b-e2e-ai-db-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT version_num FROM alembic_version;"'
# -> 0003_m4_recheck_retention
docker exec cams-backend-1 python -c "import urllib.request; print(urllib.request.urlopen('http://ai-api:8095/readyz', timeout=3).read())"
```

`CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` is intentionally absent from `compose.prod.yaml`.

---

## 8. Run `cams-h5` in Live API Mode

```bash
cd "$WORKSPACE/cams-h5"
cat <<'EOF' > .env.development.local
VITE_CHAT_DATA_SOURCE=api
VITE_API_BASE_URL=http://127.0.0.1:8000/api
EOF
npm run dev:h5 -- --host 127.0.0.1 --port 5173 --strictPort
```

Open **`http://127.0.0.1:5173/`** and log in with a country student ID (the login screen
maps `<student_id>` to `<student_id>@nuist.edu.cn`; the `CAMS` registration API also accepts
those numeric emails).

---

## 9. Create Local Synthetic Accounts, Activity, and Assistant Group

**9.1 Register two accounts** (fresh DB; password requires 8–72 chars with letter+digit):

```bash
# Leader
curl -fsS -X POST http://127.0.0.1:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"979645821@nuist.edu.cn","password":"M4bPass123!","name":"M4b Live Leader","student_id":"979645821","department":"CST","year":3}'

# Student
curl -fsS -X POST http://127.0.0.1:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"979645832@nuist.edu.cn","password":"M4bPass123!","name":"M4b Live Student","student_id":"979645832","department":"CST","year":3}'
```

**9.2 Create an organization + published activity fixture and grant the leader `PRESIDENT`**
(migrations do not seed an organization or activity on a fresh DB; this prints `org_id|activity_id`):

```bash
docker exec -i cams-db-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qAt -v ON_ERROR_STOP=1' <<'SQL'
INSERT INTO organizations (name, description, is_active)
SELECT 'Campus Tech Club', 'Local synthetic organization for M4b testing', true
WHERE NOT EXISTS (SELECT 1 FROM organizations WHERE name = 'Campus Tech Club');

INSERT INTO activities (
  org_id, created_by, title, description, category, type, status, has_waitlist, published_at
)
SELECT o.id, u.id, 'Campus Tech Meetup 2026',
       'Student tech demos, lightning talks, and networking.',
       'Technology', 'WORKSHOP', 'PUBLISHED', false, now()
FROM organizations o, users u
WHERE o.name = 'Campus Tech Club'
  AND u.email = '979645821@nuist.edu.cn'
  AND NOT EXISTS (
    SELECT 1 FROM activities a
    WHERE a.org_id = o.id AND a.title = 'Campus Tech Meetup 2026'
  );

INSERT INTO organization_roles (student_id, org_id, assigned_by, role, is_active)
SELECT s.id, o.id, NULL, 'PRESIDENT', true
FROM students s
JOIN users u ON u.id = s.user_id
CROSS JOIN organizations o
WHERE u.email = '979645821@nuist.edu.cn'
  AND o.name = 'Campus Tech Club'
  AND NOT EXISTS (
    SELECT 1 FROM organization_roles r
    WHERE r.student_id = s.id AND r.org_id = o.id AND r.role = 'PRESIDENT' AND r.is_active
  );

SELECT o.id, a.id
FROM organizations o
JOIN activities a ON a.org_id = o.id
WHERE o.name = 'Campus Tech Club' AND a.title = 'Campus Tech Meetup 2026';
SQL
```

Use the printed `org_id` / `activity_id` when creating a group manually in
`cams-h5` (or set them as the linked activity). No pre-existing org/activity is
assumed on a fresh database.

**9.3 Run the automated live 4-repository E2E smoke** (creates its own synthetic
organization + published activity fixture, leader/student accounts, group,
invite, knowledge, DM and `@assistant` question; checks M3b/M4b endpoints and
real LLM/worker):

```bash
cd "$WORKSPACE/campusly-ai-engine"
.venv/bin/python scripts/m4b_live_e2e.py
# Expected final line: M4B_LIVE_4REPO_E2E=PASS
```

If your CAMS Postgres container has a different name, set
`CAMS_DB_CONTAINER=<name>` (and optionally `CAMS_API_BASE_URL=http://127.0.0.1:8000/api`).

**9.4 Run the automated V2-M3 live 4-repository Personal Assistant E2E smoke**
(creates its own synthetic org, active ongoing bootcamp session, completed clone
source sprint, President/revoked-President/volunteer accounts; covers Personal DM
provisioning, multi-turn create → revise → publish, clone → draft → publish, live
edit, attendance report, implicit ongoing-session bundled VOLUNTEER window +
volunteer, role revocation, staleness conflict, and metrics):

```bash
cd "$WORKSPACE/campusly-ai-engine"
.venv/bin/python scripts/v2_live_e2e.py
# Expected final line: V2_M3_LIVE_4REPO_E2E=PASS
```

For the bootstrap demo stack on port `8001`, pass
`CAMS_API_BASE_URL=http://127.0.0.1:8001/api CAMS_DB_CONTAINER=campusly-demo-core-db-1`.
Release `cams-h5` builds now default to live API chat mode via
`.env.production` (`VITE_CHAT_DATA_SOURCE=api`).

**9.5 Run the automated V3-M1 live 4-repository Org Members, Dynamic Powers & Scoped
Personal Assistant E2E smoke** (creates its own synthetic org, ongoing bootcamp, draft/walk-in/
revocation/reviewer activities, 14 synthetic accounts, org group and proposal fixtures; covers
Org Team/power grants/audit/no-store, Acting President read-only + 409, 0-power member, Activity
Drafter draft-only proposal + publish/search denials, Event Ops report + window/volunteer +
roster/stats, mid-flight partial revocation overlay + clean Cancel + last-power revocation,
Core-authoritative group assistant access + instant 403 revocation, DRAFT/check-eligibility
security fixes, reviewer redaction/additive union, and live LLM turns; optionally writes browser
fixture state):

```bash
cd "$WORKSPACE/campusly-ai-engine"
NO_PROXY=localhost,127.0.0.1 \
CAMS_API_BASE_URL=http://127.0.0.1:8000/api \
CAMS_DB_CONTAINER=v3-m1-core-db-1 \
V3_M1_STATE_OUT=/tmp/opencode/v3-m1-stack/browser-state.json \
.venv/bin/python scripts/v3_m1_live_e2e.py
# Expected final line: V3_M1_LIVE_4REPO_E2E=PASS
```

The V3-M1 run uses the `CAMS` V3-M1a+V3-M1b branch, `campusly-ai-engine` V3-M1b production
containers, `cams-h5` live API production bundle and unmodified `campusly-messaging` Schema v6.
Evidence and exact SHAs are recorded in
`docs/engineering/evidence/V3-M1.md` and `docs/handoff/V3-M1.md`.

---

## 10. Manual Test Scenarios in `cams-h5`

1. **Leader Panel & Inline Remembered · Undo (M2):** Log in as leader, open the assistant-enabled
   group → `Group info` → Assistant tab. Check knowledge add/edit/remove, settings mode/pause,
   open questions/conflicts and inline `Remembered · Undo` on a chat message.
2. **Assistant Enablement, Linked Activities & Viewer Status (M3):** In `New group`, pick an
   eligible same-org activity and enable the assistant; as a member, verify the top activity bar
   shows only the viewer's own status and the activity-group card opens the linked group.
3. **Grounded @assistant Reply (M1/M3):** In the group ask `@assistant <question about linked
   activity or saved knowledge>`; verify the agent reply carries `message.metadata` outcome and
   source chips.
4. **DM Draft reply (M4):**
   - As student, DM the leader: *"Is Java allowed for our project in the M4b live test?"*
   - As leader, open the DM; the `Draft reply` chip and long-press **Draft reply** appear because
     `GET /api/messaging/assistant/led-groups` returns the leader's assistant-enabled group.
   - Click **Draft reply** → composer is prefilled with a grounded draft and shows the removable
     source banner (`Draft from ... · edit before sending`). Edit and send as yourself.
   - Ask an unknown question (e.g. *"Will lunch be provided at the M4b live test?"*): the
     non-blocking note banner appears with an honest `unanswered` note and **no** conflicting
     prefill. Type a manual answer and send; the **"Save this answer to a group's knowledge?"**
     prompt appears; tap it, choose the target group / activity, edit the topic, and tap
     **Save to knowledge** (POST `/api/messaging/groups/{cid}/assistant/knowledge` with manual
     source). Verify the item appears in the Leader Panel.
5. **Privacy / Fail-closed:** As a student, `GET /api/messaging/groups/{cid}/assistant/knowledge`
   is `403` after joining (or `404` as a non-member); `POST /api/messaging/assistant/draft-reply`
   returns `403 {"error":"not_a_group_leader"}`, and both success/error responses carry
   `Cache-Control: no-store`.

---

## 11. Teardown

Stop in reverse dependency order (CAMS before Messaging so the shared bridge network can be
removed cleanly):

```bash
export WORKSPACE="$HOME/Projects"

cd "$WORKSPACE/cams-h5" && # Ctrl+C Vite if running in foreground

cd "$WORKSPACE/CAMS"
docker compose -f docker-compose.yml -f docker-compose.override.yml \
  -f docker-compose.messaging.yml -f docker-compose.ai.yml down

cd "$WORKSPACE/campusly-ai-engine"
docker compose -p m4b-e2e-ai --env-file .local/e2e.env \
  -f compose.prod.yaml -f .local/compose.local-cams.yml down -v

cd "$WORKSPACE/campusly-messaging"
scripts/local_cams_down.sh
```

---

## 12. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `network campusly-messaging-cams-api declared as external, but could not be found` | CAMS started before Messaging | Start `campusly-messaging/scripts/local_cams_up.sh` first |
| `401 unauthorized` on Messaging HTTP/WS | `MESSAGING_SIGNING_KID`/key mismatch between CAMS `.env`, `public.json`, and the running Messaging API | Confirm kid/key match; restart Messaging with `--public-keys <public.json>` |
| CAMS logs `502 Bad Gateway` calling `http://ai-api:8095` | Host `HTTP_PROXY` intercepts internal Docker DNS | Add `ai-api` to CAMS `NO_PROXY`/`no_proxy` (Section 6 override) |
| `service "migrate" didn't complete` with `Failed to initialize cache at /tmp/uv-cache: Permission denied` | Older image built root-owned uv cache before dropping to uid 10001 | Use M4b Dockerfile (`rm -rf /tmp/uv-cache` before `USER campusly`) and rebuild |
| CAMS worker restarts with `MESSAGING_SIGNING_KEY_FILE must be set` | `docker-compose.messaging.yml` must mount the signing key for `worker` too | Use CAMS commit `528bbca1` or newer; check `docker compose ... config` |
| AI draft returns `503 draft_unavailable` | AI Engine down, group `needs_resync`, or a sibling group is resyncing | Check `curl http://127.0.0.1:8095/readyz`; inspect AI Engine worker logs; wait for F8 resync to finish |
| H5 login says incorrect password for a synthetic account | H5 maps student ID to `<student_id>@nuist.edu.cn` | Register the account with that numeric email (or update `users.email` in local DB) |
| `docker build`/compose mount denied for a path outside the workspace | Docker Desktop only shares selected paths | Put key files and overrides under the project `.local/` or `~/.config/...` shared directories |
| Live F8 410 test skipped during `make verify` | Worktree not beside `campusly-messaging`, or Go missing on PATH | Set `CAMPUSLY_MESSAGING_REPO=$WORKSPACE/campusly-messaging` and add Go 1.25 `bin/` to `PATH` |
