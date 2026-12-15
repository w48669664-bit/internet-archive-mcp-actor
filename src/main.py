"""Apify Actor entrypoint with graceful local CLI fallback mode."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from .client import ActorInput, InternetArchiveClient, parse_actor_input

try:  # Available on Apify Cloud / when requirements.txt is installed
    from apify import Actor
except ImportError:  # pragma: no cover - local fallback without apify SDK
    Actor = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


async def execute_run(
    raw_input: dict[str, Any] | None,
    client: InternetArchiveClient | None = None,
) -> dict[str, Any]:
    """Execute one Actor run across any of the 3 modes and return items + billing events."""
    cfg: ActorInput = parse_actor_input(raw_input)
    events: list[dict[str, Any]] = [{"eventName": "actor-start", "count": 1}]

    owns_client = client is None
    active_client = client or InternetArchiveClient(
        timeout_seconds=cfg.timeout_seconds,
        max_retries=cfg.max_retries,
    )

    items: list[dict[str, Any]] = []
    extra_meta: dict[str, Any] = {}

    if owns_client:
        async with active_client:
            items, extra_meta, mode_events = await _dispatch_mode(cfg, active_client)
    else:
        items, extra_meta, mode_events = await _dispatch_mode(cfg, active_client)

    events.extend(mode_events)

    summary = {
        "mode": cfg.mode,
        "itemCount": len(items),
        "chargeEventsEnabled": cfg.charge_events,
        "events": events,
        **extra_meta,
    }
    return {
        "items": items,
        "summary": summary,
        "events": events,
    }


async def _dispatch_mode(
    cfg: ActorInput,
    client: InternetArchiveClient,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    if cfg.mode == "wayback_snapshots":
        snapshots = await client.get_wayback_snapshots(cfg)
        mode_events = (
            [{"eventName": "snapshot-item", "count": len(snapshots)}]
            if snapshots
            else []
        )
        return (
            snapshots,
            {"url": cfg.url, "fromDate": cfg.from_date, "toDate": cfg.to_date},
            mode_events,
        )

    if cfg.mode == "wayback_diff_extract":
        report = await client.diff_wayback_snapshots(cfg)
        mode_events = (
            [{"eventName": "diff-analysis", "count": 1}]
            if report.get("status") == "completed"
            else []
        )
        return (
            [report],
            {
                "url": cfg.url,
                "diffStatus": report.get("status"),
                "changed": report.get("changed"),
            },
            mode_events,
        )

    if cfg.mode == "archive_catalog_search":
        catalog_items, total_found = await client.search_archive_catalog(cfg)
        mode_events = (
            [{"eventName": "catalog-item", "count": len(catalog_items)}]
            if catalog_items
            else []
        )
        return (
            catalog_items,
            {
                "query": cfg.query,
                "mediatype": cfg.mediatype,
                "totalFound": total_found,
            },
            mode_events,
        )

    raise ValueError(f"Unsupported mode: {cfg.mode}")


async def _safe_charge(event_name: str, count: int) -> None:
    """Emit an Apify Pay-Per-Event charge without failing on free/non-PPE runs."""
    if Actor is None or count <= 0:
        return
    charge_fn = getattr(Actor, "charge", None)
    if charge_fn is None:
        return
    try:
        await charge_fn(event_name=event_name, count=count)
    except Exception as exc:  # noqa: BLE001
        Actor.log.debug(
            "Skipping Pay-Per-Event charge '%s' x%d (PPE not active): %s",
            event_name,
            count,
            exc,
        )


async def _run_apify_actor() -> None:
    """Run inside the Apify platform runtime using `apify.Actor`."""
    assert Actor is not None
    async with Actor:
        raw_input = await Actor.get_input() or {}
        Actor.log.info(
            "Starting Internet Archive & Wayback Machine Intelligence Actor (mode=%s)",
            raw_input.get("mode", "wayback_snapshots"),
        )

        try:
            cfg = parse_actor_input(raw_input)
        except ValueError as exc:
            await Actor.fail(status_message=f"Input validation error: {exc}")
            return

        if cfg.charge_events:
            await _safe_charge("actor-start", 1)

        try:
            result = await execute_run(raw_input)
        except Exception as exc:  # noqa: BLE001
            Actor.log.exception("Actor execution failed: %s", exc)
            await Actor.fail(status_message=f"Execution failed: {exc}")
            return

        items = result["items"]
        summary = result["summary"]

        if items:
            await Actor.push_data(items)

        if cfg.charge_events:
            for event in result["events"]:
                if event["eventName"] != "actor-start":
                    await _safe_charge(event["eventName"], int(event["count"]))

        await Actor.set_value("OUTPUT", summary)
        Actor.log.info(
            "Completed mode='%s' with %d dataset item(s).",
            summary["mode"],
            summary["itemCount"],
        )


def _parse_local_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="internet-archive-mcp-actor",
        description="Run Internet Archive & Wayback Machine Intelligence Actor locally.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Force local CLI execution even when apify SDK is installed.",
    )
    parser.add_argument("--input", dest="input_json", help="Raw JSON input string.")
    parser.add_argument(
        "--input-file", dest="input_file", help="Path to a JSON input file."
    )
    parser.add_argument(
        "--output",
        dest="output_file",
        help="Optional path to write JSON results (defaults to stdout).",
    )
    parser.add_argument("--mode", help="Operation mode override.")
    parser.add_argument("--url", help="Target URL for Wayback modes.")
    parser.add_argument("--from-date", dest="fromDate", help="Wayback start date.")
    parser.add_argument("--to-date", dest="toDate", help="Wayback end date.")
    parser.add_argument("--from-timestamp", dest="fromTimestamp")
    parser.add_argument("--to-timestamp", dest="toTimestamp")
    parser.add_argument("--query", help="Internet Archive catalog search query.")
    parser.add_argument("--mediatype", help="Catalog media type filter.")
    parser.add_argument("--year-from", dest="yearFrom", type=int)
    parser.add_argument("--year-to", dest="yearTo", type=int)
    parser.add_argument("--language", help="Catalog language filter.")
    parser.add_argument("--sort", help="Catalog sort order.")
    parser.add_argument("--limit", type=int, help="Maximum records to return.")
    return parser.parse_args(argv)


def _load_local_input(args: argparse.Namespace) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if args.input_file:
        raw = json.loads(Path(args.input_file).read_text(encoding="utf-8"))
    elif args.input_json:
        raw = json.loads(args.input_json)
    elif os.environ.get("INPUT_JSON"):
        raw = json.loads(os.environ["INPUT_JSON"])

    cli_overrides = {
        "mode": args.mode,
        "url": args.url,
        "fromDate": args.fromDate,
        "toDate": args.toDate,
        "fromTimestamp": args.fromTimestamp,
        "toTimestamp": args.toTimestamp,
        "query": args.query,
        "mediatype": args.mediatype,
        "yearFrom": args.yearFrom,
        "yearTo": args.yearTo,
        "language": args.language,
        "sort": args.sort,
        "limit": args.limit,
    }
    for key, value in cli_overrides.items():
        if value is not None:
            raw[key] = value
    return raw


async def _run_local_cli(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    args = _parse_local_cli_args(argv)
    try:
        raw_input = _load_local_input(args)
        result = await execute_run(raw_input)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    rendered = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output_file:
        Path(args.output_file).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


def _should_use_local_mode(argv: list[str]) -> bool:
    if Actor is None:
        return True
    if os.environ.get("LOCAL_RUN", "").strip().lower() in ("1", "true", "yes"):
        return True
    if "--local" in argv or "--input" in argv or "--input-file" in argv or "--mode" in argv:
        return True
    # When running locally without Apify runtime env vars and no CLI flags, still
    # let Apify SDK run if APIFY_IS_AT_HOME is set or user explicitly uses apify CLI.
    return False


async def main(argv: list[str] | None = None) -> None:
    effective_argv = sys.argv[1:] if argv is None else argv
    if _should_use_local_mode(effective_argv):
        exit_code = await _run_local_cli(effective_argv)
        if exit_code != 0:
            raise SystemExit(exit_code)
    else:
        await _run_apify_actor()
