#!/usr/bin/env python3
"""Preflight and post-up verification for the Campusly 4-repo demo stack.

Generated ``up.sh`` calls this script twice:
  1. ``--preflight`` before starting containers: checks required host ports and
     refuses to touch a messaging stack that uses a different public key.
  2. Post-up (default mode): verifies health endpoints, migration level, non-root
     AI Engine runtime, CAMS -> AI Docker DNS reachability, and F8 worker settings.

The checks are read-only and stdlib-only so they work before ``uv sync``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXPECTED_AI_MIGRATION = "0004_v2_personal_assistant"
DEMO_CORE_PROJECT = "campusly-demo-core"
DEMO_AI_PROJECT = "campusly-demo-ai"
MESSAGING_PROJECT = "campusly-messaging-cams-local"
MESSAGING_PORTS = (28094, 28095, 28096, 28097)
HTTP_TIMEOUT_SECONDS = 3.0


@dataclass
class Report:
    """Collect PASS/FAIL checks without aborting on the first failure."""

    passes: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        line = f"{'PASS' if condition else 'FAIL'} {name}" + (f" :: {detail}" if detail else "")
        print(line, flush=True)
        if condition:
            self.passes.append(name)
        else:
            self.failures.append(f"{name} ({detail})" if detail else name)
        return condition

    def finish(self, marker: str) -> int:
        print(f"\nSUMMARY: {len(self.passes)} passed, {len(self.failures)} failed", flush=True)
        if self.failures:
            print("FAILURES: " + "; ".join(self.failures), flush=True)
            print(f"{marker}=FAIL", flush=True)
            return 1
        print(f"{marker}=PASS", flush=True)
        return 0


@dataclass(frozen=True)
class Container:
    name: str
    project: str
    service: str
    ports: tuple[int, ...]


def _docker() -> str | None:
    path = shutil.which("docker")
    return path


def _run(cmd: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - trusted local docker commands
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _host_ports(ports_field: str) -> tuple[int, ...]:
    """Extract host-side published ports from ``docker ps --format {{.Ports}}``."""
    found: list[int] = []
    for token in ports_field.split(","):
        token = token.strip()
        if "->" not in token:
            continue
        left = token.split("->", 1)[0]
        host_port = left.rsplit(":", 1)[-1]
        if host_port.isdigit():
            found.append(int(host_port))
    return tuple(found)


def _list_containers(docker: str, report: Report) -> list[Container] | None:
    result = _run(
        [
            docker,
            "ps",
            "--format",
            '{{.Names}}\t{{.Label "com.docker.compose.project"}}\t'
            '{{.Label "com.docker.compose.service"}}\t{{.Ports}}',
        ]
    )
    if result.returncode != 0:
        report.check(
            "docker daemon reachable",
            False,
            result.stderr.strip()[:200] or "docker ps failed",
        )
        return None
    report.check("docker daemon reachable", True)
    containers: list[Container] = []
    for raw in result.stdout.splitlines():
        parts = raw.split("\t")
        if len(parts) != 4:
            continue
        name, project, service, ports = parts
        containers.append(
            Container(
                name=name.strip(),
                project=project.strip(),
                service=service.strip(),
                ports=_host_ports(ports),
            )
        )
    return containers


def _port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _container_mount_source(docker: str, container: str, destination: str) -> str | None:
    result = _run(
        [
            docker,
            "inspect",
            container,
            "--format",
            '{{range .Mounts}}{{.Destination}}={{.Source}}{{"\\n"}}{{end}}',
        ]
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if "=" not in line:
            continue
        dest, source = line.split("=", 1)
        if dest.strip() == destination:
            return source.strip()
    return None


def _messaging_key_matches(
    docker: str,
    containers: list[Container],
    messaging_public_key: str | None,
) -> tuple[bool, str]:
    if not messaging_public_key:
        return False, "pass --messaging-public-key to compare the running messaging keyring"
    expected = Path(messaging_public_key).expanduser().resolve()
    api = next(
        (c for c in containers if c.project == MESSAGING_PROJECT and c.service == "api"),
        None,
    )
    if api is None:
        return False, "messaging API container not found"
    source = _container_mount_source(docker, api.name, "/public.json")
    if source is None:
        return False, f"{api.name} does not mount /public.json"
    actual = Path(source).expanduser().resolve()
    return actual == expected, f"running={actual} expected={expected}"


def run_preflight(args: argparse.Namespace, report: Report) -> int:
    docker = _docker()
    if not report.check("docker executable available", docker is not None):
        return report.finish("DEMO_PREFLIGHT")

    assert docker is not None  # noqa: S101 - narrowed by report.check above
    containers = _list_containers(docker, report)
    if containers is None:
        return report.finish("DEMO_PREFLIGHT")

    expected_owners = {
        args.core_port: (args.core_project,),
        args.core_db_port: (args.core_project,),
        args.core_redis_port: (args.core_project,),
        args.ai_port: (args.ai_project,),
        args.ai_db_port: (args.ai_project,),
    }
    for port in MESSAGING_PORTS:
        expected_owners[port] = (MESSAGING_PROJECT,)

    messaging_running = any(c.project == MESSAGING_PROJECT for c in containers)
    if messaging_running:
        key_ok, key_detail = _messaging_key_matches(docker, containers, args.messaging_public_key)
        report.check(
            "existing messaging stack uses bootstrap keyring",
            key_ok,
            key_detail
            if key_ok
            else f"{key_detail}. Stop the existing stack with "
            "scripts/local_cams_down.sh before bootstrapping.",
        )

    for port, allowed_projects in expected_owners.items():
        owners = [c for c in containers if port in c.ports]
        listening = _port_listening(port)
        if not listening and not owners:
            report.check(f"port {port} available", True)
            continue
        owner_names = ", ".join(f"{c.name} ({c.project})" for c in owners) or "host process"
        allowed = bool(owners) and all(c.project in allowed_projects for c in owners)
        if allowed:
            report.check(f"port {port} available", True, f"reused by {owner_names}")
        else:
            report.check(
                f"port {port} available",
                False,
                f"in use by {owner_names}. Stop that stack or pass a different "
                "bootstrap port flag.",
            )
    return report.finish("DEMO_PREFLIGHT")


def _http_get(url: str) -> tuple[int, bytes, dict[str, str]]:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"unsupported URL scheme: {url}")
    request = urllib.request.Request(url, method="GET")  # noqa: S310
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310
        headers = {k.lower(): v for k, v in response.headers.items()}
        return int(response.status), response.read(), headers


def _check_http(
    report: Report,
    name: str,
    url: str,
    *,
    timeout: float = 30.0,
    validator: Any = None,
    detail: str = "",
) -> None:
    deadline = time.monotonic() + timeout
    last_error = ""
    while True:
        try:
            status, body, headers = _http_get(url)
            rendered = f"status={status}"
            if status == 200 and (validator is None or validator(body, headers)):
                report.check(name, True, detail or rendered)
                return
            last_error = rendered
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = str(exc)[:160]
        if time.monotonic() >= deadline:
            report.check(name, False, detail or last_error)
            return
        time.sleep(1.0)


def _readyz_validator(body: bytes, _headers: dict[str, str]) -> bool:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return any(
        isinstance(payload, dict) and payload.get(key) == "ready"
        for key in ("status", "state", "ok")
    )


def _metrics_validator(body: bytes, _headers: dict[str, str]) -> bool:
    return b"campusly_ai_draft_replies_total" in body


def _container_for(containers: list[Container], project: str, service: str) -> Container | None:
    return next(
        (c for c in containers if c.project == project and c.service == service),
        None,
    )


def _container_env(docker: str, container: str) -> dict[str, str]:
    result = _run(
        [
            docker,
            "inspect",
            container,
            "--format",
            "{{range .Config.Env}}{{println .}}{{end}}",
        ]
    )
    env: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            env[key] = value
    return env


def run_verify(args: argparse.Namespace, report: Report) -> int:
    core_base = f"http://127.0.0.1:{args.core_port}"
    ai_base = f"http://127.0.0.1:{args.ai_port}"

    _check_http(report, "Core API /docs", f"{core_base}/docs")
    _check_http(report, "AI Engine /readyz", f"{ai_base}/readyz", validator=_readyz_validator)
    _check_http(report, "AI Engine /metrics", f"{ai_base}/metrics", validator=_metrics_validator)
    _check_http(report, "Messaging API /readyz", "http://127.0.0.1:28094/readyz")
    _check_http(report, "Messaging worker /readyz", "http://127.0.0.1:28095/readyz")
    _check_http(report, "Messaging edge /readyz", "http://127.0.0.1:28097/readyz")

    docker = _docker()
    if not report.check("docker executable available", docker is not None):
        return report.finish("DEMO_STACK_VERIFY")
    assert docker is not None  # noqa: S101 - narrowed by report.check above
    containers = _list_containers(docker, report)
    if containers is None:
        return report.finish("DEMO_STACK_VERIFY")

    core_backend = _container_for(containers, args.core_project, "backend")
    ai_api = _container_for(containers, args.ai_project, "api")
    ai_worker = _container_for(containers, args.ai_project, "worker")
    ai_db = _container_for(containers, args.ai_project, "db")
    report.check("Core backend container running", core_backend is not None)
    report.check("AI Engine API container running", ai_api is not None)
    report.check("AI Engine worker container running", ai_worker is not None)
    report.check("AI Engine database container running", ai_db is not None)

    if ai_api is not None:
        result = _run([docker, "exec", ai_api.name, "id", "-u"])
        uid = result.stdout.strip()
        report.check("AI Engine API runs as uid 10001", uid == "10001", f"uid={uid or 'unknown'}")
    if ai_db is not None:
        result = _run(
            [
                docker,
                "exec",
                ai_db.name,
                "sh",
                "-c",
                'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc '
                '"SELECT version_num FROM alembic_version;"',
            ]
        )
        version = result.stdout.strip()
        report.check(
            "AI Engine migration head",
            result.returncode == 0 and version == args.expected_ai_migration,
            f"version={version or 'unknown'} expected={args.expected_ai_migration}",
        )
    if ai_worker is not None:
        env = _container_env(docker, ai_worker.name)
        report.check(
            "AI Engine worker F8 join_floor",
            env.get("CAMPUSLY_AI_F8_START_MODE") == "join_floor",
            f"start_mode={env.get('CAMPUSLY_AI_F8_START_MODE', 'unset')}",
        )
        report.check(
            "AI Engine worker F8 intake transport",
            env.get("CAMPUSLY_AI_INTAKE_TRANSPORT") == "f8",
            f"transport={env.get('CAMPUSLY_AI_INTAKE_TRANSPORT', 'unset')}",
        )
    if core_backend is not None:
        result = _run(
            [
                docker,
                "exec",
                core_backend.name,
                "python",
                "-c",
                "import urllib.request; "
                "r = urllib.request.urlopen('http://ai-api:8095/readyz', timeout=3); "
                "print(r.getcode(), r.read().decode())",
            ],
            timeout=15.0,
        )
        output = f"{result.stdout.strip()} {result.stderr.strip()}".strip()
        ok = result.returncode == 0 and "200" in result.stdout and "ready" in result.stdout.lower()
        report.check("CAMS container reaches http://ai-api:8095/readyz", ok, output[:200])

    return report.finish("DEMO_STACK_VERIFY")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Preflight checks and post-up verification for the Campusly demo stack."
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Check ports and existing stacks before bootstrap starts any containers.",
    )
    parser.add_argument("--core-project", default=DEMO_CORE_PROJECT)
    parser.add_argument("--ai-project", default=DEMO_AI_PROJECT)
    parser.add_argument("--core-port", type=int, default=8001)
    parser.add_argument("--core-db-port", type=int, default=55433)
    parser.add_argument("--core-redis-port", type=int, default=56379)
    parser.add_argument("--ai-port", type=int, default=8095)
    parser.add_argument("--ai-db-port", type=int, default=55432)
    parser.add_argument(
        "--messaging-public-key",
        default=None,
        help="Expected CAMS/.local/messaging/public.json path for preflight key checks.",
    )
    parser.add_argument(
        "--expected-ai-migration",
        default=EXPECTED_AI_MIGRATION,
        help=f"Expected alembic head in the AI Engine database (default: {EXPECTED_AI_MIGRATION}).",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if args.preflight:
        return run_preflight(args, Report())
    return run_verify(args, Report())


if __name__ == "__main__":
    sys.exit(main())
