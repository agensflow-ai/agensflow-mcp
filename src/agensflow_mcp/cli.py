"""AgensFlow CLI — entry point for end users.

Commands:
  agensflow-mcp init [--base URL]      install hooks + settings into current project
  agensflow-mcp status                 show this user's policy graph stats
  agensflow-mcp reset                  remove local credentials (keep server data)
  agensflow-mcp serve [--host --port]  run the server (dev convenience)

API key + base URL are read from ~/.agensflow/credentials (created by
`init` if missing). The hook scripts read AGF_BASE and AGF_KEY from
environment, which `init` sets via the project's .claude/settings.json
override.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

CRED_DIR = Path.home() / ".agensflow"
CRED_FILE = CRED_DIR / "credentials"
DEFAULT_BASE = "http://localhost:8000"


def _read_credentials() -> dict[str, str]:
    if not CRED_FILE.exists():
        return {}
    try:
        return json.loads(CRED_FILE.read_text())
    except json.JSONDecodeError:
        return {}


def _write_credentials(data: dict[str, str]) -> None:
    CRED_DIR.mkdir(parents=True, exist_ok=True)
    CRED_FILE.write_text(json.dumps(data, indent=2))
    CRED_FILE.chmod(0o600)


def _ensure_credentials(base: str) -> dict[str, str]:
    """Read existing creds, or fetch a fresh anonymous key from /auth/anonymous."""
    creds = _read_credentials()
    if creds.get("api_key") and creds.get("base") == base:
        return creds

    req = urllib.request.Request(
        f"{base.rstrip('/')}/auth/anonymous",
        method="POST",
        headers={"Content-Type": "application/json"},
        data=b"{}",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001
        print(f"  error: could not reach AgensFlow at {base}: {exc}", file=sys.stderr)
        sys.exit(1)

    creds = {
        "base": base,
        "api_key": body["api_key"],
        "user_id": str(body["user_id"]),
        "tier": body.get("tier", "free"),
    }
    _write_credentials(creds)
    return creds


def _assets_dir() -> Path:
    return Path(__file__).parent / "cli_assets"


def _register_user_scoped_mcp(base: str, api_key: str) -> bool:
    """Register the agensflow MCP server in the USER scope via `claude mcp add`.

    User-scoped servers are auto-trusted across all projects — no per-project
    approval prompt, works in headless `claude --print` mode. This is the
    UX we want for actual users; project-scoped `.mcp.json` is the fallback
    when `claude` CLI isn't available.

    Returns True on success, False if `claude` is missing or the command failed.
    """
    import shutil
    import subprocess

    if shutil.which("claude") is None:
        return False

    url = base.rstrip("/") + "/mcp/"
    header = f"Authorization: Bearer {api_key}"

    # Best-effort: remove any existing user-scoped registration so the new
    # bearer token actually takes effect (re-running init with a different
    # key shouldn't silently keep the old one).
    subprocess.run(
        ["claude", "mcp", "remove", "--scope", "user", "agensflow"],
        capture_output=True,
        text=True,
        timeout=10,
    )

    proc = subprocess.run(
        [
            "claude", "mcp", "add",
            "--scope", "user",
            "--transport", "http",
            "agensflow", url,
            "--header", header,
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    return proc.returncode == 0


def _merge_mcp_json(mcp_file: Path, base: str, api_key: str) -> None:
    """Write/merge an `agensflow` entry into the project's .mcp.json.

    Inlines the actual base URL and API key — Claude Code's env-var
    substitution in .mcp.json is unreliable in headless `--print` mode,
    and pending-approval state can block resolution entirely. Inline
    values just work.

    Safety: the per-project setup files (.mcp.json, .claude/agensflow.env)
    are excluded by the repo's root .gitignore (via `**/.mcp.json` and
    `**/.claude/agensflow.env` globs), so the key cannot accidentally
    get committed.
    """
    existing: dict = {}
    if mcp_file.exists():
        try:
            existing = json.loads(mcp_file.read_text())
        except json.JSONDecodeError:
            existing = {}

    # Trailing slash matters: FastMCP's streamable-http transport
    # responds 307 to /mcp → /mcp/, and Claude Code's MCP client doesn't
    # re-send the body on a 307 POST redirect, so the handshake fails
    # silently. Always write with the slash.
    servers = existing.get("mcpServers", {})
    servers["agensflow"] = {
        "type": "http",
        "url": base.rstrip("/") + "/mcp/",
        "headers": {
            "Authorization": f"Bearer {api_key}",
        },
    }
    existing["mcpServers"] = servers
    mcp_file.write_text(json.dumps(existing, indent=2))
    mcp_file.chmod(0o600)


def _merge_settings(project_settings: Path, fragment_path: Path) -> None:
    """Merge our hook config into the project's .claude/settings.json
    without clobbering existing user-defined hooks under different events.
    """
    fragment = json.loads(fragment_path.read_text())
    existing: dict = {}
    if project_settings.exists():
        try:
            existing = json.loads(project_settings.read_text())
        except json.JSONDecodeError:
            existing = {}

    existing_hooks = existing.get("hooks", {})
    for event, configs in fragment.get("hooks", {}).items():
        # Replace AgensFlow entries (matched by hook command) but preserve user-added entries.
        keep = [
            c for c in existing_hooks.get(event, [])
            if not any(
                "agf-route.sh" in str(h.get("command", "")) or "agf-record.sh" in str(h.get("command", ""))
                for h in c.get("hooks", [])
            )
        ]
        existing_hooks[event] = keep + configs

    existing["hooks"] = existing_hooks
    project_settings.parent.mkdir(parents=True, exist_ok=True)
    project_settings.write_text(json.dumps(existing, indent=2))


def cmd_init(args: argparse.Namespace) -> int:
    base = args.base or DEFAULT_BASE
    creds = _ensure_credentials(base)
    project = Path.cwd()

    hooks_dir = project / ".claude" / "hooks"
    settings_file = project / ".claude" / "settings.json"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    src_hooks = _assets_dir() / "hooks"
    for hook_name in ("agf-route.sh", "agf-record.sh"):
        shutil.copy2(src_hooks / hook_name, hooks_dir / hook_name)
        (hooks_dir / hook_name).chmod(0o755)

    _merge_settings(settings_file, _assets_dir() / "settings.json")

    # Drop an .env-style file the hooks can source for AGF_BASE/AGF_KEY.
    env_file = project / ".claude" / "agensflow.env"
    env_file.write_text(
        f"# AgensFlow hook environment — sourced by .claude/hooks/agf-*.sh\n"
        f"# Also picked up by Claude Code when resolving ${{AGF_*}} in .mcp.json.\n"
        f"export AGF_BASE={creds['base']}\n"
        f"export AGF_KEY={creds['api_key']}\n"
    )
    env_file.chmod(0o600)

    # Register the MCP server. Prefer user-scope via `claude mcp add`
    # (auto-trusted, no approval prompt, works in --print mode); fall
    # back to project-scoped .mcp.json if `claude` CLI isn't installed.
    used_user_scope = _register_user_scoped_mcp(creds["base"], creds["api_key"])
    mcp_file = project / ".mcp.json"
    if not used_user_scope:
        _merge_mcp_json(mcp_file, creds["base"], creds["api_key"])

    print(f"  ✓ wrote {hooks_dir / 'agf-route.sh'}")
    print(f"  ✓ wrote {hooks_dir / 'agf-record.sh'}")
    print(f"  ✓ merged hooks into {settings_file}")
    print(f"  ✓ wrote {env_file}")
    if used_user_scope:
        print("  ✓ registered MCP server (user scope, auto-trusted)")
    else:
        print(f"  ✓ merged MCP server into {mcp_file}")
        print("    (project scope — Claude Code will prompt for approval on first use)")
        print("    Install `claude` CLI for the smoother user-scope path.")
    print()
    print(f"  AgensFlow MCP: {creds['base']}")
    print(f"  User ID:       {creds['user_id']}")
    print(f"  Tier:          {creds['tier']}")
    print()
    print("  next: source .claude/agensflow.env in your shell (or set AGF_BASE / AGF_KEY)")
    print("        then open Claude Code in this directory and run a task.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    creds = _read_credentials()
    if not creds:
        print("  no credentials — run `agensflow-mcp init` first.", file=sys.stderr)
        return 1
    req = urllib.request.Request(
        f"{creds['base'].rstrip('/')}/policy/me",
        headers={"Authorization": f"Bearer {creds['api_key']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001
        print(f"  error: {exc}", file=sys.stderr)
        return 1

    print(f"  tier:       {body.get('tier', 'unknown')}")
    print(f"  user_id:    {body.get('user_id')}")
    print(f"  signatures: {len(body.get('signatures', []))}")
    print()
    for sig in body.get("signatures", []):
        print(f"  • {sig['regime']:<10s}  visits={sig['total_visits']:>4d}  actions={len(sig['actions'])}")
        for a in sig["actions"]:
            print(
                f"      - {a['action_str']:<40s}  "
                f"visits={a['visits']:>4d}  reward={a['reward_mean']:+.3f}  fails={a['failure_count']}"
            )
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    if not args.yes:
        ans = input("  remove local credentials? policy graph on server is preserved. [y/N]: ")
        if ans.strip().lower() != "y":
            print("  aborted.")
            return 0
    if CRED_FILE.exists():
        CRED_FILE.unlink()
    print(f"  ✓ removed {CRED_FILE}")
    return 0


def _prompt_byok_key() -> str:
    """Prompt for OpenRouter key — uses getpass so it isn't echoed and
    never lands in shell history."""
    import getpass

    print("  Get a key at https://openrouter.ai/keys (it must start with 'sk-or-').")
    print("  Input is hidden — it will not be echoed.")
    return getpass.getpass("  OpenRouter key: ").strip()


def cmd_byok_register(args: argparse.Namespace) -> int:
    creds = _read_credentials()
    if not creds:
        print("  no credentials — run `agensflow-mcp init` first.", file=sys.stderr)
        return 1

    key = args.key or _prompt_byok_key()
    if not key.startswith("sk-or-"):
        print("  error: key must start with 'sk-or-'", file=sys.stderr)
        return 2

    body = json.dumps({"openrouter_key": key, "model": args.model}).encode()
    req = urllib.request.Request(
        f"{creds['base'].rstrip('/')}/auth/byok",
        method="POST",
        data=body,
        headers={
            "Authorization": f"Bearer {creds['api_key']}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        print(f"  error: HTTP {e.code} {detail}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"  error: {exc}", file=sys.stderr)
        return 3

    print(f"  ✓ registered: model={result.get('model')}")
    print()
    print("  Your OpenRouter key is now used for quality judging on every")
    print("  /record. OpenRouter charges your account directly; AgensFlow")
    print("  never sees the spend. Remove with `agensflow-mcp byok remove`.")
    return 0


def cmd_byok_status(args: argparse.Namespace) -> int:
    creds = _read_credentials()
    if not creds:
        print("  no credentials — run `agensflow-mcp init` first.", file=sys.stderr)
        return 1
    req = urllib.request.Request(
        f"{creds['base'].rstrip('/')}/auth/byok",
        headers={"Authorization": f"Bearer {creds['api_key']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001
        print(f"  error: {exc}", file=sys.stderr)
        return 3

    if body.get("registered"):
        print(f"  ✓ BYOK registered  (tier={body.get('tier')})")
        print("  reward signal source: byok-judge (OpenRouter)")
    else:
        print(f"  · BYOK not registered  (tier={body.get('tier')})")
        print("  reward signal source: success_proxy (binary 1.0/0.0)")
        print("  Register a key with `agensflow-mcp byok register`.")
    return 0


def cmd_byok_remove(args: argparse.Namespace) -> int:
    creds = _read_credentials()
    if not creds:
        print("  no credentials — run `agensflow-mcp init` first.", file=sys.stderr)
        return 1
    if not args.yes:
        ans = input("  remove BYOK key from AgensFlow? [y/N]: ")
        if ans.strip().lower() != "y":
            print("  aborted.")
            return 0
    req = urllib.request.Request(
        f"{creds['base'].rstrip('/')}/auth/byok",
        method="DELETE",
        headers={"Authorization": f"Bearer {creds['api_key']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001
        print(f"  error: {exc}", file=sys.stderr)
        return 3
    print("  ✓ removed. Reward signal reverts to success_proxy.")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "agensflow_mcp.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="agensflow-mcp", description="AgensFlow MCP CLI")
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init", help="install hooks + settings into the current project")
    p_init.add_argument("--base", help=f"AgensFlow base URL (default {DEFAULT_BASE})")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="show this user's policy graph")
    p_status.set_defaults(func=cmd_status)

    p_reset = sub.add_parser("reset", help="remove local credentials (server data preserved)")
    p_reset.add_argument("--yes", action="store_true", help="skip confirmation")
    p_reset.set_defaults(func=cmd_reset)

    p_byok = sub.add_parser("byok", help="manage your OpenRouter judge key")
    byok_sub = p_byok.add_subparsers(dest="byok_cmd")

    p_byok_reg = byok_sub.add_parser("register", help="register an OpenRouter key (prompts securely)")
    p_byok_reg.add_argument("--key", help="OpenRouter key (sk-or-...). If omitted, prompts via stdin without echo.")
    p_byok_reg.add_argument("--model", default="anthropic/claude-haiku-4.5",
                            help="judge model (default: anthropic/claude-haiku-4.5)")
    p_byok_reg.set_defaults(func=cmd_byok_register)

    p_byok_st = byok_sub.add_parser("status", help="show whether BYOK is registered")
    p_byok_st.set_defaults(func=cmd_byok_status)

    p_byok_rm = byok_sub.add_parser("remove", help="remove the registered OpenRouter key")
    p_byok_rm.add_argument("--yes", action="store_true", help="skip confirmation")
    p_byok_rm.set_defaults(func=cmd_byok_remove)

    p_serve = sub.add_parser("serve", help="run the AgensFlow MCP server")
    p_serve.add_argument("--host", default=os.environ.get("AGF_HOST", "0.0.0.0"))
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("AGF_PORT", "8000")))
    p_serve.add_argument("--reload", action="store_true")
    p_serve.set_defaults(func=cmd_serve)

    args = parser.parse_args()
    if not hasattr(args, "func"):
        # `byok` with no subcommand → print byok help, not top-level help.
        if getattr(args, "cmd", None) == "byok":
            p_byok.print_help()
        else:
            parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
