# Live Demo Runbook, Teammate Handoff & Server Deployment Guide

This guide lets **any teammate or fresh cloud server** reproduce the entire 4-repo Campusly AI Engine live demo — keys, environment variables, Docker stack, Caddy reverse proxy, spotless dummy database, and the 4-Act linear walkthrough — **without copying `.local/` or `.env` files**.

> **Why `.local/` and `.env` are NOT in GitHub:** They contain machine-specific private Ed25519 keys (`*.pem`), random DB passwords, and your LLM API key. Instead, tracked script [`scripts/bootstrap_demo.py`](../../scripts/bootstrap_demo.py) regenerates everything locally on any laptop or server from just **one** secret: `CAMPUSLY_AI_LLM_API_KEY`.

---

## 1. Zero-to-Live Reproduction (Any Teammate or Fresh Server)

### Prerequisites
- Docker Engine + Docker Compose v2 (`docker compose version`)
- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)
- Node.js 20+ & `npm`
- Go 1.25+ *(only on first boot to compile `campusly-messaging-engine/.local/image/messaging`)*
- One valid `CAMPUSLY_AI_LLM_API_KEY` (all other secrets are auto-generated randomly)

### Step 1 — Clone All 4 Repositories Side-by-Side
```bash
mkdir -p ~/campusly-demo && cd ~/campusly-demo
git clone -b main https://github.com/chandra-deb/campusly-messaging-engine.git
git clone -b grp-core-assistant https://github.com/chandra-deb/Campusly-Core.git
git clone -b grp-ai-engine https://github.com/chandra-deb/campusly-ai-engine.git
git clone -b grp-h5-assistant https://github.com/chandra-deb/Campusly-Frontend.git
```

### Step 2 — Bootstrap Keys, Random `.env`s & Deploy Bundle

**Option A — Local Laptop:**
```bash
cd ~/campusly-demo/campusly-ai-engine
uv sync
CAMPUSLY_AI_LLM_API_KEY="sk-your-key" uv run python scripts/bootstrap_demo.py
```

**Option B — Public Cloud Server (IP or Domain behind Caddy on Port 80 / 443):**
```bash
cd ~/campusly-demo/campusly-ai-engine
uv sync
CAMPUSLY_AI_LLM_API_KEY="sk-your-key" uv run python scripts/bootstrap_demo.py \
  --public-url https://demo.yourdomain.com
# Or with a bare server IP (HTTP on port 80):
# --public-url http://203.0.113.10
```

What `bootstrap_demo.py` creates automatically (all gitignored):
- Fresh Ed25519 keypairs for **Messaging**, **Core → AI**, and **AI → Core**
- Random `.env` files for Core, AI Engine, and Frontend (only `CAMPUSLY_AI_LLM_API_KEY` is real; unused email/SMS/push services are safely disabled)
- Default loopback ports chosen to avoid a standard local dev stack: Core API `8001`, Core DB `55433`, Core Redis `56379`, AI API `8095`, AI DB `55432` (Messaging uses `28094–28097`). Override with `--core-port`, `--core-db-port`, `--core-redis-port`, `--ai-port`, `--ai-db-port`.
- `.local/demo-deploy/up.sh`, `reset-demo.sh`, `down.sh`, Docker Compose overrides, and (in server mode) a single-origin `Caddyfile` routing:
  - `/` → static built `Campusly-Frontend/dist/build/h5`
  - `/api/*` → `Campusly-Core` (`127.0.0.1:8001`)
  - `/messaging/*` → Messaging HTTP API (`127.0.0.1:28094`)
  - `/messaging-ws/*` → Messaging Edge WebSocket (`127.0.0.1:28096`)
  - `campusly-ai-engine` stays **100% private** on the internal Docker network (`http://ai-api:8095`)

> **Existing local dev stacks:** `up.sh` runs preflight via `scripts/verify_demo_stack.py` before touching anything. It refuses occupied ports and refuses to reuse an existing `campusly-messaging-cams-local` stack whose `/public.json` keyring differs from this bootstrap's key. Pass alternate port flags for conflicts, or stop your existing messaging stack with `scripts/local_cams_down.sh` first. `down.sh` only stops Messaging if bootstrap started it.

### Step 3 — Boot the Entire 4-Repo Stack
```bash
bash .local/demo-deploy/up.sh
```
`up.sh` preflights ports, starts messaging → Core → AI Engine, waits for readiness, then runs `scripts/verify_demo_stack.py` automatically (Core `/docs`, AI `/readyz` + `/metrics`, messaging/vendor endpoints, AI DB migration head `0004_v2_personal_assistant`, non-root AI container uid, F8 `join_floor` worker settings, and CAMS → `http://ai-api:8095/readyz` Docker DNS reachability). You can rerun the checks manually:
```bash
uv run python scripts/verify_demo_stack.py --core-port 8001 --ai-port 8095
```
- **Server mode:** Builds the H5 bundle and brings Caddy live at your `--public-url` automatically.
- **Local mode:** Start the Frontend dev server in a second terminal:
  ```bash
  cd ~/campusly-demo/Campusly-Frontend
  npm run dev:h5 -- --host 127.0.0.1 --port 5173 --strictPort
  ```

### Step 4 — Seed / Reset the Spotless Demo Database (Repeatable Anytime!)
```bash
# Daytime presentation (Session 2 live 09:00–21:00 Asia/Shanghai all day):
bash .local/demo-deploy/reset-demo.sh --mode daytime --demo-date 2026-12-24

# Late-night rehearsal (00:00–07:59 Asia/Shanghai — anchors Session 2 right around current clock):
bash .local/demo-deploy/reset-demo.sh --mode now
```

> **Tip before your defense:** Run `reset-demo.sh --mode daytime` 10 minutes before presenting to wipe all test messages/proposals across Core, AI Engine, Messaging, and Redis and restore the exact clean starting state in ~5 seconds.

### Step 5 — Optional Live V2 Agent Smoke
After seeding, verify the deterministic seeded accounts, RBAC, Personal Assistant provisioning, and AI DB persistence:
```bash
uv run python scripts/smoke_demo_agent.py
# Add --live to exercise live LLM paths (DM Draft reply + @assistant F8 reply):
uv run python scripts/smoke_demo_agent.py --live
# Expected final line: DEMO_AGENT_SMOKE=PASS
```
If you used non-default bootstrap ports, pass `--cams-api-url http://127.0.0.1:<core-port>/api` and `--ai-db-container <ai-project>-db-1`.

| Symptom | Cause | Fix |
| --- | --- | --- |
| `up.sh` preflight fails with `port ... in use` | Another stack publishes that port (e.g. local dev `cams` or `v2-e2e-ai`) | Stop it or rerun `bootstrap_demo.py` with alternate `--core-port` / `--core-db-port` / `--core-redis-port` / `--ai-port` / `--ai-db-port`; Messaging ports `28094–28097` require stopping `campusly-messaging/scripts/local_cams_down.sh` first |
| Preflight reports existing messaging stack key mismatch | A running `campusly-messaging-cams-local` stack mounts a different `/public.json` | Stop it with `scripts/local_cams_down.sh` before `up.sh`, or reuse the same bootstrap keyring |
| `down.sh` prints `Skipping messaging stack teardown` | Bootstrap did not start the existing Messaging stack (no `messaging.started` marker) | Expected non-destructive behavior; stop that stack separately if desired |
| `verify_demo_stack.py` reports migration mismatch | AI Engine DB is not at `0004_v2_personal_assistant` | Wait for the `migrate` service or run `docker compose -p campusly-demo-ai ... up -d migrate`; update `--expected-ai-migration` only when a new migration is added |

### Manual `seed_demo.py` Invocation (Custom External DB URLs)
If you manage databases outside the generated Docker Compose stack:
```bash
uv run python scripts/seed_demo.py --reset --mode daytime --demo-date 2026-12-24 \
  --cams-api-url https://<your-core-domain>/api \
  --cams-db-url postgresql://<user>:<pass>@<host>:5432/<camps_db> \
  --ai-db-url postgresql://<user>:<pass>@<host>:5432/<campusly_ai_db> \
  --messaging-db-url postgresql://<user>:<pass>@<host>:5432/<messaging_db> \
  --redis-url redis://<host>:6379/0
```

---

## 2. Sanitized Demo Accounts & Seeded Data

All 21 accounts are 100% fictional (`DemoPass123!` default; override via `DEMO_ACCOUNT_PASSWORD`):

| Role | Name | Student ID (Login) | Email | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **Org President** | **Lin Wei** | `202383000001` | `202383000001@nuist.edu.cn` | Active `PRESIDENT` of **CESS** (1 org → silent auto-select). Main organizer window. |
| **Regular Student** | **Ayesha Rahman** | `202383000002` | `202383000002@nuist.edu.cn` | Registered student (no Personal Assistant access → RBAC proof). Secondary window. |
| **Volunteer #1 ("Rahim")** | **Rahim Uddin** | `202383000008` | `202383000008@nuist.edu.cn` | First Rahim (CST) — triggers deterministic volunteer disambiguation chips. |
| **Volunteer #2 ("Rahim")** | **Rahim Hassan** | `202383000019` | `202383000019@nuist.edu.cn` | Second Rahim (AI) — ensures AI never guesses the wrong volunteer. |
| **Volunteer #3 ("Sara")** | **Sara Ahmed** | `202383000012` | `202383000012@nuist.edu.cn` | Unambiguous volunteer match (IET). |
| **Cohort (16 more)** | `202383000003`–`202383000021` | — | — | 20 total registered students in `AI & Python Bootcamp`. |

**Seeded Activities (CESS):**
1. **`AI & Python Bootcamp` (`ACTIVE` — happening NOW):**
   - **Session 1 (Yesterday, `COMPLETED`):** `STATIC_QR` attendance window with **16/20 checked in (80%)**.
   - **Session 2 (Today, `ONGOING NOW`, Engineering Hall B201):** 0 attendance windows, 0 volunteers → unambiguous target for implicit *"this session"* commands.
   - Pre-linked V1 AI-assisted Group Chat (`AI & Python Bootcamp`, mode `auto`) with `Lin Wei`, `Ayesha Rahman`, `Rahim Uddin`, and `Sara Ahmed` joined.
2. **`Fall Code Sprint 2026` (`COMPLETED` — last month):** Historical competition supporting fuzzy cloning if asked in Q&A.
3. **Open slot for Live Creation:** **`Cloud & Docker Workshop`** is created, refined, and published live during Act 1.

---

## 3. Locked 4-Act Linear Walkthrough (~5.5 Minutes)

Keep two browser windows (or profiles): **Window A = Lin Wei (President)**, **Window B = Ayesha Rahman (Student)**.

### Act 1 — Conversational Activity Creation, Revision Diff & Atomic Publish (V2)
*(Window A → Chat Inbox → Pinned **Personal Assistant**)*

1. **Prompt 1 (Create Draft Proposal `r1`):**
   > `Create a workshop called Cloud & Docker Workshop next Friday 2-5pm at Engineering Hall B201, max 60 seats, waitlist 20, registration closes Thursday midnight.`
   - **Expected:** AI parses `Asia/Shanghai` time → runs Core dry-run validation → renders **Proposal Card `r1`** with **`Create & Publish`** / **`Save as Draft`** / **`Cancel`**.
2. **Prompt 2 (Multi-Turn Refinement `r1 → r2`):**
   > `Actually move the start time to 2:30pm and increase max seats to 80.`
   - **Expected:** **Proposal Card `r2`** appears with highlighted **"Updated from rev 1"** diff box; **Rev 1 card flips to `Superseded`** (buttons locked).
3. **Action:** Tap **`Create & Publish`** → card flips to **`Approved · Published`** with **`Open Activity`** and **`Open Group`** buttons. Tap **`Open Activity`** briefly (2–3s) to prove the event is live, then return to Personal Assistant DM.

### Act 2 — Implicit Ongoing-Session Event-Day Ops & Volunteer Disambiguation (V2)
*(Window A → Same **Personal Assistant** DM)*

4. **Prompt 3 (Live Attendance Report):**
   > `Show me today's attendance report.`
   - **Expected:** Structured **Report Card** for **`AI & Python Bootcamp`** (`20 registered`, Session 1 `16/20 · 80%`, Session 2 live).
5. **Prompt 4 (Implicit Context — NO Activity Name Needed!):**
   > `Create a 30-minute attendance window right now and make Rahim and Sara volunteers for this session.`
   - **Expected:** AI automatically infers ongoing **`AI & Python Bootcamp` (Session 2)** from its trusted live-session context → detects **two Rahims** → refuses to guess and displays clickable disambiguation chips!
6. **Action:** Tap **`Rahim Uddin · 202383000008 · CST`** chip → AI posts atomic bundled **Proposal Card** (`Live · 30 min Volunteer QR` + hydrated `Rahim Uddin` & `Sara Ahmed`) → tap **`Approve`** → **`Done`**.

### Act 3 — RBAC Proof, Group Assistant Q&A & Silent Leader Learning (V1)
*(Switch to Window B — **Ayesha Rahman (Student)**)*

7. **RBAC Proof:** Open Chat Inbox → **no Personal Assistant row** (`eligible: false`). Open Activities list → **`Cloud & Docker Workshop`** (published in Act 1) is live!
8. **Prompt 5 (Student in `AI & Python Bootcamp` Group Chat — Live Core Grounding):**
   > `Where is today's session held and what time does it end?`
   - **Expected:** AI replies in seconds with **`Engineering Hall B201`** and the exact live session end time in **`Asia/Shanghai`** local time + source tag.
9. **Prompt 6 (Student in `AI & Python Bootcamp` Group Chat — Honest Escalation):**
   > `Do we need to bring our own laptops with Python installed?`
   - **Expected:** Not on the activity page → AI honestly states it doesn't know yet and escalates to leaders.
10. **Prompt 7 *(Switch to Window A — President in `AI & Python Bootcamp` Group Chat)*:**
    > `Yes, please bring a laptop with Python 3.12 installed.`
    - **Expected:** AI **silently saves** the rule as group knowledge (verifiable immediately in **Group info → Assistant** Leader Panel!).

### Act 4 — Private 1:1 DM `Draft reply` Closing Loop (V1 M4)
*(Window B → 1:1 DM with **Lin Wei**, then Window A → same DM)*

11. **Prompt 8 *(Window B — Student private DM to Lin Wei)*:**
    > `Hey Lin Wei! Quick question — where is today's AI & Python Bootcamp session and do we need to bring laptops?`
12. **Action *(Window A — President opens Student's DM)*:**
    - Tap **`Draft reply`** → AI reads BOTH live Core (`Engineering Hall B201`, local campus time) AND the newly learned laptop rule (`Python 3.12`) with **zero DM storage**, inserting a ready-to-send reply with source citations → tap **`Send`**!

---

## 4. Optional: Re-Record the Master Study Video Anytime
```bash
cd campusly-ai-engine
bash .local/demo-deploy/reset-demo.sh
env -u HTTP_PROXY -u HTTPS_PROXY uv run --with playwright python scripts/record_demo_video.py
```
Outputs `../demo-recordings/campusly-ai-engine-live-demo.mp4` and 18 Retina screenshots under `../demo-recordings/screenshots/`.
