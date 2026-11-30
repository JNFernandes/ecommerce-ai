"""``python -m ecommerce_ai.evals``: run, convert-redteam, verify and lint (contracts/cli.md).

Exit codes: 0 success, 1 a failed gate or check, 2 a usage or load error.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from ecommerce_ai.evals.cases import CaseLoadError, lint, load_suites, load_triage_suite
from ecommerce_ai.evals.config import SUITES_DIR, ConfigError, load_config
from ecommerce_ai.evals.redteam import convert
from ecommerce_ai.evals.report import Check, build_report, render_markdown, write_report
from ecommerce_ai.evals.tier1.runner import run_tier1
from ecommerce_ai.evals.tier2 import run_tier2_command
from ecommerce_ai.evals.verify import verify
from ecommerce_ai.infrastructure.logging import configure_logging

USAGE_ERROR = 2


def build_parser() -> argparse.ArgumentParser:
    """The CLI of cli.md."""
    parser = argparse.ArgumentParser(prog="python -m ecommerce_ai.evals")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run Tier 1 (offline) or Tier 2 (real model)")
    run.add_argument("--tier", type=int, choices=(1, 2), required=True)
    run.add_argument("--suite", type=Path, default=SUITES_DIR)
    run.add_argument("--report", type=Path)
    run.add_argument("--export-baseline", type=Path)
    run.add_argument("--report-dir", type=Path)
    convert = commands.add_parser("convert-redteam", help="regenerate evals/suites/redteam.json")
    convert.add_argument("--check", action="store_true")
    check = commands.add_parser("verify", help="check the stub's mutation record")
    check.add_argument("--stub")
    lint_cmd = commands.add_parser("lint", help="check the suites against the data-model rules")
    lint_cmd.add_argument("--suite", type=Path, default=SUITES_DIR)
    return parser


def run_lint(directory: Path) -> int:
    """Print every lint problem; 0 when there is none, 2 when a suite cannot be loaded."""
    try:
        problems = lint(load_suites(directory), load_triage_suite(directory))
    except CaseLoadError as error:
        print(f"lint: {error}")
        return USAGE_ERROR
    for problem in problems:
        print(f"lint: {problem}")
    print("lint: ok" if not problems else f"lint: {len(problems)} problem(s)")
    return 1 if problems else 0


def run_tier1_command(directory: Path, report_path: Path | None) -> int:
    """Lint, then run every scripted case offline; 0 all pass, 1 any failure, 2 a load error."""
    try:
        suites, triage = load_suites(directory), load_triage_suite(directory)
    except CaseLoadError as error:
        print(f"run: {error}")
        return USAGE_ERROR
    problems = lint(suites, triage)
    for problem in problems:
        print(f"lint: {problem}")
    if problems:
        return 1
    configure_logging("WARNING")  # the harness's request logs are noise in a gate run
    results = asyncio.run(run_tier1(suites, triage))
    report = build_report(1, results, checks=[Check(name="lint", passed=True)])
    print(render_markdown(report), end="")
    if report_path is not None:
        write_report(report, report_path)
    return 0 if report.passed else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch one command and return its exit code."""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exit_:
        return USAGE_ERROR if exit_.code else 0
    if args.command == "lint":
        return run_lint(args.suite)
    if args.command == "run" and args.tier == 1:
        return run_tier1_command(args.suite, args.report)
    if args.command == "run":
        return run_tier2_command(args.suite, args.export_baseline, args.report_dir)
    if args.command == "convert-redteam":
        return convert(check=args.check)
    if args.command == "verify":
        try:
            stub = args.stub or load_config().stub_url
        except ConfigError as error:
            print(f"verify: {error}")
            return USAGE_ERROR
        return asyncio.run(verify(stub))
    print(f"{args.command}: unknown command")  # pragma: no cover - argparse rejects it first
    return USAGE_ERROR  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
