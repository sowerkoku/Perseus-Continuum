"""Dashboard config panel for the Perseus Vault memory provider.

Loaded by path from the plugin dir; may import only the pure-data
plugins.memory.config_schema module (the one Hermes module a schema file
may import). storage=STORAGE_FLAT_JSON: the core reads and writes
$HERMES_HOME/perseus-vault/config.json for the panel — the provider only
reads that file, so panel and wizard never split-brain. The bearer token
is a secret: the panel stores it in the env store under
PERSEUS_VAULT_MCP_TOKEN (never read back, only is_set), matching the
provider's scoped-secret resolution.
"""
from plugins.memory.config_schema import (
    ProviderConfigSchema,
    ProviderField,
    KIND_TEXT,
    KIND_SECRET,
    STORAGE_FLAT_JSON,
)

CONFIG_SCHEMA = ProviderConfigSchema(
    name="perseus-vault",
    label="Perseus Vault",
    storage=STORAGE_FLAT_JSON,
    docs_url="https://github.com/sowerkoku/Perseus-Continuum",
    fields=(
        ProviderField(
            key="token",
            label="MCP bearer token",
            kind=KIND_SECRET,
            env_key="PERSEUS_VAULT_MCP_TOKEN",
            description="Perseus Vault MCP bearer token (stored in .env, never read back)",
            placeholder="set via hermes memory setup or paste here",
            inline=True,
        ),
        ProviderField(
            key="url",
            label="Vault endpoint URL",
            kind=KIND_TEXT,
            default="http://localhost:8767/message",
            description="Perseus Vault MCP endpoint URL (env PERSEUS_VAULT_URL wins)",
            inline=True,
        ),
        ProviderField(
            key="workspace_hash",
            label="Workspace scope hash",
            kind=KIND_TEXT,
            default="",
            description="Workspace scope hash; blank = global/unscoped "
                        "(env PERSEUS_VAULT_WORKSPACE wins)",
        ),
    ),
)
