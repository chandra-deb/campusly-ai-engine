#!/usr/bin/env python3
"""Record a complete real-time 4-Act live demo walkthrough video + Retina PNG screenshots.

Drives the REAL live 4-repo stack (`http://127.0.0.1:5173`, Core `8001`, Messaging `28094`,
AI Engine `8095` + live LLM) using Playwright + local Chromium/Brave and stitches crisp
chapter title cards with `ffmpeg` into a single universally playable H.264 `.mp4` study video.

Usage:
    cd campusly-ai-engine
    uv run python scripts/seed_demo.py --reset
    env -u HTTP_PROXY -u HTTPS_PROXY uv run --with playwright python scripts/record_demo_video.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

VIEWPORT_W = 460
VIEWPORT_H = 880
DEMO_PASSWORD = os.environ.get("DEMO_ACCOUNT_PASSWORD", "DemoPass123!")  # noqa: S105
PRESIDENT_ID = "202383000001"
STUDENT_ID = "202383000002"

CHAPTERS: dict[str, tuple[str, str, str, list[str]]] = {
    "intro": (
        "CAMPUSLY AI ENGINE",
        "4-Act Live Walkthrough",
        "Reproducible Demo Study Video",
        [
            "Act 1 — Conversational Create, Refine & Publish (V2)",
            "Act 2 — Event-Day Ops + Implicit Session Context (V2)",
            "Act 3 — Student RBAC, Group Q&A & Auto-Learning (V1)",
            "Act 4 — Private 1:1 DM Draft Reply Finale (V1 M4)",
        ],
    ),
    "act1": (
        "ACT 1 · PERSONAL ASSISTANT (V2)",
        "Create, Refine & Publish",
        "President Lin Wei · CESS",
        [
            "1. Create Cloud & Docker Workshop via natural language",
            "2. Multi-turn refinement (r1 -> r2 diff, r1 superseded)",
            "3. 1-tap Create & Publish -> verify live activity page",
        ],
    ),
    "act2": (
        "ACT 2 · EVENT-DAY OPS (V2)",
        "Implicit Ongoing-Session Context",
        "AI & Python Bootcamp · Live Session 2",
        [
            "1. Live attendance report (Day-1 80% + Day-2 live)",
            "2. Implicit prompt — ZERO activity name typed!",
            "3. Volunteer disambiguation chips + hydrated bundle",
        ],
    ),
    "act3": (
        "ACT 3 · GROUP ASSISTANT & RBAC (V1)",
        "Grounded Q&A & Auto-Learning",
        "Student Ayesha Rahman -> President Lin Wei",
        [
            "1. Student RBAC proof (no Personal Assistant access)",
            "2. Live Core grounded answer + honest escalation",
            "3. Leader replies once -> AI learns silently",
        ],
    ),
    "act4": (
        "ACT 4 · PRIVATE DM DRAFT REPLY",
        "Full-Circle Organizer Co-Pilot",
        "Zero DM Storage · Live Core + Learned Knowledge",
        [
            "1. Student sends private 1:1 DM to President",
            "2. President taps Draft reply -> grounded in 1 tap",
            "3. Combines live Core + rule learned 30s ago!",
        ],
    ),
    "outro": (
        "LIVE WALKTHROUGH COMPLETE",
        "100% Reproducible Demo",
        "Run scripts/seed_demo.py --reset anytime",
        [
            "President Login : 202383000001 / DemoPass123!",
            "Student Login   : 202383000002 / DemoPass123!",
            "Full Runbook    : docs/guides/live-demo-runbook.md",
        ],
    ),
}


def _find_browser_executable(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for candidate in (
        "/usr/bin/brave-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def _render_chapter_card_png(
    browser: Browser,
    out_png: Path,
    kicker: str,
    title: str,
    subtitle: str,
    bullets: list[str],
) -> None:
    bullets_html = "".join(f"<li>{b}</li>" for b in bullets)
    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: {VIEWPORT_W}px;
    height: {VIEWPORT_H}px;
    background: radial-gradient(circle at 20% 15%, #312e81 0%, #111827 55%, #09090b 100%);
    color: #f8fafc;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans", sans-serif;
    display: flex;
    flex-direction: column;
    justify-content: center;
    padding: 44px 36px;
  }}
  .pill {{
    display: inline-block;
    align-self: flex-start;
    padding: 7px 14px;
    border-radius: 999px;
    background: rgba(129, 140, 248, 0.22);
    border: 1px solid rgba(165, 180, 252, 0.4);
    color: #c7d2fe;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.09em;
    margin-bottom: 20px;
  }}
  h1 {{
    font-size: 32px;
    line-height: 1.18;
    font-weight: 800;
    letter-spacing: -0.02em;
    margin-bottom: 12px;
    color: #ffffff;
  }}
  .sub {{
    font-size: 15px;
    color: #94a3b8;
    margin-bottom: 30px;
    font-weight: 500;
  }}
  .card {{
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 18px;
    padding: 20px 22px;
  }}
  ul {{
    list-style: none;
    display: flex;
    flex-direction: column;
    gap: 13px;
  }}
  li {{
    font-size: 14px;
    line-height: 1.45;
    color: #e2e8f0;
    padding-left: 14px;
    border-left: 3px solid #818cf8;
  }}
</style>
</head>
<body>
  <div class="pill">{kicker}</div>
  <h1>{title}</h1>
  <div class="sub">{subtitle}</div>
  <div class="card"><ul>{bullets_html}</ul></div>
</body>
</html>"""
    ctx = browser.new_context(viewport={"width": VIEWPORT_W, "height": VIEWPORT_H})
    try:
        page = ctx.new_page()
        page.set_content(html, wait_until="load")
        page.screenshot(path=str(out_png))
    finally:
        ctx.close()


def _dismiss_popups(page: Page) -> None:
    for label in ("Not now", "Later", "Close"):
        loc = page.get_by_text(label, exact=True)
        if loc.count() > 0 and loc.first.is_visible():
            try:
                loc.first.click(timeout=1500)
                page.wait_for_timeout(300)
            except Exception:  # noqa: BLE001, S110
                pass


def _capture_auth_state(
    browser: Browser,
    base_url: str,
    student_id: str,
    state_path: Path,
) -> None:
    """Sign in cleanly in a throwaway context and save storageState for instant clip startup."""
    ctx = browser.new_context(viewport={"width": VIEWPORT_W, "height": VIEWPORT_H})
    ctx.route("https://*.webpushr.com/**", lambda route: route.abort())
    try:
        page = ctx.new_page()
        page.goto(f"{base_url}/#/modules/auth/pages/login", wait_until="domcontentloaded")
        page.wait_for_selector("input.uni-input-input", timeout=20_000)
        page.wait_for_timeout(800)
        _dismiss_popups(page)
        page.locator('input.uni-input-input[type="text"]').first.fill(student_id)
        page.locator('input.uni-input-input[type="password"]').first.fill(DEMO_PASSWORD)
        page.get_by_text("Sign in", exact=True).click()
        page.wait_for_url("**/student/pages/home**", timeout=20_000)
        page.wait_for_timeout(1200)
        _dismiss_popups(page)
        ctx.storage_state(path=str(state_path))
        print(f"[auth] Saved authenticated state for {student_id} -> {state_path.name}")
    finally:
        ctx.close()


def _new_recording_context(
    browser: Browser,
    storage_state: Path,
    video_dir: Path,
) -> tuple[BrowserContext, Page]:
    ctx = browser.new_context(
        viewport={"width": VIEWPORT_W, "height": VIEWPORT_H},
        device_scale_factor=2,
        storage_state=str(storage_state),
        record_video_dir=str(video_dir),
        record_video_size={"width": VIEWPORT_W, "height": VIEWPORT_H},
    )
    ctx.route("https://*.webpushr.com/**", lambda route: route.abort())
    page = ctx.new_page()
    return ctx, page


def _scroll_chat_bottom(page: Page) -> None:
    page.evaluate(
        """() => {
            const scrollables = Array.from(document.querySelectorAll('uni-scroll-view, div, main'))
                .filter(el => el.scrollHeight > el.clientHeight + 20);
            for (const el of scrollables) {
                el.scrollTop = el.scrollHeight;
            }
            window.scrollTo(0, document.body.scrollHeight);
        }"""
    )


def _send_chat_message(page: Page, text: str) -> None:
    ta = page.locator("textarea").last
    ta.wait_for(state="visible", timeout=15_000)
    ta.click()
    ta.type(text, delay=14)
    page.wait_for_timeout(350)
    send_btn = page.locator(".send-btn").last
    send_btn.click()
    page.wait_for_timeout(500)
    _scroll_chat_bottom(page)


def _wait_for_text(page: Page, needle: str, *, timeout_s: float = 75.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = page.locator("body").inner_text()
        if needle.lower() in body.lower():
            page.wait_for_timeout(700)
            _scroll_chat_bottom(page)
            return
        page.wait_for_timeout(800)
    snippet = page.locator("body").inner_text()[-600:]
    raise TimeoutError(f"Timed out waiting for {needle!r} after {timeout_s}s. Tail:\n{snippet}")


def _wait_for_any_text(page: Page, needles: list[str], *, timeout_s: float = 75.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = page.locator("body").inner_text()
        low = body.lower()
        for n in needles:
            if n.lower() in low:
                page.wait_for_timeout(700)
                _scroll_chat_bottom(page)
                return n
        page.wait_for_timeout(800)
    snippet = page.locator("body").inner_text()[-600:]
    raise TimeoutError(f"Timed out waiting for any of {needles!r}. Tail:\n{snippet}")


def _snap(page: Page, screenshots_dir: Path, filename: str, *, pause_ms: int = 2400) -> Path:
    _scroll_chat_bottom(page)
    page.wait_for_timeout(400)
    out = screenshots_dir / filename
    page.screenshot(path=str(out))
    print(f"[shot] {filename}")
    if pause_ms > 0:
        page.wait_for_timeout(pause_ms)
    return out


def _close_and_collect_video(ctx: BrowserContext, page: Page, target_webm: Path) -> Path:
    video = page.video
    ctx.close()
    if video is None:
        raise RuntimeError("Playwright video recording was not attached to page.")
    raw_path = Path(video.path())
    shutil.move(str(raw_path), str(target_webm))
    print(f"[clip] Saved {target_webm.name}")
    return target_webm


def _ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg executable not found in PATH")
    return found


def _video_codec_args() -> list[str]:
    """Use libx264 when available, otherwise libopenh264 (Fedora/Linux default H.264)."""
    probe = subprocess.run(  # noqa: S603 - fixed local ffmpeg encoder probe
        [_ffmpeg_bin(), "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=False,
    )
    if "libx264" in probe.stdout:
        return ["-c:v", "libx264", "-preset", "medium", "-crf", "20"]
    return ["-c:v", "libopenh264", "-b:v", "2500k"]


def _encode_card_mp4(png_path: Path, mp4_path: Path, seconds: float = 2.6) -> None:
    subprocess.run(  # noqa: S603 - fixed local ffmpeg encode
        [
            _ffmpeg_bin(),
            "-y",
            "-loop",
            "1",
            "-t",
            f"{seconds:.2f}",
            "-i",
            str(png_path),
            "-vf",
            f"scale={VIEWPORT_W}:{VIEWPORT_H},fps=30,format=yuv420p",
            *_video_codec_args(),
            "-movflags",
            "+faststart",
            str(mp4_path),
        ],
        check=True,
        capture_output=True,
    )


def _transcode_webm_to_mp4(webm_path: Path, mp4_path: Path) -> None:
    subprocess.run(  # noqa: S603 - fixed local ffmpeg transcode
        [
            _ffmpeg_bin(),
            "-y",
            "-i",
            str(webm_path),
            "-vf",
            f"scale={VIEWPORT_W}:{VIEWPORT_H},fps=30,format=yuv420p",
            *_video_codec_args(),
            "-movflags",
            "+faststart",
            str(mp4_path),
        ],
        check=True,
        capture_output=True,
    )


def _concat_mp4s(segments: list[Path], out_mp4: Path) -> None:
    concat_file = out_mp4.parent / "concat_list.txt"
    concat_file.write_text(
        "\n".join(f"file '{seg.resolve()}'" for seg in segments) + "\n",
        encoding="utf-8",
    )
    subprocess.run(  # noqa: S603 - fixed local ffmpeg concat
        [
            _ffmpeg_bin(),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        check=True,
        capture_output=True,
    )


def run_recording(
    *,
    base_url: str,
    summary_path: Path,
    out_dir: Path,
    executable_path: str | None,
) -> dict[str, Any]:
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    pa_cid = summary["personal_assistant_conversation_id"]
    grp_cid = summary["bootcamp_group_conversation_id"]
    dm_cid = summary["student_president_dm_conversation_id"]

    screenshots_dir = out_dir / "screenshots"
    work_dir = out_dir / "_work"
    raw_videos_dir = work_dir / "raw"
    cards_dir = work_dir / "cards"
    segs_dir = work_dir / "segments"
    for d in (screenshots_dir, work_dir, raw_videos_dir, cards_dir, segs_dir):
        d.mkdir(parents=True, exist_ok=True)

    transcript: list[str] = []
    pres_state = work_dir / "president_state.json"
    stu_state = work_dir / "student_state.json"

    browser_exe = _find_browser_executable(executable_path)
    print(f"[browser] Using executable={browser_exe or '(playwright default)'}")

    with sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {"headless": True, "args": ["--no-sandbox"]}
        if browser_exe:
            launch_kwargs["executable_path"] = browser_exe
        browser = p.chromium.launch(**launch_kwargs)
        try:
            # 0. Render all crisp HTML chapter title cards
            card_mp4s: dict[str, Path] = {}
            for key, (kicker, title, subtitle, bullets) in CHAPTERS.items():
                png = cards_dir / f"card_{key}.png"
                mp4 = segs_dir / f"card_{key}.mp4"
                _render_chapter_card_png(browser, png, kicker, title, subtitle, bullets)
                _encode_card_mp4(png, mp4, seconds=2.8 if key in ("intro", "outro") else 2.4)
                card_mp4s[key] = mp4

            # 1. Authenticate President & Student once cleanly (outside recorded clips!)
            _capture_auth_state(browser, base_url, PRESIDENT_ID, pres_state)
            _capture_auth_state(browser, base_url, STUDENT_ID, stu_state)

            # ==============================================================
            # ACT 1 — President: Conversational Create, Refine & Publish
            # ==============================================================
            ctx, page = _new_recording_context(browser, pres_state, raw_videos_dir)
            page.goto(f"{base_url}/#/modules/chat/pages/inbox", wait_until="domcontentloaded")
            _wait_for_text(page, "Personal Assistant", timeout_s=25)
            _dismiss_popups(page)
            _snap(page, screenshots_dir, "01_president_inbox.png", pause_ms=2200)

            page.get_by_text("Personal Assistant", exact=False).first.click()
            _wait_for_text(page, "Create, edit & manage activities", timeout_s=20)
            page.wait_for_timeout(800)

            # Prompt 1 -> Proposal Card r1
            _send_chat_message(
                page,
                "Create a workshop called Cloud & Docker Workshop next Friday 2-5pm "
                "at Engineering Hall B201, max 60 seats, waitlist 20, "
                "registration closes Thursday midnight.",
            )
            _wait_for_text(page, "Create & Publish", timeout_s=80)
            _snap(page, screenshots_dir, "02_act1_proposal_r1.png", pause_ms=3200)
            transcript.append("Act 1 Step 1: Proposal Card r1 rendered with Create & Publish.")

            # Prompt 2 -> Proposal Card r2 with diff + r1 Superseded
            _send_chat_message(
                page,
                "Actually move the start time to 2:30pm and increase max seats to 80.",
            )
            _wait_for_any_text(page, ["Updated from rev 1", "Superseded by rev 2"], timeout_s=80)
            _snap(page, screenshots_dir, "03_act1_proposal_r2_diff.png", pause_ms=3400)
            transcript.append("Act 1 Step 2: Proposal Card r2 diff rendered; r1 superseded.")

            # Approve -> Create & Publish
            page.get_by_text("Create & Publish", exact=True).last.click()
            _wait_for_any_text(page, ["Approved · Published", "Open Activity"], timeout_s=45)
            _snap(page, screenshots_dir, "04_act1_approved_published.png", pause_ms=2800)
            transcript.append("Act 1 Step 3: Approved & Published Cloud & Docker Workshop.")

            # Open Activity -> live proof!
            page.get_by_text("Open Activity", exact=False).last.click()
            _wait_for_text(page, "Cloud & Docker Workshop", timeout_s=25)
            page.wait_for_timeout(1200)
            out_act = screenshots_dir / "05_act1_live_activity_detail.png"
            page.screenshot(path=str(out_act))
            print(f"[shot] {out_act.name}")
            page.wait_for_timeout(2400)

            act1_webm = _close_and_collect_video(ctx, page, work_dir / "act1.webm")

            # ==============================================================
            # ACT 2 — President: Report + Implicit Ongoing-Session + Disambig
            # ==============================================================
            ctx, page = _new_recording_context(browser, pres_state, raw_videos_dir)
            page.goto(
                f"{base_url}/#/modules/chat/pages/room?conversationId={pa_cid}",
                wait_until="domcontentloaded",
            )
            _wait_for_text(page, "Create, edit & manage activities", timeout_s=25)
            _scroll_chat_bottom(page)
            page.wait_for_timeout(1000)

            # Prompt 3 -> Attendance Report
            _send_chat_message(page, "Show me today's attendance report.")
            _wait_for_any_text(page, ["Attendance report", "AI & Python Bootcamp"], timeout_s=80)
            _snap(page, screenshots_dir, "06_act2_attendance_report.png", pause_ms=3600)
            transcript.append("Act 2 Step 1: Attendance Report card rendered.")

            # Prompt 4 -> IMPLICIT ONGOING SESSION (no activity name!) -> Disambiguation chips
            _send_chat_message(
                page,
                "Create a 30-minute attendance window right now and make Rahim "
                "and Sara volunteers for this session.",
            )
            _wait_for_any_text(page, ["Which student?", "Rahim Uddin"], timeout_s=80)
            _snap(page, screenshots_dir, "07_act2_implicit_disambiguation.png", pause_ms=3400)
            transcript.append(
                "Act 2 Step 2: Implicit ongoing-session inference + Rahim disambiguation chips."
            )

            # Tap Rahim Uddin chip -> Hydrated Bundled Proposal Card!
            page.get_by_text("Rahim Uddin", exact=False).last.click()
            _wait_for_text(page, "Volunteer QR", timeout_s=80)
            page.wait_for_timeout(1000)
            _snap(page, screenshots_dir, "08_act2_bundled_proposal_hydrated.png", pause_ms=3800)
            card_text = page.locator("body").inner_text()
            has_hydrated = "202383000008" in card_text and "Sara Ahmed" in card_text
            transcript.append(
                f"Act 2 Step 3: Bundled proposal hydrated names visible={has_hydrated}."
            )

            # Click Approve -> Done!
            page.get_by_text("Approve", exact=True).last.click()
            _wait_for_text(page, "Assigned 2 volunteer", timeout_s=45)
            _snap(page, screenshots_dir, "09_act2_bundled_approved.png", pause_ms=3000)
            transcript.append("Act 2 Step 4: Bundled Volunteer QR + 2 volunteers approved.")

            act2_webm = _close_and_collect_video(ctx, page, work_dir / "act2.webm")

            # ==============================================================
            # ACT 3a — Student: RBAC Proof + Group Q&A (Grounded + Escalated)
            # ==============================================================
            ctx, page = _new_recording_context(browser, stu_state, raw_videos_dir)
            page.goto(f"{base_url}/#/modules/student/pages/home", wait_until="domcontentloaded")
            _wait_for_text(page, "Cloud & Docker Workshop", timeout_s=25)
            _dismiss_popups(page)
            page.wait_for_timeout(1000)
            out_home = screenshots_dir / "10_act3_student_home_new_workshop.png"
            page.screenshot(path=str(out_home))
            print(f"[shot] {out_home.name}")
            page.wait_for_timeout(2200)

            page.goto(f"{base_url}/#/modules/chat/pages/inbox", wait_until="domcontentloaded")
            _wait_for_text(page, "AI & Python Bootcamp", timeout_s=25)
            page.wait_for_timeout(1000)
            _snap(page, screenshots_dir, "11_act3_student_inbox_rbac.png", pause_ms=2400)
            inbox_text = page.locator("body").inner_text()
            transcript.append(
                "Act 3 Step 1: Student sees new workshop & NO Personal Assistant "
                f"(present={'Personal Assistant' in inbox_text})."
            )

            page.get_by_text("AI & Python Bootcamp", exact=False).first.click()
            _wait_for_text(page, "AI & Python Bootcamp", timeout_s=20)
            page.wait_for_timeout(900)

            # Q1 -> Live Core Grounding in Asia/Shanghai local time!
            _send_chat_message(
                page,
                "Where is today's session held and what time does it end?",
            )
            _wait_for_text(page, "Engineering Hall B201", timeout_s=75)
            _snap(page, screenshots_dir, "12_act3_group_qa_grounded.png", pause_ms=3400)
            transcript.append("Act 3 Step 2: V1 Group Q&A answered from live Core in local time.")

            # Q2 -> Honest Escalation
            _send_chat_message(
                page,
                "Do we need to bring our own laptops with Python installed?",
            )
            _wait_for_any_text(page, ["Passed on", "passed this"], timeout_s=75)
            _snap(page, screenshots_dir, "13_act3_group_qa_escalated.png", pause_ms=3000)
            transcript.append("Act 3 Step 3: V1 Group Q&A honestly escalated unknown question.")

            act3a_webm = _close_and_collect_video(ctx, page, work_dir / "act3a_student.webm")

            # ==============================================================
            # ACT 3b — President: Silent Leader Auto-Learning + Leader Panel
            # ==============================================================
            ctx, page = _new_recording_context(browser, pres_state, raw_videos_dir)
            page.goto(
                f"{base_url}/#/modules/chat/pages/room?conversationId={grp_cid}",
                wait_until="domcontentloaded",
            )
            _wait_for_text(page, "laptops with Python", timeout_s=25)
            _scroll_chat_bottom(page)
            page.wait_for_timeout(900)

            _send_chat_message(
                page,
                "Yes, please bring a laptop with Python 3.12 installed.",
            )
            # Wait for silent leader_statement extraction & reload assistant metadata!
            page.wait_for_timeout(9000)
            page.reload(wait_until="domcontentloaded")
            _wait_for_text(page, "Python 3.12", timeout_s=25)
            _scroll_chat_bottom(page)
            _snap(page, screenshots_dir, "14_act3_leader_auto_learned.png", pause_ms=2800)

            # Open Group Info -> Assistant tab to show learned knowledge in Leader Panel!
            page.locator(".more-btn").first.click()
            _wait_for_text(page, "Assistant", timeout_s=20)
            page.get_by_text("Assistant", exact=True).first.click()
            _wait_for_any_text(
                page, ["Python 3.12", "laptop", "What the assistant knows"], timeout_s=20
            )
            page.wait_for_timeout(1200)
            out_lp = screenshots_dir / "15_act3_leader_panel_knowledge.png"
            page.screenshot(path=str(out_lp))
            print(f"[shot] {out_lp.name}")
            lp_text = page.locator("body").inner_text()
            learned_ok = "python 3.12" in lp_text.lower() or "laptop" in lp_text.lower()
            transcript.append(f"Act 3 Step 4: Silent auto-learning in Leader Panel={learned_ok}.")
            page.wait_for_timeout(3000)

            act3b_webm = _close_and_collect_video(ctx, page, work_dir / "act3b_leader.webm")

            # ==============================================================
            # ACT 4a — Student sends Private 1:1 DM to President
            # ==============================================================
            ctx, page = _new_recording_context(browser, stu_state, raw_videos_dir)
            page.goto(
                f"{base_url}/#/modules/chat/pages/room?conversationId={dm_cid}",
                wait_until="domcontentloaded",
            )
            _wait_for_text(page, "Lin Wei", timeout_s=25)
            page.wait_for_timeout(800)

            _send_chat_message(
                page,
                "Hey Lin Wei! Quick question — where is today's AI & Python Bootcamp "
                "session and do we need to bring laptops?",
            )
            _snap(page, screenshots_dir, "16_act4_student_dm_question.png", pause_ms=2400)
            transcript.append("Act 4 Step 1: Student sent private 1:1 DM to Lin Wei.")

            act4a_webm = _close_and_collect_video(ctx, page, work_dir / "act4a_student_dm.webm")

            # ==============================================================
            # ACT 4b — President: 1-Tap Draft Reply combining Core + Learned!
            # ==============================================================
            ctx, page = _new_recording_context(browser, pres_state, raw_videos_dir)
            # Load inbox first so led-groups bootstrap cleanly, then open Ayesha DM!
            page.goto(f"{base_url}/#/modules/chat/pages/inbox", wait_until="domcontentloaded")
            _wait_for_text(page, "Ayesha Rahman", timeout_s=25)
            page.wait_for_timeout(700)
            page.get_by_text("Ayesha Rahman", exact=False).first.click()
            _wait_for_text(page, "do we need to bring laptops", timeout_s=25)
            page.wait_for_timeout(1200)
            if page.get_by_text("Draft reply", exact=True).count() == 0:
                page.reload(wait_until="domcontentloaded")
                _wait_for_text(page, "Draft reply", timeout_s=25)

            _scroll_chat_bottom(page)
            page.wait_for_timeout(1200)
            page.get_by_text("Draft reply", exact=True).last.click()
            _wait_for_any_text(page, ["Draft from", "edit before sending"], timeout_s=75)
            page.wait_for_timeout(1200)
            _snap(page, screenshots_dir, "17_act4_president_draft_reply.png", pause_ms=3800)
            draft_val = page.locator("textarea").last.input_value()
            transcript.append(f"Act 4 Step 2: Draft reply generated -> {draft_val}")

            # Send the drafted reply!
            page.locator(".send-btn").last.click()
            page.wait_for_timeout(2000)
            _snap(page, screenshots_dir, "18_act4_president_dm_sent.png", pause_ms=3000)
            transcript.append("Act 4 Step 3: President sent grounded drafted reply cleanly.")

            act4b_webm = _close_and_collect_video(ctx, page, work_dir / "act4b_president_dm.webm")

        finally:
            browser.close()

    # ------------------------------------------------------------------
    # Transcode clips & concatenate with crisp chapter title cards
    # ------------------------------------------------------------------
    clip_mp4s: dict[str, Path] = {}
    for name, webm in (
        ("act1", act1_webm),
        ("act2", act2_webm),
        ("act3a", act3a_webm),
        ("act3b", act3b_webm),
        ("act4a", act4a_webm),
        ("act4b", act4b_webm),
    ):
        mp4 = segs_dir / f"{name}.mp4"
        _transcode_webm_to_mp4(webm, mp4)
        clip_mp4s[name] = mp4

    ordered_segments = [
        card_mp4s["intro"],
        card_mp4s["act1"],
        clip_mp4s["act1"],
        card_mp4s["act2"],
        clip_mp4s["act2"],
        card_mp4s["act3"],
        clip_mp4s["act3a"],
        clip_mp4s["act3b"],
        card_mp4s["act4"],
        clip_mp4s["act4a"],
        clip_mp4s["act4b"],
        card_mp4s["outro"],
    ]
    final_mp4 = out_dir / "campusly-ai-engine-live-demo.mp4"
    _concat_mp4s(ordered_segments, final_mp4)
    print(f"[done] Master live walkthrough video -> {final_mp4}")

    transcript_path = out_dir / "recording-transcript.md"
    transcript_path.write_text(
        "# Live Walkthrough Recording Transcript\n\n"
        + "\n".join(f"- {line}" for line in transcript)
        + "\n",
        encoding="utf-8",
    )
    return {
        "video": str(final_mp4),
        "screenshots_dir": str(screenshots_dir),
        "transcript": transcript,
    }


def _parse_args() -> argparse.Namespace:
    default_out = Path(__file__).resolve().parents[2] / "demo-recordings"
    parser = argparse.ArgumentParser(
        description="Record real-time 4-Act live walkthrough video + screenshots."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:5173")
    parser.add_argument("--summary", default=".local/demo-seed-summary.json")
    parser.add_argument("--out-dir", default=str(default_out))
    parser.add_argument("--browser-executable", default=None)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    result = run_recording(
        base_url=args.base_url.rstrip("/"),
        summary_path=Path(args.summary),
        out_dir=Path(args.out_dir),
        executable_path=args.browser_executable,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
