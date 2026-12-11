# Perseus Vault — CLI Reference

> Full command-line reference. For install and quickstart, see the [README](../README.md).

```bash
# Server
perseus-vault serve --db /data/perseus-vault.db
perseus-vault serve --web --port 8767 --encryption-key ~/.perseus-vault/secret.key
perseus-vault serve --llm-endpoint http://localhost:11434/api/generate --llm-model llama3
perseus-vault serve --transport sse --port 8787 --mcp-token my-secret-token

# Maintenance (operate directly on DB, no server needed)
perseus-vault stats          --db /data/perseus-vault.db
perseus-vault forget         --db /data/perseus-vault.db --category decision --key stale-choice --reason "superseded"
perseus-vault prune          --db /data/perseus-vault.db --category junk --min-decay 0.1 --dry-run
perseus-vault purge          --db /data/perseus-vault.db --dry-run
perseus-vault decay          --db /data/perseus-vault.db
perseus-vault reindex        --db /data/perseus-vault.db
perseus-vault vault-export   --db /data/perseus-vault.db --vault-dir ./export/
perseus-vault vault-import   --db /data/perseus-vault.db --vault-dir ./export/
perseus-vault obsidian-sync  ~/obsidian-vault/Perseus Vault/          # one-shot export to an Obsidian vault
perseus-vault obsidian-sync  ~/obsidian-vault/Perseus Vault/ --watch  # continuous sync on every memory change

# Key management
perseus-vault keygen --key-file ~/.perseus-vault/secret.key

# #918: read-only TUI inspector (retrieval telemetry, claim cards, entity
# state, decay, bi-temporal history). Never writes; repairs go through the
# governed MCP tools. Requires the default `tui` feature.
perseus-vault inspect --db /data/perseus-vault.db --key-file ~/.perseus-vault/secret.key
```

### Live updates without restarting the session

`perseus-vault serve` detects when its own binary is replaced on disk
mid-session (the normal `cargo build` / reinstall flow) and refuses to serve
results from the stale process image — every tool answers a loud, explicit
error instead of degrading into empty results (#858, #1045). Two recovery
paths, both on the same stdio connection (no client restart):

- **Explicit:** call `perseus_vault_handoff_restart {"confirm": true}` — the
  process hot-swaps to the new binary and the session continues seamlessly,
  with the MCP session state (initialization + agent identity) preserved.
- **Automatic (opt-in):** launch the server with
  `PERSEUS_VAULT_AUTO_HANDOFF=1` and the swap happens transparently on the
  next tool call, which the new binary answers directly.

On macOS/Linux the swap is a true `exec` (same PID, same pipes). Windows
locks a running executable, so mid-session replacement is not possible there;
update across a session boundary. Full contract and the local dev workflow:
[`docs/specs/live-update-handoff.md`](docs/specs/live-update-handoff.md).

> **Manual DB edits.** The maintenance verbs above and the normal MCP write path
> keep the FTS5 index in sync automatically. Editing the `entities` table
> **directly** with `sqlite3` (a manual `DELETE`/`UPDATE`) bypasses that sync and
> can leave orphaned index rows — "ghost" recall hits for content that is already
> gone. After any direct SQL edit, run `perseus-vault maintain --db <path>` (or
> `perseus-vault reindex`) to reconcile the FTS index.

### Flags

| Flag | Description |
|---|---|
| `--db` | SQLite database path (default: `~/.perseus-vault/data/perseus-vault.db`) |
| `--web` | Start web dashboard |
| `--port` | Dashboard port (default: 8767) |
| `--web-bind` | Dashboard bind address (default: 127.0.0.1) |
| `--transport` | MCP transport: `stdio` (default), `sse`, or `http` |
| `--mcp-token` | Bearer token for SSE/HTTP transport auth |
| `--encryption-key` | AES-256-GCM key file path |
| `--llm-endpoint` | LLM API endpoint for `perseus_vault_ask` and embeddings |
| `--llm-model` | LLM model name (default: llama3) |
| `--llm-api-key` | API key for LLM endpoints (OpenAI, Azure, etc.) |
| `--embedding-endpoint` | OpenAI-compatible embedding endpoint |
| `--connectors-config` | Path to connectors.yaml |

### Database location

The **canonical** database path is:

```
~/.perseus-vault/data/perseus-vault.db
```

Always pass `--db` (or set `$PERSEUS_VAULT_DB_PATH`) in scripts, MCP host configs,
and cron/harvest jobs so every invocation targets the same file. Resolution is
intentionally simple and side-effect free (apart from creating the data dir):

1. `$PERSEUS_VAULT_DB_PATH` wins when set.
2. Otherwise the canonical `~/.perseus-vault/data/perseus-vault.db` is used (the
   data directory is created for fresh installs).

Legacy product paths are **no longer probed** — there is no multi-path fallback
and no ambiguity warning. (The encryption *key* is the one thing that still falls
back to a pre-rebrand `~/.mimir/secret.key`; the database itself does not.)

