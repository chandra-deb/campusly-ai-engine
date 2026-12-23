#!/usr/bin/env python3
"""Reproducible, sanitized demo database seeder for Campusly AI Engine live showcases.

Works identically on a local 4-repo Docker stack OR a remote/cloud deployment:
  - Resets demo/runtime state across Core Postgres, AI Engine Postgres, Messaging Postgres,
    and Core Redis when `--reset` is passed (preserving all schema migrations).
  - Registers 21 sanitized fictional accounts through Core's real `/api/auth/register` API
    (1 CESS President + 20 students including two students named "Rahim" for deterministic
    volunteer disambiguation and one unambiguous "Sara").
  - Seeds one clean organization (`Computer Engineering Student Society (CESS)`), one
    historical completed activity (`Fall Code Sprint 2026`), and one ongoing 2-day event
    (`AI & Python Bootcamp`) whose Day-1 session has 16/20 (80%) attendance and whose Day-2
    session is ONGOING NOW with zero windows/volunteers for implicit event-day prompts.
  - Provisions the live `AI & Python Bootcamp` V1 AI-assisted group chat (with student
    members joined via real invite redemption), a 1:1 DM between Student & President, and
    the President's V2 Personal Assistant DM.

Example (local 4-repo stack):
    uv run python scripts/seed_demo.py --reset

Example (deployed server for daytime defense):
    uv run python scripts/seed_demo.py --reset --mode daytime --demo-date 2026-12-24 \\
        --cams-api-url https://api.example.com/api \\
        --cams-db-url postgresql://user:pass@host:5432/camps_db \\
        --ai-db-url postgresql://user:pass@host:5432/campusly_ai \\
        --messaging-db-url postgresql://user:pass@host:5432/messaging
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import asyncpg
import httpx

DEMO_PASSWORD = os.environ.get("DEMO_ACCOUNT_PASSWORD", "DemoPass123!")  # noqa: S105
ORG_NAME = "Computer Engineering Student Society (CESS)"
ORG_DESC = (
    "NUIST student engineering society hosting technical bootcamps, workshops, and coding sprints."
)
LOCAL_TZ = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class DemoUser:
    student_id: str
    name: str
    department: str
    year: int
    role_tag: str = "student"  # "president" | "student" | "volunteer_target"

    @property
    def email(self) -> str:
        return f"{self.student_id}@nuist.edu.cn"


# 100% fictional, sanitized 12-digit NUIST-format student IDs (inferred as BACHELOR/MASTER).
PRESIDENT = DemoUser("202383000001", "Lin Wei", "CST", 3, "president")
PRIMARY_STUDENT = DemoUser("202383000002", "Ayesha Rahman", "CST", 3, "student")
COHORT_STUDENTS: list[DemoUser] = [
    PRIMARY_STUDENT,
    DemoUser("202383000003", "Daniel Mensah", "AI", 3),
    DemoUser("202383000004", "Fatima Al-Mansoor", "CST", 2),
    DemoUser("202383000005", "Chen Hao", "EIE", 3),
    DemoUser("202383000006", "Nadia Kowalski", "IET", 2),
    DemoUser("202383000007", "Omar Farooq", "AI", 4),
    # Intentional pair sharing first name "Rahim" -> triggers deterministic disambiguation chips!
    DemoUser("202383000008", "Rahim Uddin", "CST", 3, "volunteer_target"),
    DemoUser("202383000009", "Mei Ling", "EIE", 2),
    DemoUser("202383000010", "Samuel Osei", "CST", 3),
    DemoUser("202383000011", "Hana Tanaka", "AI", 2),
    # Unambiguous volunteer match!
    DemoUser("202383000012", "Sara Ahmed", "IET", 3, "volunteer_target"),
    DemoUser("202383000013", "Tariq Al-Zahrani", "CST", 4),
    DemoUser("202383000014", "Priya Nair", "AI", 3),
    DemoUser("202383000015", "Lucas Silva", "EIE", 3),
    DemoUser("202383000016", "Amina Yusuf", "IET", 2),
    DemoUser("202383000017", "Wang Ming", "CST", 2),
    DemoUser("202383000018", "Elena Petrova", "AI", 3),
    DemoUser("202383000019", "Rahim Hassan", "AI", 2, "volunteer_target"),
    DemoUser("202383000020", "David Kim", "CST", 3),
    DemoUser("202383000021", "Zainab Malik", "IET", 4),
]
ALL_USERS: list[DemoUser] = [PRESIDENT, *COHORT_STUDENTS]


def _normalize_pg_url(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgresql+psycopg://", "postgresql://"
    )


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


def _default_cams_db_url() -> str:
    env_override = os.environ.get("DEMO_CAMS_DB_URL")
    if env_override:
        return _normalize_pg_url(env_override)
    cams_env = Path(__file__).resolve().parents[2] / "Campusly-Core" / ".env"
    user = _read_dotenv_value(cams_env, "POSTGRES_USER") or "chandra"
    pw = _read_dotenv_value(cams_env, "POSTGRES_PASSWORD") or "localdevpassword"
    db = _read_dotenv_value(cams_env, "POSTGRES_DB") or "camps_db"
    port = _read_dotenv_value(cams_env, "POSTGRES_PORT") or "5432"
    return f"postgresql://{user}:{pw}@127.0.0.1:{port}/{db}"


def _default_ai_db_url() -> str:
    env_override = os.environ.get("DEMO_AI_DB_URL")
    if env_override:
        return _normalize_pg_url(env_override)
    ai_env = Path(__file__).resolve().parents[1] / ".env"
    raw = _read_dotenv_value(ai_env, "CAMPUSLY_AI_DATABASE_URL")
    if raw:
        return _normalize_pg_url(raw)
    return "postgresql://campusly_ai:campusly_ai@127.0.0.1:55432/campusly_ai"


def _flush_redis(redis_url: str) -> None:
    parsed = urlparse(redis_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 6379
    try:
        with socket.create_connection((host, port), timeout=3.0) as sock:
            if parsed.password:
                pw_bytes = parsed.password.encode("utf-8")
                sock.sendall(
                    b"*2\r\n$4\r\nAUTH\r\n$"
                    + str(len(pw_bytes)).encode()
                    + b"\r\n"
                    + pw_bytes
                    + b"\r\n"
                )
                sock.recv(256)
            sock.sendall(b"*1\r\n$7\r\nFLUSHDB\r\n")
            resp = sock.recv(256).decode("utf-8", errors="ignore").strip()
            print(f"[reset] Flushed Core Redis {host}:{port} -> {resp}")
    except OSError as exc:
        print(f"[warn] Skipping Redis flush ({host}:{port}): {exc}")


async def _reset_ai_db(ai_db_url: str) -> None:
    conn = await asyncpg.connect(_normalize_pg_url(ai_db_url))
    try:
        await conn.execute(
            """
            TRUNCATE TABLE
                proposal_revisions,
                proposals,
                personal_dms,
                runs,
                processed_events,
                escalations,
                knowledge_items,
                groups
            RESTART IDENTITY CASCADE;
            """
        )
        print("[reset] Cleared campusly-ai-engine PostgreSQL tables (migrations preserved).")
    finally:
        await conn.close()


async def _reset_messaging_db(
    messaging_db_url: str | None,
    messaging_db_container: str | None,
) -> None:
    sql = """
    TRUNCATE TABLE
        consumer_deliveries,
        consumer_subscriptions,
        durable_event_targets,
        durable_events,
        app_event_streams,
        retired_provision_keys,
        invitations,
        outbox,
        messages,
        members,
        conversations
    RESTART IDENTITY CASCADE;
    """
    if messaging_db_url:
        conn = await asyncpg.connect(_normalize_pg_url(messaging_db_url))
        try:
            await conn.execute(sql)
            print(
                "[reset] Cleared campusly-messaging-engine DB via URL (schema_versions preserved)."
            )
        finally:
            await conn.close()
        return

    if not messaging_db_container:
        print(
            "[warn] No --messaging-db-url or --messaging-db-container set; "
            "skipping Messaging reset."
        )
        return

    docker_bin = shutil.which("docker")
    if not docker_bin:
        print("[warn] docker executable not found; skipping container-based Messaging DB reset.")
        return

    proc = await asyncio.create_subprocess_exec(
        docker_bin,
        "exec",
        "-i",
        messaging_db_container,
        "sh",
        "-c",
        'psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-messaging}"',
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate(input=sql.encode("utf-8"))
    if proc.returncode != 0:
        err_msg = stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(
            f"Messaging DB reset failed in container {messaging_db_container}: {err_msg}"
        )
    print(
        f"[reset] Cleared campusly-messaging-engine DB in container {messaging_db_container} "
        "(schema_versions preserved)."
    )


async def _reset_core_db(cams_db_url: str) -> None:
    demo_emails = [u.email for u in ALL_USERS]
    conn = await asyncpg.connect(_normalize_pg_url(cams_db_url))
    try:
        async with conn.transaction():
            # Clean all messaging/AI/event demo tables cleanly while preserving non-demo admin users
            # and alembic_version.
            await conn.execute(
                """
                TRUNCATE TABLE
                    ai_approval_receipts,
                    ai_personal_dms,
                    ai_leader_notifications,
                    messaging_group_activities,
                    messaging_group_invites,
                    messaging_groups,
                    volunteer_scan_logs,
                    attendance_checks,
                    attendance_windows,
                    session_volunteers,
                    registration_waitlist,
                    activity_registrations,
                    activity_sessions,
                    activities,
                    organization_roles,
                    organizations
                RESTART IDENTITY CASCADE;
                """
            )
            await conn.execute(
                """
                DELETE FROM students
                WHERE user_id IN (SELECT id FROM users WHERE email = ANY($1::text[]));
                """,
                demo_emails,
            )
            await conn.execute(
                "DELETE FROM users WHERE email = ANY($1::text[]);",
                demo_emails,
            )
        print("[reset] Cleared Campusly-Core demo tables and synthetic demo accounts.")
    finally:
        await conn.close()


def _compute_session_schedule(
    *,
    mode: str,
    demo_date_str: str | None,
    now_utc: datetime,
) -> tuple[date, datetime, datetime, date, datetime, datetime]:
    """Compute clock-safe Session 1 (completed yesterday) and Session 2 (ONGOING NOW today).

    Core's `_validate_window_times` requires `now_utc.date() == session_date` for live windows
    (`is_live=True`) and `start_time - 30m <= now_utc <= end_time`.
    """
    if mode == "daytime":
        target_day = (
            date.fromisoformat(demo_date_str)
            if demo_date_str
            else now_utc.astimezone(LOCAL_TZ).date()
        )
        # 09:00-21:00 Asia/Shanghai == 01:00-13:00 UTC on `target_day` (same UTC & local date!).
        s2_date = target_day
        s2_start = datetime.combine(s2_date, time(9, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
        s2_end = datetime.combine(s2_date, time(21, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
    else:
        # `now` mode: guaranteed live at ANY hour (including late-night rehearsals!).
        s2_date = date.fromisoformat(demo_date_str) if demo_date_str else now_utc.date()
        day_start_utc = datetime.combine(s2_date, time(0, 5), tzinfo=UTC)
        day_end_utc = datetime.combine(s2_date, time(23, 50), tzinfo=UTC)
        if 0 <= now_utc.hour < 13 and s2_date == now_utc.date():
            # Normal Beijing daytime (08:00-21:00 Asia/Shanghai): clean 09:00-21:00 local window.
            s2_start = datetime.combine(s2_date, time(9, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
            s2_end = datetime.combine(s2_date, time(21, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
        else:
            # Late night / early morning: anchor right around `now_utc` inside `s2_date` UTC!
            s2_start = max(
                day_start_utc,
                (now_utc - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0),
            )
            s2_end = min(day_end_utc, s2_start + timedelta(hours=6))
            if s2_end <= now_utc + timedelta(hours=1):
                s2_end = day_end_utc

    s1_date = s2_date - timedelta(days=1)
    s1_start = datetime.combine(s1_date, time(9, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
    s1_end = datetime.combine(s1_date, time(12, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
    return s1_date, s1_start, s1_end, s2_date, s2_start, s2_end


def _register_and_login_all(
    client: httpx.Client,
    cams_api_url: str,
) -> dict[str, dict[str, str]]:
    """Register all 21 sanitized demo users via real Core API and return tokens for key accounts."""
    tokens: dict[str, dict[str, str]] = {}
    key_ids = {
        PRESIDENT.student_id,
        PRIMARY_STUDENT.student_id,
        "202383000008",  # Rahim Uddin
        "202383000012",  # Sara Ahmed
    }
    for u in ALL_USERS:
        r = client.post(
            f"{cams_api_url}/auth/register",
            json={
                "email": u.email,
                "password": DEMO_PASSWORD,
                "name": u.name,
                "student_id": u.student_id,
                "department": u.department,
                "year": u.year,
            },
        )
        if r.status_code not in (200, 201, 400, 409):
            raise RuntimeError(f"Failed to register {u.email}: HTTP {r.status_code} {r.text[:300]}")
        if u.student_id in key_ids:
            login = client.post(
                f"{cams_api_url}/auth/login",
                json={"email": u.email, "password": DEMO_PASSWORD},
            )
            if login.status_code != 200:
                raise RuntimeError(
                    f"Failed to login {u.email}: HTTP {login.status_code} {login.text[:300]}"
                )
            data = login.json()
            tokens[u.student_id] = {
                "access_token": data["access_token"],
                "email": u.email,
                "name": u.name,
            }
    print(f"[seed] Registered {len(ALL_USERS)} sanitized accounts via Core /auth/register.")
    return tokens


async def _seed_core_domain_data(
    *,
    cams_db_url: str,
    mode: str,
    demo_date_str: str | None,
) -> dict[str, Any]:
    now_utc = datetime.now(UTC)
    s1_date, s1_start, s1_end, s2_date, s2_start, s2_end = _compute_session_schedule(
        mode=mode,
        demo_date_str=demo_date_str,
        now_utc=now_utc,
    )

    conn = await asyncpg.connect(_normalize_pg_url(cams_db_url))
    try:
        async with conn.transaction():
            # 1. Resolve created user_ids and student DB primary keys
            rows = await conn.fetch(
                """
                SELECT u.id AS user_id, u.email, u.name,
                       s.id AS student_pk, s.student_id, s.department
                FROM users u
                JOIN students s ON s.user_id = u.id
                WHERE u.email = ANY($1::text[])
                ORDER BY s.student_id ASC;
                """,
                [u.email for u in ALL_USERS],
            )
            by_sid = {r["student_id"]: dict(r) for r in rows}
            if PRESIDENT.student_id not in by_sid:
                raise RuntimeError("President account missing after /auth/register")
            pres = by_sid[PRESIDENT.student_id]

            # 2. Organization: CESS (1 org -> instant silent org auto-selection!)
            org_id: int = await conn.fetchval(
                """
                INSERT INTO organizations (name, description, created_by, is_active)
                VALUES ($1, $2, $3, true)
                ON CONFLICT (name) DO UPDATE
                    SET description = EXCLUDED.description, is_active = true
                RETURNING id;
                """,
                ORG_NAME,
                ORG_DESC,
                pres["user_id"],
            )

            # 3. Assign Lin Wei as active PRESIDENT (real, not acting)
            existing_role = await conn.fetchval(
                """
                SELECT id FROM organization_roles
                WHERE student_id = $1 AND org_id = $2 AND role = 'PRESIDENT' AND is_active = true;
                """,
                pres["student_pk"],
                org_id,
            )
            if existing_role is None:
                await conn.execute(
                    """
                    INSERT INTO organization_roles (
                        student_id, org_id, assigned_by, role, is_acting, is_active
                    )
                    VALUES ($1, $2, NULL, 'PRESIDENT', false, true);
                    """,
                    pres["student_pk"],
                    org_id,
                )

            # 4. Historical Activity 0: Fall Code Sprint 2026 (COMPLETED — supports fuzzy cloning)
            past_day = s2_date - timedelta(days=30)
            past_start = datetime.combine(past_day, time(10, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
            past_end = datetime.combine(past_day, time(13, 0), tzinfo=LOCAL_TZ).astimezone(UTC)
            past_desc = (
                "Timed algorithmic problem-solving sprint hosted by CESS for CST and AI students."
            )
            past_act_id: int = await conn.fetchval(
                """
                INSERT INTO activities (
                    org_id, created_by, title, description, category, type,
                    entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
                    requires_approval, questionnaire_schema, reviewer_emails,
                    registration_open, registration_close, start_date, end_date,
                    status, published_at, priority_departments, priority_academic_levels
                ) VALUES (
                    $1, $2, 'Fall Code Sprint 2026', $3,
                    'ACADEMIC', 'COMPETITION',
                    'REGISTERED', 'INDIVIDUAL', 80, true, 15,
                    false, '{}'::jsonb, '{}'::text[],
                    $4, $5, $6, $7,
                    'COMPLETED', $4, '["CST", "AI"]'::json, '["BACHELOR"]'::json
                )
                RETURNING id;
                """,
                org_id,
                pres["user_id"],
                past_desc,
                past_start - timedelta(days=14),
                past_start - timedelta(days=1),
                past_start,
                past_end,
            )
            await conn.execute(
                """
                INSERT INTO activity_sessions (
                    activity_id, session_number, session_date, location,
                    start_time, end_time, status
                ) VALUES ($1, 1, $2, 'Computer Center Lab 302', $3, $4, 'COMPLETED');
                """,
                past_act_id,
                past_day,
                past_start,
                past_end,
            )

            # 5. Activity 1 (ACTIVE — happening RIGHT NOW!): AI & Python Bootcamp
            bootcamp_desc = (
                "Two-day hands-on bootcamp covering Python data workflows, "
                "FastAPI backends, and practical LLM agents."
            )
            bootcamp_id: int = await conn.fetchval(
                """
                INSERT INTO activities (
                    org_id, created_by, title, description, category, type,
                    entry_mode, registration_mode, max_participants, has_waitlist, waitlist_max,
                    requires_approval, questionnaire_schema, reviewer_emails,
                    registration_open, registration_close, start_date, end_date,
                    status, published_at, priority_departments, priority_academic_levels
                ) VALUES (
                    $1, $2, 'AI & Python Bootcamp', $3,
                    'ACADEMIC', 'WORKSHOP',
                    'REGISTERED', 'INDIVIDUAL', 30, true, 10,
                    false, '{}'::jsonb, '{}'::text[],
                    $4, $5, $6, $7,
                    'ACTIVE', $4, '["CST", "AI"]'::json, '["BACHELOR", "MASTER"]'::json
                )
                RETURNING id;
                """,
                org_id,
                pres["user_id"],
                bootcamp_desc,
                s1_start - timedelta(days=7),
                s1_start - timedelta(hours=2),
                s1_start,
                s2_end,
            )

            # Session 1 (Yesterday — completed with 16/20 checked in = 80%)
            sess1_id: int = await conn.fetchval(
                """
                INSERT INTO activity_sessions (
                    activity_id, session_number, session_date, location,
                    start_time, end_time, status
                ) VALUES ($1, 1, $2, 'Engineering Hall B201', $3, $4, 'COMPLETED')
                RETURNING id;
                """,
                bootcamp_id,
                s1_date,
                s1_start,
                s1_end,
            )

            # Session 2 (TODAY — ONGOING NOW, 0 windows, 0 volunteers!)
            sess2_id: int = await conn.fetchval(
                """
                INSERT INTO activity_sessions (
                    activity_id, session_number, session_date, location,
                    start_time, end_time, status
                ) VALUES ($1, 2, $2, 'Engineering Hall B201', $3, $4, 'SCHEDULED')
                RETURNING id;
                """,
                bootcamp_id,
                s2_date,
                s2_start,
                s2_end,
            )

            # Register all 20 cohort students for AI & Python Bootcamp
            cohort_pks: list[int] = []
            for idx, u in enumerate(COHORT_STUDENTS, start=1):
                st = by_sid[u.student_id]
                cohort_pks.append(st["student_pk"])
                await conn.execute(
                    """
                    INSERT INTO activity_registrations (
                        student_id, activity_id, source, status,
                        registered_at, is_priority, is_level_priority,
                        ticket_number, used_member_invite
                    ) VALUES ($1, $2, 'REGISTRATION', 'REGISTERED', $3, $4, true, $5, false)
                    ON CONFLICT (activity_id, student_id) DO NOTHING;
                    """,
                    st["student_pk"],
                    bootcamp_id,
                    s1_start - timedelta(days=3, hours=idx),
                    u.department in {"CST", "AI"},
                    idx,
                )

            # Completed STATIC_QR attendance window on Session 1 with 16/20 scanned (80%)
            win1_open = s1_start + timedelta(minutes=10)
            win1_close = s1_start + timedelta(minutes=40)
            win1_id: int = await conn.fetchval(
                """
                INSERT INTO attendance_windows (
                    session_id, window_number, qr_token, opens_at, closes_at,
                    is_active, attendance_mode
                ) VALUES ($1, 1, $2, $3, $4, false, 'STATIC_QR')
                RETURNING id;
                """,
                sess1_id,
                f"demo-bootcamp-s1-{uuid.uuid4().hex[:12]}",
                win1_open,
                win1_close,
            )
            for idx, st_pk in enumerate(cohort_pks[:16], start=1):
                await conn.execute(
                    """
                    INSERT INTO attendance_checks (
                        window_id, student_id, scanned_at, device_info, is_valid, verification_mode
                    ) VALUES ($1, $2, $3, $4, true, 'SELF_SCAN')
                    ON CONFLICT (window_id, student_id) DO NOTHING;
                    """,
                    win1_id,
                    st_pk,
                    win1_open + timedelta(minutes=min(28, idx)),
                    f"CampuslyH5/2.0 (demo-device-{idx:02d})",
                )

        print(
            f"[seed] Seeded org_id={org_id} ('{ORG_NAME}'), "
            f"past_activity_id={past_act_id}, bootcamp_id={bootcamp_id} "
            f"(Session 1={sess1_id} [16/20=80%], Session 2={sess2_id} [ONGOING NOW])."
        )
        return {
            "org_id": org_id,
            "org_name": ORG_NAME,
            "president_user_id": pres["user_id"],
            "student_user_id": by_sid[PRIMARY_STUDENT.student_id]["user_id"],
            "past_activity_id": past_act_id,
            "bootcamp_activity_id": bootcamp_id,
            "bootcamp_session_1_id": sess1_id,
            "bootcamp_session_2_id": sess2_id,
            "session_2_date": s2_date.isoformat(),
            "session_2_start_local": s2_start.astimezone(LOCAL_TZ).isoformat(),
            "session_2_end_local": s2_end.astimezone(LOCAL_TZ).isoformat(),
        }
    finally:
        await conn.close()


def _provision_messaging_and_assistants(
    client: httpx.Client,
    cams_api_url: str,
    tokens: dict[str, dict[str, str]],
    domain: dict[str, Any],
) -> dict[str, Any]:
    """Use real Core Messaging & Assistant HTTP APIs to provision group, DM, and Personal DM."""
    pres_hdr = {"Authorization": f"Bearer {tokens[PRESIDENT.student_id]['access_token']}"}
    stu_hdr = {"Authorization": f"Bearer {tokens[PRIMARY_STUDENT.student_id]['access_token']}"}

    # 1. Create AI-assisted activity group for `AI & Python Bootcamp`
    grp_resp = client.post(
        f"{cams_api_url}/messaging/groups",
        headers=pres_hdr,
        json={
            "name": "AI & Python Bootcamp",
            "description": "Official Q&A group for AI & Python Bootcamp (V1 AI Assistant active).",
            "client_key": f"demo-bootcamp-grp-{domain['bootcamp_activity_id']}",
            "org_id": domain["org_id"],
            "activity_ids": [domain["bootcamp_activity_id"]],
            "enable_assistant": True,
            "assistant_mode": "auto",
        },
    )
    if grp_resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Failed to create bootcamp group: HTTP {grp_resp.status_code} {grp_resp.text[:400]}"
        )
    grp_data = grp_resp.json()
    group_cid = grp_data["conversation_id"]
    invite_code = (grp_data.get("active_invite") or {}).get("code")
    if not invite_code:
        inv_resp = client.post(
            f"{cams_api_url}/messaging/groups/{group_cid}/invites",
            headers=pres_hdr,
            json={"max_uses": 50},
        )
        inv_resp.raise_for_status()
        invite_code = inv_resp.json()["code"]

    # 2. Join primary student + Rahim Uddin + Sara Ahmed into the activity group via real invite
    for sid in (PRIMARY_STUDENT.student_id, "202383000008", "202383000012"):
        hdr = {"Authorization": f"Bearer {tokens[sid]['access_token']}"}
        red = client.post(f"{cams_api_url}/messaging/invites/{invite_code}/redeem", headers=hdr)
        if red.status_code not in (200, 201):
            raise RuntimeError(
                f"Failed to redeem invite for {sid}: HTTP {red.status_code} {red.text[:300]}"
            )

    # 3. Provision 1:1 DM between Student (Ayesha) and President (Lin Wei) for Act 4 Draft reply
    dm_resp = client.post(
        f"{cams_api_url}/messaging/dms",
        headers=stu_hdr,
        json={"peer_user_id": domain["president_user_id"]},
    )
    if dm_resp.status_code not in (200, 201):
        raise RuntimeError(
            "Failed to create 1:1 student-president DM: "
            f"HTTP {dm_resp.status_code} {dm_resp.text[:300]}"
        )
    direct_dm_cid = dm_resp.json()["conversation_id"]

    # 4. Provision President's V2 Personal Assistant DM
    pa_resp = client.post(
        f"{cams_api_url}/messaging/assistant/personal-dm",
        headers=pres_hdr,
        json={},
    )
    if pa_resp.status_code != 200 or not pa_resp.json().get("eligible"):
        raise RuntimeError(
            "Personal Assistant DM provisioning failed: "
            f"HTTP {pa_resp.status_code} {pa_resp.text[:400]}"
        )
    pa_data = pa_resp.json()

    print(
        f"[seed] Provisioned group_cid={group_cid} "
        f"(assistant_synced={grp_data.get('assistant_synced')}), "
        f"student_dm_cid={direct_dm_cid}, personal_assistant_cid={pa_data['conversation_id']}."
    )
    return {
        "bootcamp_group_conversation_id": group_cid,
        "bootcamp_group_invite_code": invite_code,
        "student_president_dm_conversation_id": direct_dm_cid,
        "personal_assistant_conversation_id": pa_data["conversation_id"],
        "personal_assistant_agent_sub": pa_data["agent_sub"],
    }


def _print_cheat_sheet(summary: dict[str, Any]) -> None:
    print("\n" + "=" * 72)
    print("CAMPUSLY AI ENGINE — REPRODUCIBLE LIVE DEMO SEED READY")
    print("=" * 72)
    print(f"Organization        : {summary['org_name']} (org_id={summary['org_id']})")
    print(f"President Login     : {PRESIDENT.student_id}  (or {PRESIDENT.email}) / {DEMO_PASSWORD}")
    print(
        f"Student Login       : {PRIMARY_STUDENT.student_id}  "
        f"(or {PRIMARY_STUDENT.email}) / {DEMO_PASSWORD}"
    )
    print(
        f"Ongoing Activity    : AI & Python Bootcamp (id={summary['bootcamp_activity_id']}) "
        f"Session 2 (id={summary['bootcamp_session_2_id']}) "
        f"{summary['session_2_start_local']} -> {summary['session_2_end_local']}"
    )
    print(
        "Volunteer Pair      : Rahim Uddin (202383000008 · CST) vs Rahim Hassan (202383000019 · AI)"
    )
    print("Unambiguous Vol.    : Sara Ahmed (202383000012 · IET)")
    print("-" * 72)
    print("GOLDEN PROMPTS (4-ACT LINEAR FLOW):")
    print(
        '  [Act 1 - Personal DM] "Create a workshop called Cloud & Docker Workshop next Friday '
        "2-5pm at Engineering Hall B201, max 60 seats, waitlist 20, "
        'registration closes Thursday midnight."'
    )
    print(
        '  [Act 1 - Personal DM] "Actually move the start time to 2:30pm '
        'and increase max seats to 80."'
    )
    print("  [Act 1 - Card Tap]    Click 'Create & Publish' -> glance at 'Open Activity'")
    print('  [Act 2 - Personal DM] "Show me today\'s attendance report."')
    print(
        '  [Act 2 - Personal DM] "Create a 30-minute attendance window right now and make Rahim '
        'and Sara volunteers for this session."'
    )
    print("  [Act 2 - Disambig.]   Click 'Rahim Uddin · 202383000008 · CST' -> Click 'Approve'")
    print('  [Act 3 - Student Grp] "Where is today\'s session held and what time does it end?"')
    print('  [Act 3 - Student Grp] "Do we need to bring our own laptops with Python installed?"')
    print('  [Act 3 - Pres. Grp]   "Yes, please bring a laptop with Python 3.12 installed."')
    print(
        "  [Act 4 - Student DM]  \"Hey Lin Wei! Quick question — where is today's AI & Python "
        'Bootcamp session and do we need to bring laptops?"'
    )
    print("  [Act 4 - Pres. DM]    Tap 'Draft reply' -> review grounded draft -> Send!")
    print("=" * 72 + "\n")


async def _async_main(args: argparse.Namespace) -> dict[str, Any]:
    if args.reset:
        await _reset_ai_db(args.ai_db_url)
        await _reset_messaging_db(args.messaging_db_url, args.messaging_db_container)
        await _reset_core_db(args.cams_db_url)
        if not args.skip_redis_flush:
            _flush_redis(args.redis_url)

    cams_api_url = args.cams_api_url.rstrip("/")
    with httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
        tokens = _register_and_login_all(client, cams_api_url)
        domain = await _seed_core_domain_data(
            cams_db_url=args.cams_db_url,
            mode=args.mode,
            demo_date_str=args.demo_date,
        )
        # Flush Redis once after SQL seed so Core never serves stale empty lists!
        if not args.skip_redis_flush:
            _flush_redis(args.redis_url)
        messaging_info = _provision_messaging_and_assistants(client, cams_api_url, tokens, domain)

    return {
        **domain,
        **messaging_info,
        "seeded_at_utc": datetime.now(UTC).isoformat(),
        "cams_api_url": cams_api_url,
        "accounts": {
            "president": {"student_id": PRESIDENT.student_id, "email": PRESIDENT.email},
            "student": {"student_id": PRIMARY_STUDENT.student_id, "email": PRIMARY_STUDENT.email},
        },
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reproducible sanitized dummy database seeder for Campusly AI Engine live demo."
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Wipe runtime demo state across AI Engine, Messaging, Core DBs and Redis.",
    )
    parser.add_argument(
        "--mode",
        choices=("now", "daytime"),
        default="now",
        help="'now' anchors Session 2 to current clock; 'daytime' uses 09:00-21:00 Asia/Shanghai.",
    )
    parser.add_argument(
        "--demo-date",
        default=None,
        help="Override session date YYYY-MM-DD (default: today UTC in now mode, local in daytime).",
    )
    parser.add_argument(
        "--cams-api-url",
        default=os.environ.get("DEMO_CAMS_API_URL", "http://127.0.0.1:8001/api"),
        help="Campusly Core API base URL (default: http://127.0.0.1:8001/api).",
    )
    parser.add_argument(
        "--cams-db-url",
        default=_default_cams_db_url(),
        help="Campusly Core PostgreSQL connection URL.",
    )
    parser.add_argument(
        "--ai-db-url",
        default=_default_ai_db_url(),
        help="campusly-ai-engine PostgreSQL connection URL.",
    )
    parser.add_argument(
        "--messaging-db-url",
        default=os.environ.get("DEMO_MESSAGING_DB_URL"),
        help="Messaging PostgreSQL URL (optional; falls back to --messaging-db-container).",
    )
    parser.add_argument(
        "--messaging-db-container",
        default=os.environ.get("DEMO_MESSAGING_DB_CONTAINER", "campusly-messaging-cams-local-db-1"),
        help="Docker container name for Messaging Postgres when --messaging-db-url is unset.",
    )
    parser.add_argument(
        "--redis-url",
        default=os.environ.get("DEMO_REDIS_URL", "redis://127.0.0.1:6379/0"),
        help="Campusly Core Redis URL for cache flush (default: redis://127.0.0.1:6379/0).",
    )
    parser.add_argument(
        "--skip-redis-flush",
        action="store_true",
        help="Skip Redis FLUSHDB (useful if Redis is inaccessible externally).",
    )
    parser.add_argument(
        "--summary-out",
        default=".local/demo-seed-summary.json",
        help="Path to write JSON summary of seeded IDs (set empty to skip).",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    summary = asyncio.run(_async_main(args))
    if args.summary_out:
        out_path = Path(args.summary_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"[seed] Wrote demo seed summary -> {out_path}")
    _print_cheat_sheet(summary)


if __name__ == "__main__":
    main()
