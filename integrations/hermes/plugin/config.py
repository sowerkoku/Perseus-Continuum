"""Perseus Vault plugin: native configuration and identity resolution.

Greenfield config model (Hermes MemoryProvider guide):
- secrets and endpoint via the native secret store: ``agent.secret_scope.
  get_secret`` (profile-scoped ``.env``, fail-closed under multiplexing);
- non-secret panel values via ``config_schema.py`` STORAGE_FLAT_JSON: the
  core reads/writes ``$HERMES_HOME/perseus-vault/config.json``;
- resolution order: scoped secret env -> panel config.json -> defaults.

No ``perseus-vault.json`` sidecar, no config.yaml section, no legacy env
bridges (MCP_PERSEUS_VAULT_API_KEY / MCP_HOST_PORT / PERSEUS_MCP_URL).
"""

from __future__ import annotations

import json
import logging
import os
import socket
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "0.5.0"

DEFAULT_URL = "http://localhost:8767/message"

TOKEN_ENV = "PERSEUS_VAULT_MCP_TOKEN"
URL_ENV = "PERSEUS_VAULT_URL"
WORKSPACE_ENV = "PERSEUS_VAULT_WORKSPACE"
SUFFIX_ENV = "PERSEUS_VAULT_AGENT_SUFFIX"

# Call timeouts (host prefetch budget: MemoryManager joins prefetch() with
# ~8s, so two serialized recall calls must fit inside _SYNC_CALL_TIMEOUT).
SYNC_CALL_TIMEOUT = 3.0
WARM_CALL_TIMEOUT = 15.0

# Session-capture cap (distill + checkpoint evidence trimming).
SESSION_CAPTURE_MAX_CHARS = 8000

# Values that never form part of an identity suffix.
_IDENTITY_SKIP = {"", "default", ".hermes", "hermes"}


def get_token() -> str:
    """Bearer token via the native secret store (profile-scoped .env).

    Uses ``agent.secret_scope.get_secret`` so multiplexed gateways read the
    OWNING profile's secret, never the ambient environment. Fail-closed:
    an unarmed/ambiguous scope yields "" and the provider stays disabled.
    """
    try:
        from agent.secret_scope import get_secret
        return (get_secret(TOKEN_ENV, "") or "").strip()
    except Exception:
        # No secret scope available (pre-initialize probes, foreign hosts):
        # fall back to the process environment, still canonical-only.
        return (os.environ.get(TOKEN_ENV, "") or "").strip()


def read_panel_config(hermes_home: Optional[str]) -> Dict[str, Any]:
    """Read the core-managed flat-JSON panel config (STORAGE_FLAT_JSON).

    ``$HERMES_HOME/perseus-vault/config.json``; {} on any error (the panel
    file is owned by the core/web_server; the provider only reads it).
    """
    if not hermes_home:
        return {}
    path = Path(hermes_home) / "perseus-vault" / "config.json"
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _scoped_env(name: str) -> str:
    """Env value through the secret scope when available (profile-correct)."""
    try:
        from agent.secret_scope import get_secret
        val = get_secret(name, "")
    except Exception:
        val = os.environ.get(name, "")
    return (val or "").strip()


def resolve_url(hermes_home: Optional[str]) -> str:
    """Endpoint: scoped env -> panel config.json -> default."""
    return (_scoped_env(URL_ENV)
            or str(read_panel_config(hermes_home).get("url") or "").strip()
            or DEFAULT_URL)


def resolve_workspace_hash(hermes_home: Optional[str]) -> str:
    """Workspace scope: scoped env -> panel config.json -> "" (global)."""
    return (_scoped_env(WORKSPACE_ENV)
            or str(read_panel_config(hermes_home).get("workspace_hash") or "").strip())


def agent_identity_suffix(hermes_home: Optional[str] = None,
                          agent_id: Optional[str] = None) -> str:
    """Per-profile/per-agent identity suffix for the vault client name.

    Chain (first meaningful wins): PERSEUS_VAULT_AGENT_SUFFIX -> agent_id
    kwarg -> HERMES_PROFILE -> hermes_home basename -> hostname. Generic
    values ("", "default", ".hermes") are skipped so a single-profile host
    keeps its stable hostname identity.
    """
    for candidate in (
        _scoped_env(SUFFIX_ENV),
        str(agent_id or "").strip(),
        str(os.environ.get("HERMES_PROFILE", "") or "").strip(),
        Path(hermes_home).name if hermes_home else "",
        _hostname(),
    ):
        if candidate and candidate.lower() not in _IDENTITY_SKIP:
            return candidate
    return _hostname()


def _hostname() -> str:
    try:
        return socket.gethostname().strip()
    except OSError:
        return ""


def client_name(hermes_home: Optional[str] = None,
                agent_id: Optional[str] = None) -> str:
    """Full MCP clientInfo name: hermes-perseus-vault[-suffix]."""
    suffix = agent_identity_suffix(hermes_home, agent_id)
    return f"hermes-perseus-vault-{suffix}" if suffix else "hermes-perseus-vault"
