"""CLI entrypoint: `python -m campusly_ai api | worker | demo-core`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from pathlib import Path

import uvicorn

from campusly_ai.api.app import create_app
from campusly_ai.dev_demo import create_demo_core_app
from campusly_ai.settings import get_settings
from campusly_ai.worker import build_deps, run_worker


async def _run_worker_main() -> None:
    settings = get_settings()
    deps, engine = build_deps(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await run_worker(deps, stop)
    finally:
        await deps.http.aclose()
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(prog="campusly_ai")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("api", help="Run the Core -> AI FastAPI server")
    sub.add_parser("worker", help="Run the F8 durable consumer & run worker")
    demo = sub.add_parser("demo-core", help="Run local demo Core AI-tools stub for live testing")
    demo.add_argument("--port", type=int, default=8096)
    demo.add_argument("--config", type=Path, default=None)

    args = parser.parse_args()
    settings = get_settings()

    if args.command == "api":
        uvicorn.run(
            create_app(settings),
            host="127.0.0.1",
            port=settings.port,
        )
    elif args.command == "worker":
        asyncio.run(_run_worker_main())
    elif args.command == "demo-core":
        uvicorn.run(
            create_demo_core_app(args.config),
            host="127.0.0.1",
            port=args.port,
        )


if __name__ == "__main__":
    main()
