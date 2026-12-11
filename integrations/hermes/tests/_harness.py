#!/usr/bin/env python3
"""Shared test harness for the Hermes greenfield integration suite.

Extracted from the deleted test_contract_i1.py (old-vs-new parity suite) so the
surviving current-provider tests — notably test_contract_i3.py — keep a single
loading/initialization harness WITHOUT depending on the retired parity suite.

Provides:
  * load_provider(installer_src=None, tag=...)  — loads the REAL greenfield
    plugin.provider (see _plugin_loader); the installer_src argument is accepted
    for signature compatibility but ignored (the thin installer no longer embeds
    the provider).  Uses the host-faithful spawn_context_thread stub.
  * StubMCP            — minimal MCP stand-in injected during initialize().
  * make_ready(mod,..) — initialize() through the REAL code path, then swap in
    a fake client.
  * join_workers(mod)  — join spawned prefetch workers (mod._pv_handle).
  * base               — test_checkpoint_api_v2 (FakeVault / FakeClient fakes).
  * INSTALLER / REPO / HERE — path constants.
"""
import contextvars  # noqa: F401  (re-exported for test modules)
import subprocess   # noqa: F401
import sys
import threading    # noqa: F401
import types        # noqa: F401
from pathlib import Path

from _plugin_loader import load_plugin_provider

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent.parent  # repo root
INSTALLER = HERE.parent / "install-perseus-vault.py"

sys.path.insert(0, str(HERE))
import test_checkpoint_api_v2 as base  # noqa: E402  (guarded by __main__)


def load_provider(installer_src=None, tag="plugin"):
    """Load the greenfield plugin.provider with a host-faithful stub.

    ``installer_src`` is accepted for backward compatibility with the retired
    AST-extraction loader but is ignored: the provider is imported from the real
    plugin/ modules, not extracted from the installer.
    """
    return load_plugin_provider(faithful=True)


class StubMCP:
    """Minimal MCP stand-in. Mirrors MCPClient.__init__'s _client_name
    resolution so the greenfield initialize() (which reads
    ``self._client._client_name`` for the autoauth write identity) works."""

    def __init__(self, *a, **k):
        self._client_name = (k.get("client_name") or "").strip() or "stub-client"

    def initialize(self):
        return {}

    def list_tools(self):
        return []


def make_ready(mod, *, session_id, hermes_home, gsk, client=None):
    """Initialize through the REAL initialize() path with a contract-compliant
    kwarg set (hermes_home included), then swap in a fake client."""
    orig_mcp = mod.MCPClient
    mod.MCPClient = StubMCP
    try:
        p = mod.PerseusVaultProvider()
        p._load_config = lambda: p._config.update(
            {"api_key": "***", "url": "http://fake", "workspace_hash": ""})
        p.initialize(session_id, hermes_home=str(hermes_home),
                     gateway_session_key=gsk)
        assert p._enabled, "provider must activate with a token configured"
        if client is not None:
            p._client = client
        return p
    finally:
        mod.MCPClient = orig_mcp


def join_workers(mod, timeout=5.0):
    for t in mod._pv_handle["threads"]:
        t.join(timeout)
    mod._pv_handle["threads"].clear()
