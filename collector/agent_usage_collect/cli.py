"""Command-line interface for agent-usage-collect."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from . import __version__
from .config import load_config, load_webhook_secret
from .http_client import HttpClient, HttpTransportError
from .normalizer import build_provider_result, build_report
from .providers import CollectorContext, get_provider, list_provider_names
from .redact import redact_secrets
from .tokens import TokenStore
from .webhook import send_report

_SUBCOMMANDS = frozenset({"providers", "login", "logout", "status"})
_SENSITIVE_OUTPUT_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
        "webhook_secret",
        "token",
        "secret",
    }
)


def default_context_factory(cli_device: Optional[str] = None) -> CollectorContext:
    """Construct the default runtime ``CollectorContext``."""
    env = dict(os.environ)
    home_dir = Path.home()
    config = load_config(cli_device=cli_device, home_dir=home_dir, env=env)
    token_store = TokenStore(config.config_dir, env=env)
    http_client = HttpClient()
    return CollectorContext(
        config=config,
        token_store=token_store,
        http_client=http_client,
        home_dir=home_dir,
        env=env,
    )


def _strip_sensitive_fields(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_sensitive_fields(v)
            for k, v in obj.items()
            if str(k).lower() not in _SENSITIVE_OUTPUT_KEYS
        }
    if isinstance(obj, list):
        return [_strip_sensitive_fields(item) for item in obj]
    if isinstance(obj, str):
        return redact_secrets(obj)
    return obj


def _split_subcommand(
    argv: Sequence[str],
) -> tuple[Optional[str], list[str], Optional[str]]:
    """Detect an optional subcommand while allowing ``--device`` before or after it."""
    tokens = list(argv)
    leading_device: Optional[str] = None
    remaining: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _SUBCOMMANDS and not remaining:
            return tok, tokens[idx + 1 :], leading_device
        if tok == "--device" and idx + 1 < len(tokens):
            leading_device = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("--device="):
            leading_device = tok.split("=", 1)[1]
            idx += 1
            continue
        remaining.append(tok)
        idx += 1
    if leading_device is not None:
        return None, ["--device", leading_device, *remaining], None
    return None, remaining, None


def _build_root_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-usage-collect",
        description=(
            "Collect AI agent usage from accounts and optionally send to webhook.\n\n"
            "Subcommands:\n"
            "  providers [names...]   List providers or collect for specific providers\n"
            "  login <provider>       Sign in to a provider account\n"
            "  logout <provider>      Remove stored collector login for a provider\n"
            "  status                 Show collector configuration and auth status"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Collect usage once, print JSON, and send to webhook unless --no-send",
    )
    parser.add_argument(
        "--no-send",
        action="store_true",
        help="Print JSON only without sending to the webhook",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Override device name in the output report",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _build_providers_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-usage-collect providers",
        description="List supported providers or collect usage for selected providers.",
    )
    parser.add_argument(
        "names",
        nargs="*",
        help="Optional provider names to collect",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Accepted for compatibility when collecting specific providers",
    )
    parser.add_argument(
        "--no-send",
        action="store_true",
        help="Print JSON only without sending to the webhook",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Override device name in the output report",
    )
    return parser


def _build_login_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-usage-collect login",
        description="Start collector-owned account sign-in for a provider.",
    )
    parser.add_argument("provider", help="Provider name to sign in to")
    parser.add_argument(
        "--device-auth",
        action="store_true",
        help="Use OAuth device authorization flow when supported",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Use manual redirect URL / code copy-paste instead of localhost callback",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Override device name",
    )
    return parser


def _build_logout_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-usage-collect logout",
        description="Delete collector-owned stored credentials for a provider.",
    )
    parser.add_argument("provider", help="Provider name to log out from")
    parser.add_argument(
        "--device",
        default=None,
        help="Override device name",
    )
    return parser


def _build_status_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-usage-collect status",
        description="Display collector configuration, webhook status, and provider auth status.",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Override device name",
    )
    return parser


def _collect_and_emit(
    ctx: CollectorContext,
    provider_names: Sequence[str],
    *,
    no_send: bool,
) -> int:
    results: list[dict[str, Any]] = []
    for name in provider_names:
        try:
            provider = get_provider(name)
        except KeyError as exc:
            results.append(
                build_provider_result(
                    provider=name,
                    status="unsupported",
                    note=redact_secrets(str(exc)),
                )
            )
            continue

        try:
            res = provider.collect(ctx)
        except HttpTransportError as exc:
            msg = redact_secrets(str(exc))
            print(f"warning: {name}: {msg}", file=sys.stderr)
            res = build_provider_result(
                provider=name,
                status="network_error",
                note=msg,
            )
        except Exception as exc:  # noqa: BLE001
            msg = redact_secrets(str(exc))
            print(f"warning: {name}: {msg}", file=sys.stderr)
            res = build_provider_result(
                provider=name,
                status="parse_error",
                note=msg,
            )
        results.append(res)

    report = build_report(ctx.config.device, results, generated_at=ctx.now)
    print(json.dumps(report, indent=2))

    if no_send:
        return 0

    secret, secret_warning = load_webhook_secret(ctx.config.config_dir, env=ctx.env)
    if secret_warning:
        print(f"warning: {secret_warning}", file=sys.stderr)

    send_res = send_report(
        report=report,
        webhook_url=ctx.config.webhook_url,
        secret=secret,
        state_dir=ctx.config.state_dir,
        http_client=ctx.http_client,
    )
    if send_res.warning:
        print(f"warning: {redact_secrets(send_res.warning)}", file=sys.stderr)
    if send_res.error:
        print(f"error: {redact_secrets(send_res.error)}", file=sys.stderr)
        return 1
    return 0


def _cmd_status(ctx: CollectorContext) -> int:
    secret, secret_warning = load_webhook_secret(ctx.config.config_dir, env=ctx.env)
    if secret_warning:
        print(f"warning: {secret_warning}", file=sys.stderr)

    provider_statuses: list[dict[str, Any]] = []
    for name in ctx.config.providers:
        try:
            provider = get_provider(name)
            st = provider.auth_status(ctx)
        except KeyError:
            st = {
                "provider": name,
                "supports_login": False,
                "own_login": ctx.token_store.get(name) is not None,
                "implemented": False,
                "backend": ctx.token_store.backend_name,
            }
        provider_statuses.append(_strip_sensitive_fields(st))

    payload = {
        "device": ctx.config.device,
        "config_dir": str(ctx.config.config_dir),
        "state_dir": str(ctx.config.state_dir),
        "webhook_url": ctx.config.webhook_url,
        "webhook_secret_configured": bool(secret),
        "token_backend": ctx.token_store.backend_name,
        "pending_retry": (ctx.config.state_dir / "last.json").is_file(),
        "providers": provider_statuses,
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_login(
    ctx: CollectorContext,
    provider_name: str,
    *,
    device_auth: bool,
    manual: bool,
) -> int:
    known = list_provider_names()
    if provider_name not in known:
        print(
            f"error: unknown provider '{provider_name}'. Supported: {', '.join(known)}",
            file=sys.stderr,
        )
        return 2
    try:
        provider = get_provider(provider_name)
    except KeyError as exc:
        print(f"error: {redact_secrets(str(exc))}", file=sys.stderr)
        return 1

    if not provider.supports_login:
        print(
            f"error: provider '{provider_name}' does not support interactive login.",
            file=sys.stderr,
        )
        return 1

    try:
        result = provider.login(ctx, device_auth=device_auth, manual=manual)
    except Exception as exc:  # noqa: BLE001
        print(f"error: login failed: {redact_secrets(str(exc))}", file=sys.stderr)
        return 1

    safe_result = _strip_sensitive_fields(result)
    print(json.dumps(safe_result, indent=2))
    return 0


def _cmd_logout(ctx: CollectorContext, provider_name: str) -> int:
    known = list_provider_names()
    if provider_name not in known:
        print(
            f"error: unknown provider '{provider_name}'. Supported: {', '.join(known)}",
            file=sys.stderr,
        )
        return 2
    try:
        provider = get_provider(provider_name)
        removed = provider.logout(ctx)
    except KeyError:
        removed = ctx.token_store.delete(provider_name)

    print(json.dumps({"provider": provider_name, "logged_out": bool(removed)}, indent=2))
    return 0


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    context_factory: Optional[Callable[[Optional[str]], CollectorContext]] = None,
) -> int:
    """CLI entry point returning process exit code."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    factory = context_factory if context_factory is not None else default_context_factory

    subcmd, sub_args, leading_device = _split_subcommand(raw_args)

    try:
        if subcmd == "providers":
            args = _build_providers_parser().parse_args(sub_args)
            device = args.device if args.device is not None else leading_device
            known = list_provider_names()
            if not args.names:
                print(json.dumps({"providers": list(known)}, indent=2))
                return 0
            unknown = [n for n in args.names if n not in known]
            if unknown:
                print(
                    f"error: unknown provider(s): {', '.join(unknown)}. "
                    f"Supported: {', '.join(known)}",
                    file=sys.stderr,
                )
                return 2
            ctx = factory(device)
            return _collect_and_emit(ctx, args.names, no_send=args.no_send)

        if subcmd == "login":
            args = _build_login_parser().parse_args(sub_args)
            device = args.device if args.device is not None else leading_device
            ctx = factory(device)
            return _cmd_login(
                ctx,
                args.provider,
                device_auth=args.device_auth,
                manual=args.manual,
            )

        if subcmd == "logout":
            args = _build_logout_parser().parse_args(sub_args)
            device = args.device if args.device is not None else leading_device
            ctx = factory(device)
            return _cmd_logout(ctx, args.provider)

        if subcmd == "status":
            args = _build_status_parser().parse_args(sub_args)
            device = args.device if args.device is not None else leading_device
            ctx = factory(device)
            return _cmd_status(ctx)

        root_parser = _build_root_parser()
        args = root_parser.parse_args(sub_args)
        if not args.once:
            root_parser.print_help(sys.stderr)
            return 2
        ctx = factory(args.device)
        return _collect_and_emit(ctx, ctx.config.providers, no_send=args.no_send)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1
