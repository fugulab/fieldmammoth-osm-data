"""Command-line interface: python3 -m mapdata {fetch,build,check} ..."""

import argparse
import os
import shutil
import subprocess
import sys

from . import MapdataError, build, checks, fetch

# Relative to the current directory; the README runs everything from the repository root.
DEFAULT_CACHE = "cache"
DEFAULT_WORK = "work"
DEFAULT_OUTPUT = "output"


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m mapdata",
        description="Build FieldMammoth's map labels (mapdata.mbtiles) and search index "
                    "(searchindex.sqlite) from OpenStreetMap data for Japan.",
        allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common_args(p):
        # Validated below: on older Pythons (seen on 3.9), nargs="*" with choices
        # rejects an empty list.
        p.add_argument("regions", nargs="*", metavar="REGION",
                       help=f"Geofabrik regions to use (default: all). One of: {', '.join(fetch.REGIONS)}")
        p.add_argument("--cache-dir", default=DEFAULT_CACHE,
                       help="where downloaded inputs are kept (default: ./cache)")
        p.add_argument("--mountain-list", default=fetch.MEIZAN_SNAPSHOT, metavar="PATH",
                       help="famous-mountain list snapshot (default: ./data/meizan.json)")

    p = sub.add_parser("fetch", allow_abbrev=False, help="download the regional extracts")
    add_common_args(p)
    p.add_argument("--force", action="store_true", help="download again even if cached")
    p.add_argument("--refresh-mountains", action="store_true",
                   help="also rewrite the famous-mountain list snapshot from Wikidata")
    p.add_argument("--contact", default=os.environ.get("MAPDATA_CONTACT"),
                   help="your contact URL or email address, sent in the User-Agent; required for "
                        "--refresh-mountains (default: $MAPDATA_CONTACT)")

    p = sub.add_parser("build", allow_abbrev=False,
                       help="build the tileset and the search index, then run the self-checks")
    add_common_args(p)
    p.add_argument("--output-dir", default=DEFAULT_OUTPUT,
                   help="where the built files are written (default: ./output)")
    p.add_argument("--work-dir", default=DEFAULT_WORK,
                   help="intermediate files, about 1 GB for all regions (default: ./work)")
    p.add_argument("--skip-tiles", action="store_true",
                   help="write only the search index (faster, for testing)")
    p.add_argument("--keep-work", action="store_true", help="keep the intermediate GeoJSON files")

    p = sub.add_parser("check", allow_abbrev=False,
                       help="run the self-checks on an existing search index")
    p.add_argument("--output-dir", default=DEFAULT_OUTPUT,
                   help="where the search index is (default: ./output)")

    args = parser.parse_args(argv)
    if args.command in ("fetch", "build"):
        unknown = [r for r in args.regions if r not in fetch.REGIONS]
        if unknown:
            parser.error(f"unknown region(s): {', '.join(unknown)} (choose from {', '.join(fetch.REGIONS)})")
        args.regions = [r for r in fetch.REGIONS if r in args.regions] or list(fetch.REGIONS)
    if args.command == "fetch" and args.refresh_mountains and not args.contact:
        # Wikimedia's User-Agent policy asks automated clients for a way to reach
        # whoever runs them.
        parser.error("--refresh-mountains needs --contact or MAPDATA_CONTACT")
    return args


def _require_tools(tools: list) -> None:
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise MapdataError(f"missing tools: {', '.join(missing)} (see README: Requirements)")


def _tool_version(tool: str) -> str:
    """First line of `tool --version`, logged so a build states what made it."""
    result = subprocess.run([tool, "--version"], capture_output=True, text=True)
    lines = (result.stdout or result.stderr).strip().splitlines()
    return lines[0] if lines else f"{tool} (unknown version)"


def _print_sources(cache_dir: str, regions: list) -> None:
    """Log which dated extracts the build uses, as recorded by `fetch`."""
    sources = fetch.load_sources(cache_dir)
    for region in regions:
        entry = sources.get(region)
        if entry:
            print(f"Input {region}: {entry.get('url')} (Last-Modified: {entry.get('last_modified')})")
        else:
            print(f"Input {region}: snapshot not recorded in {fetch.SOURCES_FILE}")


def _fetch(args) -> None:
    agent = fetch.user_agent(args.contact)
    fetch.fetch(args.regions, args.cache_dir, agent, args.force)
    if args.refresh_mountains:
        fetch.refresh_meizan(args.mountain_list, agent)


def _build(args) -> bool:
    _require_tools(["osmium"] if args.skip_tiles else ["osmium", "tippecanoe", "tippecanoe-decode"])
    paths = [fetch.extract_path(args.cache_dir, region) for region in args.regions]
    missing = [path for path in paths if not os.path.exists(path)]
    if missing:
        raise MapdataError("inputs missing; run `python3 -m mapdata fetch` first:\n  " + "\n  ".join(missing))
    tools = ["osmium"] if args.skip_tiles else ["osmium", "tippecanoe"]
    print("Tools: " + ", ".join(_tool_version(tool) for tool in tools))
    _print_sources(args.cache_dir, args.regions)
    return build.build(paths, args.mountain_list, args.work_dir, args.output_dir,
                       skip_tiles=args.skip_tiles, keep_work=args.keep_work)


def _check(args) -> bool:
    path = os.path.join(args.output_dir, "searchindex.sqlite")
    if not os.path.exists(path):
        raise MapdataError(f"no search index at {path}")
    return checks.check_search_index(path)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "fetch":
            _fetch(args)
            return 0
        ok = _build(args) if args.command == "build" else _check(args)
    except MapdataError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"Error: {error.cmd[0]} exited with status {error.returncode}", file=sys.stderr)
        return 1
    print("All checks passed." if ok else "Checks FAILED; see the lines above.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
