"""Command-line interface: ``infergate serve|validate|keys``."""

import argparse
import json
import sys

from infergate import __version__
from infergate.config import Env, load_config
from infergate.db import init_db, make_engine
from infergate.keys import KeyService


def _keys(env: Env) -> KeyService:
    return KeyService(init_db(make_engine(env.database_url)))


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from infergate.app import create_app

    env = Env()
    cfg = load_config(args.config or env.config)
    app = create_app(cfg, env)
    if app.state.admin_key_generated:
        print(
            f"INFERGATE_ADMIN_KEY not set; generated one for this run:\n  {app.state.admin_key}",
            file=sys.stderr,
        )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    cfg = load_config(args.file)
    print(
        f"OK: {len(cfg.providers)} provider(s), {len(cfg.models)} model route(s), "
        f"auth {'required' if cfg.gateway.require_auth else 'disabled'}"
    )
    for m in cfg.models:
        print(
            f"  {m.alias}: {m.strategy} -> "
            + ", ".join(f"{t.provider}/{t.model}" for t in m.targets)
        )
    return 0


def _cmd_keys(args: argparse.Namespace) -> int:
    svc = _keys(Env())
    if args.action == "create":
        row, secret = svc.create(args.name, args.rpm, args.budget, args.models or [])
        print(json.dumps({"id": row.id, "name": row.name, "key": secret}, indent=2))
        print("Store this key now; it cannot be shown again.", file=sys.stderr)
    elif args.action == "list":
        for k in svc.list():
            state = "revoked" if k["revoked"] else "active"
            print(
                f"{k['id']:>3}  {k['prefix']}…  {k['name']:<24} {state:<8} rpm={k['rpm']} "
                f"budget={k['monthly_budget_usd']} spent=${k['spent_this_month_usd']}"
            )
    else:
        if not svc.revoke(args.id):
            print(f"error: no key with id {args.id}", file=sys.stderr)
            return 2
        print(f"revoked key {args.id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="infergate", description="Multi-LLM gateway")
    p.add_argument("--version", action="version", version=f"infergate {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the gateway, admin API and dashboard")
    s.add_argument("--config", help="TOML config (default: $INFERGATE_CONFIG or infergate.toml)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.set_defaults(func=_cmd_serve)

    v = sub.add_parser("validate", help="validate a config file")
    v.add_argument("file")
    v.set_defaults(func=_cmd_validate)

    k = sub.add_parser("keys", help="manage client API keys")
    ksub = k.add_subparsers(dest="action", required=True)
    c = ksub.add_parser("create")
    c.add_argument("--name", required=True)
    c.add_argument("--rpm", type=int, default=60)
    c.add_argument("--budget", type=float, help="monthly budget in USD")
    c.add_argument("--models", nargs="*", help="restrict the key to these model aliases")
    ksub.add_parser("list")
    r = ksub.add_parser("revoke")
    r.add_argument("id", type=int)
    k.set_defaults(func=_cmd_keys)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
