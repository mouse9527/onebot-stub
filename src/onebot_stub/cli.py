"""Command line: ``onebot-stub run | report | validate``."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from .config import ConfigError, load_targets
from .recorder import read_records
from .report import analyze, render_json, render_markdown, runs_in, select_run
from .runner import ReplayRunner
from .scenario import ScenarioError, load_scenario
from .transport import ControlServer
from .util import parse_duration


def _hostport(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep:
        return "0.0.0.0", int(value)
    return host or "0.0.0.0", int(port)


def _duration_arg(value: str) -> float:
    try:
        return parse_duration(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onebot-stub", description="Scriptable OneBot v11 stub")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="replay a scenario against one or more targets")
    run.add_argument("--scenario", "-s", required=True, help="scenario file (YAML / JSON)")
    run.add_argument("--targets", "-t", required=True, help="targets file (YAML / JSON)")
    run.add_argument("--out", "-o", default="recordings", help="directory for <target>.jsonl and report.{md,json}")
    run.add_argument("--repeat", type=int, default=1, help="rounds to replay (0 = forever)")
    run.add_argument("--time-scale", type=float, default=1.0, help="multiply timeline durations (tests use 0.01)")
    run.add_argument("--wait-ready", type=_duration_arg, default=60.0, help="wait this long for connections (real time)")
    run.add_argument("--linger", type=_duration_arg, default=30.0, help="wait after each round for late replies")
    run.add_argument("--window", type=_duration_arg, default=120.0, help="attribution window for the report")
    run.add_argument("--control", default=None, help="host:port for /healthz and /images/* (optional)")

    rep = sub.add_parser("report", help="build the comparison report from recordings")
    rep.add_argument("recordings", nargs="+", help="<target>.jsonl files")
    rep.add_argument("--format", choices=("md", "json"), default="md")
    rep.add_argument("--window", type=_duration_arg, default=120.0)
    rep.add_argument(
        "--run", default="latest",
        help="recordings append across runs: latest (default, = what `run` printed) | all | <run id>",
    )
    rep.add_argument("--output", "-o", default=None, help="write to file instead of stdout")

    val = sub.add_parser("validate", help="check a scenario (and optionally a targets file)")
    val.add_argument("scenario")
    val.add_argument("--targets", default=None)
    return parser


async def _run(args: argparse.Namespace) -> int:
    scenario = load_scenario(args.scenario)
    targets = load_targets(args.targets)
    out = Path(args.out)
    runner = ReplayRunner(
        scenario,
        targets,
        out_dir=out,
        time_scale=args.time_scale,
        repeat=args.repeat,
        wait_ready=args.wait_ready,
        linger=args.linger,
    )
    control: ControlServer | None = None
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, main_task.cancel)
        except (NotImplementedError, RuntimeError):
            pass
    await runner.start()
    try:
        if args.control:
            host, port = _hostport(args.control)
            control = ControlServer(host, port, runner.sessions)
            await control.start()
        missing = await runner.wait_ready()
        if missing:
            logging.warning("targets not connected after %.0fs: %s (replaying anyway)", args.wait_ready, missing)
        await runner.replay()
    except asyncio.CancelledError:
        logging.info("interrupted, writing report")
        if main_task is not None:
            main_task.uncancel()
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                pass
        if control is not None:
            await control.stop()
        await runner.stop()
    reports = [analyze(r.records, window=args.window) for r in runner.recorders.values()]
    md = render_markdown(reports, window=args.window)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(md, encoding="utf-8")
    (out / "report.json").write_text(
        json.dumps(render_json(reports), ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(md)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        if args.command == "validate":
            scenario = load_scenario(args.scenario)
            print(f"scenario {scenario.name!r}: {len(scenario.events)} events, "
                  f"{len(scenario.action_faults)} action faults, {len(scenario.timed_faults)} timed faults")
            if args.targets:
                targets = load_targets(args.targets)
                print("targets: " + ", ".join(f"{t.name} ({t.role})" for t in targets))
            return 0
        if args.command == "report":
            reports = []
            for path in args.recordings:
                records = read_records(path)
                runs = runs_in(records)
                if len(runs) > 1 and args.run == "latest":
                    print(f"note: {path} holds {len(runs)} runs ({', '.join(runs)}); reporting the latest "
                          "(use --run all or --run <id>)", file=sys.stderr)
                try:
                    selected = select_run(records, args.run)
                except KeyError as exc:
                    print(f"error: {path}: {exc.args[0]}", file=sys.stderr)
                    return 2
                reports.append(analyze(selected, window=args.window))
            if args.format == "json":
                text = json.dumps(render_json(reports), ensure_ascii=False, indent=2, default=str)
            else:
                text = render_markdown(reports, window=args.window)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
            else:
                print(text)
            return 0
        return asyncio.run(_run(args))
    except (ScenarioError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
