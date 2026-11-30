"""Command line entry point: ``edit-my-persona``."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .store import DEFAULT_MAX_BYTES, ConfigError, PersonaStore, StoreConfig


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="edit-my-persona",
        description="MCP server: the agent edits its own persona; every edit is a git commit + changelog entry.",
    )
    p.add_argument("--repo-dir", default=_env("PERSONA_REPO_DIR"),
                   help="git repository holding the persona (created if missing) [env PERSONA_REPO_DIR]")
    p.add_argument("--persona-file", default=_env("PERSONA_FILE", "SOUL.md"),
                   help="persona file, relative to --repo-dir (default SOUL.md) [env PERSONA_FILE]")
    p.add_argument("--max-bytes", type=int, default=int(_env("PERSONA_MAX_BYTES", str(DEFAULT_MAX_BYTES))),
                   help=f"largest accepted persona in bytes (default {DEFAULT_MAX_BYTES}) [env PERSONA_MAX_BYTES]")
    p.add_argument("--author-name", default=_env("PERSONA_AUTHOR_NAME", "大肥鱼"),
                   help="git author/committer name [env PERSONA_AUTHOR_NAME]")
    p.add_argument("--author-email", default=_env("PERSONA_AUTHOR_EMAIL", "persona-bot@localhost"),
                   help="git author/committer email [env PERSONA_AUTHOR_EMAIL]")
    p.add_argument("--transport", choices=["stdio", "http"], default=_env("PERSONA_MCP_TRANSPORT", "stdio"),
                   help="stdio (default) or streamable HTTP [env PERSONA_MCP_TRANSPORT]")
    p.add_argument("--host", default=_env("PERSONA_MCP_HOST", "127.0.0.1"), help="HTTP listen host")
    p.add_argument("--port", type=int, default=int(_env("PERSONA_MCP_PORT", "8000")), help="HTTP listen port")
    p.add_argument("--path", default=_env("PERSONA_MCP_PATH", "/mcp"), help="HTTP MCP endpoint path")
    p.add_argument("--token-env", default="PERSONA_MCP_TOKEN",
                   help="environment variable holding the Bearer token for HTTP (default PERSONA_MCP_TOKEN)")
    p.add_argument("--insecure-no-auth", action="store_true",
                   help="HTTP without a token; local experiments only, never in the cluster")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.repo_dir:
        print("edit-my-persona: --repo-dir (or PERSONA_REPO_DIR) is required", file=sys.stderr)
        return 2

    token: str | None = None
    if args.transport == "http":
        token = os.environ.get(args.token_env) or None
        if token is None and not args.insecure_no_auth:
            print(
                f"edit-my-persona: HTTP transport needs a Bearer token in ${args.token_env}; "
                "refusing to start (use --insecure-no-auth only for local experiments)",
                file=sys.stderr,
            )
            return 2

    try:
        store = PersonaStore(
            StoreConfig(
                repo_dir=Path(args.repo_dir),
                persona_file=args.persona_file,
                max_bytes=args.max_bytes,
                author_name=args.author_name,
                author_email=args.author_email,
            )
        )
    except ConfigError as exc:
        print(f"edit-my-persona: {exc}", file=sys.stderr)
        return 2

    from .server import build_http_app, build_server

    server = build_server(store, host=args.host, port=args.port, path=args.path)
    if args.transport == "stdio":
        server.run("stdio")
        return 0

    import uvicorn

    uvicorn.run(build_http_app(server, token), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
