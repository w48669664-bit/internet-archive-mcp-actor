# Internet Archive & Wayback Machine Intelligence Actor (MCP-Ready)

**Give AI agents, market researchers, OSINT analysts, and compliance teams structured access to web history and the Internet Archive — powered by 100% official public APIs.**

[![Apify Actor](https://img.shields.io/badge/Apify-Store%20Actor-00C2FF)](https://apify.com)
[![MCP Ready](https://img.shields.io/badge/MCP-Claude%20%26%20Cursor%20Ready-6E56CF)](https://mcp.apify.com)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)](https://www.python.org)

---

## Why Use This Actor?

Most web scrapers only see a page *today*. **Internet Archive & Wayback Machine Intelligence** unlocks decades of verifiable web history and millions of open datasets, books, papers, and software archives in clean, LLM-ready JSON — with zero CAPTCHAs, zero browser overhead, and zero anti-bot fragility.

### Three Focused Intelligence Modes

| Mode | Official Public Endpoint | Killer Use Cases |
| :--- | :--- | :--- |
| **`wayback_snapshots`** | `web.archive.org/cdx/search/cdx` | Build snapshot timelines, audit domain history, filter by HTTP status & content hash (`digest`), discover historical URLs across subdomains. |
| **`wayback_diff_extract`** | `web.archive.org/web/{ts}id_/{url}` | **Competitor pricing, ToS, privacy policy & landing-page change monitoring.** Automatically selects earliest vs. latest snapshots (or exact timestamps), strips Wayback toolbar/scripts, and outputs clean readable text, heading diffs, word delta, added/removed lines, and a diff ratio. |
| **`archive_catalog_search`** | `archive.org/advancedsearch.php` | Search millions of books, open datasets, research papers, software packages, audio, and video with mediatype, year range, language, and popularity filters — returning direct detail, download, and metadata URLs. |

---

## Quick Input & Output Examples

### 1. Wayback Machine Snapshots (`wayback_snapshots`)

**Input:**
```json
{
  "mode": "wayback_snapshots",
  "url": "https://openai.com/pricing",
  "fromDate": "20240101",
  "toDate": "20241231",
  "statusFilter": "200",
  "collapse": "digest",
  "matchType": "exact",
  "limit": 25
}
```

**Sample Dataset Record:**
```json
{
  "mode": "wayback_snapshots",
  "recordType": "snapshot",
  "timestamp": "20240513182011",
  "isoDate": "2024-05-13T18:20:11Z",
  "originalUrl": "https://openai.com/pricing",
  "statusCode": 200,
  "mimeType": "text/html",
  "lengthBytes": 48210,
  "digest": "X7Y9Z...",
  "archiveUrl": "https://web.archive.org/web/20240513182011/https://openai.com/pricing",
  "rawArchiveUrl": "https://web.archive.org/web/20240513182011id_/https://openai.com/pricing"
}
```

### 2. Historical Web Page Diff & Change Extract (`wayback_diff_extract`)

**Input (auto-picks earliest vs. latest snapshot in range, or pass explicit `fromTimestamp` / `toTimestamp`):**
```json
{
  "mode": "wayback_diff_extract",
  "url": "https://stripe.com/pricing",
  "fromDate": "20240101",
  "toDate": "20250101",
  "maxDiffLines": 100,
  "includeTextPreview": true
}
```

**Sample Dataset Record:**
```json
{
  "mode": "wayback_diff_extract",
  "recordType": "diff_report",
  "status": "completed",
  "url": "https://stripe.com/pricing",
  "fromIsoDate": "2024-01-04T09:12:44Z",
  "toIsoDate": "2024-12-28T16:40:02Z",
  "changed": true,
  "similarityRatio": 0.7824,
  "diffRatio": 0.2176,
  "wordCountBefore": 1140,
  "wordCountAfter": 1295,
  "wordDelta": 155,
  "wordDeltaPct": 13.6,
  "addedLineCount": 24,
  "removedLineCount": 14,
  "headingsAdded": ["H2: Usage-Based Billing"],
  "headingsRemoved": [],
  "summary": "Moderate changes detected (diff ratio 21.8%): +24 / -14 lines, word count 1140 -> 1295 (+155 words)."
}
```

### 3. Internet Archive Catalog Search (`archive_catalog_search`)

**Input:**
```json
{
  "mode": "archive_catalog_search",
  "query": "artificial intelligence dataset",
  "mediatype": "data",
  "yearFrom": 2022,
  "yearTo": 2026,
  "language": "eng",
  "sort": "downloads desc",
  "limit": 20
}
```

**Sample Dataset Record:**
```json
{
  "mode": "archive_catalog_search",
  "recordType": "catalog_item",
  "identifier": "open-ai-benchmark-corpus-2024",
  "title": "Open AI Benchmark Corpus 2024",
  "creator": "Open Research Lab",
  "mediatype": "data",
  "year": 2024,
  "downloads": 18420,
  "language": "eng",
  "detailUrl": "https://archive.org/details/open-ai-benchmark-corpus-2024",
  "downloadUrl": "https://archive.org/download/open-ai-benchmark-corpus-2024",
  "metadataUrl": "https://archive.org/metadata/open-ai-benchmark-corpus-2024"
}
```

---

## Native MCP Integration (Claude Desktop, Cursor, Windsurf, AI Agents)

Because this Actor uses a clean, strongly typed Apify Input Schema with concise LLM-friendly output summaries, it works out of the box as a **Model Context Protocol (MCP) tool** through Apify's official MCP server (`@apify/actors-mcp-server`).

### Claude Desktop / Cursor MCP Config

Add the following to your `claude_desktop_config.json` or `.cursor/mcp.json` (replace `<YOUR_APIFY_TOKEN>` with your Apify API token):

```json
{
  "mcpServers": {
    "internet-archive-intelligence": {
      "command": "npx",
      "args": [
        "-y",
        "@apify/actors-mcp-server",
        "--actors",
        "tangible_flatfish/internet-archive-mcp-actor"
      ],
      "env": {
        "APIFY_TOKEN": "<YOUR_APIFY_TOKEN>"
      }
    }
  }
}
```

Or connect via Apify Hosted Remote MCP URL:
```text
https://mcp.apify.com/?actors=tangible_flatfish/internet-archive-mcp-actor
```

**Example AI Agent Prompts:**
- *"Check how `https://openai.com/pricing` changed between Jan 2024 and Dec 2024 using `wayback_diff_extract` and summarize pricing tier additions."*
- *"List the last 15 unique Wayback Machine captures for `https://anthropic.com/legal/privacy` in 2024."*
- *"Search the Internet Archive for open datasets about climate modeling published since 2021 sorted by downloads."*

---

## Transparent Pay-Per-Event (PPE) Pricing

Designed for high-frequency AI agent calls and predictable research budgets (see `.actor/pay_per_event.json`):

| Event Name | Suggested Price (USD) | Charged When |
| :--- | ---: | :--- |
| `actor-start` | `$0.005` | Once per Actor run |
| `snapshot-item` | `$0.0005` | Per Wayback CDX snapshot record returned (`$0.50` / 1,000) |
| `diff-analysis` | `$0.010` | Per completed two-snapshot Wayback text extraction & diff |
| `catalog-item` | `$0.0005` | Per Internet Archive catalog item returned (`$0.50` / 1,000) |

**Typical Run Cost:**
- **1 competitor pricing diff:** `$0.015`
- **25 Wayback snapshots:** `$0.0175`
- **50 Archive.org catalog items:** `$0.030`

---

## Ethical & Lawful Data Sourcing

- **100% Official Public APIs:** Queries only the public Wayback Machine CDX API, public Wayback raw archive captures (`id_`), and the public Internet Archive Advanced Search API.
- **Zero CAPTCHA / Zero Auth Bypass:** No login walls, no private data, no headless browser bloat.
- **Polite Client Design:** Identifies itself clearly via `User-Agent`, respects `Retry-After` headers on HTTP 429, and uses bounded exponential backoff on transient 5xx responses.

---

## Local Development & Testing

Run the full unit test suite locally (zero network access needed):

```bash
python3 -m unittest discover -s tests -v
```

Run the Actor locally in CLI mode (works with or without the Apify SDK installed):

```bash
python3 -m src --local \
  --mode wayback_snapshots \
  --url https://example.com \
  --from-date 20240101 \
  --limit 5
```

Or with a JSON input payload:

```bash
python3 -m src --local --input '{"mode":"archive_catalog_search","query":"python programming","mediatype":"texts","limit":5}'
```
