Based on **Perseus Vault** by Perseus-Computing-LLC (a discontinued project, removed from GitHub).

---

# Perseus Continuum

> **Persistent, encrypted memory for AI agents. One Rust binary, one file, no cloud.**

[![Build and Test](https://img.shields.io/github/actions/workflow/status/sowerkoku/Perseus-Continuum/test.yml)](https://github.com/sowerkoku/Perseus-Continuum/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/github/license/sowerkoku/Perseus-Continuum)](./LICENSE)
[![Hermes](https://img.shields.io/badge/integrations-Hermes-gold)](integrations/hermes/)

Give your agents memory that survives the session, so they stop re-deriving what they
already learned and stop repeating past mistakes. Hybrid recall (BM25 + dense + RRF),
bi-temporal history, and **AES-256-GCM** at rest, exposed as **173 canonical MCP tools**
that work with any host.

**One binary. One file. No Docker. No Postgres. No cloud.** Local-first, air-gap ready, MIT.

## One-Line Install

```bash
curl -sSf https://raw.githubusercontent.com/sowerkoku/Perseus-Continuum/main/scripts/install.sh | sh
```

That's it. Perseus Vault is installed to `~/.local/bin/perseus-vault`. Start it:

```bash
perseus-vault serve --db ~/.perseus-vault/data/perseus-vault.db
```

> **Encryption is enabled automatically for the default installation.** The first
> run creates `~/.perseus-vault/secret.key` with owner-only permissions and an
> encrypted database canary. Back up that key: it cannot be recovered. Explicit
> `--encryption-key` paths remain supported, and existing plaintext databases are
> preserved for migration with `perseus-vault init --rekey`. Use `doctor` to
> inspect the actual on-disk state.

> **macOS note (Apple Silicon).** A freshly built or copied binary is
> SIGKILLed on first run (`Killed: 9`, no other output) by the OS binary
> policy — even with no quarantine attribute. The one-line installer and the
> `bootstrap.sh` build-from-source installer ad-hoc code-sign Perseus Vault for
> you. If you build the binary yourself, sign it once **after each rebuild**:
>
> ```bash
> cargo build --release
> cp target/release/perseus-vault ~/.local/bin/perseus-vault
> codesign --force --sign - ~/.local/bin/perseus-vault   # required on Apple Silicon; fixes "Killed: 9"
> ```
>
> `--force` re-signs an already-signed binary (needed after every rebuild); the
> step is harmless on Intel macOS and unnecessary on Linux/Windows.

Then wire your MCP client(s) — and the full recall/capture loop — in one command:

```bash
perseus-vault install-client --hooks --rules
```

This autodetects Claude Code / Codex / Cursor (pass `--client <name>` for
claude-desktop, hermes, windsurf, vscode, zed, or generic; `--all-detected`
wires every detected client), merges the MCP server registration into the
client's config without clobbering anything (a `.bak-perseus` backup is
written first), points every client at **one shared memory database**,
registers the session lifecycle hooks (recall injection on SessionStart,
hygiene on session end — the `docs/lifecycle-hooks.md` contract), and appends
the memory usage rules to `CLAUDE.md`/`AGENTS.md`. Re-running is a no-op; add
`--dry-run` to preview every file it would touch.

Or connect any MCP host by hand (Claude Desktop, Cursor, Hermes Agent, Perseus, etc.):

```json
{
  "mcpServers": {
    "perseus-vault": {
      "command": "perseus-vault",
      "args": ["serve", "--db", "~/.perseus-vault/data/perseus-vault.db"]
    }
  }
}
```

## For Agents: Connect Over MCP

When the primary consumer is an agent, the interface is **MCP** — the agent
adopts the Vault through its MCP client, and no per-machine CLI install is
needed beyond running the server itself:

```bash
# 1. Run the server (one line)
perseus-vault serve --db ~/.perseus-vault/data/perseus-vault.db &

# 2. Register it in the agent's MCP client config
#    { "mcpServers": { "perseus-vault": {
#        "command": "perseus-vault",
#        "args": ["serve", "--db", "~/.perseus-vault/data/perseus-vault.db"] } } }

# 3. Verify the agent-facing surface
perseus-vault doctor
```

`perseus-vault install-client --hooks --rules` wires the whole
recall/capture loop for Claude Code / Codex / Cursor / Hermes in one command.
For the agent-facing capability map — which tool does which job, and the
planning-boundary pattern — see
[docs/integration/agent-adoption.md](docs/integration/agent-adoption.md).

## 30-Second Quickstart

```bash
# Start Perseus Vault
perseus-vault serve --db memory.db &
sleep 1

# Remember a fact (via MCP JSON-RPC on stdio)
echo '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"perseus_vault_remember","arguments":{"category":"demo","key":"hello","body_json":"{\"text\":\"Hello from Perseus Vault!\"}"}}}' | perseus-vault serve --db memory.db

# Search for it
echo '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"perseus_vault_recall","arguments":{"query":"Hello"}}}' | perseus-vault serve --db memory.db
```

## Memory model

Perseus Vault keeps three planes distinct:

- **Implicit working context** — the host's current prompt, transcript, and any
  context block a client chooses to inject. Ephemeral and host-owned; not persisted
  merely because Vault returned it.
- **Explicit durable memory** — written by an explicit `perseus_vault_remember`,
  `perseus_vault_capture`, `write`, or `capture` operation. The server owns the
  SQLite record, history, journal, decay, archive, and purge lifecycle.
- **Derived projections** — consolidated/synthesized records and exported Markdown.
  They carry provenance but are not a replacement for the durable source records.

`perseus-vault prepare` and `perseus_vault_context` read durable records to produce a
bounded, task-relevant **active working context** — a rolling snapshot, not a background
write. Recall-first output is budgeted per host model. See
[retention and context semantics](docs/retention.md), the
[memory operations taxonomy](docs/specs/memory-operations-taxonomy.md) (four
questions, four contracts), and the
[upgrade and migration playbook](docs/migration/upgrade-playbook.md).

## Works With Every MCP Client

Perseus Vault is a standard MCP **stdio** server — the same `perseus-vault serve` command works
everywhere. Run `perseus-vault doctor` to validate your install and print this matrix locally.

| Client | Status | Config |
|---|---|---|
| Claude Desktop | ✅ | `claude_desktop_config.json` |
| Claude Code / Hermes | ✅ | `.mcp.json` / `config.yaml` |
| Cursor | ✅ | `.cursor/mcp.json` |
| Windsurf | ✅ | `mcp_config.json` |
| VS Code + Continue.dev | ✅ | `config.json` |
| Zed | ✅ | `settings.json` |
| Codex CLI | ✅ | `~/.codex/config.toml` |

Copy-paste config snippets for each: **[docs/clients/](docs/clients/)**.

Then wire the **recall → work → capture → consolidate** loop to your client's
session events (SessionStart/Stop hooks for Claude Code, Codex, and Cursor,
plus a portable AGENTS.md fallback): **[docs/lifecycle-hooks.md](docs/lifecycle-hooks.md)**.

Auditing what the Vault remembers, from where, and under which authority:
**[docs/evidence-chain-guidance.md](docs/evidence-chain-guidance.md)** — evidence chains,
write-time provenance tags, and continuous attestation for durable memory.

## Why Perseus Vault

Perseus Vault is the **only** memory engine that is simultaneously MCP-native,
local-first, zero-dependency, AND agent-first. Headline results:

| Benchmark | Result |
|---|---|
| **LongMemEval QA** (official CoT harness) | **81.4%** (407/500, accepted frozen-default run) vs Zep 63.8%, Mem0 49.0% |
| **LOCOMO** (mem0's own harness) | **87.9%** overall vs Mem0 82.2%, Zep 33.8% |
| **Bi-temporal time-travel** (SQL:2011, offline gauntlet) | **13/13 (100%)** across valid-time, transaction-time, and bi-temporal axes |
| **Hybrid recall @ 100K entities** | **1.00 @5** — keyword collapses to ~0.015 (a ~66× gap) |

Full methodology, reproduction commands, and committed artifacts:
[LongMemEval](benchmark/longmemeval/) ·
[temporal gauntlet](benchmark/temporal/README.md) ·
[scale / stress test](benchmark/scale/README.md) ·
[recall accuracy](benchmark/lambda/) ·
[vs Mem0](docs/comparison/perseus-vault-vs-mem0.md) ·
[vs Letta](docs/comparison/perseus-vault-vs-letta.md) ·
[vs Zep](docs/comparison/perseus-vault-vs-zep.md) ·
[release validation](docs/benchmark-results/v2.22-release-validation-2026-07-31.md).

[Full leaderboard →](https://github.com/sowerkoku/Perseus-Continuum/blob/main/benchmarks-index.html)

Deploying beside a model server on a GPU host? See the
[AMD MI300X deployment reference](docs/deployment-amd-mi300x.md).

## Framework Integrations

The first-class integration targets Hermes. Any MCP-compatible client can
connect directly — no adapter needed:

| Host | Integration | Type |
|---|---|---|
| [**Hermes**](integrations/hermes/) | `PerseusVaultMemory` | `Memory` implementation |

The integration:
- Connects via MCP stdio subprocess (persistent session)
- Maps the framework's memory interface to Perseus Vault tools
- Comes with a README quickstart (5 minutes to working)

Any MCP-compatible framework works with Perseus Vault directly. See
[MCP client and framework integrations](docs/clients/README.md) for the full list.

## MCP Tools

**173 canonical MCP tools** (`perseus_vault_*`) are exposed over `tools/list` and
grouped by job — entity CRUD, search & RAG, graph, journal, state, lifecycle,
quality, keystones (policy rules), vault transfer, and metrics/ops. The full
per-tool reference, advertisement scopes, and the complete "tools by job" cheat
sheet live in **[docs/mcp-tools.md](docs/mcp-tools.md)**.

Quick orientation for agents:

| Job | Tools |
|---|---|
| Remember a fact / decision / correction | `remember`, `capture`, `journal`, `correct` |
| Recall before planning | `recall`, `recall_when`, `context`, `ask` |
| "What did we believe then?" | `as_of`, `valid_at`, `bitemporal`, `history` |
| Policy that survives compaction | `keystone_get`, `keystone_set` |
| Ops, trust, and scope | `health`, `stats`, `agent` |

## CLI

```bash
# Start the server
perseus-vault serve --db ~/.perseus-vault/data/perseus-vault.db

# Common maintenance (operate directly on the DB, no server needed)
perseus-vault stats    --db <path>
perseus-vault decay    --db <path>
perseus-vault reindex  --db <path>
perseus-vault prune    --db <path> --dry-run
```

Full command reference, every flag, database-path resolution, and the live-update
handoff contract: **[docs/cli-reference.md](docs/cli-reference.md)**.

## Your AI Memory in Obsidian

Every entity exports to a plain Markdown note with YAML frontmatter and `[[WikiLink]]`
backlinks, so your agent's memory becomes a navigable knowledge base in Obsidian,
Logseq, or Notion — 100% local, encrypted at rest:

```bash
perseus-vault obsidian-sync ~/obsidian-vault/Perseus\ Vault/          # one-shot export
perseus-vault obsidian-sync ~/obsidian-vault/Perseus\ Vault/ --watch  # live sync on change
```

## Features

- **Hybrid search (default)** — BM25/FTS5 + dense vectors fused via RRF with automatic
  query expansion. Bundled in-process embeddings (all-MiniLM-L6-v2, 384-dim) mean dense
  search works with **zero config and zero network**. → [retrieval modes](docs/retrieval-modes.md)
- **Memory lifecycle** — three biomimetic layers (world / episodic / semantic), Ebbinghaus
  decay, layer promotion, automatic archival. → [retention](docs/retention.md)
- **Recall-first context injection** — `prepare`/`context` retrieve only task-relevant
  facts under a per-model budget (no standing prompt blob).
- **RAG & embeddings** — `perseus_vault_ask` for grounded Q&A over your memory via any LLM.
- **Encryption** — AES-256-GCM at rest, enabled by default for fresh installs. → [ENCRYPTION.md](docs/ENCRYPTION.md)
- **Web dashboard** — built-in Axum server with search, entity table, graph, timeline.
- **External connectors** — GitHub issues + file watcher (content-hash dedup).
- **Multi-transport** — stdio (default), SSE, HTTP, with bearer-token auth. → [transport](docs/transport.md)

## Memory banks (per-client isolation)

Designate a **memory bank** per project and keep one profile, one Vault, and one shared
skill library — bank names map deterministically to isolated workspaces, so every
instance pointing at the same name shares scope with no registry to maintain. Full
contract: [Hermes profile ↔ Vault workspace binding](docs/specs/hermes-profile-workspace-binding.md).

## Government & Federal Procurement

Built for government deployment from the ground up: MIT license (no copyleft),
published [SBOM](./docs/SBOM.md), fully air-gapped, AES-256-GCM at rest, immutable
audit trail. Details: **[docs/federal-buyers.md](docs/federal-buyers.md)**.

## Privacy

Perseus Vault is a local-first MCP server — **no data collection, no telemetry, no
phone-home**. Everything stays in your local SQLite file. Full policy:
**[PRIVACY.md](PRIVACY.md)**.

## Release & Verification

Release binaries are built from tagged commits via GitHub Actions with SHA-256
checksums and SLSA provenance attestations. Verification and reproducible-build
steps: **[RELEASING.md](RELEASING.md)**.

## Links

- [docs/](docs/) — full documentation (clients, integration, specs, comparison, security).
- [docs/ROADMAP.md](docs/ROADMAP.md) — project roadmap.
- [Releases](https://github.com/sowerkoku/Perseus-Continuum/releases) — binaries + attestations.

## License

MIT — see [LICENSE](./LICENSE).