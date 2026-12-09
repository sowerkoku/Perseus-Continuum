"""Perseus Vault plugin: minimal MCP HTTP client + write-outcome validation.

Extracted verbatim from the monolith provider (multi-session Mcp-Session-Id
capture/replay and -32001 re-negotiation preserved) plus the greenfield
additions:
- per-profile/per-agent client identity (``client_name`` parameter);
- ``extract_outcome_class`` / ``write_disposition``: explicit validation of
  the server's stable admission outcome on write tools, so a write that is
  NOT ``save`` is never reported to the agent as a silent success
  (compatible with server-side autoauth).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _default_client_name() -> str:
    """Env/hostname fallback identity for bare constructions (CLI)."""
    suffix = os.environ.get("PERSEUS_VAULT_AGENT_SUFFIX", "").strip()
    if not suffix:
        try:
            suffix = socket.gethostname().strip()
        except OSError:
            suffix = ""
    return f"hermes-perseus-vault-{suffix}" if suffix else "hermes-perseus-vault"


class MCPClient:
    """Minimal MCP HTTP client for Perseus Vault; returns {ok, text, data}."""

    PROTOCOL = "2025-06-18"

    def __init__(self, url: str, token: str, client_name: str = ""):
        self.url = url
        self.token = token
        self.next_id = 1
        # Mcp-Session-Id captured from the initialize response and replayed on
        # every later request, so the server attributes this connection to its
        # own session (multi-session). Empty until initialize() succeeds.
        self.session_id = ""
        # Per-profile/per-agent identity (greenfield): the provider passes the
        # resolved client name from config.client_name(); a bare construction
        # falls back to the env/hostname suffix so the CLI keeps working.
        self._client_name = (client_name or "").strip() or _default_client_name()

    def _client_info(self) -> dict:
        """clientInfo carrying the resolved per-profile agent name."""
        from .config import PLUGIN_VERSION
        return {"name": self._client_name, "version": PLUGIN_VERSION}


    def _request(self, method: str, params: dict | None = None,
                 timeout: float = 30.0) -> dict:
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        self.next_id += 1
        if params is not None:
            message["params"] = params

        data = json.dumps(message).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.url,
            data=data,
            method="POST",
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                # The server assigns Mcp-Session-Id on initialize; capture it
                # (header lookup is case-insensitive) so later requests replay it.
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid.strip()
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {e.code}: {body[:400]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"Connection error: {e.reason}")
        if not body.strip():
            return {}
        # Defensive: streamable HTTP may frame with SSE even when JSON was
        # requested. Prefer JSON; fall back to the last data: payload.
        if body.lstrip().startswith(("event:", "data:")):
            lines = [l[5:].strip() for l in body.splitlines()
                     if l.startswith("data:")]
            body = lines[-1] if lines else body
        return json.loads(body)

    def initialize(self) -> dict:
        return self._request(
            "initialize",
            {
                "protocolVersion": self.PROTOCOL,
                "capabilities": {},
                "clientInfo": self._client_info(),
            },
        )

    def list_tools(self) -> list:
        result = self._request("tools/list")
        return result.get("result", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict | None = None,
                  timeout: float = 30.0) -> dict:
        """Call a Vault MCP tool; returns {"ok": bool, "text": str, "data": Any}."""
        raw = self._request("tools/call",
                            {"name": name, "arguments": arguments or {}},
                            timeout=timeout)
        # Stale/missing-session guard: the server rejects an unknown or absent
        # Mcp-Session-Id with -32001 (e.g. after a restart). Re-negotiate once --
        # re-initialize and replay the call under the fresh session; if
        # re-negotiation fails, fall through and surface the original error.
        err = raw.get("error") or {}
        msg = str(err.get("message", "")).lower()
        if err.get("code") == -32001 and ("session" in msg or "initialize" in msg):
            self.session_id = ""
            try:
                self.initialize()
                raw = self._request("tools/call",
                                    {"name": name, "arguments": arguments or {}},
                                    timeout=timeout)
            except RuntimeError:
                pass
        if "error" in raw:
            return {"ok": False, "text": json.dumps(raw["error"]), "data": None}
        result = raw.get("result", {}) or {}
        is_error = bool(result.get("isError", False))
        parts = [c.get("text", "") for c in result.get("content", [])
                 if c.get("type") == "text"]
        text = "\n".join(p for p in parts if p)
        data = result.get("structuredContent")
        if not text and data is not None:
            text = json.dumps(data)
        return {"ok": not is_error, "text": text, "data": data}



# ---------------------------------------------------------------------------
# Write-outcome validation (greenfield): the server emits one stable
# outcome_class per admission decision: save | drop | block |
# pending_approval. Anything but "save" must NOT surface as a silent
# success (Carlos policy 2026-12-09).
# ---------------------------------------------------------------------------

OUTCOME_SAVE = "save"
OUTCOME_REVIEW = "pending_approval"
OUTCOME_REJECTED = ("drop", "block")

# Tools whose result carries an admission outcome_class.
WRITE_TOOLS = frozenset({
    "perseus_vault_remember", "perseus_vault_capture", "perseus_vault_journal",
})


def _outcome_from_obj(obj: Any) -> Optional[str]:
    if not isinstance(obj, dict):
        return None
    oc = obj.get("outcome_class")
    return oc.strip() if isinstance(oc, str) and oc.strip() else None


def extract_outcome_class(res: Dict[str, Any]) -> Optional[str]:
    """Pull the stable outcome_class from a tool result ({ok, text, data}).

    Checks structuredContent (``data``), then the text payload as JSON, then
    a nested JSON ``result`` string. None when the tool emitted no outcome
    (read tools, older servers): callers treat None as "no admission info"
    and never as success-by-assumption for writes they explicitly validate.
    """
    oc = _outcome_from_obj(res.get("data"))
    if oc:
        return oc
    text = res.get("text") or ""
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    oc = _outcome_from_obj(parsed)
    if oc:
        return oc
    inner = parsed.get("result") if isinstance(parsed, dict) else None
    if isinstance(inner, str):
        try:
            return _outcome_from_obj(json.loads(inner))
        except Exception:
            return None
    return None


def write_disposition(outcome_class: Optional[str]) -> str:
    """Map an outcome_class to a client disposition.

    saved | review | rejected | unknown (unknown = server emitted none;
    the caller logs it but does not invent a verdict).
    """
    if outcome_class == OUTCOME_SAVE:
        return "saved"
    if outcome_class == OUTCOME_REVIEW:
        return "review"
    if outcome_class in OUTCOME_REJECTED:
        return "rejected"
    return "unknown"
