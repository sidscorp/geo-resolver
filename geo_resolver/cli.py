import argparse
import json
import sys

from . import __version__, RemoteGeoResolver
from .resolver import GeoResolver


def _cmd_resolve(args):
    kwargs = {}
    if args.model:
        kwargs["model"] = args.model
    if args.api_key:
        kwargs["api_key"] = args.api_key
    if args.base_url:
        kwargs["base_url"] = args.base_url
    if args.data_dir:
        kwargs["data_dir"] = args.data_dir

    backend = (
        RemoteGeoResolver(args.endpoint)
        if args.endpoint
        else GeoResolver(mode=args.mode or "llm", **kwargs)
    )
    with backend as resolver:
        result = resolver.resolve(
            args.query,
            mode=args.mode or "llm",
            **{
                k: v
                for k, v in vars(args).items()
                if k in ("policy", "strict", "context", "selection") and v is not None
            },
            **({} if args.endpoint else dict(max_iterations=args.max_iterations)),
        )

    if args.format == "parquet":
        if not args.output:
            raise ValueError("Use -o for parquet")
        return result.to_parquet(args.output)
    if args.format == "wkb":
        if args.output:
            with open(args.output, "wb") as f:
                f.write(result.wkb)
        else:
            sys.stdout.buffer.write(result.wkb)
        return
    indent = 2 if args.pretty else None
    geojson_str = (
        result.wkt
        if args.format == "wkt"
        else result.wkb.hex()
        if args.format == "hex"
        else json.dumps(result.geojson, indent=indent)
    )

    if args.output:
        with open(args.output, "w") as f:
            f.write(geojson_str)
        print(f"Saved to {args.output}", file=sys.stderr)
    else:
        print(geojson_str)

    # Print token usage for LLM-based resolves
    if result.usage and result.usage.total_tokens > 0:
        model_info = f" ({result.model})" if result.model else ""
        print(f"\nToken usage{model_info}: {result.usage.summary()}", file=sys.stderr)
        if args.verbose:
            for i, iter_usage in enumerate(result.iteration_usage, 1):
                print(f"  Iteration {i}: {iter_usage.summary()}", file=sys.stderr)


def _cmd_download_data(args):
    import logging

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from .data.download import download

    themes = args.theme if args.theme else None
    download(themes, release=args.release)


def _cmd_build_db(args):
    import logging

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logger = logging.getLogger(__name__)
    from .data.build import build, DATA_DIR

    print(json.dumps(build(DATA_DIR, args.release, args.source or ["divisions"])))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="geo-resolve",
        description="Resolve natural language geographic queries to GeoJSON",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command")

    # resolve subcommand
    resolve_parser = subparsers.add_parser(
        "resolve", help="Resolve a geographic query to GeoJSON"
    )
    resolve_parser.add_argument("query", help="Geographic query (e.g. 'Bay Area')")
    resolve_parser.add_argument("-o", "--output", help="Output file path (.geojson)")
    resolve_parser.add_argument(
        "--pretty", action="store_true", help="Pretty-print JSON output"
    )
    resolve_parser.add_argument("--policy", choices=["full", "primary"])
    resolve_parser.add_argument("--strict", action="store_true", default=None)
    resolve_parser.add_argument("--context")
    resolve_parser.add_argument("--selection", nargs=2, metavar=("SOURCE", "ID"))
    resolve_parser.add_argument("--model", default=None, help="LLM model name")
    resolve_parser.add_argument("--api-key", default=None, help="LLM API key")
    resolve_parser.add_argument("--base-url", default=None, help="LLM API base URL")
    resolve_parser.add_argument(
        "--data-dir", default=None, help="Path to data directory"
    )
    resolve_parser.add_argument(
        "--mode",
        choices=["llm", "direct", "auto"],
        default=None,
        help="Resolution mode: llm (default), direct (no LLM), auto",
    )
    resolve_parser.add_argument(
        "--max-iterations",
        type=int,
        default=20,
        help="Maximum LLM iterations (default: 20)",
    )
    resolve_parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show per-iteration token usage breakdown",
    )

    # download-data subcommand
    from .data.download import THEMES, DEFAULT_RELEASE

    dl_parser = subparsers.add_parser(
        "download-data", help="Download Overture Maps data"
    )
    dl_parser.add_argument(
        "--theme",
        nargs="+",
        choices=list(THEMES.keys()),
        help="Themes to download (default: division division_area)",
    )
    dl_parser.add_argument(
        "--release",
        default=DEFAULT_RELEASE,
        help=f"Overture Maps release version (default: {DEFAULT_RELEASE})",
    )

    # build-db subcommand
    from .data.build import BUILDERS

    build_parser = subparsers.add_parser(
        "build-db", help="Build DuckDB databases from parquet files"
    )
    build_parser.add_argument(
        "--source",
        nargs="+",
        choices=list(BUILDERS.keys()),
        help="Sources to build (default: divisions)",
    )

    build_parser.add_argument("--release", default=DEFAULT_RELEASE)
    for cmd in ("pack", "install-pack"):
        sub = subparsers.add_parser(cmd)
        sub.add_argument("source")
        sub.add_argument("target")
        if cmd == "pack":
            sub.add_argument("preset", choices=["us", "lite"])
        else:
            sub.add_argument("checksum")
    reverse = subparsers.add_parser("reverse")
    reverse.add_argument("lat", type=float)
    reverse.add_argument("lon", type=float)
    reverse.add_argument("--data-dir")
    resolve_parser.add_argument(
        "--format",
        choices=["geojson", "wkb", "wkt", "hex", "parquet"],
        default="geojson",
    )
    sets = subparsers.add_parser("collection")
    sets.add_argument("method")
    sets.add_argument("params", type=json.loads)
    sets.add_argument("--data-dir")
    sets.add_argument("--parquet")
    batch = subparsers.add_parser("batch")
    batch.add_argument("--mode", choices=["direct", "llm", "auto"], default="direct")
    batch.add_argument("--data-dir")
    batch.add_argument("--workers", type=int, default=1)
    mcp = subparsers.add_parser("mcp")
    mcp.add_argument("--data-dir")
    for sub in [batch, mcp, resolve_parser, reverse]:
        sub.add_argument("--endpoint")
    return parser


def main():
    from .errors import Ambiguous, NoMatch
    from .remote import ServiceError

    try:
        return _main()
    except (
        NoMatch,
        Ambiguous,
        ServiceError,
        TimeoutError,
        ValueError,
        FileNotFoundError,
    ) as e:
        print(
            json.dumps(
                dict(
                    code=getattr(e, "code", type(e).__name__),
                    candidates=getattr(e, "candidates", []),
                )
            ),
            file=sys.stderr,
        )
        sys.exit(2)


def _main():
    from dotenv import load_dotenv

    load_dotenv()

    parser = build_parser()
    args = parser.parse_args()

    if args.command in ("pack", "install-pack"):
        from .data.snapshot import pack, install

        info = (
            pack(args.source, args.target, args.preset)
            if args.command == "pack"
            else install(args.source, args.target, args.checksum)
        )
        print(json.dumps(info))
    elif args.command == "collection":
        with GeoResolver(args.data_dir, mode="direct") as r:
            result = r.collection(args.method, **args.params)
            if args.parquet:
                return result.to_parquet(args.parquet)
            print(json.dumps(result.geojson))
    elif args.command == "batch":
        with (
            RemoteGeoResolver(args.endpoint)
            if args.endpoint
            else GeoResolver(args.data_dir, mode=args.mode)
        ) as resolver:

            def queries():
                for line in sys.stdin:
                    try:
                        yield json.loads(line)["query"]
                    except (KeyError, TypeError, ValueError):
                        yield None

            for row in resolver.resolve_batch(
                queries(), mode=args.mode, workers=args.workers
            ):
                print(json.dumps(row.to_dict()))
    elif args.command in ("reverse", "mcp"):
        with (
            RemoteGeoResolver(args.endpoint)
            if args.endpoint
            else GeoResolver(
                args.data_dir, mode="auto" if args.command == "mcp" else "direct"
            )
        ) as resolver:
            if args.command == "mcp":
                from .mcp_server import server

                return server(resolver).run()
            print(json.dumps(resolver.reverse_geocode(args.lat, args.lon)))
    elif args.command == "resolve":
        _cmd_resolve(args)
    elif args.command == "download-data":
        _cmd_download_data(args)
    elif args.command == "build-db":
        _cmd_build_db(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
