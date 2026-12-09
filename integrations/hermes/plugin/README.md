# Perseus Vault Memory Provider for Hermes

Persistent, cross-session knowledge for [Hermes Agent](https://hermes-agent.nousresearch.com)
via the Perseus Vault MCP HTTP endpoint: semantic search, bi-temporal queries,
governed admission (autoauth), and pre-compress checkpoints with session-end
distillation.

**Line 0.5.x — greenfield modular layout.** Native Hermes MemoryProvider
contract: scoped secrets (`agent.secret_scope`), core-managed flat-JSON panel
config, explicit write-outcome validation, per-profile/per-agent identity,
`agent_context`-gated writes, and `AgentNotice` degradation reporting.

## Installation

```bash
python3 install-perseus-vault.py            # interactive
PERSEUS_VAULT_MCP_TOKEN=*** python3 install-perseus-vault.py   # non-interactive
python3 install-perseus-vault.py --migrate  # + copy legacy non-secret values
```

The installer runs the G1-G5 host-contract gates first (fail-closed), copies
this modular tree into `$HERMES_HOME/plugins/perseus-vault/`, writes the token
to `.env` (native secret store, additive), writes `url`/`workspace_hash` to
the core-managed panel config, enables the plugin, sets `memory.provider`,
and reports the built-in memory state **read-only** (it never mutates
`config.yaml`). Zero-backup policy: no `.bak` files are created.

## Configuration

Resolution order (greenfield, no legacy bridges):

1. **Scoped secret env** (`agent.secret_scope.get_secret`, profile-correct):
   `PERSEUS_VAULT_MCP_TOKEN`, `PERSEUS_VAULT_URL`, `PERSEUS_VAULT_WORKSPACE`.
2. **Panel config** `$HERMES_HOME/perseus-vault/config.json` (core-managed,
   `STORAGE_FLAT_JSON`; edited from Desktop → Capabilities → Memory).
3. **Defaults** (`http://localhost:8767/message`, global workspace).

| Key | Env var | Secret | Default | Description |
|-----|---------|--------|---------|-------------|
| token | `PERSEUS_VAULT_MCP_TOKEN` | yes (`.env`) | — | MCP bearer token |
| url | `PERSEUS_VAULT_URL` | no | `http://localhost:8767/message` | Vault MCP endpoint |
| workspace_hash | `PERSEUS_VAULT_WORKSPACE` | no | `""` (global) | Workspace scope filter |

`hermes memory setup` prompts for the token only (minimal-schema guidance);
url/workspace are optional and live in the panel config or env.

The legacy `$HERMES_HOME/perseus-vault.json` sidecar and the
`MCP_PERSEUS_VAULT_API_KEY` / `MCP_HOST_PORT` / `PERSEUS_MCP_URL` bridges are
**gone** in 0.5.x. `--migrate` copies non-secret legacy values forward; the
token stays in `.env`. Delete the legacy file manually after verification.

## Lifecycle hooks (MemoryProvider)

| Hook | Behavior |
|------|----------|
| `is_available()` | Config/credential check only — **no network** |
| `initialize(session_id, **kwargs)` | Binds `hermes_home`, `agent_context`, `notice_callback`; resolves identity; connects MCP |
| `prefetch(query)` | Bounded synchronous recall on cold start (issue #753 pattern) |
| `queue_prefetch(query)` | Background recall warm for the next turn (`spawn_context_thread`) |
| `on_turn_start(turn, message)` | Warms the prefetch cache at turn 1 |
| `sync_turn(...)` | Non-blocking local buffer, flushed at session end |
| `on_session_switch(...)` | Rebinds per-session state (no Vault calls) |
| `on_pre_compress(messages)` | Checkpoint API **v2**: content-addressed, idempotent, fail-closed |
| `on_session_end(messages)` | The ONLY distillation path: replays unconsumed checkpoints, receipt-keyed idempotent recovery |
| `on_memory_write(...)` | Mirrors built-in memory writes (hybrid mode support) |
| `shutdown()` | Closes the client |

**Write gating:** automatic writes (turn buffer, mirror, distillation) run for
`agent_context == "primary"` only. **Identity:** MCP `clientInfo.name` is
`hermes-perseus-vault[-<suffix>]` (suffix: `PERSEUS_VAULT_AGENT_SUFFIX` →
agent id → `HERMES_PROFILE` → profile dir → hostname); the CLI uses
`hermes-perseus-vault-cli[-<suffix>]`. **Multi-session:** `Mcp-Session-Id`
captured on initialize and replayed; stale sessions (-32001) trigger one
re-negotiation and replay.

**Write outcomes are explicit:** a write that is not `save` is never reported
as a silent success. `pending_approval` → "stored for review" + `AgentNotice`
(warn); `drop`/`block` → rejected + `AgentNotice` (error). Compatible with
server-side autoauth admission.

## Tools (curated allowlist)

Read: `perseus_vault_context`, `perseus_vault_recall`,
`perseus_vault_recall_when`, `perseus_vault_semantic_search`,
`perseus_vault_stats`. Write (scoped): `perseus_vault_remember`,
`perseus_vault_forget`, `perseus_vault_journal`, `perseus_vault_capture`,
`perseus_vault_admission_decide`. No purge/consolidate/authority/state/admin
tools are exposed to the agent.

## CLI

```bash
hermes perseus-vault status        # connection + tool count
hermes perseus-vault tools         # list MCP tools
hermes perseus-vault recall <q>    # FTS5 keyword recall
hermes perseus-vault semantic <q>  # vector search
hermes perseus-vault remember <category> <content> [--key K] [--type T] [--tags a,b]
hermes perseus-vault stats         # Vault statistics
hermes perseus-vault config        # resolved config (token redacted)
```

## Built-in memory (hybrid mode)

If Hermes built-in memory (`memory.memory_enabled` /
`memory.user_profile_enabled`) stays ON, both MEMORY.md/USER.md and the Vault
are injected (hybrid — supported; built-in writes mirror to the Vault via
`on_memory_write`). For vault-only, set both to `false` in `config.yaml`.
The installer only **reports** this state; it never changes it.

## Module layout

```
plugin/
├── __init__.py        register(ctx) — one fresh instance per load
├── plugin.yaml        manifest (name, version, cli_commands)
├── config_schema.py   dashboard panel (STORAGE_FLAT_JSON)
├── provider.py        PerseusVaultProvider lifecycle
├── mcp_client.py      MCP HTTP client + write-outcome validation
├── recall.py          FTS hygiene + recall-block builder
├── checkpoints.py     pre-compress checkpoint API v2 (mixin)
├── distill.py         session-end distillation (mixin)
├── config.py          native resolution + identity
├── cli.py             register_cli(subparser)
└── README.md          this file
```

## Troubleshooting

- `hermes memory status` shows unavailable → restart the gateway/session so
  the new `.env` token is picked up.
- Writes land in `pending_approval` → the server's admission governance is
  reviewing them; check `perseus_vault_admission_decide` / server logs.
- Connection errors → verify the endpoint (`hermes perseus-vault config`) and
  that the vault server is reachable.