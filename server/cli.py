"""Command-line entry point for local and hosted review servers."""

import argparse
import json
from pathlib import Path

import uvicorn

from .app import create_app
from .background_removal import limit_heap_retention
from .catalog import ensure_catalog
from .catalog_updates import selected_source
from .hosted import USAGE_EVENTS, HostedStore


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Silicone Shadows UI.")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--products", type=Path)
    parser.add_argument(
        "--catalog-source", type=Path, default=Path("catalog_source.json")
    )
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--hosted", action="store_true")
    parser.add_argument(
        "--database", type=Path, default=Path(".local/hosted/state.sqlite3")
    )
    parser.add_argument("--pending", type=Path, default=Path(".local/hosted/pending"))
    parser.add_argument("--create-invite", metavar="NAME")
    parser.add_argument(
        "--login-link",
        metavar="NAME",
        help="create a ten-minute, one-use sign-in link for an existing account",
    )
    parser.add_argument("--revoke-sessions", metavar="NAME")
    parser.add_argument(
        "--merge-users",
        metavar="NAME",
        help="fold duplicate accounts with this name into the oldest one",
    )
    parser.add_argument(
        "--usage",
        nargs="?",
        const=30,
        type=int,
        metavar="DAYS",
        help="print anonymous daily usage counts for the last DAYS days (default 30)",
    )
    parser.add_argument("--reviewer", action="store_true")
    parser.add_argument(
        "--secure-cookies",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="require HTTPS for hosted session cookies (default: true)",
    )
    parser.add_argument("--image-base-url", default="https://fantasytoybox.net/")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--trusted-host",
        action="append",
        help="accepted Host value in hosted mode; repeat for multiple names",
    )
    args = parser.parse_args()

    if args.create_invite or args.login_link:
        store = HostedStore(args.database)
        try:
            if args.create_invite:
                token = store.create_invite(args.create_invite, args.reviewer)
                print(f"Invite path: /invite/{token}")
            else:
                token = store.create_login_link(args.login_link)
                print(f"Login link path (one use, expires in 10 minutes): /invite/{token}")
        except ValueError as error:
            parser.error(str(error))
        return
    if args.usage is not None:
        print_usage(HostedStore(args.database).usage(args.usage), args.usage)
        return
    if args.merge_users:
        count = HostedStore(args.database).merge_users(args.merge_users)
        print(f"Merged {count} duplicate account(s) into {args.merge_users}")
        return
    if args.revoke_sessions:
        count = HostedStore(args.database).revoke_sessions(args.revoke_sessions)
        print(f"Revoked {count} session(s) for {args.revoke_sessions}")
        return

    args.input = args.input or Path(
        ".local/hosted/images" if args.hosted else ".local/images"
    )
    args.work = args.work or Path(
        ".local/hosted/work" if args.hosted else ".local/work"
    )
    args.input.mkdir(parents=True, exist_ok=True)
    managed_catalog = args.products is None
    if managed_catalog:
        try:
            args.catalog_source = selected_source(
                args.catalog_source, args.work.resolve().parent
            )
            args.products = ensure_catalog(args.catalog_source)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            parser.error(str(error))
    elif not args.products.is_file():
        parser.error(f"product catalog does not exist: {args.products}")
    print(f"Silicone Shadows: http://{args.host}:{args.port}")
    limit_heap_retention()
    uvicorn.run(
        create_app(
            args.input,
            args.work,
            args.products,
            args.image_base_url,
            args.dataset,
            HostedStore(args.database) if args.hosted else None,
            args.pending if args.hosted else None,
            args.secure_cookies,
            args.trusted_host,
            args.catalog_source if managed_catalog else None,
        ),
        host=args.host,
        port=args.port,
        access_log=not args.hosted,
        proxy_headers=args.hosted,
        forwarded_allow_ips="127.0.0.1" if args.hosted else None,
        server_header=not args.hosted,
    )


def print_usage(usage: dict[str, dict[str, int]], days: int) -> None:
    if not usage:
        print(f"No usage counted in the last {days} days.")
        return
    print("UTC day     " + "  ".join(USAGE_EVENTS.values()))
    widths = [len(label) for label in USAGE_EVENTS.values()]
    totals = dict.fromkeys(USAGE_EVENTS, 0)
    for day, counts in usage.items():
        for event in USAGE_EVENTS:
            totals[event] += counts.get(event, 0)
        cells = (str(counts.get(event, 0)) for event in USAGE_EVENTS)
        print(f"{day}  " + "  ".join(c.rjust(w) for c, w in zip(cells, widths)))
    cells = (str(totals[event]) for event in USAGE_EVENTS)
    print("Total       " + "  ".join(c.rjust(w) for c, w in zip(cells, widths)))


if __name__ == "__main__":
    main()
