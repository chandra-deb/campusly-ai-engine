#!/usr/bin/env python3
"""Live smoke check for the seeded Campusly V2 Agent demo stack.

Runs deterministic checks against the seeded demo accounts and stack wiring:
  - seed summary present and demo president/student login works
  - seeded group has the assistant enabled and is visible to its leader
  - Personal Assistant DM provisioning is eligible and persisted in AI DB
  - student RBAC: no led-groups, member group access, forbidden leader knowledge

Pass ``--live`` to also exercise the live LLM paths:
  - leader DM Draft reply with grounded sources
  - student ``@assistant`` group question answered by the F8 worker

Defaults match ``scripts/bootstrap_demo.py`` (Core on 8001, seeded summary in
``.local/demo-seed-summary.json``). Override ``--cams-api-url`` and
``--ai-db-container`` for custom deployments.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

PRESIDENT_EMAIL = "202383000001@nuist.edu.cn"
STUDENT_EMAIL = "202383000002@nuist.edu.cn"
DEMO_PASSWORD = os.environ.get("DEMO_ACCOUNT_PASSWORD", "DemoPass123!")  # noqa: S105
PASSES: list[str] = []
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    line = f"{'PASS' if condition else 'FAIL'} {name}" + (f" :: {detail}" if detail else "")
    print(line, flush=True)
    if condition:
        PASSES.append(name)
    else:
        FAILURES.append(name)
    return condition


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def jwt_sub(token: str) -> str:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return str(json.loads(base64.urlsafe_b64decode(payload))["sub"])


def login(client: httpx.Client, base_url: str, email: str, password: str) -> tuple[str, str]:
    response = client.post(
        f"{base_url}/auth/login",
        json={"email": email, "password": password},
    )
    check(f"login {email}", response.status_code == 200, f"status={response.status_code}")
    if response.status_code != 200:
        return "", ""
    token = str(response.json()["access_token"])
    return token, jwt_sub(token)


def _personal_dm_rows(docker: str, container: str) -> list[str]:
    result = subprocess.run(  # noqa: S603 - trusted local docker command
        [
            docker,
            "exec",
            container,
            "sh",
            "-c",
            'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc '
            "\"SELECT owner_user_id || '|' || agent_sub || '|' || conversation_id "
            'FROM personal_dms"',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def run_live_checks(
    client: httpx.Client,
    *,
    cams: str,
    summary: dict[str, Any],
    president_token: str,
    student_token: str,
    group_cid: str,
    group_agent_sub: str,
    timeout: int,
) -> None:
    draft_message = (
        "Hey Lin Wei! Quick question — where is today's AI & Python Bootcamp session "
        "and do we need to bring laptops?"
    )
    started = time.monotonic()
    response = client.post(
        f"{cams}/messaging/assistant/draft-reply",
        headers=auth(president_token),
        json={
            "message_text": draft_message,
            "recent_messages": [{"sender_role": "student", "text": draft_message}],
        },
        timeout=httpx.Timeout(float(timeout), connect=5.0),
    )
    elapsed = time.monotonic() - started
    check(
        "leader draft-reply 200",
        response.status_code == 200,
        f"status={response.status_code} elapsed={elapsed:.2f}s",
    )
    if response.status_code == 200:
        draft = response.json()
        check(
            "draft-reply cache-control no-store",
            "no-store" in response.headers.get("cache-control", ""),
            response.headers.get("cache-control", ""),
        )
        check(
            "draft-reply produced grounded text",
            bool(str(draft.get("draft_text") or "").strip())
            and draft.get("outcome") in ("answer", "undecided", "public-only")
            and bool(draft.get("source_label")),
            f"outcome={draft.get('outcome')} source={draft.get('source_label')}",
        )
        print(f"  draft preview: {str(draft.get('draft_text') or '')[:140]}", flush=True)

    token_response = client.post(f"{cams}/messaging/token", headers=auth(student_token))
    check(
        "student messaging token",
        token_response.status_code == 200,
        f"status={token_response.status_code}",
    )
    if token_response.status_code != 200 or not group_agent_sub:
        return
    token_body = token_response.json()
    msg_base = str(token_body["http_base_url"]).rstrip("/")
    msg_token = str(token_body["token"])
    question = "Where is today's session held and what time does it end?"
    suffix = str(int(time.time()))
    response = client.post(
        f"{msg_base}/v1/conversations/{group_cid}/messages",
        headers=auth(msg_token),
        json={
            "client_key": f"demo-agent-smoke-{suffix}",
            "text": f"@assistant {question}",
            "mentions": [{"kind": "agent", "sub": group_agent_sub}],
        },
    )
    check(
        "student sends @assistant group question",
        response.status_code == 200,
        f"status={response.status_code}",
    )
    if response.status_code != 200:
        return
    question_seq = int(response.json().get("seq") or 0)
    deadline = time.monotonic() + timeout
    reply: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        history = client.get(
            f"{msg_base}/v1/conversations/{group_cid}/messages",
            headers=auth(msg_token),
            params={"after": question_seq, "limit": 20},
        )
        if history.status_code == 200:
            for message in history.json().get("messages", []):
                if str(message.get("sender", "")).startswith("agent:"):
                    reply = message
                    break
            if reply:
                break
        time.sleep(2)
    if reply is None:
        check("group assistant replied via agent principal", False, "timeout waiting for reply")
        return
    text = str(reply.get("text") or "")
    meta = reply.get("metadata") or {}
    check(
        "group assistant replied via agent principal",
        str(reply.get("sender", "")).startswith(f"agent:{group_agent_sub}"),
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
        "group assistant grounded in today's session",
        any(token in text.lower() for token in ("b201", "engineering hall")),
        text[:160],
    )
    print(f"  assistant reply: {text[:180]}", flush=True)
    print(f"  seeded personal DM id: {summary.get('personal_assistant_conversation_id')}")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Smoke-test seeded Campusly V2 Agent demo accounts and live AI flows."
    )
    parser.add_argument("--cams-api-url", default="http://127.0.0.1:8001/api")
    parser.add_argument(
        "--summary",
        default=".local/demo-seed-summary.json",
        help="Seed summary JSON written by reset-demo.sh/seed_demo.py.",
    )
    parser.add_argument("--ai-db-container", default="campusly-demo-ai-db-1")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Also test live LLM draft reply and @assistant reply paths.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=75,
        help="Seconds to wait for live LLM responses (default: 75).",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    cams = args.cams_api_url.rstrip("/")
    summary_path = Path(args.summary)
    if not check("seed summary exists", summary_path.exists(), str(summary_path)):
        print("Run reset-demo.sh (or seed_demo.py) before this smoke check.", flush=True)
        return 1
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    required = [
        "org_id",
        "bootcamp_activity_id",
        "bootcamp_group_conversation_id",
        "personal_assistant_conversation_id",
        "personal_assistant_agent_sub",
    ]
    missing = [key for key in required if not summary.get(key)]
    if not check("seed summary has required IDs", not missing, f"missing={missing}"):
        return 1
    group_cid = str(summary["bootcamp_group_conversation_id"])

    client = httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0))
    president_token, president_id = login(client, cams, PRESIDENT_EMAIL, DEMO_PASSWORD)
    student_token, _student_id = login(client, cams, STUDENT_EMAIL, DEMO_PASSWORD)
    if not check(
        "demo accounts logged in",
        bool(president_token and student_token),
        f"president_id={president_id}",
    ):
        return 1

    me = client.get(f"{cams}/auth/me", headers=auth(president_token))
    check(
        "president has PRESIDENT role",
        me.status_code == 200 and "PRESIDENT" in json.dumps(me.json()),
        f"status={me.status_code}",
    )

    detail = client.get(f"{cams}/messaging/groups/{group_cid}", headers=auth(president_token))
    detail_body = detail.json() if detail.status_code == 200 else {}
    check(
        "seeded bootcamp group assistant enabled",
        detail.status_code == 200
        and detail_body.get("assistant_enabled") is True
        and any(
            int(activity.get("id", -1)) == int(summary["bootcamp_activity_id"])
            for activity in detail_body.get("linked_activities", [])
        ),
        f"status={detail.status_code}",
    )
    group_agent_sub = str(detail_body.get("agent_sub") or "")
    check("seeded bootcamp group has agent_sub", bool(group_agent_sub), group_agent_sub)

    led = client.get(f"{cams}/messaging/assistant/led-groups", headers=auth(president_token))
    led_groups = led.json().get("groups", []) if led.status_code == 200 else []
    check(
        "leader led-groups includes bootcamp group",
        led.status_code == 200
        and any(group.get("conversation_id") == group_cid for group in led_groups),
        f"status={led.status_code} count={len(led_groups)}",
    )

    pa = client.post(
        f"{cams}/messaging/assistant/personal-dm",
        headers=auth(president_token),
        json={},
    )
    pa_body = pa.json() if pa.status_code == 200 else {}
    check(
        "president Personal Assistant DM eligible",
        pa.status_code == 200
        and pa_body.get("eligible") is True
        and pa_body.get("agent_sub") == summary["personal_assistant_agent_sub"]
        and pa_body.get("conversation_id") == summary["personal_assistant_conversation_id"],
        f"status={pa.status_code}",
    )

    docker = shutil.which("docker")
    if check("docker executable available", docker is not None):
        assert docker is not None  # noqa: S101
        expected_row = (
            f"{president_id}|{summary['personal_assistant_agent_sub']}|"
            f"{summary['personal_assistant_conversation_id']}"
        )
        deadline = time.monotonic() + 10
        rows: list[str] = []
        while time.monotonic() < deadline:
            rows = _personal_dm_rows(docker, args.ai_db_container)
            if any(row.startswith(expected_row) for row in rows):
                break
            time.sleep(1)
        check(
            "AI DB personal_dms row persisted",
            any(row.startswith(expected_row) for row in rows),
            f"rows={len(rows)}",
        )

    student_group = client.get(f"{cams}/messaging/groups/{group_cid}", headers=auth(student_token))
    check(
        "student is member of seeded group",
        student_group.status_code == 200 and student_group.json().get("caller_role") == "member",
        f"status={student_group.status_code}",
    )
    student_led = client.get(f"{cams}/messaging/assistant/led-groups", headers=auth(student_token))
    check(
        "student led-groups empty (RBAC)",
        student_led.status_code == 200 and student_led.json().get("groups") == [],
        f"status={student_led.status_code}",
    )
    knowledge = client.get(
        f"{cams}/messaging/groups/{group_cid}/assistant/knowledge",
        headers=auth(student_token),
    )
    check(
        "student leader knowledge forbidden",
        knowledge.status_code == 403,
        f"status={knowledge.status_code}",
    )

    if args.live:
        run_live_checks(
            client,
            cams=cams,
            summary=summary,
            president_token=president_token,
            student_token=student_token,
            group_cid=group_cid,
            group_agent_sub=group_agent_sub,
            timeout=args.timeout,
        )

    print(f"\nSUMMARY: {len(PASSES)} passed, {len(FAILURES)} failed", flush=True)
    if FAILURES:
        print("FAILURES: " + ", ".join(FAILURES), flush=True)
        print("DEMO_AGENT_SMOKE=FAIL", flush=True)
        return 1
    print("DEMO_AGENT_SMOKE=PASS", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
