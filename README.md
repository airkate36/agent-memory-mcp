# agent-memory-mcp

[![Tests](https://github.com/airkate36/agent-memory-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/airkate36/agent-memory-mcp/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python >= 3.10](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![MCP: stdio](https://img.shields.io/badge/MCP-stdio-6b46c1.svg)](https://modelcontextprotocol.io)
[![agent-memory-mcp MCP server](https://glama.ai/mcp/servers/airkate36/agent-memory-mcp/badges/score.svg)](https://glama.ai/mcp/servers/airkate36/agent-memory-mcp)

English | [简体中文](README.zh-CN.md)

A local-first, dependency-free **three-layer memory server** for AI assistants, exposed over
**MCP stdio**. It gives an agent a private memory that can be searched, corrected, superseded, and
audited — all inside SQLite and plain Markdown files on your own machine.

- Pure Python standard library (`sqlite3`, `json`, `pathlib`, …), Python ≥ 3.10, **zero third-party runtime dependencies**.
- JSON-RPC over stdin/stdout, protocol `2024-11-05`, server name `agent-memory-mcp`.
- **12 MCP tools**: 6 impression tools + 6 episode tools.
- Messages are stored verbatim; sensitive numbers/keys are masked before impressions and episodes are written.
- No network code, no telemetry, no cloud, no vector database.

> If you need a hosted, multi-user memory platform or semantic vector search, this is not that.
> It is a deliberately small, inspectable memory layer for one person and their local agents.

## Glama listing

This server is listed on [Glama](https://glama.ai/mcp/servers/airkate36/agent-memory-mcp).
The listing lets you browse its tools and quality score, and you can test the server online with
the [MCP Inspector](https://glama.ai/mcp/inspector) before installing it locally.

## Why another memory server?

Most "agent memory" layers collapse everything into one store. This project keeps **three
independent sources of truth**:

| Layer | Source of truth | What it is |
| --- | --- | --- |
| Conversation | `messages` table in SQLite | Verbatim chat turns. Stored exactly as given (no masking, no splitting). Available through the library API `store.add_message()` / `store.recent_messages()`, **not** exposed as MCP tools. |
| Impressions | `impressions` table in SQLite | Atomic facts and conclusions, one fact per row, ≤ 40 characters. Deduplication, masking, splitting, importance, hit counts, and supersede chains live here. |
| Episodes | `episodes/*.md` | Long-form conclusions, retrospectives and lessons. Plain Markdown files, filename = id, simple front matter. Human-readable and searchable. |

All three layers are **sources of truth**; they do not derive from each other. The append-only
event log (`events.jsonl`) records changes for auditability.

The MCP surface intentionally covers **impressions (6 tools) and episodes (6 tools)** only. A
host application that wants to record the raw conversation can call the library API directly
(`store.add_message(...)` / `store.recent_messages(...)`) or use the `messages` table.

## How it works

```mermaid
flowchart LR
    Client["MCP client<br/>Claude Code · Codex · custom agent"] -->|"JSON-RPC / stdio<br/>12 tools"| Server["agent-memory-mcp"]
    Server --> DB[("memory.db<br/>messages + impressions")]
    Server --> Episodes["episodes/*.md"]
    Server --> Events["events.jsonl<br/>append-only audit log"]
    Client -.->|"host API"| Store["store.add_message()<br/>store.recent_messages()"]
    Store -.-> DB
```

- **Read by default**: MCP tools only see memories owned by `operator`. Set
  `AGENT_MEMORY_READ_AGENT=1` to allow reading other owners too.
- **Writes from MCP/CLI** are always owned by `operator`. Other owners can be written through the
  Python API, which is useful for keeping an assistant's own memories separate from human-curated ones.
- **Masking before storage**: card numbers (Luhn), ID-like strings, API keys (`sk-…`), private-key
  blocks, and password/verification-code patterns are replaced with placeholders such as
  `《已隐去：卡号》`. Episodes edited by hand are masked again on read/search output.
- **Optional FTS5**: if SQLite FTS5 is available, BM25 contributes a bounded boost; otherwise the
  server silently falls back to bigram + keyword matching.

## Quick start

Requirements: **Python ≥ 3.10**. No other packages are required.

### Install from source

```bash
git clone https://github.com/airkate36/agent-memory-mcp.git
cd agent-memory-mcp
python -m pip install .
agent-memory-mcp --selftest
```

Or run without installing:

```bash
python -m agent_memory_mcp --selftest
python -m agent_memory_mcp
```

### Try the CLI

```bash
python -m agent_memory_mcp add "用户偏好喝乌龙茶，不加糖。" --keywords "乌龙茶,偏好"
python -m agent_memory_mcp search "乌龙茶" --limit 3
python -m agent_memory_mcp episode save demo-episode \
  --title "部署复盘" --body "先验证备份，再迁移数据库。"
python -m agent_memory_mcp episode read demo-episode
python -m agent_memory_mcp episode search "备份"
python -m agent_memory_mcp events --limit 20
```

Data is stored under `~/.agent-memory-mcp/` by default (Windows:
`%USERPROFILE%\.agent-memory-mcp`):

```text
~/.agent-memory-mcp/
├── memory.db          # messages + impressions
├── events.jsonl       # append-only events (>4 MiB rotates to events-YYYYMM.jsonl)
├── episodes/          # Markdown episodes
└── synonyms.json      # optional custom synonym groups
```

Override the directory with `AGENT_MEMORY_HOME`; it is read on every call.

## Connect an MCP client

The server uses stdin/stdout for JSON-RPC and writes logs/errors to stderr. No port is opened.

### Claude Code

```bash
claude mcp add agent-memory-mcp -- agent-memory-mcp
# with a custom data directory:
claude mcp add agent-memory-mcp -e AGENT_MEMORY_HOME=~/.agent-memory-mcp -- agent-memory-mcp
```

### Codex CLI

```bash
codex mcp add agent-memory-mcp -- agent-memory-mcp
```

### Generic `mcp.json` (also in [`examples/mcp.json`](examples/mcp.json))

```json
{
  "mcpServers": {
    "agent-memory-mcp": {
      "command": "agent-memory-mcp",
      "args": [],
      "env": {
        "AGENT_MEMORY_HOME": "~/.agent-memory-mcp"
      }
    }
  }
}
```

Without `pip install`, use your Python interpreter with `args: ["-m", "agent_memory_mcp"]` and add
the repository root to `PYTHONPATH` (or start in the repository directory). The key under
`mcpServers` is client-chosen; `serverInfo.name` returned by `initialize` is always
`agent-memory-mcp`.

### Environment variables

| Variable | Values | Purpose |
| --- | --- | --- |
| `AGENT_MEMORY_HOME` | directory path | Data directory; defaults to `~/.agent-memory-mcp`. Read on every call. |
| `AGENT_MEMORY_READ_AGENT` | `1` / `true` / `yes` / `on` | Open the read gate: allow reading memories/episodes owned by other owners (e.g. `agent`). Default: closed, `operator` only. |
| `AGENT_MEMORY_QUIET` | `1` / `on` / `true` / `yes` (quiet); `all` (show all duplicate reports) | Controls optional stderr warnings. |

## MCP tools

**Impressions (6)**

| Tool | Key arguments | Behavior |
| --- | --- | --- |
| `memory_search` | `query` (required), `limit` (default 3, 1–20) | Search active, readable memories; returns `#id`, score, text and keywords; increments `hits`. |
| `memory_read` | `id` | Read one full memory card: text, keywords, owner, status, hits, supersede pointer. |
| `memory_remember` | `text` (required), `keywords` (comma-separated or array), `importance` (0.05–1, default 0.8) | Mask → split → deduplicate → insert. Long text is split into at most 3 rows (≤40 chars each); overflow is reported, not silently dropped. |
| `memory_forget` | `id`, `reason` (optional) | Soft delete: mark `archived`; text stays for audit but is no longer recalled. |
| `memory_supersede` | `old_id`, `text`, `keywords`, `importance` | Insert a new memory and mark the old one `superseded`, with `superseded_by` pointing to the new id. Old must be `active`/`faded`; duplicate new text leaves old unchanged; failure rolls back. |
| `memory_list_events` | `limit` (default 20, 1–200), `kind`, `id` | Recent audit events (including episode saves, supersedes and archives); text/title/from/to are masked on output and before writing to `events.jsonl`. |

`min_score` (default 0.5) exists for evaluation/debugging and is intentionally not part of the
public tool schema.

**Episodes (6)**

| Tool | Key arguments | Behavior |
| --- | --- | --- |
| `episode_save` | `title` (required), `body` (required), `id`, `keywords`, `lesson` | Write or overwrite `episodes/<id>.md`; without `id` generates `ep-<date>-<time>-<slug>`. Masks title/body/lesson/keywords before writing. |
| `episode_read` | `id` | Return metadata and body, including a `状态` line (`active` / `archived` / `superseded`, with `被替代为 <new_id>` when superseded); archived and superseded episodes stay readable and traceable. Masks fields on read, including manually edited Markdown. |
| `episode_search` | `query` (required), `limit` (default 5, 1–20) | Bigram search over title + body + lesson of **active** episodes only; returns score, 120-char snippet, lesson (all masked). |
| `episode_list` | `status` (default `active`; `active` / `archived` / `superseded` / `all`), `limit` (default 20, 1–100) | List readable episodes as `编号 \| 标题 \| 时间 \| 归属 \| 状态`; respects the owner read gate. |
| `episode_forget` | `id` (required), `reason` (optional) | Soft archive: mark an `active` episode `archived` with `archive_reason`; body and file are kept, it is no longer searched. Already archived/superseded episodes return a hint. Respects the owner read gate. |
| `episode_supersede` | `old_id`, `body` (required), `title`, `keywords`, `lesson`, `importance` | Create a new episode (new id, owned by `operator`, `active`) and mark the old one `superseded` with `superseded_by`/`superseded_at`. `title`, `keywords`, `lesson`, `importance` are inherited from the old episode when omitted; the old must be `active` and readable. Logs a `supersede` event with both ids; on failure the new file is rolled back and the old stays `active`. |

Protocol behavior: `initialize`, `notifications/initialized`, `ping`, `tools/list`,
`tools/call`; notifications without `id` get no response. Invalid JSON returns `-32700`; a valid
non-object returns `-32600`; unknown methods `-32601`; unknown tool/bad arguments `-32602`; tool
exceptions return a normal response with `result.isError: true` while the server keeps serving.
`--selftest` runs a full handshake + tool + bad-input sequence in a temporary directory and
removes it afterwards.

## Privacy and access boundaries

- **No network**: no HTTP calls, telemetry, or downloads. Data lives only in `AGENT_MEMORY_HOME`
  and logs go to stderr.
- **Read gate**: MCP returns only `owner == "operator"` impressions and episodes by default;
  `memory_search`, `memory_read`, `memory_supersede`, `memory_forget`, `episode_read` and
  `episode_search`, `episode_list`, `episode_forget` and `episode_supersede` all respect it.
  `AGENT_MEMORY_READ_AGENT=1` opens it. `memory_list_events` is not owner-filtered (event stream
  is visible as a whole).
- **Write ownership**: MCP and CLI writes to `impressions` and `episodes` always use
  `owner = "operator"`. Other owners are available only through the library API
  (`api.remember(owner=...)`, `store.add_impression(owner=...)`, `episodes.save(owner=...)`).
- **Sensitive gate**: masks before writing impressions and episodes, and again on output for
  manually edited episodes. It is regex-based and is **not** a compliance-grade redaction system.
  See [`docs/PRIVACY.md`](docs/PRIVACY.md).
- **Raw messages are not masked** by design. Do not enable raw message storage for data you are
  not allowed to keep locally.
- Default data directory is under your home directory; `.gitignore` excludes it. To delete data,
  stop the server and remove that directory.

## Search design (summary)

1. Text is tokenized into overlapping CJK bigrams + lowercase Latin words; optional
   `synonyms.json` query expansion (`{"groups": [["term a", "term b"], ...]}`) is supported but
   contains no built-in personal/domain synonyms.
2. Smoothed IDF: `idf = log((N + 1) / (1 + df)) + 1`; content score `raw = Σ tf·idf`.
3. Keyword bonus: each query term matching a row's keywords adds `0.55`, capped at `1.1`
   (requires at least one keyword hit).
4. Optional FTS5: if available, normalized BM25 adds up to `+0.35`; FTS only boosts candidates
   already found by bigram/keyword overlap, and fails silently to `{}` when unavailable.
5. Final score: `score = raw · D · 2.5 / sqrt(term_count) + keyword_bonus + 0.35 · fts_score`,
   with `D = importance × max(0.8, 0.5^(days/180)) × (1 + min(0.15, 0.3·log1p(hits)))` and
   default threshold `min_score = 0.5`.
6. Sort by `(-score, id)`, return top `limit`, increment `hits`.

This is lexical retrieval (bigrams + keywords + FTS), not embeddings.

## Limitations and trade-offs

- Lexical search, not semantic vectors; synonyms need `synonyms.json`.
- Deduplication applies only to `status = 'active'` rows of the same `agent_id` with identical
  text or punctuation/whitespace/case-normalized fingerprint; archived/superseded text writes as
  a new row.
- Text longer than 3 × 40 characters is not all stored; the response reports the remainder.
- Sensitive-info detection is regex-based (Luhn card numbers, IDs, `sk-` keys, private-key blocks,
  password/code contexts); it will not catch every free-form secret.
- `memory_list_events` is not owner-filtered; text/title snippets are masked, but timestamps and counts
  remain visible.
- Single-process local SQLite; no multi-process write coordination, encryption, or server auth.
- Episodes are plain Markdown with small front matter (including lifecycle fields `status`,
  `superseded_by`, `superseded_at`, `archive_reason`; files without them are treated as `active`).
  Archived/superseded episodes are hidden from default lists and search but kept on disk for
  traceability; manually edited files remain readable, but you are responsible for keeping the
  format parseable (malformed lines are skipped, not fatal).

## Tests

```bash
python -m unittest discover -s tests -v
python -m agent_memory_mcp --selftest
python -m compileall -q agent_memory_mcp examples tests
```

Tests use only the standard library and write temporary data under `tests/.tmp/`, cleaned up after
each case. No dependency on the parent project or external services.

## Repository layout

```text
agent_memory_mcp/   # package: store, recall, episodes, events, MCP server, CLI
docs/               # DESIGN.md and PRIVACY.md
examples/           # generic mcp.json and client demo
tests/              # stdlib unittest suite
```

## Contributing

Issues and pull requests are welcome. Please run the test suite and `--selftest` before opening a
PR. This project intentionally stays small and dependency-free; discuss new runtime dependencies
before adding them.

## License

MIT — see [`LICENSE`](LICENSE). Detailed design notes: [`docs/DESIGN.md`](docs/DESIGN.md); privacy
details: [`docs/PRIVACY.md`](docs/PRIVACY.md).
