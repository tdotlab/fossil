"""Fossil's local-first command line."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .acquire import AcquisitionError
from .case import investigate, load_case, replay


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="fossil", description="Investigate software relationships from verifiable evidence.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("investigate", help="Inspect a GitHub repo, local directory, or ZIP")
    run.add_argument("target")
    run.add_argument("--candidate", action="append", default=[], help="Optional candidate; repeatable")
    run.add_argument("--no-discovery", action="store_true", help="Only test explicit/prior candidates")
    run.add_argument("--exclude", action="append", default=[], metavar="OWNER/REPO", help="Ignore this repository as a discovered lead; repeatable")
    run.add_argument("--case", type=Path, help="New, empty output directory")
    run.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "fossil")
    run.add_argument("--max-candidates", type=int, default=4, choices=range(1, 11), metavar="1..10")
    run.add_argument("--offline", action="store_true", help="Use cached HTTP/Git data only")
    run.add_argument("--refresh", action="store_true", help="Refresh cached GitHub data")
    run.add_argument("--follow-up", type=Path, help="Revisit candidates from a saved case; preserve the original")
    run.add_argument("--ai", action="store_true", help="Enable optional OpenAI-compatible lead suggestions and interpretation")
    rep = sub.add_parser("replay", help="Verify and recompute a saved case without network access")
    rep.add_argument("case", type=Path)
    hist = sub.add_parser("history", help="List saved investigations")
    hist.add_argument("--cases", type=Path, default=Path.home() / ".fossil" / "cases")
    args = parser.parse_args(argv)
    try:
        if args.command == "history":
            for path in sorted(args.cases.glob("*/case.json")):
                try:
                    c = load_case(path.parent)
                except (AcquisitionError, OSError) as e:
                    print("Fossil: skipped:", e, file=sys.stderr)
                    continue
                print(c["created_at"], c["id"], c["target"]["input"], path.parent)
            return 0
        if args.command == "replay":
            c = replay(args.case.resolve())
            print(f"Verified case {c['id']}: snapshot hashes and {len(c['comparisons'])} comparisons reproduced offline."
                  + (f" Note: {c['replay_note']}." if c["replay_note"] else ""))
            return 0
        if args.offline and args.refresh:
            parser.error("--offline and --refresh are mutually exclusive")
        path = (args.case or Path.home() / ".fossil" / "cases" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")).resolve()
        client = None
        # A follow-up revisits the earlier case's candidates, which are often GitHub repositories.
        revisited = [c["candidate"]["input"] for c in load_case(args.follow_up, "comparisons")["comparisons"]] if args.follow_up else []
        if not args.no_discovery or any(not Path(x).expanduser().exists() for x in [args.target] + args.candidate + revisited):
            from .github import GitHub
            client = GitHub(args.cache.resolve(), offline=args.offline, refresh=args.refresh)
        ai = None
        if args.ai:
            from .ai import Advisor
            ai = Advisor()
        case = investigate(args.target, args.candidate, path, discover=not args.no_discovery, client=client,
                           max_candidates=args.max_candidates, ai=ai, follow_up=args.follow_up, exclude=args.exclude)
        print("Report:", path / "report.md")
        print("Evidence:", path / "case.json")
        for c in case["comparisons"]:
            print(f"{c['candidate']['input']}: {c['verdict']} ({len(c['matches'])} source matches)")
        if not case["comparisons"]:
            print("No candidate comparison completed; see discovery trail and limitations.")
        # A candidate the operator named and Fossil could not compare is a failure, not a negative finding.
        named = [x for x in case["leads"] if x["repository"] in args.candidate and x["status"].startswith(("failed:", "not examined:"))]
        for lead in named:
            print(f"Fossil: {lead['repository']} was not compared: {lead['status']}", file=sys.stderr)
        return 2 if named else 0
    except (AcquisitionError, OSError, ValueError) as e:
        print("Fossil:", str(e), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Fossil: interrupted; completed evidence may remain in the case directory.", file=sys.stderr)
        return 130
