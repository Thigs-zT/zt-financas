"""HTTP server entrypoint for zT Finanças (FastAPI + static PWA)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

import uvicorn

from app.api import create_app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="zT Finanças — Web Server & PWA")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8090,
        help="Port to listen on (default: 8090).",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional SQLite database path override (defaults to DB_PATH from .env).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    app = create_app(db_path=args.db_path)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
