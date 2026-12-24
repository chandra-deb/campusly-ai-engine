"""Unit tests for the demo bootstrapper renderers (no Docker or network required)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str) -> ModuleType:
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load script module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_compose_cams_demo_isolates_ports_volumes_and_messaging_key(tmp_path: Path) -> None:
    bootstrap = _load_script("bootstrap_demo")
    core_priv_key = tmp_path / "core-private.pem"
    ai_pub_dir = tmp_path / "ai-pub"
    rendered = bootstrap._render_compose_cams_demo(
        core_port=18001,
        core_db_port=55443,
        core_redis_port=56389,
        core_priv_key=core_priv_key,
        ai_pub_dir=ai_pub_dir,
    )
    assert '"127.0.0.1:18001:8000"' in rendered
    assert '"127.0.0.1:55443:5432"' in rendered
    assert '"127.0.0.1:56389:6379"' in rendered
    assert "MESSAGING_SIGNING_KID=local-cams-k1" in rendered
    assert "name: campusly-demo-core_postgres_data" in rendered
    assert "name: campusly-demo-core_redis_data" in rendered
    assert f"{core_priv_key}:/run/secrets/ai-core-private.pem:ro" in rendered
    assert f"{ai_pub_dir}:/run/secrets/ai-tools-pub:ro" in rendered


def test_compose_ai_demo_wires_join_floor_and_custom_db_port() -> None:
    bootstrap = _load_script("bootstrap_demo")
    rendered = bootstrap._render_compose_ai_demo(ai_db_port=55444)
    assert '"127.0.0.1:55444:5432"' in rendered
    assert "CAMPUSLY_AI_F8_START_MODE: join_floor" in rendered
    assert 'CAMPUSLY_AI_F8_LEASE_LIMIT: "10"' in rendered
    assert "CAMPUSLY_AI_COALESCE_SECONDS" in rendered
    assert "NO_PROXY: localhost,127.0.0.1,db,messaging-api,cams-api,ai-api" in rendered


def test_ai_prod_env_exposes_host_port_without_dev_minter(tmp_path: Path) -> None:
    bootstrap = _load_script("bootstrap_demo")
    rendered = bootstrap._render_ai_prod_env(
        ai_pg_user="campusly_ai",
        ai_pg_password="secret",
        ai_pg_db="campusly_ai",
        core_pub_dir=tmp_path / "core-pub",
        ai_priv_file=tmp_path / "ai-private.pem",
        ai_port=18095,
        llm_base_url="https://llm.example/v1",
        llm_api_key="sk-test",
        llm_model="test-model",
    )
    assert "CAMPUSLY_AI_HOST_PORT=18095" in rendered
    assert "CAMPUSLY_AI_CORE_BASE_URL=http://cams-api:8000" in rendered
    assert "CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH" not in rendered
    assert "CAMPUSLY_AI_LLM_API_KEY=sk-test" in rendered


def test_up_script_preflights_markers_and_verifies(tmp_path: Path) -> None:
    bootstrap = _load_script("bootstrap_demo")
    deploy_dir = tmp_path / "deploy"
    rendered = bootstrap._render_up_sh(
        ai_repo=Path("/repos/ai"),
        core_repo=Path("/repos/core"),
        msg_repo=Path("/repos/msg"),
        fe_repo=Path("/repos/fe"),
        deploy_dir=deploy_dir,
        core_port=18001,
        core_db_port=55443,
        core_redis_port=56389,
        ai_port=18095,
        ai_db_port=55444,
        cors_origins="http://127.0.0.1:5173",
        public_origin=None,
    )
    assert "verify_demo_stack.py --preflight" in rendered
    assert "--core-db-port 55443" in rendered
    assert "--core-redis-port 56389" in rendered
    assert "--ai-port 18095" in rendered
    assert '--messaging-public-key "/repos/core/.local/messaging/public.json"' in rendered
    assert f'touch "{deploy_dir / "messaging.started"}"' in rendered
    assert "verify_demo_stack.py \\" in rendered
    assert "http://127.0.0.1:18095/readyz" in rendered


def test_down_script_only_stops_messaging_when_marker_exists(tmp_path: Path) -> None:
    bootstrap = _load_script("bootstrap_demo")
    deploy_dir = tmp_path / "deploy"
    marker = deploy_dir / "messaging.started"
    rendered = bootstrap._render_down_sh(
        ai_repo=Path("/repos/ai"),
        core_repo=Path("/repos/core"),
        msg_repo=Path("/repos/msg"),
        deploy_dir=deploy_dir,
    )
    assert f'if [ -f "{marker}" ]; then' in rendered
    assert "Skipping messaging stack teardown (not started by bootstrap)." in rendered
    assert f'rm -f "{marker}"' in rendered


def test_reset_script_uses_configured_host_ports(tmp_path: Path) -> None:
    bootstrap = _load_script("bootstrap_demo")
    rendered = bootstrap._render_reset_demo_sh(
        ai_repo=Path("/repos/ai"),
        core_port=18001,
        core_redis_port=56389,
        cams_db_url="postgresql://user:pass@127.0.0.1:55443/camps_db",
        ai_db_url="postgresql://ai:pass@127.0.0.1:55444/campusly_ai",
    )
    assert "http://127.0.0.1:18001/api" in rendered
    assert "postgresql://user:pass@127.0.0.1:55443/camps_db" in rendered
    assert "postgresql://ai:pass@127.0.0.1:55444/campusly_ai" in rendered
    assert "redis://127.0.0.1:56389/0" in rendered
    assert '--messaging-db-container "campusly-messaging-cams-local-db-1"' in rendered
