#!/usr/bin/env python3
"""Live 4-repo V2-M3 Personal Assistant E2E smoke against the local stack.

Exercises the real Core + Messaging + AI Engine + real LLM worker path with a fresh
synthetic organization, activities, and students created on every run:

- Personal DM eligibility/provisioning + no-store contracts
- Multi-turn create -> revise (`r1 -> r2` diff) -> publish + idempotent replay
- Clone -> save as draft -> publish
- Guarded live `update_activity` after publish
- Attendance report card
- Implicit ongoing-session bundled `[VOLUNTEER window, assign_session_volunteers]`
- Role revocation (403 fail-closed + access-inactive DM reply)
- Staleness conflict (`409 stale_activity` synced to failed proposal)

Prerequisites: local 4-repo stack (Messaging 28094, Core API 8000/8001, AI Engine
8095) and Docker access to the Core Postgres container (`CAMS_DB_CONTAINER`).
No tokens, passwords, or LLM API keys are printed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

CAMS = os.environ.get("CAMS_API_BASE_URL", "http://127.0.0.1:8000/api").rstrip("/")
AI = os.environ.get("AI_ENGINE_BASE_URL", "http://127.0.0.1:8095").rstrip("/")
CAMS_DB_CONTAINER = os.environ.get("CAMS_DB_CONTAINER", "cams-db-1")
LOCAL_TZ = ZoneInfo("Asia/Shanghai")
CLIENT_TIMEOUT = httpx.Timeout(150.0, connect=5.0)
client = httpx.Client(timeout=CLIENT_TIMEOUT)
passes: list[str] = []
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    line = f"{'PASS' if cond else 'FAIL'} {name}" + (f" :: {detail}" if detail else "")
    print(line, flush=True)
    (passes if cond else failures).append(name)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def jwt_sub(token: str) -> str:
    import base64

    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    decoded = json.loads(base64.urlsafe_b64decode(payload))
    sub = decoded["sub"]
    return str(sub)


def register_and_login(
    suffix: str, label: str, name: str, student_id: str
) -> tuple[str, str, str, str]:
    email = f"v2.{label}.{suffix}@nuist.edu.cn"
    password = "V2Pass123!"  # noqa: S105 - synthetic local test account
    r = client.post(
        f"{CAMS}/auth/register",
        json={
            "email": email,
            "password": password,
            "name": name,
            "student_id": student_id,
            "department": "CST",
            "year": 3,
        },
    )
    check(f"register {label}", r.status_code in (200, 201), f"status={r.status_code}")
    if r.status_code not in (200, 201):
        print(r.text[:500], flush=True)
    r = client.post(f"{CAMS}/auth/login", json={"email": email, "password": password})
    check(f"login {label}", r.status_code == 200, f"status={r.status_code}")
    if r.status_code != 200:
        print(r.text[:500], flush=True)
        sys.exit(1)
    token = str(r.json()["access_token"])
    return email, password, token, jwt_sub(token)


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


def metadata_of(message: dict[str, Any]) -> dict[str, Any]:
    raw = message.get("metadata")
    return raw if isinstance(raw, dict) else {}


def parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def get_proposal(token: str, proposal_id: str, revision: int | None = None) -> httpx.Response:
    params = {"revision": revision} if revision is not None else None
    return client.get(
        f"{CAMS}/messaging/assistant/proposals/{proposal_id}",
        headers=auth(token),
        params=params,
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


def send_dm_message(
    msg_base: str, token: str, conversation_id: str, client_key: str, text: str
) -> int | None:
    r = client.post(
        f"{msg_base}/v1/conversations/{conversation_id}/messages",
        headers=auth(token),
        json={"client_key": client_key, "text": text},
    )
    check(f"send DM {client_key}", r.status_code == 200, f"status={r.status_code}")
    if r.status_code != 200:
        print(r.text[:500], flush=True)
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
    proposal_id: str | None = None,
    revision: int | None = None,
    timeout: float = 150.0,
) -> tuple[int | None, dict[str, Any] | None]:
    sent_seq = send_dm_message(msg_base, token, conversation_id, client_key, prompt)
    if sent_seq is None:
        return None, None

    def is_match(message: dict[str, Any]) -> bool:
        md = metadata_of(message)
        if md.get("v") != 2 or md.get("kind") != "proposal":
            return False
        if proposal_id is not None and str(md.get("proposalId")) != proposal_id:
            return False
        if revision is not None and md.get("revision") != revision:
            return False
        return True

    card = wait_for_agent_message(
        msg_base,
        token,
        conversation_id,
        sent_seq,
        label,
        is_match,
        timeout=timeout,
    )
    return sent_seq, card


def provision_fixture(
    *,
    suffix: str,
    org_name: str,
    boot_title: str,
    sprint_title: str,
    leader_uid: str,
    revoke_uid: str,
    alpha_uid: str,
    beta_uid: str,
) -> dict[str, int]:
    sql = """
INSERT INTO organizations (name, description, created_by, is_active)
VALUES (:'org_name', 'Synthetic live V2 E2E organization', :'leader_uid', true)
RETURNING id AS org_id \\gset

SELECT id AS leader_student_pk FROM students WHERE user_id = :'leader_uid' \\gset
SELECT id AS revoke_student_pk FROM students WHERE user_id = :'revoke_uid' \\gset
SELECT id AS alpha_student_pk FROM students WHERE user_id = :'alpha_uid' \\gset
SELECT id AS beta_student_pk FROM students WHERE user_id = :'beta_uid' \\gset

INSERT INTO organization_roles (student_id, org_id, assigned_by, role, is_acting, is_active)
VALUES
  (:leader_student_pk, :org_id, NULL, 'PRESIDENT', false, true),
  (:revoke_student_pk, :org_id, NULL, 'PRESIDENT', false, true);

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, published_at, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'leader_uid', :'boot_title',
  'Synthetic active bootcamp for the V2-M3 live E2E.',
  'Technology', 'WORKSHOP',
  'REGISTERED', 'INDIVIDUAL', 50, true, 10,
  false, '{}'::jsonb, '{}'::text[],
  now() - interval '7 days', now() + interval '1 day',
  now() - interval '1 hour', now() + interval '3 hours',
  'ACTIVE', now() - interval '1 day', '["CST", "AI"]'::json, '["BACHELOR"]'::json
) RETURNING id AS boot_activity_id \\gset

INSERT INTO activity_sessions (
  activity_id, session_number, session_date, location, start_time, end_time, status
) VALUES (
  :boot_activity_id, 1, (now() at time zone 'utc')::date,
  'Engineering Hall B201', now() - interval '1 hour', now() + interval '3 hours', 'SCHEDULED'
) RETURNING id AS boot_session_id \\gset

INSERT INTO activity_registrations (
  student_id, activity_id, source, status, registered_at,
  is_priority, is_level_priority, ticket_number, used_member_invite
) VALUES
  (:alpha_student_pk, :boot_activity_id, 'REGISTRATION', 'REGISTERED',
   now() - interval '1 day', false, false, 1, false),
  (:beta_student_pk, :boot_activity_id, 'REGISTRATION', 'REGISTERED',
   now() - interval '1 day', false, false, 2, false)
ON CONFLICT (activity_id, student_id) DO NOTHING;

INSERT INTO activities (
  org_id, created_by, title, description, category, type,
  entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
  requires_approval, questionnaire_schema, reviewer_emails,
  registration_open, registration_close, start_date, end_date,
  status, published_at, priority_departments, priority_academic_levels
) VALUES (
  :org_id, :'leader_uid', :'sprint_title',
  'Timed algorithmic code sprint for CST and AI students.',
  'ACADEMIC', 'COMPETITION',
  'REGISTERED', 'INDIVIDUAL', 80, true, 15,
  false, '{}'::jsonb, '{}'::text[],
  now() - interval '44 days', now() - interval '31 days',
  now() - interval '30 days', now() - interval '30 days' + interval '3 hours',
  'COMPLETED', now() - interval '44 days', '["CST", "AI"]'::json, '["BACHELOR"]'::json
) RETURNING id AS sprint_activity_id \\gset

INSERT INTO activity_sessions (
  activity_id, session_number, session_date, location, start_time, end_time, status
) VALUES (
  :sprint_activity_id, 1, (now() at time zone 'utc' - interval '30 days')::date,
  'Computer Center Lab 302',
  now() - interval '30 days', now() - interval '30 days' + interval '3 hours', 'COMPLETED'
);

SELECT :org_id || '|' || :boot_activity_id || '|' || :boot_session_id || '|' ||
       :leader_student_pk || '|' || :revoke_student_pk || '|' ||
       :alpha_student_pk || '|' || :beta_student_pk || '|' || :sprint_activity_id;
"""
    output = psql(
        sql,
        {
            "org_name": org_name,
            "boot_title": boot_title,
            "sprint_title": sprint_title,
            "leader_uid": leader_uid,
            "revoke_uid": revoke_uid,
            "alpha_uid": alpha_uid,
            "beta_uid": beta_uid,
        },
    )
    lines = [line for line in output.splitlines() if "|" in line]
    if not lines:
        raise RuntimeError(f"fixture SQL returned no ids: {output[:300]}")
    parts = lines[-1].split("|")
    if len(parts) != 8 or not all(part.isdigit() for part in parts):
        raise RuntimeError(f"fixture SQL returned malformed ids: {parts}")
    keys = (
        "org_id",
        "boot_activity_id",
        "boot_session_id",
        "leader_student_pk",
        "revoke_student_pk",
        "alpha_student_pk",
        "beta_student_pk",
        "sprint_activity_id",
    )
    return {key: int(value) for key, value in zip(keys, parts, strict=True)}


def main() -> int:
    suffix = str(int(time.time()))
    base_student_id = int(time.time()) % 10**7
    org_name = f"V2 E2E Org {suffix}"
    alpha_name = f"V2 Volunteer Alpha {suffix}"
    boot_title = f"V2 E2E Bootcamp {suffix}"
    sprint_title = f"V2 E2E Code Sprint {suffix}"
    workshop_title = f"V2 E2E Workshop {suffix}"
    clone_title = f"V2 E2E Sprint Clone {suffix}"

    ready = client.get(f"{AI}/readyz")
    check(
        "AI Engine /readyz",
        ready.status_code == 200 and ready.json().get("status") == "ready",
        f"status={ready.status_code}",
    )

    leader_email, _, leader_token, leader_uid = register_and_login(
        suffix, "organizer", "V2 Live Organizer", f"9{base_student_id:07d}01"
    )
    _, _, revoke_token, revoke_uid = register_and_login(
        suffix, "revoke", "V2 Revoke Organizer", f"9{base_student_id:07d}02"
    )
    alpha_email, _, alpha_token, alpha_uid = register_and_login(
        suffix, "alpha", alpha_name, f"9{base_student_id:07d}03"
    )
    _, _, beta_token, beta_uid = register_and_login(
        suffix, "beta", "V2 Volunteer Beta", f"9{base_student_id:07d}04"
    )
    # Alpha/Beta login tokens prove active accounts; not used further in API calls.
    check("volunteer login tokens returned", bool(alpha_token and beta_token))

    try:
        fixture = provision_fixture(
            suffix=suffix,
            org_name=org_name,
            boot_title=boot_title,
            sprint_title=sprint_title,
            leader_uid=leader_uid,
            revoke_uid=revoke_uid,
            alpha_uid=alpha_uid,
            beta_uid=beta_uid,
        )
        check(
            "provision org/activities/session/volunteer fixture",
            True,
            f"org={fixture['org_id']} bootcamp={fixture['boot_activity_id']} "
            f"session={fixture['boot_session_id']} sprint={fixture['sprint_activity_id']}",
        )
    except Exception as exc:
        check("provision org/activities/session/volunteer fixture", False, str(exc)[:300])
        return finish()

    org_id = fixture["org_id"]
    boot_activity_id = fixture["boot_activity_id"]
    boot_session_id = fixture["boot_session_id"]
    alpha_student_pk = fixture["alpha_student_pk"]
    sprint_activity_id = fixture["sprint_activity_id"]

    # ---------------------------------------------------------------
    # 1. Personal DM provisioning + first turn (create -> revise -> publish)
    # ---------------------------------------------------------------
    r = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(leader_token))
    check(
        "organizer personal-dm eligible",
        r.status_code == 200 and r.json().get("eligible") is True,
        f"status={r.status_code}",
    )
    check(
        "personal-dm cache-control no-store",
        "no-store" in r.headers.get("cache-control", ""),
        r.headers.get("cache-control", ""),
    )
    dm = r.json()
    dm_cid = str(dm.get("conversation_id") or "")
    check(
        "personal-dm provisioned canonical conversation + agent_sub",
        bool(dm_cid) and dm.get("agent_sub") == f"pa-{leader_uid}",
        f"agent_sub={dm.get('agent_sub')}",
    )
    check(
        "personal-dm organizations include fixture org",
        any(o.get("org_id") == org_id for o in dm.get("organizations", [])),
    )

    r = client.post(f"{CAMS}/messaging/token", headers=auth(leader_token))
    check("organizer messaging token", r.status_code == 200, f"status={r.status_code}")
    if r.status_code != 200 or not dm_cid:
        return finish()
    msg_base = str(r.json()["http_base_url"]).rstrip("/")
    leader_msg_token = str(r.json()["token"])
    # Let the worker discover the new `pa-<user_id>` principal and create its F8 subscription.
    time.sleep(2.5)

    create_prompt = (
        f"Create a workshop called {workshop_title} next Friday 2-5pm at Engineering Hall B201, "
        "max 60 seats, waitlist 20, registration closes Thursday midnight."
    )
    sent_seq, card = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-create-{suffix}",
        create_prompt,
        label="create workshop proposal card",
    )
    check("create workshop proposal card posted", card is not None)
    if card is None:
        return finish()
    md = metadata_of(card)
    proposal_id = str(md.get("proposalId") or "")
    check(
        "create card metadata v2/r1/create_activity_bundle",
        md.get("v") == 2
        and md.get("kind") == "proposal"
        and md.get("revision") == 1
        and md.get("proposalKind") == "create_activity_bundle"
        and bool(proposal_id),
        f"kind={md.get('proposalKind')} rev={md.get('revision')}",
    )

    r = get_proposal(leader_token, proposal_id)
    check("GET create proposal 200", r.status_code == 200, f"status={r.status_code}")
    if r.status_code != 200:
        print(r.text[:800], flush=True)
        return finish()
    detail = r.json()
    action0 = detail["actions"][0]
    check(
        "r1 pending create_activity_bundle with publish+draft variants",
        detail.get("status") == "pending_approval"
        and detail.get("kind") == "create_activity_bundle"
        and detail.get("revision") == 1
        and "publish" in detail.get("allowed_variants", [])
        and "draft" in detail.get("allowed_variants", [])
        and detail.get("preferred_variant") == "publish"
        and action0.get("type") == "create_activity_bundle"
        and action0.get("title") == workshop_title
        and len(action0.get("sessions", [])) == 1
        and action0.get("max_participants") == 60,
        f"allowed={detail.get('allowed_variants')} max={action0.get('max_participants')}",
    )

    revise_prompt = "Actually move the start time to 2:30pm and increase max seats to 80."
    sent_seq2, card2 = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-revise-{suffix}",
        revise_prompt,
        label="revised proposal card",
        proposal_id=proposal_id,
    )
    check("revise proposal keeps same id and posts r2", card2 is not None)
    if card2 is None:
        return finish()
    check(
        "r2 card metadata revision=2",
        metadata_of(card2).get("revision") == 2,
        str(metadata_of(card2).get("revision")),
    )
    r = get_proposal(leader_token, proposal_id)
    detail2 = r.json() if r.status_code == 200 else {}
    action2 = (detail2.get("actions") or [{}])[0]
    now_local = datetime.now(LOCAL_TZ)
    next_friday = now_local.date() + timedelta(days=(4 - now_local.weekday()) % 7 or 7)
    start_utc = parse_iso_dt(action2.get("sessions", [{}])[0].get("start_time"))
    start_local = start_utc.astimezone(LOCAL_TZ) if start_utc is not None else None
    check(
        "r2 pending with next-Friday 2:30pm start and 80 seats + diff",
        r.status_code == 200
        and detail2.get("revision") == 2
        and detail2.get("status") == "pending_approval"
        and detail2.get("changes_from_previous")
        and action2.get("max_participants") == 80
        and start_local is not None
        and start_local.date() == next_friday
        and start_local.hour == 14
        and start_local.minute == 30,
        f"start={start_local} expected_date={next_friday} "
        f"changes={detail2.get('changes_from_previous')}",
    )
    r = get_proposal(leader_token, proposal_id, revision=1)
    old = r.json() if r.status_code == 200 else {}
    check(
        "r1 superseded and locked",
        r.status_code == 200
        and old.get("revision") == 1
        and old.get("status") == "superseded"
        and old.get("allowed_variants") == [],
        f"status={old.get('status')}",
    )

    r = decide_proposal(leader_token, proposal_id, 2, "approve", "publish")
    check("approve publish returns 200", r.status_code == 200, f"status={r.status_code}")
    check(
        "decisions cache-control no-store",
        "no-store" in r.headers.get("cache-control", ""),
        r.headers.get("cache-control", ""),
    )
    published = r.json() if r.status_code == 200 else {}
    exec_result = published.get("execution_result") or {}
    workshop_aid = exec_result.get("activity_id")
    check(
        "create publish executed with PUBLISHED activity + group",
        published.get("status") == "executed"
        and (published.get("decision") or {}).get("decision") == "approve"
        and (published.get("decision") or {}).get("variant") == "publish"
        and isinstance(workshop_aid, int)
        and exec_result.get("activity_status") == "PUBLISHED"
        and bool(exec_result.get("group_conversation_id")),
        f"activity_id={workshop_aid} status={exec_result.get('activity_status')}",
    )
    check(
        "published hydrated_entities contract present",
        isinstance(published.get("hydrated_entities"), dict)
        and set(published["hydrated_entities"].keys()) >= {"activities", "sessions", "students"},
    )
    if not isinstance(workshop_aid, int):
        return finish()

    r = decide_proposal(leader_token, proposal_id, 2, "approve", "publish")
    replay = r.json() if r.status_code == 200 else {}
    replay_activity_id = (replay.get("execution_result") or {}).get("activity_id")
    check(
        "idempotent replay same decision returns executed receipt",
        r.status_code == 200
        and replay.get("status") == "executed"
        and replay_activity_id == workshop_aid,
        f"status={r.status_code} activity_id={replay_activity_id}",
    )

    r = client.get(f"{CAMS}/activities/{workshop_aid}", headers=auth(leader_token))
    activity = r.json() if r.status_code == 200 else {}
    sessions = activity.get("sessions") or []
    sess_start = parse_iso_dt((sessions[0] if sessions else {}).get("start_time"))
    check(
        "Core activity published with revised 80 seats and 14:30 local start",
        r.status_code == 200
        and activity.get("title") == workshop_title
        and activity.get("status") == "PUBLISHED"
        and activity.get("max_participants") == 80
        and len(sessions) == 1
        and sess_start is not None
        and sess_start.astimezone(LOCAL_TZ).hour == 14
        and sess_start.astimezone(LOCAL_TZ).minute == 30,
        f"status={activity.get('status')} max={activity.get('max_participants')} "
        f"start={sess_start.astimezone(LOCAL_TZ) if sess_start else None}",
    )

    confirm = wait_for_agent_message(
        msg_base,
        leader_msg_token,
        dm_cid,
        int(card2.get("seq") or 0),
        "publish confirmation reply",
        lambda m: (
            metadata_of(m).get("v") == 2
            and metadata_of(m).get("kind") == "reply"
            and metadata_of(m).get("headline") == "Done"
            and metadata_of(m).get("proposalId") == proposal_id
        ),
        timeout=60,
    )
    check("publish confirmation DM posted", confirm is not None)

    # ---------------------------------------------------------------
    # 2. Clone -> save as draft -> publish
    # ---------------------------------------------------------------
    future_date = (datetime.now(LOCAL_TZ).date() + timedelta(days=45)).isoformat()
    clone_prompt = (
        f"Clone the activity {sprint_title} into a new activity called {clone_title} "
        f"on {future_date} from 2-5pm at Computer Center Lab 302, max 90 seats."
    )
    _, clone_card = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-clone-{suffix}",
        clone_prompt,
        label="clone proposal card",
    )
    check("clone proposal card posted", clone_card is not None)
    if clone_card is None:
        return finish()
    clone_md = metadata_of(clone_card)
    clone_pid = str(clone_md.get("proposalId") or "")
    r = get_proposal(leader_token, clone_pid)
    clone_detail = r.json() if r.status_code == 200 else {}
    clone_action = (clone_detail.get("actions") or [{}])[0]
    check(
        "clone proposal attributes source activity + supports draft",
        r.status_code == 200
        and clone_detail.get("kind") == "create_activity_bundle"
        and clone_action.get("type") == "create_activity_bundle"
        and clone_action.get("cloned_from_activity_id") == sprint_activity_id
        and (clone_detail.get("cloned_from") or {}).get("activity_id") == sprint_activity_id
        and "draft" in clone_detail.get("allowed_variants", []),
        f"cloned_from={clone_detail.get('cloned_from')} "
        f"allowed={clone_detail.get('allowed_variants')}",
    )

    r = decide_proposal(leader_token, clone_pid, 1, "approve", "draft")
    draft_res = r.json() if r.status_code == 200 else {}
    clone_exec = draft_res.get("execution_result") or {}
    clone_aid = clone_exec.get("activity_id")
    check(
        "clone saved as DRAFT",
        r.status_code == 200
        and draft_res.get("status") == "executed"
        and isinstance(clone_aid, int)
        and clone_exec.get("activity_status") == "DRAFT",
        f"status={draft_res.get('status')} activity_status={clone_exec.get('activity_status')}",
    )
    if isinstance(clone_aid, int):
        r = client.get(f"{CAMS}/activities/{clone_aid}", headers=auth(leader_token))
        check(
            "Core clone activity status DRAFT",
            r.status_code == 200 and r.json().get("status") == "DRAFT",
            f"status={r.json().get('status') if r.status_code == 200 else r.status_code}",
        )

    publish_prompt = f"Publish {clone_title} now."
    _, pub_card = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-publish-clone-{suffix}",
        publish_prompt,
        label="publish clone proposal card",
    )
    check("publish clone proposal card posted", pub_card is not None)
    if pub_card is None:
        return finish()
    pub_pid = str(metadata_of(pub_card).get("proposalId") or "")
    r = get_proposal(leader_token, pub_pid)
    pub_detail = r.json() if r.status_code == 200 else {}
    pub_action = (pub_detail.get("actions") or [{}])[0]
    check(
        "publish proposal targets cloned DRAFT with expected_version",
        r.status_code == 200
        and pub_detail.get("kind") == "publish_activity"
        and pub_action.get("type") == "publish_activity"
        and pub_action.get("activity_id") == clone_aid
        and bool(pub_action.get("expected_version"))
        and pub_detail.get("allowed_variants") == ["execute"],
        f"kind={pub_detail.get('kind')} activity_id={pub_action.get('activity_id')}",
    )
    r = decide_proposal(leader_token, pub_pid, 1, "approve", "execute")
    pub_res = r.json() if r.status_code == 200 else {}
    check(
        "clone published via publish_activity proposal",
        r.status_code == 200
        and pub_res.get("status") == "executed"
        and (pub_res.get("execution_result") or {}).get("activity_status") == "PUBLISHED",
        f"activity_status={(pub_res.get('execution_result') or {}).get('activity_status')}",
    )

    # ---------------------------------------------------------------
    # 3. Guarded live update_activity after publish
    # ---------------------------------------------------------------
    edit_prompt = f"Increase max seats for {workshop_title} to 90."
    _, edit_card = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-edit-{suffix}",
        edit_prompt,
        label="live edit proposal card",
    )
    check("live update proposal card posted", edit_card is not None)
    if edit_card is None:
        return finish()
    edit_pid = str(metadata_of(edit_card).get("proposalId") or "")
    r = get_proposal(leader_token, edit_pid)
    edit_detail = r.json() if r.status_code == 200 else {}
    edit_action = (edit_detail.get("actions") or [{}])[0]
    check(
        "update_activity proposal carries patch + expected_version",
        r.status_code == 200
        and edit_detail.get("kind") == "update_activity"
        and edit_action.get("type") == "update_activity"
        and edit_action.get("activity_id") == workshop_aid
        and (edit_action.get("patch") or {}).get("max_participants") == 90
        and bool(edit_action.get("expected_version")),
        f"patch={edit_action.get('patch')}",
    )
    r = decide_proposal(leader_token, edit_pid, 1, "approve", "execute")
    edit_res = r.json() if r.status_code == 200 else {}
    check(
        "live update executed",
        r.status_code == 200 and edit_res.get("status") == "executed",
        f"status={r.status_code}",
    )
    r = client.get(f"{CAMS}/activities/{workshop_aid}", headers=auth(leader_token))
    check(
        "Core workshop max_participants updated to 90",
        r.status_code == 200 and r.json().get("max_participants") == 90,
        f"max={r.json().get('max_participants') if r.status_code == 200 else r.status_code}",
    )

    # ---------------------------------------------------------------
    # 4. Attendance report card (read-only, no active proposal clobber)
    # ---------------------------------------------------------------
    report_prompt = f"Show me the attendance report for {boot_title}."
    report_seq = send_dm_message(
        msg_base, leader_msg_token, dm_cid, f"v2-report-{suffix}", report_prompt
    )
    if report_seq is not None:
        report_msg = wait_for_agent_message(
            msg_base,
            leader_msg_token,
            dm_cid,
            report_seq,
            "attendance report card",
            lambda m: metadata_of(m).get("v") == 2 and metadata_of(m).get("kind") == "report",
        )
    else:
        report_msg = None
    check("attendance report card posted", report_msg is not None)
    if report_msg is not None:
        report_md = metadata_of(report_msg)
        metrics = report_md.get("metrics") or []
        check(
            "attendance report metadata + activity link + string metrics",
            report_md.get("reportType") == "attendance"
            and report_md.get("activityId") == boot_activity_id
            and isinstance(metrics, list)
            and len(metrics) >= 1
            and all(
                isinstance(m, dict)
                and isinstance(m.get("label"), str)
                and isinstance(m.get("value"), str)
                for m in metrics
            ),
            f"activityId={report_md.get('activityId')} metrics={len(metrics)}",
        )

    # ---------------------------------------------------------------
    # 5. Implicit ongoing-session bundled VOLUNTEER window + volunteer
    # ---------------------------------------------------------------
    bundle_prompt = (
        "Create a 30-minute attendance window right now and assign "
        f"{alpha_name} as a volunteer for this session."
    )
    _, bundle_card = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-bundle-{suffix}",
        bundle_prompt,
        label="bundled volunteer proposal card",
    )
    check("bundled window+volunteer proposal card posted", bundle_card is not None)
    if bundle_card is None:
        return finish()
    bundle_pid = str(metadata_of(bundle_card).get("proposalId") or "")
    r = get_proposal(leader_token, bundle_pid)
    bundle_detail = r.json() if r.status_code == 200 else {}
    bundle_actions = bundle_detail.get("actions") or []
    by_type = {str(a.get("type")): a for a in bundle_actions if isinstance(a, dict)}
    window_action = by_type.get("create_attendance_window") or {}
    volunteer_action = by_type.get("assign_session_volunteers") or {}
    hydrated_students = (bundle_detail.get("hydrated_entities") or {}).get("students") or []
    check(
        "implicit ongoing session resolved to fixture bootcamp session",
        window_action.get("activity_id") == boot_activity_id
        and window_action.get("session_id") == boot_session_id
        and volunteer_action.get("activity_id") == boot_activity_id
        and volunteer_action.get("session_id") == boot_session_id,
        f"window={window_action.get('activity_id')}/{window_action.get('session_id')} "
        f"boot={boot_activity_id}/{boot_session_id}",
    )
    check(
        "bundle has live 30m VOLUNTEER window + alpha student_ids",
        window_action.get("attendance_mode") == "VOLUNTEER"
        and window_action.get("is_live") is True
        and window_action.get("duration_minutes") == 30
        and volunteer_action.get("student_ids") == [alpha_student_pk],
        f"mode={window_action.get('attendance_mode')} "
        f"student_ids={volunteer_action.get('student_ids')}",
    )
    check(
        "bundle hydrated_entities exposes volunteer name/ID/department",
        any(
            isinstance(s, dict)
            and s.get("student_id") == alpha_student_pk
            and s.get("name") == alpha_name
            and bool(s.get("university_id"))
            and s.get("department") == "CST"
            for s in hydrated_students
        ),
        str(hydrated_students)[:300],
    )
    r = decide_proposal(leader_token, bundle_pid, 1, "approve", "execute")
    bundle_res = r.json() if r.status_code == 200 else {}
    bundle_exec = bundle_res.get("execution_result") or {}
    check(
        "bundle executed atomically with created window + assigned volunteer",
        r.status_code == 200
        and bundle_res.get("status") == "executed"
        and len(bundle_exec.get("created_window_ids") or []) >= 1
        and alpha_student_pk in (bundle_exec.get("assigned_volunteer_student_ids") or []),
        f"windows={bundle_exec.get('created_window_ids')} "
        f"volunteers={bundle_exec.get('assigned_volunteer_student_ids')}",
    )
    window_count = psql(
        """
SELECT count(*) FROM attendance_windows
WHERE session_id = :boot_session_id AND attendance_mode = 'VOLUNTEER' AND is_active = true;
""",
        {"boot_session_id": str(boot_session_id)},
    )
    volunteer_count = psql(
        """
SELECT count(*) FROM session_volunteers
WHERE session_id = :boot_session_id AND student_id = :alpha_student_pk AND is_active = true;
""",
        {"boot_session_id": str(boot_session_id), "alpha_student_pk": str(alpha_student_pk)},
    )
    check(
        "Core DB contains active VOLUNTEER window + volunteer assignment",
        window_count.isdigit()
        and int(window_count) >= 1
        and volunteer_count.isdigit()
        and int(volunteer_count) >= 1,
        f"windows={window_count} volunteers={volunteer_count}",
    )

    # ---------------------------------------------------------------
    # 6. Role revocation fail-closed
    # ---------------------------------------------------------------
    r = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(revoke_token))
    revoke_dm = r.json() if r.status_code == 200 else {}
    check(
        "revocation-test organizer personal-dm eligible",
        r.status_code == 200 and revoke_dm.get("eligible") is True,
        f"status={r.status_code}",
    )
    revoke_cid = str(revoke_dm.get("conversation_id") or "")
    r = client.post(f"{CAMS}/messaging/token", headers=auth(revoke_token))
    revoke_msg_token = str(r.json()["token"]) if r.status_code == 200 else ""
    time.sleep(2.5)
    revoke_prompt = (
        f"Create a workshop called V2 Revoke Workshop {suffix} on {future_date} "
        "from 2-4pm at Engineering Hall B201."
    )
    _, revoke_card = propose_and_wait(
        msg_base,
        revoke_msg_token,
        revoke_cid,
        f"v2-revoke-create-{suffix}",
        revoke_prompt,
        label="revocation pending proposal card",
        timeout=150,
    )
    check("revocation pending proposal card posted", revoke_card is not None)
    if revoke_card is None:
        return finish()
    revoke_pid = str(metadata_of(revoke_card).get("proposalId") or "")
    active_before = psql(
        """
SELECT count(*) FROM organization_roles
WHERE student_id = :revoke_student_pk AND org_id = :org_id
  AND role = 'PRESIDENT' AND is_active = true;
""",
        {"revoke_student_pk": str(fixture["revoke_student_pk"]), "org_id": str(org_id)},
    )
    psql(
        """
UPDATE organization_roles SET is_active = false
WHERE student_id = :revoke_student_pk AND org_id = :org_id AND role = 'PRESIDENT';
""",
        {"revoke_student_pk": str(fixture["revoke_student_pk"]), "org_id": str(org_id)},
    )
    active_after = psql(
        """
SELECT count(*) FROM organization_roles
WHERE student_id = :revoke_student_pk AND org_id = :org_id
  AND role = 'PRESIDENT' AND is_active = true;
""",
        {"revoke_student_pk": str(fixture["revoke_student_pk"]), "org_id": str(org_id)},
    )
    check(
        "PRESIDENT role revoked in Core DB",
        active_before == "1" and active_after == "0",
        f"before={active_before} after={active_after}",
    )
    r = decide_proposal(revoke_token, revoke_pid, 1, "approve", "draft")
    check(
        "revoked organizer decision rejected 403 permission_denied",
        r.status_code == 403 and r.json().get("error") == "permission_denied",
        f"status={r.status_code} body={r.text[:160]}",
    )
    check(
        "revoked decision error cache-control no-store",
        "no-store" in r.headers.get("cache-control", ""),
        r.headers.get("cache-control", ""),
    )
    r = get_proposal(revoke_token, revoke_pid)
    check(
        "revoked organizer proposal GET fails closed 403",
        r.status_code == 403,
        f"status={r.status_code}",
    )
    r = client.post(f"{CAMS}/messaging/assistant/personal-dm", headers=auth(revoke_token))
    check(
        "revoked organizer personal-dm now ineligible",
        r.status_code == 200 and r.json().get("eligible") is False,
        f"status={r.status_code} "
        f"eligible={r.json().get('eligible') if r.status_code == 200 else '?'}",
    )
    revoke_seq = send_dm_message(
        msg_base, revoke_msg_token, revoke_cid, f"v2-revoked-msg-{suffix}", "Hello?"
    )
    if revoke_seq is not None:
        revoked_reply = wait_for_agent_message(
            msg_base,
            revoke_msg_token,
            revoke_cid,
            revoke_seq,
            "revoked access reply",
            lambda m: (
                metadata_of(m).get("v") == 2
                and metadata_of(m).get("kind") == "reply"
                and metadata_of(m).get("headline") == "Access inactive"
            ),
            timeout=60,
        )
    else:
        revoked_reply = None
    check(
        "revoked organizer DM reply reports access inactive",
        revoked_reply is not None
        and "no longer active" in str(revoked_reply.get("text", "")).lower(),
    )

    # ---------------------------------------------------------------
    # 7. Staleness conflict (409 stale_activity synced to failed)
    # ---------------------------------------------------------------
    stale_prompt = f"Change the maximum participants for {workshop_title} to 70."
    _, stale_card = propose_and_wait(
        msg_base,
        leader_msg_token,
        dm_cid,
        f"v2-stale-{suffix}",
        stale_prompt,
        label="stale update proposal card",
    )
    check("stale update proposal card posted", stale_card is not None)
    if stale_card is None:
        return finish()
    stale_pid = str(metadata_of(stale_card).get("proposalId") or "")
    r = get_proposal(leader_token, stale_pid)
    stale_detail = r.json() if r.status_code == 200 else {}
    stale_action = (stale_detail.get("actions") or [{}])[0]
    check(
        "stale proposal pending with expected_version",
        r.status_code == 200
        and stale_detail.get("status") == "pending_approval"
        and stale_action.get("type") == "update_activity"
        and (stale_action.get("patch") or {}).get("max_participants") == 70
        and bool(stale_action.get("expected_version")),
        f"status={stale_detail.get('status')}",
    )
    r = client.patch(
        f"{CAMS}/activities/{workshop_aid}",
        headers=auth(leader_token),
        json={"max_participants": 75},
    )
    check(
        "external Core PATCH changes activity version",
        r.status_code == 200 and r.json().get("max_participants") == 75,
        f"status={r.status_code}",
    )
    r = decide_proposal(leader_token, stale_pid, 1, "approve", "execute")
    stale_error = r.json() if r.status_code == 409 else {}
    check(
        "stale proposal approval returns 409 stale_activity",
        r.status_code == 409 and stale_error.get("error") == "stale_activity",
        f"status={r.status_code} body={r.text[:200]}",
    )
    r = get_proposal(leader_token, stale_pid)
    failed = r.json() if r.status_code == 200 else {}
    check(
        "stale proposal synced to failed status with error code",
        r.status_code == 200
        and failed.get("status") == "failed"
        and (failed.get("error") or {}).get("code") == "stale_activity",
        f"status={failed.get('status')} error={failed.get('error')}",
    )

    # ---------------------------------------------------------------
    # 8. Metrics + no PII sanity
    # ---------------------------------------------------------------
    r = client.get(f"{AI}/metrics")
    metrics_text = r.text if r.status_code == 200 else ""
    check(
        "AI Engine /metrics exposes V2 proposal counters without PII",
        r.status_code == 200
        and "campusly_ai_proposals_executed_total" in metrics_text
        and "campusly_ai_proposals_failed_total" in metrics_text
        and leader_email not in metrics_text
        and alpha_email not in metrics_text,
        f"status={r.status_code}",
    )

    return finish()


def finish() -> int:
    print(f"\nSUMMARY: {len(passes)} passed, {len(failures)} failed")
    if failures:
        print("FAILED CHECKS: " + ", ".join(failures))
        print("V2_M3_LIVE_4REPO_E2E=FAIL")
        return 1
    print("V2_M3_LIVE_4REPO_E2E=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
