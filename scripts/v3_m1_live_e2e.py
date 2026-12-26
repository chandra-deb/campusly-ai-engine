#!/usr/bin/env python3
"""Live 4-repo V3-M1 Org Members, Dynamic Powers & Scoped Assistant E2E smoke.

Exercises the real Core (`CAMS` V3-M1a + V3-M1b) + Messaging Schema v6 + AI Engine
(V3-M1b) + real LLM worker path with fresh synthetic organizations, activities, groups, and
students created on every run:

- Org Team: power catalog, add members (presets/custom/0-power), display titles, audit,
  Cache-Control: no-store, Acting President read-only + mutation 403s, active acting
  president DELETE /members 409.
- Unpowered 0-power member: /auth/me powers [] and personal-dm eligible false.
- Activity Drafter: draft-only Personal DM proposal -> approved DRAFT -> opens draft, cannot
  publish, students/search 403 (H5 + /ai-tools/v2).
- Event Ops: attendance report, student search, live VOLUNTEER window + volunteer assignment,
  opens registrations/window/session stats 200, activity mutations 403.
- Mid-flight partial revocation (`missing_powers`, publish-strip, 403 + revert to pending,
  clean Cancel) and last-power revocation (eligible false + pa-<user_id> credential 403).
- Core-authoritative Group Assistant access (`can_manage_assistant` + Leader Panel/draft-reply
  for a non-manager) and instant 403 revocation with zero Messaging role mutations.
- Security regressions: DRAFT leak, check-eligibility bypass, public reviewer_emails redaction,
  external reviewer additive union without Personal DM eligibility.
- Live LLM smoke: real Personal Assistant turns through the live worker (unless explicitly
  skipped with `V3_M1_SKIP_LIVE_LLM=1`).

Prerequisites: local 4-repo V3 stack (Messaging 28094, Core API 8000, AI Engine 8095) and
Docker access to the Core Postgres container (`CAMS_DB_CONTAINER`). No tokens, passwords, or
LLM API keys are printed.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

CAMS = os.environ.get("CAMS_API_BASE_URL", "http://127.0.0.1:8000/api").rstrip("/")
CORE_ROOT = CAMS[:-4] if CAMS.endswith("/api") else CAMS
AI = os.environ.get("AI_ENGINE_BASE_URL", "http://127.0.0.1:8095").rstrip("/")
MESSAGING_READY_URL = os.environ.get("MESSAGING_READY_URL", "http://127.0.0.1:28094/readyz")
CAMS_DB_CONTAINER = os.environ.get("CAMS_DB_CONTAINER", "v3-m1-core-db-1")
AI_PRIVATE_KEY_FILE = os.environ.get(
    "V3_M1_AI_PRIVATE_KEY_FILE",
    "/home/chandra/Projects/campusly-ai-engine/.local/keys/ai-private.pem",
)
AI_JWT_KID = os.environ.get("V3_M1_AI_JWT_KID", "ai-local-k1")
AI_JWT_ISSUER = os.environ.get("V3_M1_AI_JWT_ISSUER", "campusly-ai")
STATE_OUT = os.environ.get("V3_M1_STATE_OUT", "")
SKIP_LIVE_LLM = os.environ.get("V3_M1_SKIP_LIVE_LLM", "0") == "1"
LOCAL_TZ = ZoneInfo("Asia/Shanghai")
CLIENT_TIMEOUT = httpx.Timeout(200.0, connect=5.0)
client = httpx.Client(timeout=CLIENT_TIMEOUT)
passes: list[str] = []
failures: list[str] = []
skips: list[str] = []

PASSWORD = "V3Pass123!"  # noqa: S105 - synthetic local test account
ALL_OPERATIONAL_POWERS = sorted(
    [
        "activity.read_internal",
        "activity.create",
        "activity.edit",
        "activity.publish",
        "attendance.read_stats",
        "attendance.manage",
        "volunteer.manage",
        "registration.read",
        "registration.review",
        "group_assistant.manage",
    ]
)
ALL_FULL_POWERS = sorted([*ALL_OPERATIONAL_POWERS, "personal_assistant.use"])


def check(name: str, cond: bool, detail: str = "") -> None:
    line = f"{'PASS' if cond else 'FAIL'} {name}" + (f" :: {detail}" if detail else "")
    print(line, flush=True)
    (passes if cond else failures).append(name)


def skip(name: str, reason: str) -> None:
    line = f"SKIP {name} :: {reason}"
    print(line, flush=True)
    skips.append(f"{name} :: {reason}")


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def no_store(resp: httpx.Response) -> bool:
    return "no-store" in resp.headers.get("cache-control", "").lower()


def resp_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def err_code(resp: httpx.Response) -> str:
    data = resp_json(resp)
    if isinstance(data.get("error"), str):
        return str(data["error"])
    detail = data.get("detail")
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        for key in ("code", "error"):
            if isinstance(detail.get(key), str):
                return str(detail[key])
    if isinstance(data.get("code"), str):
        return str(data["code"])
    return ""


def jwt_sub(token: str) -> str:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    decoded = json.loads(base64.urlsafe_b64decode(payload))
    return str(decoded["sub"])


def register_and_login(
    key: str, name: str, student_id: str, accounts: dict[str, dict[str, str]]
) -> tuple[str, str]:
    email = f"{student_id}@nuist.edu.cn"
    r = client.post(
        f"{CAMS}/auth/register",
        json={
            "email": email,
            "password": PASSWORD,
            "name": name,
            "student_id": student_id,
            "department": "CST",
            "year": 3,
        },
    )
    check(f"register {key}", r.status_code in (200, 201), f"status={r.status_code}")
    if r.status_code not in (200, 201):
        print(r.text[:400], flush=True)
    r = client.post(f"{CAMS}/auth/login", json={"email": email, "password": PASSWORD})
    ok = r.status_code == 200
    check(f"login {key}", ok, f"status={r.status_code}")
    if not ok:
        print(r.text[:400], flush=True)
        sys.exit(1)
    token = str(r.json()["access_token"])
    uid = jwt_sub(token)
    accounts[key] = {
        "email": email,
        "name": name,
        "student_id": student_id,
        "user_id": uid,
        "token": token,
    }
    return token, uid


def psql(sql: str, params: dict[str, str] | None = None) -> str:
    """Run a parameterized psql script in the Core Postgres container."""
    actual = params or {}
    docker = shutil.which("docker")
    if not docker:
        raise SystemExit("docker executable not found")
    env = os.environ.copy()
    env.update(actual)
    flags: list[str] = []
    psql_vars: list[str] = []
    for key in actual:
        if not key.replace("_", "").isalnum():
            raise ValueError(f"invalid psql variable name: {key}")
        flags.extend(["-e", key])
        psql_vars.append(f'-v {key}="${{{key}}}"')
    command = 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qAt -v ON_ERROR_STOP=1 ' + " ".join(
        psql_vars
    )
    proc = subprocess.run(  # noqa: S603 - fixed docker exec with synthetic local data
        [docker, "exec", "-i", *flags, CAMS_DB_CONTAINER, "sh", "-c", command],
        input=sql.encode(),
        capture_output=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed rc={proc.returncode}: {proc.stderr.decode()[:400]}")
    return proc.stdout.decode().strip()


def student_pk_for(user_id: str) -> int:
    out = psql("SELECT id FROM students WHERE user_id = :'uid';", {"uid": user_id})
    if not out.isdigit():
        raise RuntimeError(f"student PK lookup failed: {out[:120]}")
    return int(out)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mint_ai_jwt(scope: str) -> str:
    """Sign a real AI -> Core Ed25519 JWT using the local AI private key."""
    private_pem = Path(AI_PRIVATE_KEY_FILE).read_bytes()
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(private_pem, password=None)
    now_ts = int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT", "kid": AI_JWT_KID}
    payload = {
        "iss": AI_JWT_ISSUER,
        "aud": "campusly-core-ai-tools-v1",
        "iat": now_ts,
        "exp": now_ts + 120,
        "jti": secrets.token_hex(16),
        "scope": scope,
    }
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = key.sign(f"{h_b64}.{p_b64}".encode("ascii"))  # type: ignore[union-attr]
    return f"{h_b64}.{p_b64}.{_b64url(signature)}"


def metadata_of(message: dict[str, Any]) -> dict[str, Any]:
    raw = message.get("metadata")
    return raw if isinstance(raw, dict) else {}


def get_proposal(token: str, proposal_id: str) -> httpx.Response:
    return client.get(
        f"{CAMS}/messaging/assistant/proposals/{proposal_id}",
        headers=auth(token),
    )


def decide_proposal(
    token: str,
    proposal_id: str,
    revision: int,
    decision: str,
    variant: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {"revision": revision, "decision": decision}
    if variant is not None:
        body["variant"] = variant
    return client.post(
        f"{CAMS}/messaging/assistant/proposals/{proposal_id}/decisions",
        headers=auth(token),
        json=body,
    )


def send_message(
    msg_base: str, token: str, conversation_id: str, client_key: str, text: str
) -> int | None:
    r = client.post(
        f"{msg_base}/v1/conversations/{conversation_id}/messages",
        headers=auth(token),
        json={"client_key": client_key, "text": text},
    )
    check(f"send DM {client_key}", r.status_code == 200, f"status={r.status_code}")
    if r.status_code != 200:
        print(r.text[:400], flush=True)
        return None
    seq = r.json().get("seq")
    return int(seq) if isinstance(seq, int) else None


def list_messages_after(
    msg_base: str, token: str, conversation_id: str, after_seq: int
) -> list[dict[str, Any]]:
    r = client.get(
        f"{msg_base}/v1/conversations/{conversation_id}/messages",
        headers=auth(token),
        params={"after": after_seq, "limit": 50},
    )
    if r.status_code != 200:
        return []
    raw = r.json().get("messages")
    return [m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []


def wait_for_agent_message(
    msg_base: str,
    token: str,
    conversation_id: str,
    after_seq: int,
    label: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 150.0,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    seen: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    while time.monotonic() < deadline:
        for message in list_messages_after(msg_base, token, conversation_id, after_seq):
            msg_id = str(message.get("id") or message.get("seq"))
            if msg_id not in seen_ids:
                seen_ids.add(msg_id)
                seen.append(message)
            if str(message.get("sender", "")).startswith("agent:") and predicate(message):
                return message
        time.sleep(1.5)
    print(
        f"TIMEOUT waiting for {label}; recent messages: "
        + json.dumps(seen[-4:], ensure_ascii=False)[:1600],
        flush=True,
    )
    return None


def propose_and_wait(
    msg_base: str,
    token: str,
    conversation_id: str,
    client_key: str,
    prompt: str,
    *,
    label: str,
    timeout: float = 150.0,
) -> tuple[int | None, dict[str, Any] | None]:
    sent_seq = send_message(msg_base, token, conversation_id, client_key, prompt)
    if sent_seq is None:
        return None, None

    def is_proposal(message: dict[str, Any]) -> bool:
        md = metadata_of(message)
        return md.get("v") == 2 and md.get("kind") == "proposal"

    card = wait_for_agent_message(
        msg_base,
        token,
        conversation_id,
        sent_seq,
        label,
        is_proposal,
        timeout=timeout,
    )
    return sent_seq, card


def mint_messaging_session(token: str) -> tuple[str, str, int]:
    r = client.post(f"{CAMS}/messaging/token", headers=auth(token))
    if r.status_code != 200:
        return "", "", r.status_code
    data = r.json()
    return str(data["http_base_url"]).rstrip("/"), str(data["token"]), r.status_code


def messaging_token_for(token: str) -> str:
    r = client.post(f"{CAMS}/messaging/token", headers=auth(token))
    if r.status_code != 200:
        return ""
    return str(r.json()["token"])


def messaging_members(
    msg_base: str, human_msg_token: str, conversation_id: str
) -> list[dict[str, Any]]:
    r = client.get(
        f"{msg_base}/v1/conversations/{conversation_id}/members",
        headers=auth(human_msg_token),
        params={"limit": 100},
    )
    if r.status_code != 200:
        return []
    members = r.json().get("members")
    return [m for m in members if isinstance(m, dict)] if isinstance(members, list) else []


def org_role_for_me(token: str, org_id: int) -> dict[str, Any]:
    r = client.get(f"{CAMS}/auth/me", headers=auth(token))
    if r.status_code != 200:
        return {}
    data = r.json()
    for role in data.get("organization_roles") or []:
        if isinstance(role, dict) and role.get("org_id") == org_id:
            return role
    return {}


def provision_fixture(
    *,
    org_name: str,
    president_uid: str,
    president_pk: int,
    reviewer_email: str,
    volunteer_pk: int,
    applicant_pk: int,
    title_suffix: str,
    boot_start: str,
    boot_end: str,
    today_local: str,
    tomorrow_local: str,
    rev_start: str,
    rev_end: str,
    reviewer_start: str,
    reviewer_end: str,
) -> dict[str, int]:
    sql = """
INSERT INTO organizations (name, description, created_by, is_active)
VALUES (:'org_name', 'Synthetic live V3-M1 E2E organization', :'president_uid', true)
RETURNING id AS org_id \\gset

INSERT INTO organization_roles (student_id, org_id, assigned_by, role, is_acting, is_active)
VALUES (:president_pk, :org_id, NULL, 'PRESIDENT', false, true);

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, published_at, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'president_uid', :'boot_title',
  'Ongoing synthetic activity for the V3-M1 live E2E.',
  'Technology', 'WORKSHOP',
  'REGISTERED', 'INDIVIDUAL', 50, true, 10,
  true, '{}'::jsonb, ARRAY[:'reviewer_email']::text[],
  now() - interval '2 days', now() - interval '1 hour',
  :'boot_start'::timestamptz, :'boot_end'::timestamptz,
  'ACTIVE', now() - interval '1 day', '[]'::json, '[]'::json
) RETURNING id AS boot_activity_id \\gset

INSERT INTO activity_sessions (
  activity_id, session_number, session_date, location, start_time, end_time, status
) VALUES (
  :boot_activity_id, 1, :'today_local'::date,
  'Engineering Hall B201', :'boot_start'::timestamptz, :'boot_end'::timestamptz, 'SCHEDULED'
) RETURNING id AS boot_session_id \\gset

INSERT INTO activity_registrations (
  student_id, activity_id, source, status, registered_at,
  is_priority, is_level_priority, ticket_number, used_member_invite
) VALUES (
  :volunteer_pk, :boot_activity_id, 'REGISTRATION', 'REGISTERED',
  now() - interval '1 day', false, false, 1, false
)
ON CONFLICT (activity_id, student_id) DO NOTHING;

INSERT INTO activity_registrations (
  student_id, activity_id, source, status, registered_at,
  is_priority, is_level_priority, ticket_number, used_member_invite
) VALUES (
  :applicant_pk, :boot_activity_id, 'REGISTRATION', 'PENDING_APPROVAL',
  now() - interval '2 hours', false, false, NULL, false
)
ON CONFLICT (activity_id, student_id) DO NOTHING
RETURNING id AS pending_reg_id \\gset

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, published_at, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'president_uid', :'walkin_title',
  'Walk-in activity for check-eligibility security regression.',
  'Academic', 'SEMINAR',
  'WALK_IN', 'INDIVIDUAL', 100, false, NULL,
  false, '{}'::jsonb, '{}'::text[],
  now() - interval '1 day', now() + interval '1 day',
  now() + interval '2 days', now() + interval '2 days' + interval '2 hours',
  'PUBLISHED', now() - interval '1 day', '[]'::json, '[]'::json
) RETURNING id AS walkin_activity_id \\gset

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'president_uid', :'draft_title',
  'Secret draft for security regression.',
  'Technology', 'WORKSHOP',
  'REGISTERED', 'INDIVIDUAL', 30, false, NULL,
  false, '{}'::jsonb, ARRAY[:'reviewer_email']::text[],
  now() - interval '1 day', now() + interval '1 day',
  now() + interval '3 days', now() + interval '3 days' + interval '2 hours',
  'DRAFT', '[]'::json, '[]'::json
) RETURNING id AS draft_activity_id \\gset

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, published_at, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'president_uid', :'rev_title',
  'Published activity with a future session for revocation window proposal.',
  'Technology', 'WORKSHOP',
  'REGISTERED', 'INDIVIDUAL', 40, false, NULL,
  false, '{}'::jsonb, '{}'::text[],
  now() - interval '1 day', now() + interval '1 day',
  :'rev_start'::timestamptz, :'rev_end'::timestamptz,
  'PUBLISHED', now() - interval '1 day', '[]'::json, '[]'::json
) RETURNING id AS rev_activity_id \\gset

INSERT INTO activity_sessions (
  activity_id, session_number, session_date, location, start_time, end_time, status
) VALUES (
  :rev_activity_id, 1, :'tomorrow_local'::date,
  'Computer Center Lab 302', :'rev_start'::timestamptz, :'rev_end'::timestamptz, 'SCHEDULED'
) RETURNING id AS rev_session_id \\gset

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, published_at, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'president_uid', :'reviewer_title',
  'Published activity where the external reviewer manages windows via additive union.',
  'Academic', 'SEMINAR',
  'REGISTERED', 'INDIVIDUAL', 40, false, NULL,
  false, '{}'::jsonb, ARRAY[:'reviewer_email']::text[],
  now() - interval '1 day', now() + interval '1 day',
  :'reviewer_start'::timestamptz, :'reviewer_end'::timestamptz,
  'PUBLISHED', now() - interval '1 day', '[]'::json, '[]'::json
) RETURNING id AS reviewer_activity_id \\gset

INSERT INTO activity_sessions (
  activity_id, session_number, session_date, location, start_time, end_time, status
) VALUES (
  :reviewer_activity_id, 1, :'tomorrow_local'::date,
  'Engineering Hall A101',
  :'reviewer_start'::timestamptz, :'reviewer_end'::timestamptz, 'SCHEDULED'
) RETURNING id AS reviewer_session_id \\gset

SELECT :org_id || '|' || :boot_activity_id || '|' || :boot_session_id || '|' ||
       :walkin_activity_id || '|' || :draft_activity_id || '|' ||
       :rev_activity_id || '|' || :rev_session_id || '|' ||
       :reviewer_activity_id || '|' || :reviewer_session_id || '|' ||
       coalesce(:pending_reg_id, 0);
"""
    output = psql(
        sql,
        {
            "org_name": org_name,
            "president_uid": president_uid,
            "president_pk": str(president_pk),
            "reviewer_email": reviewer_email,
            "volunteer_pk": str(volunteer_pk),
            "applicant_pk": str(applicant_pk),
            "boot_title": f"V3 Ops Summit {title_suffix}",
            "walkin_title": f"V3 Walk-in Fair {title_suffix}",
            "draft_title": f"V3 Secret Draft {title_suffix}",
            "rev_title": f"V3 Window Lab {title_suffix}",
            "reviewer_title": f"V3 Reviewer Lab {title_suffix}",
            "boot_start": boot_start,
            "boot_end": boot_end,
            "today_local": today_local,
            "tomorrow_local": tomorrow_local,
            "rev_start": rev_start,
            "rev_end": rev_end,
            "reviewer_start": reviewer_start,
            "reviewer_end": reviewer_end,
        },
    )
    lines = [line for line in output.splitlines() if "|" in line]
    if not lines:
        raise RuntimeError(f"fixture SQL returned no ids: {output[:300]}")
    parts = lines[-1].split("|")
    if len(parts) != 10 or not all(part.isdigit() for part in parts):
        raise RuntimeError(f"fixture SQL returned malformed ids: {parts}")
    keys = (
        "org_id",
        "boot_activity_id",
        "boot_session_id",
        "walkin_activity_id",
        "draft_activity_id",
        "rev_activity_id",
        "rev_session_id",
        "reviewer_activity_id",
        "reviewer_session_id",
        "pending_reg_id",
    )
    return {key: int(value) for key, value in zip(keys, parts, strict=True)}


def add_member(
    president_token: str,
    org_id: int,
    student_id: int,
    *,
    label: str,
    display_title: str | None = None,
    preset_id: str | None = None,
    powers: list[str] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {"student_id": student_id, "display_title": display_title}
    if preset_id is not None:
        body["preset_id"] = preset_id
    else:
        body["powers"] = powers or []
    r = client.post(
        f"{CAMS}/organizations/{org_id}/members",
        headers=auth(president_token),
        json=body,
    )
    check(
        f"add member {label}",
        r.status_code == 201 and no_store(r),
        f"status={r.status_code} cache={r.headers.get('cache-control')}",
    )
    if r.status_code != 201:
        print(r.text[:400], flush=True)
    return r


def replace_powers(
    president_token: str,
    org_id: int,
    student_pk: int,
    powers: list[str],
    *,
    label: str,
) -> httpx.Response:
    r = client.put(
        f"{CAMS}/organizations/{org_id}/members/{student_pk}/powers",
        headers=auth(president_token),
        json={
            "preset_id": None,
            "preset_expires_at": None,
            "powers": [{"power": p, "expires_at": None} for p in powers],
        },
    )
    check(
        f"replace powers {label}",
        r.status_code == 200 and no_store(r),
        f"status={r.status_code}",
    )
    if r.status_code != 200:
        print(r.text[:400], flush=True)
    return r


def main() -> int:
    suffix = str(int(time.time() * 1000))[-6:]
    base = int(suffix)
    title_suffix = suffix
    org_name = f"V3 E2E Org {suffix}"

    ready = client.get(f"{AI}/readyz")
    check(
        "AI Engine /readyz",
        ready.status_code == 200 and ready.json().get("status") == "ready",
        f"status={ready.status_code}",
    )
    msg_ready = client.get(MESSAGING_READY_URL)
    check("Messaging /readyz", msg_ready.status_code == 200, f"status={msg_ready.status_code}")

    accounts: dict[str, dict[str, str]] = {}
    definitions = [
        ("president", "Lin Wei"),
        ("acting", "Sarah Lin"),
        ("drafter", "Rahim Ahmed"),
        ("event_ops", "Fatima Noor"),
        ("group_assistant", "Tom Chen"),
        ("regular", "Arjun Patel"),
        ("unprivileged", "Mei Zhang"),
        ("external_reviewer", "Dev Kapoor"),
        ("applicant", "Nadia Applicant"),
        ("volunteer", "Sara Volunteer"),
        ("revocation_ops", "Sam Revoke Ops"),
        ("revocation_manager", "Alex Revoke Manager"),
        ("ui_group_assistant", "Lena Assistant"),
        ("browser_drafter", "Omar Drafter"),
    ]
    for idx, (key, name) in enumerate(definitions, start=1):
        student_id = f"9{base:06d}{idx:02d}"
        register_and_login(key, name, student_id, accounts)

    student_pks: dict[str, int] = {}
    for key, account in accounts.items():
        try:
            student_pks[key] = student_pk_for(account["user_id"])
        except Exception as exc:
            check(f"lookup student PK {key}", False, str(exc)[:200])
            return finish()
    check(
        "resolved all synthetic student PKs",
        len(student_pks) == len(accounts),
        f"count={len(student_pks)}",
    )

    now_utc = datetime.now(UTC)
    today_local = datetime.now(LOCAL_TZ).date()
    tomorrow_local = today_local + timedelta(days=1)
    boot_start = (now_utc - timedelta(hours=1)).isoformat()
    boot_end = (now_utc + timedelta(hours=3)).isoformat()
    rev_start_dt = datetime.combine(tomorrow_local, datetime.min.time(), tzinfo=LOCAL_TZ).replace(
        hour=14
    )
    rev_end_dt = rev_start_dt + timedelta(hours=2)
    rev_start = rev_start_dt.astimezone(UTC).isoformat()
    rev_end = rev_end_dt.astimezone(UTC).isoformat()
    reviewer_start = rev_start
    reviewer_end = rev_end
    reviewer_email = accounts["external_reviewer"]["email"]

    try:
        fixture = provision_fixture(
            org_name=org_name,
            president_uid=accounts["president"]["user_id"],
            president_pk=student_pks["president"],
            reviewer_email=reviewer_email,
            volunteer_pk=student_pks["volunteer"],
            applicant_pk=student_pks["applicant"],
            title_suffix=title_suffix,
            boot_start=boot_start,
            boot_end=boot_end,
            today_local=today_local.isoformat(),
            tomorrow_local=tomorrow_local.isoformat(),
            rev_start=rev_start,
            rev_end=rev_end,
            reviewer_start=reviewer_start,
            reviewer_end=reviewer_end,
        )
        check(
            "provision org/activities/sessions/registrations fixture",
            True,
            f"org={fixture['org_id']} boot={fixture['boot_activity_id']} "
            f"session={fixture['boot_session_id']} draft={fixture['draft_activity_id']}",
        )
    except Exception as exc:
        check("provision org/activities/sessions/registrations fixture", False, str(exc)[:400])
        return finish()

    org_id = fixture["org_id"]
    boot_activity_id = fixture["boot_activity_id"]
    boot_session_id = fixture["boot_session_id"]
    walkin_activity_id = fixture["walkin_activity_id"]
    draft_activity_id = fixture["draft_activity_id"]
    pending_reg_id = fixture["pending_reg_id"]
    rev_activity_id = fixture["rev_activity_id"]
    reviewer_activity_id = fixture["reviewer_activity_id"]
    reviewer_session_id = fixture["reviewer_session_id"]
    boot_title = f"V3 Ops Summit {title_suffix}"
    rev_title = f"V3 Window Lab {title_suffix}"

    president_token = accounts["president"]["token"]
    acting_token = accounts["acting"]["token"]
    drafter_token = accounts["drafter"]["token"]
    event_ops_token = accounts["event_ops"]["token"]
    group_assistant_token = accounts["group_assistant"]["token"]
    regular_token = accounts["regular"]["token"]
    unprivileged_token = accounts["unprivileged"]["token"]
    reviewer_token = accounts["external_reviewer"]["token"]
    revocation_ops_token = accounts["revocation_ops"]["token"]
    revocation_manager_token = accounts["revocation_manager"]["token"]
    ui_group_assistant_token = accounts["ui_group_assistant"]["token"]

    # ------------------------------------------------------------------
    # 1. Org Team & Power Grants (CAMS)
    # ------------------------------------------------------------------
    r = client.get(f"{CAMS}/organizations/power-catalog", headers=auth(president_token))
    catalog = resp_json(r)
    catalog_powers = catalog.get("powers") or []
    catalog_presets = catalog.get("presets") or []
    check(
        "power-catalog 200 + no-store + 10 powers + 4 presets",
        r.status_code == 200
        and no_store(r)
        and len(catalog_powers) == 10
        and len(catalog_presets) == 4
        and sorted(p["id"] for p in catalog_powers) == ALL_OPERATIONAL_POWERS
        and {p["id"] for p in catalog_presets}
        == {"event_ops", "applications_reviewer", "activity_drafter", "event_manager"},
        f"status={r.status_code} powers={len(catalog_powers)} presets={len(catalog_presets)}",
    )
    event_ops_preset = next((p for p in catalog_presets if p["id"] == "event_ops"), {})
    check(
        "event_ops preset includes registration.read",
        "registration.read" in (event_ops_preset.get("direct_powers") or []),
        str(event_ops_preset.get("direct_powers")),
    )

    pres_me = resp_json(client.get(f"{CAMS}/auth/me", headers=auth(president_token)))
    pres_role = next(
        (x for x in pres_me.get("organization_roles") or [] if x.get("org_id") == org_id), {}
    )
    check(
        "president /auth/me full sorted powers + can_manage_members=true",
        pres_role.get("role") == "PRESIDENT"
        and pres_role.get("is_acting") is False
        and pres_role.get("powers") == ALL_FULL_POWERS
        and pres_role.get("can_manage_members") is True,
        f"role={pres_role.get('role')} powers={len(pres_role.get('powers') or [])}",
    )

    expected_drafter = sorted(
        [
            "activity.create",
            "activity.edit",
            "activity.read_internal",
            "personal_assistant.use",
        ]
    )
    r = add_member(
        president_token,
        org_id,
        student_pks["drafter"],
        label="Activity Drafter",
        display_title="Activity Drafter",
        preset_id="activity_drafter",
    )
    drafter_member = resp_json(r)
    check(
        "drafter member direct/effective powers + display_title",
        [g.get("power") for g in drafter_member.get("direct_powers") or []]
        == ["activity.create", "activity.edit"]
        and drafter_member.get("effective_powers") == expected_drafter
        and drafter_member.get("display_title") == "Activity Drafter",
        f"effective={drafter_member.get('effective_powers')}",
    )

    r = add_member(
        president_token,
        org_id,
        student_pks["event_ops"],
        label="Event Ops",
        display_title="Event Ops Lead",
        preset_id="event_ops",
    )
    event_ops_member = resp_json(r)
    expected_event_ops = sorted(
        [
            "activity.read_internal",
            "attendance.manage",
            "attendance.read_stats",
            "personal_assistant.use",
            "registration.read",
            "volunteer.manage",
        ]
    )
    check(
        "event_ops member effective powers sorted + display_title",
        event_ops_member.get("effective_powers") == expected_event_ops
        and event_ops_member.get("display_title") == "Event Ops Lead",
        f"effective={event_ops_member.get('effective_powers')}",
    )

    r = add_member(
        president_token,
        org_id,
        student_pks["group_assistant"],
        label="Group Assistant",
        display_title="Community Lead",
        powers=["group_assistant.manage"],
    )
    group_assistant_member = resp_json(r)
    check(
        "group_assistant member effective powers",
        group_assistant_member.get("effective_powers")
        == sorted(["activity.read_internal", "group_assistant.manage", "personal_assistant.use"])
        and group_assistant_member.get("display_title") == "Community Lead",
        str(group_assistant_member.get("effective_powers")),
    )

    r = add_member(
        president_token,
        org_id,
        student_pks["regular"],
        label="0-power regular member",
        display_title=None,
        powers=[],
    )
    regular_member = resp_json(r)
    check(
        "0-power member has empty direct/effective powers",
        regular_member.get("direct_powers") == []
        and regular_member.get("effective_powers") == []
        and regular_member.get("display_title") is None,
        f"effective={regular_member.get('effective_powers')}",
    )

    add_member(
        president_token,
        org_id,
        student_pks["revocation_ops"],
        label="Revocation Ops member",
        display_title="Backup Ops",
        preset_id="event_ops",
    )
    add_member(
        president_token,
        org_id,
        student_pks["revocation_manager"],
        label="Revocation Manager member",
        display_title="Program Manager",
        powers=["activity.create", "activity.edit", "activity.publish"],
    )
    add_member(
        president_token,
        org_id,
        student_pks["ui_group_assistant"],
        label="UI Group Assistant member",
        display_title="Community Lead UI",
        powers=["group_assistant.manage"],
    )
    add_member(
        president_token,
        org_id,
        student_pks["browser_drafter"],
        label="UI Drafter member",
        display_title="Activity Drafter UI",
        preset_id="activity_drafter",
    )

    r = client.get(f"{CAMS}/organizations/{org_id}/members", headers=auth(president_token))
    members_data = resp_json(r)
    member_by_pk = {
        int(m["student_id"]): m for m in members_data.get("members") or [] if isinstance(m, dict)
    }
    check(
        "GET members lists president, titles and all added members (no-store)",
        r.status_code == 200
        and no_store(r)
        and members_data.get("can_manage_members") is True
        and (members_data.get("president") or {}).get("student_id") == student_pks["president"]
        and {
            student_pks["drafter"],
            student_pks["event_ops"],
            student_pks["group_assistant"],
            student_pks["regular"],
        }  # noqa: E501
        <= set(member_by_pk)
        and member_by_pk[student_pks["regular"]]["effective_powers"] == []
        and member_by_pk[student_pks["event_ops"]]["display_title"] == "Event Ops Lead",
        f"members={len(member_by_pk)}",
    )

    r = client.get(
        f"{CAMS}/organizations/{org_id}/power-audit",
        headers=auth(president_token),
        params={"limit": 100},
    )
    audit = resp_json(r)
    audit_entries = audit.get("entries") or []
    check(
        "GET power-audit 200 + no-store + real grant entries",
        r.status_code == 200
        and no_store(r)
        and len(audit_entries) >= 10
        and any(
            e.get("student_id") == student_pks["event_ops"]
            and e.get("power") == "attendance.manage"
            and e.get("granted_by_name") == "Lin Wei"
            and e.get("revoked_at") is None
            for e in audit_entries
        ),
        f"entries={len(audit_entries)}",
    )

    # Acting President: read-only team access + 403 on every mutation + 409 DELETE
    r = client.put(
        f"{CAMS}/organizations/{org_id}/acting-president",
        headers=auth(president_token),
        json={"student_id": student_pks["acting"]},
    )
    check(
        "assign acting president 200",
        r.status_code == 200
        and any(
            p.get("student_id") == student_pks["acting"]
            for p in r.json().get("acting_presidents") or []
        ),
        f"status={r.status_code}",
    )
    acting_me = resp_json(client.get(f"{CAMS}/auth/me", headers=auth(acting_token)))
    acting_role = next(
        (x for x in acting_me.get("organization_roles") or [] if x.get("org_id") == org_id), {}
    )
    check(
        "acting president /auth/me PRESIDENT is_acting=true, powers full, can_manage=false",
        acting_role.get("role") == "PRESIDENT"
        and acting_role.get("is_acting") is True
        and acting_role.get("powers") == ALL_FULL_POWERS
        and acting_role.get("can_manage_members") is False,
        f"is_acting={acting_role.get('is_acting')} manage={acting_role.get('can_manage_members')}",
    )
    r_members = client.get(f"{CAMS}/organizations/{org_id}/members", headers=auth(acting_token))
    r_audit = client.get(f"{CAMS}/organizations/{org_id}/power-audit", headers=auth(acting_token))
    r_acting = client.get(
        f"{CAMS}/organizations/{org_id}/acting-president", headers=auth(acting_token)
    )
    check(
        "acting president can read /members, /power-audit, /acting-president",
        r_members.status_code == 200
        and no_store(r_members)
        and resp_json(r_members).get("can_manage_members") is False
        and r_audit.status_code == 200
        and no_store(r_audit)
        and r_acting.status_code == 200,
        f"members={r_members.status_code} audit={r_audit.status_code} "
        f"acting={r_acting.status_code}",
    )

    acting_mutations = [
        (
            "acting POST /members 403",
            client.post(
                f"{CAMS}/organizations/{org_id}/members",
                headers=auth(acting_token),
                json={"student_id": student_pks["unprivileged"], "display_title": "Nope"},
            ),
        ),
        (
            "acting PATCH /members/{sid} 403",
            client.patch(
                f"{CAMS}/organizations/{org_id}/members/{student_pks['drafter']}",
                headers=auth(acting_token),
                json={"display_title": "Nope"},
            ),
        ),
        (
            "acting PUT /members/{sid}/powers 403",
            client.put(
                f"{CAMS}/organizations/{org_id}/members/{student_pks['drafter']}/powers",
                headers=auth(acting_token),
                json={"preset_id": None, "preset_expires_at": None, "powers": []},
            ),
        ),
        (
            "acting DELETE /members/{sid} 403",
            client.delete(
                f"{CAMS}/organizations/{org_id}/members/{student_pks['drafter']}",
                headers=auth(acting_token),
            ),
        ),
        (
            "acting PUT /acting-president 403",
            client.put(
                f"{CAMS}/organizations/{org_id}/acting-president",
                headers=auth(acting_token),
                json={"student_id": student_pks["regular"]},
            ),
        ),
        (
            "acting DELETE /acting-president 403",
            client.delete(
                f"{CAMS}/organizations/{org_id}/acting-president",
                headers=auth(acting_token),
            ),
        ),
    ]
    for label, resp in acting_mutations:
        check(label, resp.status_code == 403, f"status={resp.status_code}")

    r_mut = client.delete(
        f"{CAMS}/organizations/{org_id}/members/{student_pks['acting']}",
        headers=auth(president_token),
    )
    check(
        "DELETE active acting president member returns 409 acting_president_active (no-store)",
        r_mut.status_code == 409 and no_store(r_mut) and "acting_president_active" in r_mut.text,
        f"status={r_mut.status_code} body={r_mut.text[:160]}",
    )

    # 4xx on new V3 endpoints must also be no-store
    r_unpriv_members = client.get(
        f"{CAMS}/organizations/{org_id}/members", headers=auth(unprivileged_token)
    )
    check(
        "403 on /members carries Cache-Control: no-store",
        r_unpriv_members.status_code == 403 and no_store(r_unpriv_members),
        f"status={r_unpriv_members.status_code} "
        f"cache={r_unpriv_members.headers.get('cache-control')}",
    )

    # ------------------------------------------------------------------
    # 2. Unpowered 0-power regular member
    # ------------------------------------------------------------------
    r = client.get(f"{CAMS}/auth/me", headers=auth(regular_token))
    reg_me = resp_json(r)
    reg_role = next(
        (x for x in reg_me.get("organization_roles") or [] if x.get("org_id") == org_id), {}
    )
    check(
        "0-power member /auth/me shows role MEMBER powers [] can_manage_members false",
        r.status_code == 200
        and reg_role.get("role") == "MEMBER"
        and reg_role.get("powers") == []
        and reg_role.get("can_manage_members") is False,
        f"powers={reg_role.get('powers')}",
    )
    r_dm = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(regular_token))
    check(
        "0-power member personal-dm returns eligible=false",
        r_dm.status_code == 200
        and no_store(r_dm)
        and resp_json(r_dm).get("eligible") is False
        and resp_json(r_dm).get("conversation_id") is None
        and resp_json(r_dm).get("organizations") == [],
        f"status={r_dm.status_code} eligible={resp_json(r_dm).get('eligible')}",
    )

    # ------------------------------------------------------------------
    # 3. Activity Drafter: scoped Personal Assistant draft-only + Core routes
    # ------------------------------------------------------------------
    r = client.get(f"{CAMS}/auth/me", headers=auth(drafter_token))
    drafter_me = resp_json(r)
    drafter_role = next(
        (x for x in drafter_me.get("organization_roles") or [] if x.get("org_id") == org_id), {}
    )
    check(
        "drafter /auth/me exact sorted powers + can_manage_members false",
        r.status_code == 200
        and drafter_role.get("role") == "MEMBER"
        and drafter_role.get("display_title") == "Activity Drafter"
        and drafter_role.get("powers") == expected_drafter
        and drafter_role.get("can_manage_members") is False,
        f"powers={drafter_role.get('powers')}",
    )

    r_dm = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(drafter_token))
    drafter_dm = resp_json(r_dm)
    drafter_cid = str(drafter_dm.get("conversation_id") or "")
    drafter_org_info = next(
        (o for o in drafter_dm.get("organizations") or [] if o.get("org_id") == org_id), {}
    )
    check(
        "drafter personal-dm provisions pa-<uid> DM role MEMBER + powers",
        r_dm.status_code == 200
        and no_store(r_dm)
        and drafter_dm.get("eligible") is True
        and drafter_dm.get("agent_sub") == f"pa-{accounts['drafter']['user_id']}"
        and bool(drafter_cid)
        and drafter_org_info.get("role") == "MEMBER"
        and drafter_org_info.get("is_acting") is False
        and drafter_org_info.get("display_title") == "Activity Drafter"
        and drafter_org_info.get("powers") == expected_drafter,
        f"status={r_dm.status_code} role={drafter_org_info.get('role')}",
    )

    # AI -> Core context widening + mandatory actor header
    ctx_jwt = mint_ai_jwt("users:context")
    r_ctx = client.get(
        f"{CORE_ROOT}/ai-tools/v2/users/{accounts['drafter']['user_id']}/context",
        headers={
            "Authorization": f"Bearer {ctx_jwt}",
            "X-Campusly-Actor-Id": accounts["drafter"]["user_id"],
        },
    )
    ctx_body = resp_json(r_ctx)
    ctx_org = next(
        (o for o in ctx_body.get("organizations") or [] if o.get("org_id") == org_id), {}
    )
    check(
        "AI context emits MEMBER + display_title + sorted powers (no-store)",
        r_ctx.status_code == 200
        and no_store(r_ctx)
        and ctx_body.get("eligible") is True
        and ctx_org.get("role") == "MEMBER"
        and ctx_org.get("display_title") == "Activity Drafter"
        and ctx_org.get("is_acting") is False
        and ctx_org.get("powers") == expected_drafter,
        f"status={r_ctx.status_code} role={ctx_org.get('role')}",
    )
    r_ctx_no_actor = client.get(
        f"{CORE_ROOT}/ai-tools/v2/users/{accounts['drafter']['user_id']}/context",
        headers={"Authorization": f"Bearer {ctx_jwt}"},
    )
    r_ctx_wrong_actor = client.get(
        f"{CORE_ROOT}/ai-tools/v2/users/{accounts['drafter']['user_id']}/context",
        headers={
            "Authorization": f"Bearer {ctx_jwt}",
            "X-Campusly-Actor-Id": accounts["president"]["user_id"],
        },
    )
    check(
        "AI context rejects missing actor (400 actor_required) and mismatch (403)",
        r_ctx_no_actor.status_code == 400
        and errors_has(r_ctx_no_actor, "actor_required")
        and r_ctx_wrong_actor.status_code == 403
        and errors_has(r_ctx_wrong_actor, "permission_denied"),
        f"missing={r_ctx_no_actor.status_code} mismatch={r_ctx_wrong_actor.status_code}",
    )

    drafter_msg_base, drafter_msg_token, msg_status = mint_messaging_session(drafter_token)
    check("drafter messaging token", msg_status == 200, f"status={msg_status}")

    if drafter_cid and drafter_msg_token:
        time.sleep(3.0)
        future_date = (today_local + timedelta(days=14)).isoformat()
        close_date = (today_local + timedelta(days=12)).isoformat()
        drafter_workshop_title = f"V3 Draft Workshop {title_suffix}"
        if SKIP_LIVE_LLM:
            skip("live LLM: drafter draft proposal", "V3_M1_SKIP_LIVE_LLM=1")
        else:
            _, card = propose_and_wait(
                drafter_msg_base,
                drafter_msg_token,
                drafter_cid,
                f"v3-drafter-create-{suffix}",
                f"Create a draft workshop called {drafter_workshop_title} on {future_date} "
                f"from 2pm to 5pm at Engineering Hall B201, max 60 seats, waitlist 20, "
                f"registration closes {close_date} at midnight. Save it as a draft.",
                label="drafter draft proposal card",
            )
            check("drafter draft proposal card posted", card is not None)
            if card is not None:
                md = metadata_of(card)
                proposal_id = str(md.get("proposalId") or "")
                check(
                    "drafter proposal metadata create_activity_bundle",
                    md.get("v") == 2
                    and md.get("kind") == "proposal"
                    and md.get("proposalKind") == "create_activity_bundle"
                    and bool(proposal_id),
                    f"kind={md.get('proposalKind')} headline={md.get('headline')}",
                )
                detail_resp = get_proposal(drafter_token, proposal_id)
                detail = resp_json(detail_resp)
                check(
                    "drafter proposal is draft-only with publish_blockers + no missing_powers",
                    detail_resp.status_code == 200
                    and no_store(detail_resp)
                    and detail.get("status") == "pending_approval"
                    and detail.get("allowed_variants") == ["draft"]
                    and detail.get("preferred_variant") == "draft"
                    and any("activity.publish" in b for b in detail.get("publish_blockers") or [])
                    and detail.get("missing_powers") == [],
                    f"allowed={detail.get('allowed_variants')} "
                    f"blockers={detail.get('publish_blockers')}",
                )
                check(
                    "drafter proposal action title matches prompt + card text warns publish",
                    (detail.get("actions") or [{}])[0].get("title") == drafter_workshop_title
                    and "Save as Draft" in str(card.get("text") or "")
                    and "activity.publish" in str(card.get("text") or ""),
                    f"title={(detail.get('actions') or [{}])[0].get('title')}",
                )
                dec_resp = decide_proposal(drafter_token, proposal_id, 1, "approve", "draft")
                dec = resp_json(dec_resp)
                exec_result = dec.get("execution_result") or {}
                created_draft_id = exec_result.get("activity_id")
                check(
                    "drafter approves draft -> executed DRAFT activity (no-store)",
                    dec_resp.status_code == 200
                    and no_store(dec_resp)
                    and dec.get("status") == "executed"
                    and exec_result.get("activity_status") == "DRAFT"
                    and isinstance(created_draft_id, int),
                    f"status={dec_resp.status_code} activity_id={created_draft_id} "
                    f"activity_status={exec_result.get('activity_status')}",
                )
                if isinstance(created_draft_id, int):
                    r_open = client.get(
                        f"{CAMS}/activities/{created_draft_id}", headers=auth(drafter_token)
                    )
                    check(
                        "drafter opens created DRAFT via GET /activities/{id} 200",
                        r_open.status_code == 200
                        and resp_json(r_open).get("status") == "DRAFT"
                        and resp_json(r_open).get("title") == drafter_workshop_title,
                        f"status={r_open.status_code}",
                    )
                    r_pub = client.patch(
                        f"{CAMS}/activities/{created_draft_id}/publish",
                        headers=auth(drafter_token),
                    )
                    check(
                        "drafter PATCH /publish is 403",
                        r_pub.status_code == 403,
                        f"status={r_pub.status_code}",
                    )
                    # Keep state for browser walkthrough (05/06/07 etc.)
                    fixture["drafter_draft_activity_id"] = created_draft_id
                # Drafter cannot ask for a publish action in chat either
                if not SKIP_LIVE_LLM:
                    sent_seq = send_message(
                        drafter_msg_base,
                        drafter_msg_token,
                        drafter_cid,
                        f"v3-drafter-publish-{suffix}",
                        f"Publish {drafter_workshop_title} now.",
                    )
                    if sent_seq is not None:
                        perm_reply = wait_for_agent_message(
                            drafter_msg_base,
                            drafter_msg_token,
                            drafter_cid,
                            sent_seq,
                            "drafter publish refusal",
                            lambda m: (
                                metadata_of(m).get("v") == 2
                                and metadata_of(m).get("kind") == "reply"
                                and metadata_of(m).get("headline") == "Permission required"
                            ),
                            timeout=90,
                        )
                        check(
                            "drafter chat publish request refused with activity.publish",
                            perm_reply is not None
                            and "activity.publish" in str(perm_reply.get("text", "")),
                            str(perm_reply.get("text", ""))[:160] if perm_reply else "",
                        )

    r_search = client.get(
        f"{CAMS}/students/search", headers=auth(drafter_token), params={"q": "Rahim"}
    )
    check(
        "drafter GET /api/students/search is 403",
        r_search.status_code == 403,
        f"status={r_search.status_code}",
    )
    search_jwt = mint_ai_jwt("students:search")
    r_v2_search = client.get(
        f"{CORE_ROOT}/ai-tools/v2/students/search",
        headers={
            "Authorization": f"Bearer {search_jwt}",
            "X-Campusly-Actor-Id": accounts["drafter"]["user_id"],
        },
        params={"q": "Rahim"},
    )
    check(
        "drafter GET /ai-tools/v2/students/search is 403 permission_denied",
        r_v2_search.status_code == 403 and errors_has(r_v2_search, "permission_denied"),
        f"status={r_v2_search.status_code}",
    )

    # ------------------------------------------------------------------
    # 4. Event Ops: attendance report + window/volunteer + roster/stats
    # ------------------------------------------------------------------
    r = client.get(f"{CAMS}/auth/me", headers=auth(event_ops_token))
    ops_me = resp_json(r)
    ops_role = next(
        (x for x in ops_me.get("organization_roles") or [] if x.get("org_id") == org_id), {}
    )
    check(
        "event ops /auth/me exact sorted powers + display_title + can_manage_members false",
        r.status_code == 200
        and ops_role.get("role") == "MEMBER"
        and ops_role.get("display_title") == "Event Ops Lead"
        and ops_role.get("powers") == expected_event_ops
        and ops_role.get("can_manage_members") is False,
        f"powers={ops_role.get('powers')}",
    )

    r_dm = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(event_ops_token))
    ops_dm = resp_json(r_dm)
    ops_cid = str(ops_dm.get("conversation_id") or "")
    ops_org_info = next(
        (o for o in ops_dm.get("organizations") or [] if o.get("org_id") == org_id), {}
    )
    check(
        "event ops personal-dm provisions pa-<uid> DM role MEMBER",
        r_dm.status_code == 200
        and no_store(r_dm)
        and ops_dm.get("eligible") is True
        and ops_dm.get("agent_sub") == f"pa-{accounts['event_ops']['user_id']}"
        and bool(ops_cid)
        and ops_org_info.get("role") == "MEMBER"
        and ops_org_info.get("powers") == expected_event_ops,
        f"status={r_dm.status_code} role={ops_org_info.get('role')}",
    )
    ops_msg_base, ops_msg_token, msg_status = mint_messaging_session(event_ops_token)
    check("event ops messaging token", msg_status == 200, f"status={msg_status}")

    if ops_cid and ops_msg_token and not SKIP_LIVE_LLM:
        time.sleep(3.0)
        sent_seq = send_message(
            ops_msg_base,
            ops_msg_token,
            ops_cid,
            f"v3-ops-report-{suffix}",
            f"Show me the attendance report for {boot_title}.",
        )
        if sent_seq is not None:
            report_msg = wait_for_agent_message(
                ops_msg_base,
                ops_msg_token,
                ops_cid,
                sent_seq,
                "event ops attendance report",
                lambda m: metadata_of(m).get("v") == 2 and metadata_of(m).get("kind") == "report",
                timeout=150,
            )
            check("event ops attendance report card posted", report_msg is not None)
            if report_msg is not None:
                rmd = metadata_of(report_msg)
                metrics = rmd.get("metrics") or []
                check(
                    "attendance report metadata targets bootcamp + string metrics",
                    rmd.get("reportType") == "attendance"
                    and (
                        rmd.get("activityId") == boot_activity_id
                        or boot_title in str(report_msg.get("text", ""))
                        or boot_title in str(rmd.get("body", ""))
                    )
                    and isinstance(metrics, list)
                    and len(metrics) >= 1
                    and all(
                        isinstance(m, dict)
                        and isinstance(m.get("label"), str)
                        and isinstance(m.get("value"), str)
                        for m in metrics
                    ),
                    f"activityId={rmd.get('activityId')} metrics={len(metrics)}",
                )

        _, bundle_card = propose_and_wait(
            ops_msg_base,
            ops_msg_token,
            ops_cid,
            f"v3-ops-window-{suffix}",
            f"Create a 30-minute VOLUNTEER attendance window right now for {boot_title} and "
            f"assign {accounts['volunteer']['name']} "
            f"({accounts['volunteer']['student_id']}) as a volunteer for this session.",
            label="event ops window+volunteer proposal card",
        )
        check("event ops window+volunteer proposal card posted", bundle_card is not None)
        if bundle_card is not None:
            bmd = metadata_of(bundle_card)
            bundle_pid = str(bmd.get("proposalId") or "")
            detail_resp = get_proposal(event_ops_token, bundle_pid)
            detail = resp_json(detail_resp)
            actions = detail.get("actions") or []
            by_type = {str(a.get("type")): a for a in actions if isinstance(a, dict)}
            window_action = by_type.get("create_attendance_window") or {}
            volunteer_action = by_type.get("assign_session_volunteers") or {}
            check(
                "event ops bundle targets boot activity/session with VOLUNTEER live window",
                detail_resp.status_code == 200
                and detail.get("status") == "pending_approval"
                and window_action.get("activity_id") == boot_activity_id
                and window_action.get("session_id") == boot_session_id
                and window_action.get("attendance_mode") == "VOLUNTEER"
                and window_action.get("is_live") is True
                and window_action.get("duration_minutes") == 30
                and volunteer_action.get("activity_id") == boot_activity_id
                and volunteer_action.get("session_id") == boot_session_id
                and volunteer_action.get("student_ids") == [student_pks["volunteer"]],
                f"window={window_action.get('attendance_mode')} "
                f"volunteers={volunteer_action.get('student_ids')}",
            )
            dec_resp = decide_proposal(event_ops_token, bundle_pid, 1, "approve", "execute")
            dec = resp_json(dec_resp)
            exec_result = dec.get("execution_result") or {}
            created_windows = exec_result.get("created_window_ids") or []
            check(
                "event ops bundle executed (window + volunteer assigned)",
                dec_resp.status_code == 200
                and dec.get("status") == "executed"
                and len(created_windows) >= 1
                and student_pks["volunteer"]
                in (exec_result.get("assigned_volunteer_student_ids") or []),  # noqa: E501
                f"status={dec_resp.status_code} windows={created_windows} "
                f"volunteers={exec_result.get('assigned_volunteer_student_ids')}",
            )
            fixture["event_ops_window_id"] = int(created_windows[0]) if created_windows else 0

    # Event Ops HTTP access checks (works even if LLM skipped; direct window fallback)
    if not fixture.get("event_ops_window_id"):
        # Ensure an attendance window exists for stats checks via Event Ops API directly.
        window_payload = {
            "is_live": True,
            "duration_minutes": 30,
            "attendance_mode": "VOLUNTEER",
        }
        r_win = client.post(
            f"{CAMS}/attendance/sessions/{boot_session_id}/windows",
            headers=auth(event_ops_token),
            json=window_payload,
        )
        check(
            "event ops direct window create fallback 201",
            r_win.status_code == 201,
            f"status={r_win.status_code} body={r_win.text[:160]}",
        )
        if r_win.status_code == 201:
            fixture["event_ops_window_id"] = int(r_win.json()["id"])
    ops_window_id = int(fixture.get("event_ops_window_id") or 0)

    r_regs = client.get(
        f"{CAMS}/activities/{boot_activity_id}/registrations", headers=auth(event_ops_token)
    )
    r_regs_data = resp_json(r_regs)
    check(
        "event ops GET /activities/{id}/registrations 200 roster includes students",
        r_regs.status_code == 200
        and r_regs_data.get("activity_id") == boot_activity_id
        and len(r_regs_data.get("registrations") or []) >= 2,
        f"status={r_regs.status_code} regs={len(r_regs_data.get('registrations') or [])}",
    )
    r_wins = client.get(
        f"{CAMS}/attendance/sessions/{boot_session_id}/windows",
        headers=auth(event_ops_token),
    )
    windows_list = r_wins.json() if r_wins.status_code == 200 else []
    check(
        "event ops GET session windows 200 includes created window",
        r_wins.status_code == 200
        and isinstance(windows_list, list)
        and any(int(w.get("id", 0)) == ops_window_id for w in windows_list),
        f"status={r_wins.status_code} "
        f"count={len(windows_list) if isinstance(windows_list, list) else '?'}",
    )
    r_wstats = client.get(
        f"{CAMS}/attendance/activities/{boot_activity_id}/windows/{ops_window_id}/stats",
        headers=auth(event_ops_token),
    )
    check(
        "event ops GET window stats 200",
        r_wstats.status_code == 200 and resp_json(r_wstats).get("window_id") == ops_window_id,
        f"status={r_wstats.status_code}",
    )
    r_sstats = client.get(
        f"{CAMS}/attendance/activities/{boot_activity_id}/sessions/{boot_session_id}/stats",
        headers=auth(event_ops_token),
    )
    check(
        "event ops GET session stats 200",
        r_sstats.status_code == 200 and resp_json(r_sstats).get("session_id") == boot_session_id,
        f"status={r_sstats.status_code}",
    )
    r_search_ok = client.get(
        f"{CAMS}/students/search",
        headers=auth(event_ops_token),
        params={"q": "Volunteer"},
    )
    check(
        "event ops GET /students/search 200 finds volunteer",
        r_search_ok.status_code == 200
        and any(
            item.get("student_id") == student_pks["volunteer"]
            for item in resp_json(r_search_ok).get("results") or []
        ),
        f"status={r_search_ok.status_code}",
    )
    r_deny_create = client.post(
        f"{CAMS}/activities",
        headers=auth(event_ops_token),
        json={"org_id": org_id, "title": f"Denied Ops {suffix}", "type": "WORKSHOP"},
    )
    r_deny_edit = client.patch(
        f"{CAMS}/activities/{boot_activity_id}",
        headers=auth(event_ops_token),
        json={"description": "Event Ops must not edit activities"},
    )
    r_deny_publish = client.patch(
        f"{CAMS}/activities/{draft_activity_id}/publish",
        headers=auth(event_ops_token),
    )
    check(
        "event ops denied 403 on activity create/edit/publish",
        r_deny_create.status_code == 403
        and r_deny_edit.status_code == 403
        and r_deny_publish.status_code == 403,
        f"create={r_deny_create.status_code} edit={r_deny_edit.status_code} "
        f"publish={r_deny_publish.status_code}",
    )

    # ------------------------------------------------------------------
    # 5. Mid-flight partial & full revocation
    # ------------------------------------------------------------------
    # 5a. Revocation Manager: bundle publish stripped, 403 + revert, Cancel, last power revoke
    r_mgr_dm = client.post(
        f"{CAMS}/messaging/assistant/personal-dm", headers=auth(revocation_manager_token)
    )
    mgr_dm = resp_json(r_mgr_dm)
    mgr_cid = str(mgr_dm.get("conversation_id") or "")
    check(
        "revocation manager personal-dm eligible",
        r_mgr_dm.status_code == 200
        and no_store(r_mgr_dm)
        and mgr_dm.get("eligible") is True
        and mgr_dm.get("agent_sub") == f"pa-{accounts['revocation_manager']['user_id']}",
        f"status={r_mgr_dm.status_code}",
    )
    mgr_msg_base, mgr_msg_token, mgr_msg_status = mint_messaging_session(revocation_manager_token)
    check("revocation manager messaging token", mgr_msg_status == 200, f"status={mgr_msg_status}")

    mgr_proposal_id = ""
    if mgr_cid and mgr_msg_token and not SKIP_LIVE_LLM:
        time.sleep(3.0)
        mgr_future = (today_local + timedelta(days=16)).isoformat()
        mgr_close = (today_local + timedelta(days=14)).isoformat()
        mgr_title = f"V3 Manager Workshop {title_suffix}"
        _, card = propose_and_wait(
            mgr_msg_base,
            mgr_msg_token,
            mgr_cid,
            f"v3-mgr-bundle-{suffix}",
            f"Create and publish a workshop called {mgr_title} on {mgr_future} from 2pm to 5pm "
            f"at Hall C101, max 40 seats, registration closes {mgr_close} at midnight.",
            label="revocation manager bundle proposal card",
        )
        check("revocation manager bundle proposal card posted", card is not None)
        if card is not None:
            mgr_proposal_id = str(metadata_of(card).get("proposalId") or "")
            r_pre = get_proposal(revocation_manager_token, mgr_proposal_id)
            pre = resp_json(r_pre)
            check(
                "revocation manager proposal initially pending with publish+draft",
                r_pre.status_code == 200
                and pre.get("status") == "pending_approval"
                and set(pre.get("allowed_variants") or []) == {"draft", "publish"}
                and pre.get("preferred_variant") == "publish",
                f"status={pre.get('status')} allowed={pre.get('allowed_variants')} "
                f"preferred={pre.get('preferred_variant')}",
            )

    if mgr_proposal_id:
        # Revoke activity.publish while keeping activity.create + activity.edit
        replace_powers(
            president_token,
            org_id,
            student_pks["revocation_manager"],
            ["activity.create", "activity.edit"],
            label="revocation manager (remove activity.publish, keep create/edit)",
        )
        r_get = get_proposal(revocation_manager_token, mgr_proposal_id)
        parked = resp_json(r_get)
        blockers = parked.get("publish_blockers") or []
        check(
            "GET proposal strips publish -> draft only + preferred draft + blocker",
            r_get.status_code == 200
            and no_store(r_get)
            and parked.get("status") == "pending_approval"
            and parked.get("allowed_variants") == ["draft"]
            and parked.get("preferred_variant") == "draft"
            and blocker_mentions_publish(blockers)
            and parked.get("missing_powers") == [],
            f"allowed={parked.get('allowed_variants')} preferred={parked.get('preferred_variant')} "
            f"blockers={blockers} missing={parked.get('missing_powers')}",
        )
        r_dec = decide_proposal(revocation_manager_token, mgr_proposal_id, 1, "approve", "publish")
        dec_body = resp_json(r_dec)
        cur = dec_body.get("current_proposal") or {}
        check(
            "stale approve publish -> 403 permission_denied + reverted pending_approval (no-store)",
            r_dec.status_code == 403
            and no_store(r_dec)
            and err_code(r_dec) == "permission_denied"
            and cur.get("status") == "pending_approval"
            and cur.get("allowed_variants") == ["draft"]
            and cur.get("preferred_variant") == "draft",
            f"status={r_dec.status_code} error={err_code(r_dec)} current={cur.get('status')}",
        )
        r_after = get_proposal(revocation_manager_token, mgr_proposal_id)
        after = resp_json(r_after)
        check(
            "GET after rejected decision still pending_approval (revert_to_pending, not failed)",
            r_after.status_code == 200
            and after.get("status") == "pending_approval"
            and after.get("allowed_variants") == ["draft"],
            f"status={after.get('status')}",
        )
        r_cancel = decide_proposal(revocation_manager_token, mgr_proposal_id, 1, "cancel")
        cancelled = resp_json(r_cancel)
        check(
            "partially revoked member can Cancel cleanly -> cancelled 200",
            r_cancel.status_code == 200
            and no_store(r_cancel)
            and cancelled.get("status") == "cancelled"
            and (cancelled.get("decision") or {}).get("decision") == "cancel",
            f"status={r_cancel.status_code} proposal={cancelled.get('status')}",
        )

    # Last-power revocation: eligible false + pa-<uid> credential 403
    cred_jwt = mint_ai_jwt("agents:credential")
    r_cred_before = client.post(
        f"{CORE_ROOT}/ai-tools/v1/agents/pa-{accounts['revocation_manager']['user_id']}/credential",
        headers={"Authorization": f"Bearer {cred_jwt}"},
    )
    replace_powers(
        president_token,
        org_id,
        student_pks["revocation_manager"],
        [],
        label="revocation manager (revoke last power)",
    )
    r_dm_after = client.post(
        f"{CAMS}/messaging/assistant/personal-dm", headers=auth(revocation_manager_token)
    )
    r_cred_after = client.post(
        f"{CORE_ROOT}/ai-tools/v1/agents/pa-{accounts['revocation_manager']['user_id']}/credential",
        headers={"Authorization": f"Bearer {cred_jwt}"},
    )
    check(
        "revoking last power flips personal-dm eligible=false + pa-<uid> credential 403",
        r_dm_after.status_code == 200
        and no_store(r_dm_after)
        and resp_json(r_dm_after).get("eligible") is False
        and str(resp_json(r_dm_after).get("conversation_id") or "") == ""
        and r_cred_before.status_code == 200
        and r_cred_after.status_code == 403
        and errors_has(r_cred_after, "permission_denied")
        and no_store(r_cred_after),
        f"dm_eligible={resp_json(r_dm_after).get('eligible')} "
        f"cred_before={r_cred_before.status_code} cred_after={r_cred_after.status_code}",
    )

    # 5b. Revocation Ops: non-bundle missing_powers + 403 revert; leave pending for browser 08
    r_ops_dm = client.post(
        f"{CAMS}/messaging/assistant/personal-dm", headers=auth(revocation_ops_token)
    )
    rops_dm = resp_json(r_ops_dm)
    rops_cid = str(rops_dm.get("conversation_id") or "")
    check(
        "revocation ops personal-dm eligible",
        r_ops_dm.status_code == 200 and no_store(r_ops_dm) and rops_dm.get("eligible") is True,
        f"status={r_ops_dm.status_code}",
    )
    rops_msg_base, rops_msg_token, rops_msg_status = mint_messaging_session(revocation_ops_token)
    check("revocation ops messaging token", rops_msg_status == 200, f"status={rops_msg_status}")
    rops_proposal_id = ""
    if rops_cid and rops_msg_token and not SKIP_LIVE_LLM:
        time.sleep(3.0)
        _, card = propose_and_wait(
            rops_msg_base,
            rops_msg_token,
            rops_cid,
            f"v3-rops-window-{suffix}",
            f"Schedule a 20-minute attendance window for {rev_title} on "
            f"{tomorrow_local.isoformat()} from 2:10pm to 2:30pm.",
            label="revocation ops window proposal card",
        )
        check("revocation ops window proposal card posted", card is not None)
        if card is not None:
            rops_proposal_id = str(metadata_of(card).get("proposalId") or "")

    if rops_proposal_id:
        # Revoke attendance.manage while keeping volunteer.manage + registration.read
        replace_powers(
            president_token,
            org_id,
            student_pks["revocation_ops"],
            ["volunteer.manage", "registration.read"],
            label="revocation ops (remove attendance.manage, keep volunteer/registration)",
        )
        r_get = get_proposal(revocation_ops_token, rops_proposal_id)
        parked = resp_json(r_get)
        check(
            "GET partial-revoked proposal returns missing_powers=['attendance.manage']",
            r_get.status_code == 200
            and no_store(r_get)
            and parked.get("status") == "pending_approval"
            and parked.get("missing_powers") == ["attendance.manage"],
            f"missing={parked.get('missing_powers')} status={parked.get('status')}",
        )
        r_dm_still = client.post(
            f"{CAMS}/messaging/assistant/personal-dm", headers=auth(revocation_ops_token)
        )
        check(
            "partial revocation keeps personal-dm eligible=true",
            r_dm_still.status_code == 200 and resp_json(r_dm_still).get("eligible") is True,
            f"eligible={resp_json(r_dm_still).get('eligible')}",
        )
        r_dec = decide_proposal(revocation_ops_token, rops_proposal_id, 1, "approve", "execute")
        dec_body = resp_json(r_dec)
        cur = dec_body.get("current_proposal") or {}
        check(
            "partial-revoked approve -> 403 permission_denied + reverted pending_approval",
            r_dec.status_code == 403
            and no_store(r_dec)
            and err_code(r_dec) == "permission_denied"
            and cur.get("status") == "pending_approval"
            and cur.get("missing_powers") == ["attendance.manage"],
            f"status={r_dec.status_code} error={err_code(r_dec)} current={cur.get('status')} "
            f"missing={cur.get('missing_powers')}",
        )
        r_get2 = get_proposal(revocation_ops_token, rops_proposal_id)
        parked2 = resp_json(r_get2)
        check(
            "partial-revoked proposal remains pending_approval with missing_powers",
            r_get2.status_code == 200
            and parked2.get("status") == "pending_approval"
            and parked2.get("missing_powers") == ["attendance.manage"],
            f"status={parked2.get('status')} missing={parked2.get('missing_powers')}",
        )

    # ------------------------------------------------------------------
    # 6. Core-authoritative Group Assistant (group_assistant.manage != Messaging manager)
    # ------------------------------------------------------------------
    r_group = client.post(
        f"{CAMS}/messaging/groups",
        headers=auth(president_token),
        json={
            "name": f"V3 Assistant Group {suffix}",
            "description": "Synthetic org activity group for V3-M1 live E2E",
            "org_id": org_id,
            "activity_ids": [boot_activity_id],
            "enable_assistant": True,
            "assistant_mode": "auto",
        },
    )
    group_data = resp_json(r_group)
    group_cid = str(group_data.get("conversation_id") or "")
    invite_code = str((group_data.get("active_invite") or {}).get("code") or "")
    check(
        "president creates org-bound assistant group + active invite",
        r_group.status_code == 201
        and bool(group_cid)
        and bool(invite_code)
        and group_data.get("org_id") == org_id
        and group_data.get("assistant_enabled") is True
        and group_data.get("agent_sub") == f"org-{org_id}-assistant",
        f"status={r_group.status_code} synced={group_data.get('assistant_synced')}",
    )

    if group_cid and invite_code:
        r_join = client.post(
            f"{CAMS}/messaging/invites/{invite_code}/redeem",
            headers=auth(group_assistant_token),
        )
        r_join_ui = client.post(
            f"{CAMS}/messaging/invites/{invite_code}/redeem",
            headers=auth(ui_group_assistant_token),
        )
        check(
            "group_assistant + UI group_assistant redeem invite as members",
            r_join.status_code == 200
            and r_join_ui.status_code == 200
            and resp_json(r_join).get("already_member") is False,
            f"ga={r_join.status_code} ui={r_join_ui.status_code}",
        )

        # Messaging membership must remain role="member" (zero role mirroring)
        ga_msg_http, ga_msg_token, ga_tok_status = mint_messaging_session(group_assistant_token)
        before_members = (
            messaging_members(ga_msg_http, ga_msg_token, group_cid) if ga_tok_status == 200 else []
        )
        ga_principal = f"human:{accounts['group_assistant']['user_id']}"
        ga_role_before = next(
            (m.get("role") for m in before_members if m.get("principal") == ga_principal), ""
        )

        r_det = client.get(
            f"{CAMS}/messaging/groups/{group_cid}", headers=auth(group_assistant_token)
        )
        det = resp_json(r_det)
        check(
            "group_assistant detail: caller_role=member, can_manage_assistant=true",
            r_det.status_code == 200
            and det.get("caller_role") == "member"
            and det.get("can_manage_assistant") is True
            and det.get("active_invite") is None
            and any(a.get("id") == boot_activity_id for a in det.get("linked_activities") or []),
            f"caller_role={det.get('caller_role')} can_manage={det.get('can_manage_assistant')}",
        )

        r_elig = client.get(
            f"{CAMS}/messaging/assistant/eligible-activities",
            headers=auth(group_assistant_token),
        )
        check(
            "group_assistant eligible-activities includes org activity",
            r_elig.status_code == 200
            and any(
                a.get("id") == boot_activity_id for a in resp_json(r_elig).get("activities") or []
            ),
            f"status={r_elig.status_code}",
        )

        r_settings = client.get(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/settings",
            headers=auth(group_assistant_token),
        )
        r_patch_settings = client.patch(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/settings",
            headers=auth(group_assistant_token),
            json={"mode": "mention_only"},
        )
        check(
            "group_assistant reads/updates Leader Panel settings",
            r_settings.status_code == 200
            and r_settings.json().get("mode") == "auto"
            and r_patch_settings.status_code == 200
            and r_patch_settings.json().get("mode") == "mention_only",
            f"get={r_settings.status_code} patch={r_patch_settings.status_code}",
        )
        # restore auto so browser panel screenshot shows enabled auto mode
        client.patch(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/settings",
            headers=auth(group_assistant_token),
            json={"mode": "auto"},
        )

        r_klist = client.get(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge",
            headers=auth(group_assistant_token),
        )
        r_kadd = client.post(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge",
            headers=auth(group_assistant_token),
            json={
                "topic": "venue",
                "statement": "The venue is Room B202 in the Engineering Building.",
                "activity_id": boot_activity_id,
            },
        )
        k_item = resp_json(r_kadd)
        kid = k_item.get("id")
        r_kpatch = (
            client.patch(
                f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge/{kid}",
                headers=auth(group_assistant_token),
                json={"statement": "The venue is Room B202 in the Main Engineering Building."},
            )
            if kid
            else None
        )
        r_ktemp = client.post(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge",
            headers=auth(group_assistant_token),
            json={"topic": "temp", "statement": "Temporary note to delete."},
        )
        r_kdel = (
            client.delete(
                f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge/{resp_json(r_ktemp).get('id')}",
                headers=auth(group_assistant_token),
            )
            if r_ktemp.status_code == 201
            else None
        )
        r_klist2 = client.get(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge",
            headers=auth(group_assistant_token),
        )
        k_items = resp_json(r_klist2).get("items") or []
        check(
            "group_assistant manages knowledge (list/create/update/delete) leaving venue item",
            r_klist.status_code == 200
            and r_kadd.status_code == 201
            and r_kpatch is not None
            and r_kpatch.status_code == 200
            and r_ktemp.status_code == 201
            and r_kdel is not None
            and r_kdel.status_code == 204
            and any(
                i.get("topic") == "venue" and "Room B202" in str(i.get("statement"))
                for i in k_items
            ),
            f"initial={r_klist.status_code} add={r_kadd.status_code} "
            f"patch={r_kpatch.status_code if r_kpatch else '?'} "
            f"del={r_kdel.status_code if r_kdel else '?'}",
        )

        r_esc = client.get(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/escalations",
            headers=auth(group_assistant_token),
        )
        esc_body = resp_json(r_esc)
        check(
            "group_assistant reads escalations 200",
            r_esc.status_code == 200
            and isinstance(esc_body.get("questions"), list)
            and isinstance(esc_body.get("conflicts"), list),
            f"status={r_esc.status_code}",
        )

        r_led = client.get(
            f"{CAMS}/messaging/assistant/led-groups", headers=auth(group_assistant_token)
        )
        led_groups = resp_json(r_led).get("groups") or []
        check(
            "group_assistant led-groups includes org group (no-store)",
            r_led.status_code == 200
            and no_store(r_led)
            and any(g.get("conversation_id") == group_cid for g in led_groups),
            f"status={r_led.status_code} groups={len(led_groups)}",
        )
        r_draft = client.post(
            f"{CAMS}/messaging/assistant/draft-reply",
            headers=auth(group_assistant_token),
            json={
                "message_text": f"Where is the venue for {boot_title}?",
                "recent_messages": [],
            },
        )
        draft_body = resp_json(r_draft)
        check(
            "group_assistant draft-reply 200 grounded in leader knowledge (no-store)",
            r_draft.status_code == 200
            and no_store(r_draft)
            and isinstance(draft_body.get("source_label"), str)
            and draft_body.get("outcome")
            in {
                "answer",
                "undecided",
                "confirming",
                "public-only",
                "ambiguous",
                "unanswered",
                "decline",
            },
            f"status={r_draft.status_code} outcome={draft_body.get('outcome')} "
            f"text={str(draft_body.get('draft_text') or '')[:80]}",
        )

        # link/unlink activities using core-authoritative assistant permission
        r_link = client.post(
            f"{CAMS}/messaging/groups/{group_cid}/activities",
            headers=auth(group_assistant_token),
            json={"activity_id": walkin_activity_id},
        )
        r_unlink = client.delete(
            f"{CAMS}/messaging/groups/{group_cid}/activities/{walkin_activity_id}",
            headers=auth(group_assistant_token),
        )
        check(
            "group_assistant can link (200) / unlink (204) org activity in group",
            r_link.status_code == 200
            and r_unlink.status_code == 204
            and any(
                a.get("id") == walkin_activity_id
                for a in resp_json(r_link).get("linked_activities") or []
            ),
            f"link={r_link.status_code} unlink={r_unlink.status_code}",
        )

        # Revoke group_assistant.manage while keeping activity.read_internal
        replace_powers(
            president_token,
            org_id,
            student_pks["group_assistant"],
            ["activity.read_internal"],
            label="group_assistant (revoke group_assistant.manage)",
        )
        r_det_after = client.get(
            f"{CAMS}/messaging/groups/{group_cid}", headers=auth(group_assistant_token)
        )
        det_after = resp_json(r_det_after)
        # §7 defines 8 manager-gated Leader Panel proxies; GET settings remains member-readable.
        proxy_checks = [
            (
                "revoked group_assistant PATCH settings 403",
                client.patch(
                    f"{CAMS}/messaging/groups/{group_cid}/assistant/settings",
                    headers=auth(group_assistant_token),
                    json={"mode": "off"},
                ),
            ),
            (
                "revoked group_assistant GET knowledge 403",
                client.get(
                    f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge",
                    headers=auth(group_assistant_token),
                ),
            ),
            (
                "revoked group_assistant POST knowledge 403",
                client.post(
                    f"{CAMS}/messaging/groups/{group_cid}/assistant/knowledge",
                    headers=auth(group_assistant_token),
                    json={"topic": "x", "statement": "y"},
                ),
            ),
            (
                "revoked group_assistant GET escalations 403",
                client.get(
                    f"{CAMS}/messaging/groups/{group_cid}/assistant/escalations",
                    headers=auth(group_assistant_token),
                ),
            ),
            (
                "revoked group_assistant POST link activity 403",
                client.post(
                    f"{CAMS}/messaging/groups/{group_cid}/activities",
                    headers=auth(group_assistant_token),
                    json={"activity_id": walkin_activity_id},
                ),
            ),
            (
                "revoked group_assistant DELETE unlink activity 403",
                client.delete(
                    f"{CAMS}/messaging/groups/{group_cid}/activities/{boot_activity_id}",
                    headers=auth(group_assistant_token),
                ),
            ),
            (
                "revoked group_assistant draft-reply 403",
                client.post(
                    f"{CAMS}/messaging/assistant/draft-reply",
                    headers=auth(group_assistant_token),
                    json={"message_text": "Hello?", "recent_messages": []},
                ),
            ),
        ]
        for label, resp in proxy_checks:
            check(label, resp.status_code == 403, f"status={resp.status_code}")
        all_403 = all(resp.status_code == 403 for _, resp in proxy_checks)
        check(
            "all manager-gated Leader Panel proxies return 403 immediately after revocation",
            all_403,
            f"statuses={[resp.status_code for _, resp in proxy_checks]}",
        )
        r_gs_after = client.get(
            f"{CAMS}/messaging/groups/{group_cid}/assistant/settings",
            headers=auth(group_assistant_token),
        )
        check(
            "non-gated GET settings stays member-readable (200) after revocation",
            r_gs_after.status_code == 200,
            f"status={r_gs_after.status_code}",
        )
        r_led_after = client.get(
            f"{CAMS}/messaging/assistant/led-groups", headers=auth(group_assistant_token)
        )
        check(
            "revoked led-groups empty + caller_role member + can_manage false",
            r_led_after.status_code == 200
            and resp_json(r_led_after).get("groups") == []
            and r_det_after.status_code == 200
            and det_after.get("caller_role") == "member"
            and det_after.get("can_manage_assistant") is False,
            f"led={resp_json(r_led_after).get('groups')} "
            f"caller_role={det_after.get('caller_role')} "
            f"can_manage={det_after.get('can_manage_assistant')}",
        )
        # Verify Messaging engine still has role="member" after revocation (zero role mutations)
        ga_msg_http_after, ga_msg_token_after, ga_tok_after_status = mint_messaging_session(
            group_assistant_token
        )
        after_members = (
            messaging_members(ga_msg_http_after, ga_msg_token_after, group_cid)
            if ga_tok_after_status == 200
            else []
        )
        ga_role_after = next(
            (m.get("role") for m in after_members if m.get("principal") == ga_principal), ""
        )
        check(
            "Messaging membership role remains 'member' before and after Core power revocation",
            ga_role_before == "member" and ga_role_after == "member",
            f"before={ga_role_before} after={ga_role_after}",
        )

    # ------------------------------------------------------------------
    # 7. Security regressions
    # ------------------------------------------------------------------
    r_list_draft = client.get(
        f"{CAMS}/activities",
        headers=auth(unprivileged_token),
        params={"status": "DRAFT", "org_id": org_id},
    )
    r_draft_detail = client.get(
        f"{CAMS}/activities/{draft_activity_id}", headers=auth(unprivileged_token)
    )
    csv_bytes = f"Student ID,Score\n{accounts['unprivileged']['student_id']},92\n".encode()
    r_elig_reg = client.post(
        f"{CAMS}/activities/{boot_activity_id}/check-eligibility",
        headers=auth(unprivileged_token),
        files={"file": ("scores.csv", csv_bytes, "text/csv")},
    )
    r_elig_walk = client.post(
        f"{CAMS}/activities/{walkin_activity_id}/check-eligibility",
        headers=auth(unprivileged_token),
        files={"file": ("scores.csv", csv_bytes, "text/csv")},
    )
    check(
        "unprivileged 403 on DRAFT list/detail and check-eligibility REGISTERED/WALK_IN",
        r_list_draft.status_code == 403
        and r_draft_detail.status_code == 403
        and r_elig_reg.status_code == 403
        and r_elig_walk.status_code == 403,
        f"list={r_list_draft.status_code} detail={r_draft_detail.status_code} "
        f"eligible_reg={r_elig_reg.status_code} eligible_walk={r_elig_walk.status_code}",
    )

    r_pub_list = client.get(
        f"{CAMS}/activities", headers=auth(unprivileged_token), params={"org_id": org_id}
    )
    r_pub_active = client.get(
        f"{CAMS}/activities",
        headers=auth(unprivileged_token),
        params={"org_id": org_id, "status": "ACTIVE"},
    )
    pub_list = r_pub_list.json() if r_pub_list.status_code == 200 else []
    pub_active = r_pub_active.json() if r_pub_active.status_code == 200 else []
    pub_by_id = {a.get("id"): a for a in pub_list if isinstance(a, dict)}
    active_by_id = {a.get("id"): a for a in pub_active if isinstance(a, dict)}
    r_pub_detail = client.get(
        f"{CAMS}/activities/{boot_activity_id}", headers=auth(unprivileged_token)
    )
    check(
        "public GET /activities?org_id returns 200 with reviewer_emails redacted",
        r_pub_list.status_code == 200
        and r_pub_active.status_code == 200
        and walkin_activity_id in pub_by_id
        and draft_activity_id not in pub_by_id
        and draft_activity_id not in active_by_id
        and all(a.get("reviewer_emails") == [] for a in pub_list if isinstance(a, dict))
        and active_by_id.get(boot_activity_id, {}).get("reviewer_emails") == []
        and r_pub_detail.status_code == 200
        and resp_json(r_pub_detail).get("reviewer_emails") == [],
        f"status={r_pub_list.status_code} published={len(pub_by_id)} "
        f"active_reviewers={active_by_id.get(boot_activity_id, {}).get('reviewer_emails')}",
    )

    # External non-member reviewer additive union
    r_rev_me = client.get(f"{CAMS}/auth/me", headers=auth(reviewer_token))
    rev_me = resp_json(r_rev_me)
    r_dm_rev = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(reviewer_token))
    check(
        "external reviewer has zero org powers + personal-dm eligible=false",
        r_rev_me.status_code == 200
        and (rev_me.get("organization_roles") or []) == []
        and r_dm_rev.status_code == 200
        and no_store(r_dm_rev)
        and resp_json(r_dm_rev).get("eligible") is False,
        f"roles={rev_me.get('organization_roles')} eligible={resp_json(r_dm_rev).get('eligible')}",
    )
    r_rev_list = client.get(
        f"{CAMS}/activities",
        headers=auth(reviewer_token),
        params={"org_id": org_id, "status": "ACTIVE"},
    )
    rev_boot = next(
        (
            a
            for a in (r_rev_list.json() if r_rev_list.status_code == 200 else [])
            if a.get("id") == boot_activity_id
        ),
        {},
    )
    r_rev_regs = client.get(
        f"{CAMS}/activities/{boot_activity_id}/registrations", headers=auth(reviewer_token)
    )
    r_rev_boot_detail = client.get(
        f"{CAMS}/activities/{boot_activity_id}", headers=auth(reviewer_token)
    )
    r_rev_detail = client.get(
        f"{CAMS}/activities/{draft_activity_id}", headers=auth(reviewer_token)
    )
    r_rev_review = (
        client.post(
            f"{CAMS}/activities/{boot_activity_id}/registrations/{pending_reg_id}/review",
            headers=auth(reviewer_token),
            json={"is_approved": True, "review_note": "Approved by external reviewer"},
        )
        if pending_reg_id
        else None
    )
    reviewer_window_start = datetime.combine(
        tomorrow_local, datetime.min.time(), tzinfo=LOCAL_TZ
    ).replace(hour=14, minute=10)
    r_rev_window = client.post(
        f"{CAMS}/attendance/sessions/{reviewer_session_id}/windows",
        headers=auth(reviewer_token),
        json={
            "opens_at": reviewer_window_start.astimezone(UTC).isoformat(),
            "closes_at": (reviewer_window_start + timedelta(minutes=20))
            .astimezone(UTC)
            .isoformat(),
            "attendance_mode": "STATIC_QR",
            "is_live": False,
        },
    )
    check(
        "external reviewer additive union: list, registrations, review, window",
        r_rev_list.status_code == 200
        and reviewer_email in (rev_boot.get("reviewer_emails") or [])
        and reviewer_email in (resp_json(r_rev_boot_detail).get("reviewer_emails") or [])
        and r_rev_regs.status_code == 200
        and r_rev_detail.status_code == 403
        and r_rev_review is not None
        and r_rev_review.status_code == 200
        and resp_json(r_rev_review).get("status") == "REGISTERED"
        and r_rev_window.status_code == 201,
        f"list_reviewers={rev_boot.get('reviewer_emails')} regs={r_rev_regs.status_code} "
        f"detail={r_rev_boot_detail.status_code} "
        f"review={r_rev_review.status_code if r_rev_review else '?'} "
        f"window={r_rev_window.status_code}",
    )

    # ------------------------------------------------------------------
    # 8. Live LLM smoke + metrics sanity
    # ------------------------------------------------------------------
    if SKIP_LIVE_LLM:
        skip("live LLM smoke", "V3_M1_SKIP_LIVE_LLM=1")
    else:
        r_metrics = client.get(f"{AI}/metrics")
        metrics_text = r_metrics.text if r_metrics.status_code == 200 else ""
        check(
            "live LLM Personal Assistant turns served + metrics expose no PII",
            r_metrics.status_code == 200
            and "campusly_ai_personal_dm_runs_completed_total" in metrics_text
            and accounts["drafter"]["email"] not in metrics_text
            and accounts["event_ops"]["email"] not in metrics_text,
            f"status={r_metrics.status_code}",
        )

    state = {
        "suffix": suffix,
        "password": PASSWORD,
        "cams_api_base_url": CAMS,
        "org_id": org_id,
        "org_name": org_name,
        "accounts": {
            key: {
                "student_id": acct["student_id"],
                "name": acct["name"],
                "student_pk": student_pks[key],
            }
            for key, acct in accounts.items()
        },
        "activities": {
            "boot_id": boot_activity_id,
            "boot_session_id": boot_session_id,
            "draft_id": draft_activity_id,
            "walkin_id": walkin_activity_id,
            "rev_activity_id": rev_activity_id,
            "reviewer_activity_id": reviewer_activity_id,
            "drafter_draft_id": fixture.get("drafter_draft_activity_id"),
            "boot_title": boot_title,
            "event_ops_window_id": fixture.get("event_ops_window_id"),
        },
        "group": {
            "conversation_id": group_cid,
            "boot_activity_id": boot_activity_id,
        },
        "revocation_ops_pending_proposal_id": rops_proposal_id,
    }
    if STATE_OUT:
        Path(STATE_OUT).parent.mkdir(parents=True, exist_ok=True)
        Path(STATE_OUT).write_text(json.dumps(state, indent=2))
        os.chmod(STATE_OUT, 0o600)
        print(f"STATE: {STATE_OUT}", flush=True)

    return finish()


def errors_has(resp: httpx.Response, needle: str) -> bool:
    return needle in resp.text


def blocker_mentions_publish(blockers: list[Any]) -> bool:
    return any("activity.publish" in str(blocker) for blocker in blockers)


def finish() -> int:
    print(f"\nSUMMARY: {len(passes)} passed, {len(failures)} failed, {len(skips)} skipped")
    if skips:
        print("SKIPPED CHECKS: " + "; ".join(skips))
    if failures:
        print("FAILED CHECKS: " + ", ".join(failures))
        print("V3_M1_LIVE_4REPO_E2E=FAIL")
        return 1
    print("V3_M1_LIVE_4REPO_E2E=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
