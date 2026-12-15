"""Comprehensive unit tests for Internet Archive & Wayback Machine MCP Actor.

Compatible with both `python3 -m unittest` (stdlib) and `pytest`.
All HTTP calls are deterministically mocked — zero network access required.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any, Sequence

from src.client import (
    ARCHIVE_SEARCH_URL,
    PPE_EVENTS,
    VALID_COLLAPSE,
    VALID_MATCH_TYPES,
    VALID_MEDIATYPES,
    VALID_MODES,
    VALID_SORTS,
    WAYBACK_CDX_URL,
    ArchiveClientError,
    HttpResponse,
    InternetArchiveClient,
    build_wayback_url,
    compute_page_diff,
    extract_page_content,
    normalize_wayback_timestamp,
    parse_actor_input,
    wayback_timestamp_to_iso,
)
from src.main import execute_run

REPO_ROOT = Path(__file__).resolve().parent.parent


async def _noop_sleep(_seconds: float) -> None:
    return None


class MockTransport:
    """Deterministic async HTTP router for unit tests."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, list[tuple[str, str]]]] = []

    async def __call__(
        self, method: str, url: str, params: Sequence[tuple[str, str]]
    ) -> HttpResponse:
        param_list = list(params)
        self.calls.append((method, url, param_list))
        return self.handler(method, url, param_list)


class InputValidationTests(unittest.TestCase):
    def test_valid_wayback_snapshots_camel_and_snake_aliases(self) -> None:
        cfg_camel = parse_actor_input(
            {
                "mode": "wayback_snapshots",
                "url": "openai.com/pricing",
                "fromDate": "2024-01-01",
                "toDate": "2024-12-31",
                "statusFilter": "200",
                "collapse": "timestamp:8",
                "matchType": "prefix",
                "limit": 10,
            }
        )
        cfg_snake = parse_actor_input(
            {
                "mode": "wayback_snapshots",
                "url": "https://openai.com/pricing",
                "from_date": "20240101",
                "to_date": "20241231",
                "status_filter": "200",
                "collapse": "timestamp:8",
                "match_type": "prefix",
                "limit": 10,
            }
        )
        self.assertEqual(cfg_camel, cfg_snake)
        self.assertEqual(cfg_camel.url, "https://openai.com/pricing")
        self.assertEqual(cfg_camel.from_date, "20240101")
        self.assertEqual(cfg_camel.to_date, "20241231")

    def test_missing_url_raises_for_wayback_modes(self) -> None:
        for mode in ("wayback_snapshots", "wayback_diff_extract"):
            with self.assertRaises(ValueError):
                parse_actor_input({"mode": mode})

    def test_missing_query_raises_for_catalog_mode(self) -> None:
        with self.assertRaises(ValueError):
            parse_actor_input({"mode": "archive_catalog_search"})

    def test_invalid_mode_dates_and_bounds(self) -> None:
        with self.assertRaises(ValueError):
            parse_actor_input({"mode": "unknown_mode", "url": "https://example.com"})
        with self.assertRaises(ValueError):
            parse_actor_input(
                {
                    "mode": "wayback_snapshots",
                    "url": "https://example.com",
                    "fromDate": "20250101",
                    "toDate": "20240101",
                }
            )
        with self.assertRaises(ValueError):
            parse_actor_input(
                {
                    "mode": "wayback_snapshots",
                    "url": "https://example.com",
                    "fromDate": "bad-date",
                }
            )
        with self.assertRaises(ValueError):
            parse_actor_input(
                {
                    "mode": "archive_catalog_search",
                    "query": "ai",
                    "yearFrom": 2025,
                    "yearTo": 2020,
                }
            )
        with self.assertRaises(ValueError):
            parse_actor_input(
                {
                    "mode": "wayback_snapshots",
                    "url": "https://example.com",
                    "limit": 9999,
                }
            )

    def test_timestamp_helpers(self) -> None:
        self.assertEqual(normalize_wayback_timestamp("2024-03-15T14:22:10Z"), "20240315142210")
        self.assertEqual(wayback_timestamp_to_iso("20240315142210"), "2024-03-15T14:22:10Z")
        self.assertEqual(wayback_timestamp_to_iso("20240315"), "2024-03-15T00:00:00Z")
        self.assertEqual(
            build_wayback_url("20240315142210", "https://example.com", raw=True),
            "https://web.archive.org/web/20240315142210id_/https://example.com",
        )

    def test_nullable_and_empty_optional_fields_from_apify_ui(self) -> None:
        cfg = parse_actor_input(
            {
                "mode": "wayback_snapshots",
                "url": "https://example.com",
                "fromDate": None,
                "toDate": "",
                "statusFilter": None,
                "limit": "",
                "yearFrom": "",
                "yearTo": None,
                "includeTextPreview": None,
            }
        )
        self.assertEqual(cfg.status_filter, "200")
        self.assertEqual(cfg.limit, 25)
        self.assertIsNone(cfg.year_from)
        self.assertTrue(cfg.include_text_preview)


class HtmlExtractionAndDiffTests(unittest.TestCase):
    def test_extract_strips_scripts_styles_and_wayback_toolbar(self) -> None:
        html = """
        <!doctype html>
        <html>
          <head>
            <title>Acme Pricing</title>
            <meta name="description" content="Simple transparent pricing." />
            <link rel="canonical" href="https://acme.test/pricing" />
            <style>.hidden { display: none; }</style>
          </head>
          <body>
            <div id="wm-ipp-base">Wayback Machine Toolbar Noise 2024</div>
            <script>console.log("ignore me");</script>
            <h1>Pricing Plans</h1>
            <h2>Pro Plan</h2>
            <p>Starts at $29 per month.</p>
            <noscript>Enable JavaScript</noscript>
          </body>
        </html>
        """
        page = extract_page_content(html)
        self.assertEqual(page.title, "Acme Pricing")
        self.assertEqual(page.meta_description, "Simple transparent pricing.")
        self.assertEqual(page.canonical_url, "https://acme.test/pricing")
        self.assertEqual(
            page.headings,
            [
                {"level": "h1", "text": "Pricing Plans"},
                {"level": "h2", "text": "Pro Plan"},
            ],
        )
        self.assertNotIn("Wayback Machine Toolbar", page.text)
        self.assertNotIn("ignore me", page.text)
        self.assertNotIn("display: none", page.text)
        self.assertIn("Starts at $29 per month.", page.lines)
        self.assertGreater(page.word_count, 5)

    def test_diff_identical_pages_reports_no_change(self) -> None:
        html = "<html><head><title>Same</title></head><body><h1>Header</h1><p>Line one.</p></body></html>"
        page_a = extract_page_content(html)
        page_b = extract_page_content(html)
        diff = compute_page_diff(page_a, page_b)
        self.assertFalse(diff["changed"])
        self.assertEqual(diff["diffRatio"], 0.0)
        self.assertEqual(diff["similarityRatio"], 1.0)
        self.assertEqual(diff["wordDelta"], 0)
        self.assertEqual(diff["addedLineCount"], 0)
        self.assertEqual(diff["removedLineCount"], 0)

    def test_diff_empty_pages_no_zero_division(self) -> None:
        empty = extract_page_content("")
        populated = extract_page_content("<html><body><p>Hello world</p></body></html>")

        both_empty = compute_page_diff(empty, empty)
        self.assertFalse(both_empty["changed"])
        self.assertEqual(both_empty["wordDeltaPct"], 0.0)
        self.assertEqual(both_empty["diffRatio"], 0.0)

        empty_to_full = compute_page_diff(empty, populated)
        self.assertTrue(empty_to_full["changed"])
        self.assertIsNone(empty_to_full["wordDeltaPct"])
        self.assertEqual(empty_to_full["wordDelta"], 2)
        self.assertEqual(empty_to_full["addedLineCount"], 1)

    def test_diff_truncation_preserves_exact_total_counts(self) -> None:
        before_html = "<html><body>" + "".join(f"<p>Old line {i}</p>" for i in range(30)) + "</body></html>"
        after_html = "<html><body>" + "".join(f"<p>New line {i}</p>" for i in range(30)) + "</body></html>"
        diff = compute_page_diff(
            extract_page_content(before_html),
            extract_page_content(after_html),
            max_diff_lines=10,
        )
        self.assertTrue(diff["diffTruncated"])
        self.assertEqual(diff["addedLineCount"], 30)
        self.assertEqual(diff["removedLineCount"], 30)
        self.assertEqual(len(diff["addedLines"]), 10)
        self.assertEqual(len(diff["removedLines"]), 10)


class AsyncActorModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_mode1_wayback_snapshots_and_empty_handling(self) -> None:
        cdx_payload = [
            ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"],
            [
                "com,openai)/pricing",
                "20240201101500",
                "https://openai.com/pricing",
                "text/html",
                "200",
                "AAA111",
                "42100",
            ],
            [
                "com,openai)/pricing",
                "20240915183045",
                "https://openai.com/pricing",
                "text/html",
                "200",
                "BBB222",
                "51800",
            ],
        ]

        transport = MockTransport(
            lambda _m, _u, _p: HttpResponse(200, json.dumps(cdx_payload))
        )
        client = InternetArchiveClient(request_fn=transport, sleep_fn=_noop_sleep)

        result = await execute_run(
            {
                "mode": "wayback_snapshots",
                "url": "https://openai.com/pricing",
                "fromDate": "20240101",
                "toDate": "20241231",
                "statusFilter": "200",
                "collapse": "digest",
                "matchType": "exact",
                "limit": 20,
            },
            client=client,
        )

        self.assertEqual(len(result["items"]), 2)
        first = result["items"][0]
        self.assertEqual(first["timestamp"], "20240201101500")
        self.assertEqual(first["isoDate"], "2024-02-01T10:15:00Z")
        self.assertEqual(first["statusCode"], 200)
        self.assertEqual(first["lengthBytes"], 42100)
        self.assertIn("20240201101500id_", first["rawArchiveUrl"])
        self.assertEqual(
            result["events"],
            [
                {"eventName": "actor-start", "count": 1},
                {"eventName": "snapshot-item", "count": 2},
            ],
        )

        # Verify CDX query params sent
        method, url, params = transport.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, WAYBACK_CDX_URL)
        param_dict = dict(params)
        self.assertEqual(param_dict["filter"], "statuscode:200")
        self.assertEqual(param_dict["collapse"], "digest")
        self.assertEqual(param_dict["from"], "20240101")
        self.assertEqual(param_dict["to"], "20241231")

        # Empty CDX response
        empty_transport = MockTransport(lambda _m, _u, _p: HttpResponse(200, "[]"))
        empty_client = InternetArchiveClient(request_fn=empty_transport, sleep_fn=_noop_sleep)
        empty_result = await execute_run(
            {"mode": "wayback_snapshots", "url": "https://no-captures.example"},
            client=empty_client,
        )
        self.assertEqual(empty_result["items"], [])
        self.assertEqual(empty_result["events"], [{"eventName": "actor-start", "count": 1}])

    async def test_mode2_wayback_diff_auto_range_discovery(self) -> None:
        cdx_payload = [
            ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"],
            ["com,saas)/pricing", "20240110080000", "https://saas.example/pricing", "text/html", "200", "D1", "1200"],
            ["com,saas)/pricing", "20240615120000", "https://saas.example/pricing", "text/html", "200", "D2", "1300"],
            ["com,saas)/pricing", "20241120160000", "https://saas.example/pricing", "text/html", "200", "D3", "1500"],
        ]
        html_before = """
        <html><head><title>SaaS Pricing 2024</title></head>
        <body><h1>Pricing</h1><h2>Starter</h2><p>$19/month</p></body></html>
        """
        html_after = """
        <html><head><title>SaaS Pricing Updated</title></head>
        <body><h1>Pricing</h1><h2>Starter</h2><p>$29/month</p><h2>Enterprise AI</h2><p>Custom pricing</p></body></html>
        """

        def handler(_method: str, url: str, _params: Sequence[tuple[str, str]]) -> HttpResponse:
            if url == WAYBACK_CDX_URL:
                return HttpResponse(200, json.dumps(cdx_payload))
            if "20240110080000id_" in url:
                return HttpResponse(200, html_before)
            if "20241120160000id_" in url:
                return HttpResponse(200, html_after)
            return HttpResponse(404, "Not found")

        transport = MockTransport(handler)
        client = InternetArchiveClient(request_fn=transport, sleep_fn=_noop_sleep)

        result = await execute_run(
            {
                "mode": "wayback_diff_extract",
                "url": "https://saas.example/pricing",
                "fromDate": "20240101",
                "includeTextPreview": True,
            },
            client=client,
        )

        self.assertEqual(len(result["items"]), 1)
        report = result["items"][0]
        self.assertEqual(report["status"], "completed")
        self.assertTrue(report["changed"])
        self.assertTrue(report["titleChanged"])
        self.assertEqual(report["fromTimestamp"], "20240110080000")
        self.assertEqual(report["toTimestamp"], "20241120160000")
        self.assertIn("$29/month", report["addedLines"])
        self.assertIn("$19/month", report["removedLines"])
        self.assertIn("H2: Enterprise AI", report["headingsAdded"])
        self.assertGreater(report["diffRatio"], 0.0)
        self.assertIn("textPreviewBefore", report)
        self.assertIn("textPreviewAfter", report)
        self.assertEqual(
            result["events"],
            [
                {"eventName": "actor-start", "count": 1},
                {"eventName": "diff-analysis", "count": 1},
            ],
        )

    async def test_mode2_wayback_diff_explicit_timestamps_skips_cdx(self) -> None:
        html_a = "<html><head><title>Terms v1</title></head><body><h1>Terms</h1><p>Arbitration opt-out: 30 days.</p></body></html>"
        html_b = "<html><head><title>Terms v2</title></head><body><h1>Terms</h1><p>Arbitration opt-out: 60 days.</p></body></html>"

        def handler(_m: str, url: str, _p: Sequence[tuple[str, str]]) -> HttpResponse:
            if "20230101000000id_" in url:
                return HttpResponse(200, html_a)
            if "20240101000000id_" in url:
                return HttpResponse(200, html_b)
            raise AssertionError(f"Unexpected URL fetched: {url}")

        transport = MockTransport(handler)
        client = InternetArchiveClient(request_fn=transport, sleep_fn=_noop_sleep)

        result = await execute_run(
            {
                "mode": "wayback_diff_extract",
                "url": "https://legal.example/terms",
                "fromTimestamp": "20230101000000",
                "toTimestamp": "20240101000000",
                "includeTextPreview": False,
            },
            client=client,
        )
        self.assertEqual(len(transport.calls), 2)
        report = result["items"][0]
        self.assertEqual(report["status"], "completed")
        self.assertTrue(report["changed"])
        self.assertNotIn("textPreviewBefore", report)
        self.assertIn("Arbitration opt-out: 60 days.", report["addedLines"])
        self.assertIn("Arbitration opt-out: 30 days.", report["removedLines"])

    async def test_mode2_wayback_diff_insufficient_snapshots(self) -> None:
        single_cdx = [
            ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"],
            ["com,one)/page", "20240501000000", "https://one.example/page", "text/html", "200", "D1", "500"],
        ]
        transport = MockTransport(lambda _m, _u, _p: HttpResponse(200, json.dumps(single_cdx)))
        client = InternetArchiveClient(request_fn=transport, sleep_fn=_noop_sleep)

        result = await execute_run(
            {"mode": "wayback_diff_extract", "url": "https://one.example/page"},
            client=client,
        )
        report = result["items"][0]
        self.assertEqual(report["status"], "insufficient_snapshots")
        self.assertFalse(report["changed"])
        self.assertEqual(report["availableSnapshotCount"], 1)
        # Should NOT bill diff-analysis when diff couldn't run
        self.assertEqual(result["events"], [{"eventName": "actor-start", "count": 1}])

    async def test_mode3_archive_catalog_search(self) -> None:
        search_payload = {
            "response": {
                "numFound": 142,
                "start": 0,
                "docs": [
                    {
                        "identifier": "ai-benchmark-corpus-2024",
                        "title": "Open AI Benchmark Corpus 2024",
                        "description": ["Curated open dataset for NLP evaluation."],
                        "creator": ["Open Research Lab", "Community Contributors"],
                        "date": "2024-06-01T00:00:00Z",
                        "year": 2024,
                        "mediatype": "data",
                        "downloads": 18420,
                        "language": ["eng", "fre"],
                        "subject": ["machine learning", "datasets"],
                        "collection": "opensource_data",
                        "item_size": 987654321,
                        "avg_rating": 4.8,
                        "num_reviews": 12,
                    }
                ],
            }
        }
        transport = MockTransport(
            lambda _m, _u, _p: HttpResponse(200, json.dumps(search_payload))
        )
        client = InternetArchiveClient(request_fn=transport, sleep_fn=_noop_sleep)

        result = await execute_run(
            {
                "mode": "archive_catalog_search",
                "query": "benchmark corpus",
                "mediatype": "data",
                "yearFrom": 2022,
                "yearTo": 2025,
                "language": "eng",
                "sort": "downloads desc",
                "limit": 15,
            },
            client=client,
        )

        self.assertEqual(result["summary"]["totalFound"], 142)
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["identifier"], "ai-benchmark-corpus-2024")
        self.assertEqual(item["creator"], "Open Research Lab")
        self.assertEqual(item["language"], "eng, fre")
        self.assertEqual(
            item["detailUrl"], "https://archive.org/details/ai-benchmark-corpus-2024"
        )
        self.assertEqual(
            item["downloadUrl"], "https://archive.org/download/ai-benchmark-corpus-2024"
        )
        self.assertEqual(
            result["events"],
            [
                {"eventName": "actor-start", "count": 1},
                {"eventName": "catalog-item", "count": 1},
            ],
        )

        # Verify Lucene query construction
        _, url, params = transport.calls[0]
        self.assertEqual(url, ARCHIVE_SEARCH_URL)
        q_val = dict(params)["q"]
        self.assertIn("(benchmark corpus)", q_val)
        self.assertIn("mediatype:data", q_val)
        self.assertIn("year:[2022 TO 2025]", q_val)
        self.assertIn('language:("eng")', q_val)

    async def test_polite_retries_on_429_and_503_but_not_404(self) -> None:
        attempts = {"count": 0}

        def flaky_handler(_m: str, _u: str, _p: Sequence[tuple[str, str]]) -> HttpResponse:
            attempts["count"] += 1
            if attempts["count"] == 1:
                return HttpResponse(429, "Rate limited", headers={"Retry-After": "0.1"})
            if attempts["count"] == 2:
                return HttpResponse(503, "Service temporarily unavailable")
            return HttpResponse(200, "[]")

        sleep_calls: list[float] = []

        async def record_sleep(delay: float) -> None:
            sleep_calls.append(delay)

        client = InternetArchiveClient(
            max_retries=3,
            base_backoff_seconds=0.5,
            request_fn=MockTransport(flaky_handler),
            sleep_fn=record_sleep,
        )
        result = await execute_run(
            {"mode": "wayback_snapshots", "url": "https://retry.example"},
            client=client,
        )
        self.assertEqual(result["items"], [])
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(sleep_calls, [0.1, 1.0])

        # 404 should fail immediately without retrying
        not_found_calls = {"count": 0}

        def not_found_handler(_m: str, _u: str, _p: Sequence[tuple[str, str]]) -> HttpResponse:
            not_found_calls["count"] += 1
            return HttpResponse(404, "Missing")

        nf_client = InternetArchiveClient(
            max_retries=3,
            request_fn=MockTransport(not_found_handler),
            sleep_fn=_noop_sleep,
        )
        with self.assertRaises(ArchiveClientError) as ctx:
            await execute_run(
                {"mode": "wayback_snapshots", "url": "https://missing.example"},
                client=nf_client,
            )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(not_found_calls["count"], 1)


class ApifySchemaAndRepoIntegrityTests(unittest.TestCase):
    def test_actor_json_valid(self) -> None:
        actor_cfg = json.loads((REPO_ROOT / ".actor" / "actor.json").read_text("utf-8"))
        self.assertEqual(actor_cfg["actorSpecification"], 1)
        self.assertEqual(actor_cfg["name"], "internet-archive-mcp-actor")
        self.assertEqual(actor_cfg["input"], "./input_schema.json")
        self.assertEqual(actor_cfg["dockerfile"], "../Dockerfile")
        self.assertEqual(actor_cfg["storages"]["dataset"], "./dataset_schema.json")

    def test_input_schema_matches_code_enums(self) -> None:
        schema = json.loads((REPO_ROOT / ".actor" / "input_schema.json").read_text("utf-8"))
        self.assertEqual(schema["schemaVersion"], 1)
        props = schema["properties"]
        self.assertEqual(tuple(props["mode"]["enum"]), VALID_MODES)
        self.assertEqual(tuple(props["collapse"]["enum"]), VALID_COLLAPSE)
        self.assertEqual(tuple(props["matchType"]["enum"]), VALID_MATCH_TYPES)
        self.assertEqual(tuple(props["mediatype"]["enum"]), VALID_MEDIATYPES)
        self.assertEqual(tuple(props["sort"]["enum"]), VALID_SORTS)

    def test_dataset_schema_and_ppe_manifest_valid(self) -> None:
        dataset_schema = json.loads(
            (REPO_ROOT / ".actor" / "dataset_schema.json").read_text("utf-8")
        )
        self.assertEqual(dataset_schema["actorSpecification"], 1)
        for view_name in ("overview", "wayback_snapshots", "wayback_diff", "archive_catalog"):
            self.assertIn(view_name, dataset_schema["views"])

        ppe = json.loads(
            (REPO_ROOT / ".actor" / "pay_per_event.json").read_text("utf-8")
        )
        self.assertEqual(ppe["pricingModel"], "PAY_PER_EVENT")
        self.assertEqual(set(ppe["events"].keys()), set(PPE_EVENTS))

    def test_dockerfile_and_requirements_present(self) -> None:
        dockerfile = (REPO_ROOT / "Dockerfile").read_text("utf-8")
        self.assertIn("FROM apify/actor-python:3.12", dockerfile)
        self.assertIn('CMD ["python3", "-m", "src"]', dockerfile)

        reqs = (REPO_ROOT / "requirements.txt").read_text("utf-8")
        for pkg in ("apify>=2.0.0", "httpx>=0.27.0", "beautifulsoup4>=4.12.0", "pydantic>=2.7.0"):
            self.assertIn(pkg, reqs)


if __name__ == "__main__":
    unittest.main()
