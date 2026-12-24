"""Unit tests for demo stack verification helpers (no Docker or network required)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load_verify_module() -> ModuleType:
    path = ROOT / "scripts" / "verify_demo_stack.py"
    spec = importlib.util.spec_from_file_location("verify_demo_stack", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load script module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_demo_stack"] = module
    spec.loader.exec_module(module)
    return module


def test_host_ports_parses_docker_ps_formats() -> None:
    verify = _load_verify_module()
    ports = verify._host_ports(
        "0.0.0.0:8000->8000/tcp, [::]:8000->8000/tcp, 127.0.0.1:55433->5432/tcp"
    )
    assert ports == (8000, 8000, 55433)
    assert verify._host_ports("8095/tcp") == ()


def test_readyz_validator_accepts_ready_json_only() -> None:
    verify = _load_verify_module()
    assert verify._readyz_validator(b'{"status": "ready"}', {})
    assert verify._readyz_validator(b'{"ok": "ready"}', {})
    assert not verify._readyz_validator(b'{"status": "starting"}', {})
    assert not verify._readyz_validator(b"not json", {})


def test_metrics_validator_requires_ai_metric() -> None:
    verify = _load_verify_module()
    assert verify._metrics_validator(b"campusly_ai_draft_replies_total 0\n", {})
    assert not verify._metrics_validator(b"other_metric 1\n", {})
