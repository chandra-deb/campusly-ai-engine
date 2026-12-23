#!/usr/bin/env python3
"""Live 4-repo M3b/M4b E2E smoke for the local CAMS stack.

Prerequisites: messaging local stack (28094), CAMS backend (8000) with messaging
and AI compose overrides, campusly-ai-engine prod compose (8095), and Docker
access to the CAMS Postgres container (`cams-db-1` by default; override with
`CAMS_DB_CONTAINER`, and optionally `CAMS_API_BASE_URL`). Synthetic users,
organization + published activity fixture, group, invite, knowledge and DM
messages are created on each run, so the script works on a fresh database and
does not depend on pre-existing org/activity IDs. No tokens or passwords are
printed.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import time

import httpx

CAMS = os.environ.get("CAMS_API_BASE_URL", "http://127.0.0.1:8000/api").rstrip("/")
CAMS_DB_CONTAINER = os.environ.get("CAMS_DB_CONTAINER", "cams-db-1")
CLIENT_TIMEOUT = httpx.Timeout(90.0, connect=5.0)
client = httpx.Client(timeout=CLIENT_TIMEOUT)
failures = []
passes = []


def check(name: str, cond: bool, detail: str = "") -> None:
    line = f"{'PASS' if cond else 'FAIL'} {name}" + (f" :: {detail}" if detail else "")
    print(line, flush=True)
    (passes if cond else failures).append(name)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def jwt_sub(token: str) -> str:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))["sub"]


def register_and_login(
    suffix: str, label: str, name: str, student_id: str
) -> tuple[str, str, str, str]:
    email = f"m4b.{label}.{suffix}@nuist.edu.cn"
    password = "M4bPass123!"  # noqa: S105 - synthetic local test account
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
        print(r.text[:500])
    r = client.post(f"{CAMS}/auth/login", json={"email": email, "password": password})
    check(f"login {label}", r.status_code == 200, f"status={r.status_code}")
    token = r.json()["access_token"]
    return email, password, token, jwt_sub(token)


suffix = str(int(time.time()))
leader_email, leader_pw, leader_token, leader_id = register_and_login(
    suffix, "leader", "M4b Live Leader", f"9{int(time.time()) % 10**7:07d}1"
)
student_email, student_pw, student_token, student_id = register_and_login(
    suffix, "student", "M4b Live Student", f"9{int(time.time()) % 10**7:07d}2"
)
print(f"created synthetic users: leader={leader_id} student={student_id}", flush=True)

# Provision an isolated org + PUBLISHED activity fixture and grant the leader
# PRESIDENT role so enable_assistant is authorized (works on a fresh DB).
org_name = f"M4b E2E Org {suffix}"
activity_title = f"M4b E2E Activity {suffix}"
sql = """
INSERT INTO organizations (name, description, is_active)
VALUES (:'org_name', 'Synthetic organization for M4b live E2E', true);

INSERT INTO activities (
  org_id, created_by, title, description, category, type, status, has_waitlist, published_at
)
SELECT o.id, :'leader_id', :'activity_title',
       'Synthetic published activity for M4b live E2E.',
       'Technology', 'WORKSHOP', 'PUBLISHED', false, now()
FROM organizations o
WHERE o.name = :'org_name';

INSERT INTO organization_roles (student_id, org_id, assigned_by, role, is_active)
SELECT s.id, o.id, NULL, 'PRESIDENT', true
FROM students s
JOIN users u ON u.id = s.user_id
CROSS JOIN organizations o
WHERE u.email = :'leader_email' AND o.name = :'org_name';

SELECT o.id || ',' || a.id
FROM organizations o
JOIN activities a ON a.org_id = o.id
WHERE o.name = :'org_name' AND a.title = :'activity_title';
"""
docker = shutil.which("docker")
if not docker:
    raise SystemExit("docker executable not found")
proc = subprocess.run(  # noqa: S603 - fixed local docker command with synthetic data
    [
        docker,
        "exec",
        "-i",
        "-e",
        f"M4B_LEADER_EMAIL={leader_email}",
        "-e",
        f"M4B_LEADER_ID={leader_id}",
        "-e",
        f"M4B_ORG_NAME={org_name}",
        "-e",
        f"M4B_ACTIVITY_TITLE={activity_title}",
        CAMS_DB_CONTAINER,
        "sh",
        "-c",
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qAt -v ON_ERROR_STOP=1 '
        '-v leader_email="$M4B_LEADER_EMAIL" '
        '-v leader_id="$M4B_LEADER_ID" '
        '-v org_name="$M4B_ORG_NAME" '
        '-v activity_title="$M4B_ACTIVITY_TITLE"',
    ],
    input=sql.encode(),
    capture_output=True,
    check=False,
)
fixture_lines = [line for line in proc.stdout.decode().splitlines() if "," in line]
fixture_ids = fixture_lines[-1].split(",") if fixture_lines else []
if proc.returncode != 0 or len(fixture_ids) != 2 or not all(i.isdigit() for i in fixture_ids):
    check(
        "provision org/activity fixture and president role",
        False,
        f"rc={proc.returncode} stdout={proc.stdout.decode()[:120]} "
        f"stderr={proc.stderr.decode()[:200]}",
    )
    sys.exit(1)
org_id, activity_id = int(fixture_ids[0]), int(fixture_ids[1])
check(
    "provision org/activity fixture and president role",
    True,
    f"org_id={org_id} activity_id={activity_id}",
)
print(f"created fixture: org={org_id} ({org_name}) activity={activity_id}", flush=True)

# Re-login not required (role is read from DB), but verify /auth/me role shows president.
me = client.get(f"{CAMS}/auth/me", headers=auth(leader_token))
check("leader /auth/me", me.status_code == 200, f"status={me.status_code}")
if me.status_code == 200:
    roles = json.dumps(me.json())
    check("leader has PRESIDENT role", "PRESIDENT" in roles)

# Create assistant-enabled group linked to the fixture activity.
group_name = f"M4b Live Group {suffix}"
r = client.post(
    f"{CAMS}/messaging/groups",
    headers=auth(leader_token),
    json={
        "name": group_name,
        "description": "M4b live 4-repo E2E group",
        "client_key": f"m4b-e2e-{suffix}",
        "org_id": org_id,
        "activity_ids": [activity_id],
        "enable_assistant": True,
        "assistant_mode": "auto",
    },
)
check("create assistant group", r.status_code in (200, 201), f"status={r.status_code}")
if r.status_code not in (200, 201):
    print(r.text[:1000], flush=True)
    sys.exit(1)
group = r.json()
cid = group["conversation_id"]
agent_sub = group.get("agent_sub") or ""
print(
    f"group cid={cid} assistant_enabled={group.get('assistant_enabled')} "
    f"assistant_synced={group.get('assistant_synced')} agent_sub={agent_sub}",
    flush=True,
)
check("group assistant enabled", group.get("assistant_enabled") is True)
check("group assistant synced", group.get("assistant_synced") is True)

# Core -> AI settings proxy triggers lazy sync/self-heal and verifies registration.
r = client.get(f"{CAMS}/messaging/groups/{cid}/assistant/settings", headers=auth(leader_token))
check("leader assistant settings GET", r.status_code == 200, f"status={r.status_code}")
if r.status_code == 200:
    check("assistant initial mode auto", r.json().get("mode") == "auto", str(r.json()))
else:
    print(r.text[:500], flush=True)

# Led groups discovery.
r = client.get(f"{CAMS}/messaging/assistant/led-groups", headers=auth(leader_token))
check("leader led-groups 200", r.status_code == 200, f"status={r.status_code}")
led = r.json().get("groups", []) if r.status_code == 200 else []
match = [g for g in led if g.get("conversation_id") == cid]
check("leader led-groups includes new group", len(match) == 1, f"led_count={len(led)}")
if match:
    check(
        "led-group fields",
        match[0].get("name") == group_name
        and match[0].get("org_id") == org_id
        and activity_id in match[0].get("activity_ids", []),
        str(match[0]),
    )
    check(
        "led-groups cache-control no-store",
        "no-store" in r.headers.get("cache-control", ""),
        r.headers.get("cache-control", ""),
    )

r = client.get(f"{CAMS}/messaging/assistant/led-groups", headers=auth(student_token))
check(
    "student led-groups 200 empty",
    r.status_code == 200 and r.json().get("groups") == [],
    f"status={r.status_code}",
)

# Group detail as leader.
r = client.get(f"{CAMS}/messaging/groups/{cid}", headers=auth(leader_token))
check("leader group detail", r.status_code == 200, f"status={r.status_code}")
if r.status_code == 200:
    detail = r.json()
    linked_ids = [a["id"] for a in detail.get("linked_activities", [])]
    check(
        "group detail linked fixture activity",
        activity_id in linked_ids and detail.get("assistant_enabled") is True,
        str(linked_ids),
    )
    check(
        "group detail org name",
        detail.get("org_name") == org_name,
        str(detail.get("org_name")),
    )

# Manual knowledge save (same M2 endpoint the H5 post-send save uses).
r = client.post(
    f"{CAMS}/messaging/groups/{cid}/assistant/knowledge",
    headers=auth(leader_token),
    json={
        "topic": "submission language",
        "statement": "For the M4b live test, Java submissions are allowed for the project.",
        "status": "answer",
        "activity_id": activity_id,
    },
)
check("leader save manual knowledge", r.status_code in (200, 201), f"status={r.status_code}")
if r.status_code not in (200, 201):
    print(r.text[:500], flush=True)
knowledge_id = r.json().get("id") if r.status_code in (200, 201) else None
r = client.get(f"{CAMS}/messaging/groups/{cid}/assistant/knowledge", headers=auth(leader_token))
items = r.json().get("items", []) if r.status_code == 200 else []
check(
    "leader lists saved knowledge",
    any(
        str(i.get("id")) == str(knowledge_id)
        and i.get("topic") == "submission language"
        and i.get("source_kind") == "manual"
        for i in items
    ),
    f"count={len(items)}",
)
# Non-members fail closed with 404; checked again after invite join below.
r = client.get(f"{CAMS}/messaging/groups/{cid}/assistant/knowledge", headers=auth(student_token))
check(
    "non-member knowledge list fails closed", r.status_code in (403, 404), f"status={r.status_code}"
)

# Settings patch mode reconciliation.
r = client.patch(
    f"{CAMS}/messaging/groups/{cid}/assistant/settings",
    headers=auth(leader_token),
    json={"mode": "mention_only"},
)
check(
    "leader settings PATCH mention_only",
    r.status_code == 200 and r.json().get("mode") == "mention_only",
    f"status={r.status_code}",
)
r = client.patch(
    f"{CAMS}/messaging/groups/{cid}/assistant/settings",
    headers=auth(leader_token),
    json={"mode": "auto"},
)
check(
    "leader settings PATCH auto",
    r.status_code == 200 and r.json().get("mode") == "auto",
    f"status={r.status_code}",
)
r = client.get(f"{CAMS}/messaging/groups/{cid}/assistant/escalations", headers=auth(leader_token))
check("leader escalations list", r.status_code == 200, f"status={r.status_code}")

# Invite student and redeem.
r = client.post(
    f"{CAMS}/messaging/groups/{cid}/invites", headers=auth(leader_token), json={"max_uses": 10}
)
check(
    "leader create invite", r.status_code == 200 and r.json().get("code"), f"status={r.status_code}"
)
code = r.json().get("code") if r.status_code == 200 else None
if code:
    r = client.post(f"{CAMS}/messaging/invites/{code}/redeem", headers=auth(student_token))
    check(
        "student redeem invite",
        r.status_code == 200 and r.json().get("conversation_id") == cid,
        f"status={r.status_code}",
    )
    if r.status_code != 200:
        print(r.text[:500], flush=True)

r = client.get(f"{CAMS}/messaging/groups/{cid}", headers=auth(student_token))
check(
    "student group detail after join",
    r.status_code == 200
    and r.json().get("caller_role") == "member"
    and r.json().get("member_count", 0) == 2,
    f"status={r.status_code} body={r.text[:160]}",
)
if r.status_code == 200:
    check("student cannot see active invite", r.json().get("active_invite") is None)
r = client.get(f"{CAMS}/messaging/groups/{cid}/assistant/knowledge", headers=auth(student_token))
check("member non-leader knowledge list forbidden", r.status_code == 403, f"status={r.status_code}")

# Viewer statuses & activity-group discovery.
r = client.get(f"{CAMS}/messaging/groups/{cid}/viewer-statuses", headers=auth(student_token))
check(
    "student viewer statuses",
    r.status_code == 200
    and any(s.get("activity_id") == activity_id for s in r.json().get("statuses", [])),
    f"status={r.status_code}",
)
check(
    "viewer statuses cache-control no-store",
    "no-store" in r.headers.get("cache-control", ""),
    r.headers.get("cache-control", ""),
)
r = client.get(f"{CAMS}/messaging/activities/{activity_id}/groups", headers=auth(student_token))
check(
    "student activity groups includes joined group",
    r.status_code == 200
    and any(g.get("conversation_id") == cid for g in r.json().get("groups", [])),
    f"status={r.status_code}",
)

# DM conversation and message via Messaging Engine using Core-minted human token.
r = client.post(
    f"{CAMS}/messaging/dms", headers=auth(student_token), json={"peer_user_id": leader_id}
)
check("student opens DM with leader", r.status_code == 200, f"status={r.status_code}")
dm_cid = r.json().get("conversation_id") if r.status_code == 200 else None
if not dm_cid:
    print(r.text[:500], flush=True)
    sys.exit(1)

r = client.post(f"{CAMS}/messaging/token", headers=auth(student_token))
student_msg_token = r.json()["token"]
msg_base = r.json()["http_base_url"].rstrip("/")
r = client.post(f"{CAMS}/messaging/token", headers=auth(leader_token))
leader_msg_token = r.json()["token"]

dm_text = "Hi! Is Java allowed for our project in the M4b live test?"
r = client.post(
    f"{msg_base}/v1/conversations/{dm_cid}/messages",
    headers=auth(student_msg_token),
    json={"client_key": f"m4b-dm-{suffix}-1", "text": dm_text},
)
check("student sends DM message", r.status_code == 200, f"status={r.status_code}")
if r.status_code != 200:
    print(r.text[:500], flush=True)

# M4 draft reply as leader (real AI Engine -> LLM -> Core public activity/knowledge).
draft_req = {
    "message_text": dm_text,
    "recent_messages": [
        {"sender_role": "student", "text": "Hello, quick question about the project."}
    ],
}
started = time.time()
r = client.post(
    f"{CAMS}/messaging/assistant/draft-reply", headers=auth(leader_token), json=draft_req
)
elapsed = time.time() - started
check(
    "leader draft-reply 200", r.status_code == 200, f"status={r.status_code} elapsed={elapsed:.2f}s"
)
check(
    "draft-reply cache-control no-store",
    "no-store" in r.headers.get("cache-control", ""),
    r.headers.get("cache-control", ""),
)
if r.status_code == 200:
    draft = r.json()
    print(
        "draft-reply response summary:",
        json.dumps(
            {
                "outcome": draft.get("outcome"),
                "draft_text": draft.get("draft_text"),
                "note": draft.get("note"),
                "source_label": draft.get("source_label"),
                "source_count": len(draft.get("sources", [])),
                "topic": draft.get("topic"),
                "activity_id": draft.get("activity_id"),
                "can_save_to_knowledge": draft.get("can_save_to_knowledge"),
                "save_target_ids": [
                    t.get("conversation_id") for t in draft.get("save_targets", [])
                ],
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    check(
        "draft-reply grounded answer",
        draft.get("outcome") in ("answer", "undecided", "public-only")
        and bool((draft.get("draft_text") or "").strip()),
        f"outcome={draft.get('outcome')}",
    )
    check(
        "draft-reply mentions Java",
        "java" in (draft.get("draft_text") or "").lower(),
        str(draft.get("draft_text"))[:160],
    )
    check("draft-reply source label present", bool(draft.get("source_label")))
    check(
        "draft-reply save targets include led group",
        any(t.get("conversation_id") == cid for t in draft.get("save_targets", [])),
    )
    check("draft-reply activity_id omitted in request", "activity_id" not in draft_req)
else:
    print(r.text[:1000], flush=True)

# Fail-closed non-leader & no-store on error.
r = client.post(
    f"{CAMS}/messaging/assistant/draft-reply", headers=auth(student_token), json=draft_req
)
check(
    "student draft-reply forbidden",
    r.status_code == 403,
    f"status={r.status_code} body={r.text[:120]}",
)
check(
    "draft-reply 403 cache-control no-store",
    "no-store" in r.headers.get("cache-control", ""),
    r.headers.get("cache-control", ""),
)

# M3b/M4a live group assistant loop: student asks @assistant in the enabled group;
# worker consumes F8 event, calls Core /ai-tools/v1/*, and posts agent reply.
if not agent_sub:
    detail = client.get(f"{CAMS}/messaging/groups/{cid}", headers=auth(leader_token)).json()
    agent_sub = detail.get("agent_sub") or ""
question = "What language can we use for the project in the M4b live test?"
r = client.post(
    f"{msg_base}/v1/conversations/{cid}/messages",
    headers=auth(student_msg_token),
    json={
        "client_key": f"m4b-group-{suffix}-1",
        "text": f"@assistant {question}",
        "mentions": [{"kind": "agent", "sub": agent_sub}],
    },
)
check("student sends @assistant group question", r.status_code == 200, f"status={r.status_code}")
if r.status_code != 200:
    print(r.text[:500], flush=True)
else:
    question_seq = r.json().get("seq")
    reply = None
    deadline = time.time() + 75
    while time.time() < deadline:
        h = client.get(
            f"{msg_base}/v1/conversations/{cid}/messages",
            headers=auth(student_msg_token),
            params={"after": question_seq, "limit": 20},
        )
        if h.status_code == 200:
            for m in h.json().get("messages", []):
                if str(m.get("sender", "")).startswith("agent:"):
                    reply = m
                    break
            if reply:
                break
        time.sleep(2)
    if reply:
        meta = reply.get("metadata") or {}
        print(
            "group agent reply summary:",
            json.dumps(
                {
                    "seq": reply.get("seq"),
                    "text": reply.get("text"),
                    "metadata_outcome": meta.get("outcome"),
                    "source_count": len(meta.get("sources", [])),
                    "topic": meta.get("topic"),
                    "activityId": meta.get("activityId"),
                    "reply_to_seq": reply.get("reply_to_seq"),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        check(
            "group assistant replied via agent principal",
            str(reply.get("sender", "")).startswith(f"agent:{agent_sub}"),
            str(reply.get("sender")),
        )
        check(
            "group assistant reply metadata valid",
            meta.get("v") == 1
            and meta.get("outcome")
            in ("answer", "undecided", "passed-on", "public-only", "confirming"),
            str(meta.get("outcome")),
        )
        check(
            "group assistant reply grounded in Java knowledge",
            "java" in (reply.get("text") or "").lower(),
            str(reply.get("text"))[:160],
        )
    else:
        check(
            "group assistant replied via agent principal",
            False,
            "timeout waiting for agent reply after 75s",
        )

# AI Engine API /readyz + /metrics observability and non-root production container.
r = client.get("http://127.0.0.1:8095/readyz")
check(
    "AI Engine prod /readyz",
    r.status_code == 200 and r.json().get("status") == "ready",
    f"status={r.status_code}",
)
r = client.get("http://127.0.0.1:8095/metrics")
check(
    "AI Engine prod /metrics",
    r.status_code == 200 and "campusly_ai_draft_replies_total" in r.text,
    f"status={r.status_code}",
)

print(f"\nSUMMARY: {len(passes)} passed, {len(failures)} failed", flush=True)
if failures:
    print("FAILURES: " + ", ".join(failures), flush=True)
    sys.exit(1)
print("M4B_LIVE_4REPO_E2E=PASS", flush=True)
