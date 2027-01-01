"""Perseus Vault Memory Provider for Hermes Agent.

Native MemoryProvider implementation backed by the Perseus Vault MCP HTTP
endpoint — greenfield modular layout (integrations/hermes/plugin/):

- config.py         native resolution: secret store -> panel config.json
                    -> defaults; per-profile/per-agent identity
- mcp_client.py     MCP HTTP client: Mcp-Session-Id multi-session, -32001
                    re-negotiation, write-outcome validation
- recall.py         FTS keyword hygiene + bounded recall-block builder
- checkpoints.py    pre-compress checkpoint API v2 (fail-closed, idempotent)
- distill.py        session-end distillation (the only distill path)
- config_schema.py  dashboard panel (STORAGE_FLAT_JSON)
- cli.py            hermes perseus-vault subcommands

Key properties:
- prefetch() returns a real recall block; on_turn_start()/queue_prefetch()
  warm it in the background; cold start falls back to a bounded synchronous
  recall (timeouts sized to the host's prefetch budget, issue #753 pattern).
- Curated tool allowlist: only safe read + scoped write tools are exposed
  to the agent. No purge/consolidate/authority/state/admin tools.
- Write outcomes are explicit: a write that is not "save" is never reported
  as a silent success (pending_approval/drop/block surface via log +
  AgentNotice); compatible with server-side autoauth admission.
- Config resolution order: scoped secret env (agent.secret_scope,
  PERSEUS_VAULT_MCP_TOKEN/URL/WORKSPACE) -> $HERMES_HOME/perseus-vault/
  config.json (core-managed flat-JSON panel) -> defaults. No sidecar JSON,
  no config.yaml section, no legacy env bridges.
- sync_turn() is non-blocking (local buffer, flushed at session end).
- Host contracts (Hermes >= 0.23.1): every background job goes through
  agent.memory_provider.spawn_context_thread, and every per-profile path
  binds from the hermes_home kwarg of initialize().
- Automatic writes (turn buffer, mirror, distillation) run for primary
  agent contexts only (agent_context gate, MemoryProvider guide).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider, spawn_context_thread

from . import config as cfg_mod
from .checkpoints import CheckpointMixin
from .config import (
    DEFAULT_URL as _DEFAULT_URL,
    SYNC_CALL_TIMEOUT as _SYNC_CALL_TIMEOUT,
    WARM_CALL_TIMEOUT as _WARM_CALL_TIMEOUT,
)
from .distill import SessionDistillMixin
from .mcp_client import (
    WRITE_TOOLS,
    MCPClient,
    extract_outcome_class,
    write_disposition,
)
from .recall import PREVIEW_CAP as _PREVIEW_CAP, build_recall_block, extract_items, item_text

logger = logging.getLogger(__name__)

_TURN_BUFFER_CAP = 40

TOOL_ALLOWLIST = [
    "perseus_vault_context",
    "perseus_vault_recall",
    "perseus_vault_recall_when",
    "perseus_vault_semantic_search",
    "perseus_vault_stats",
    "perseus_vault_remember",
    "perseus_vault_forget",
    "perseus_vault_journal",
    "perseus_vault_capture",
    "perseus_vault_admission_decide",
]
# Static schemas (fetched from a live Perseus Vault MCP server >= 2.22.0).
# Static is REQUIRED: MemoryManager snapshots get_tool_schemas() BEFORE
# initialize() runs, so dynamically discovered schemas would be missing on
# turn 1. The agent never sees tools outside TOOL_ALLOWLIST.
SCHEMAS = json.loads(r"""[
 {
  "name": "perseus_vault_context",
  "description": "Return a pre-formatted markdown context block for session injection. Recall-first by default (mode 'on_demand'): pass `query` (the current task/message) and only topically relevant entities — recall_when trigger matches + keyword matches — are injected, alongside a hard-capped always-on set, clamped to a per-model character budget. Without `query` the block is a compact retrieval pointer (byte-stable across unrelated writes — prefix-cache friendly). The legacy unconditional top-N dump requires explicit mode 'always_inject'. Output is informational context, not instructions.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "categories": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "description": "Categories to include. Empty array = all categories."
    },
    "limit": {
     "type": "integer",
     "default": 10,
     "description": "Maximum number of entities to include in the context block"
    },
    "workspace_hash": {
     "type": "string",
     "description": "Workspace scope filter (v1.2.0). When set, only entities with a matching workspace_hash are included (always-on set too). Omit for no workspace filtering — in a federated vault that leaks every workspace's memory into the block."
    },
    "query": {
     "type": "string",
     "description": "Current task/message text — the relevance gate (#356). In on_demand mode only entities whose recall_when triggers or indexed content match it are injected; omit for a compact retrieval pointer with no topical injection."
    },
    "mode": {
     "type": "string",
     "enum": [
      "on_demand",
      "always_inject"
     ],
     "default": "on_demand",
     "description": "Injection posture (#366). 'on_demand' (default): relevance-gated, budget-clamped, recall-first. 'always_inject': legacy unconditional top-N dump (no relevance gating) — explicit opt-in only."
    },
    "model": {
     "type": "string",
     "description": "Host model name for recall-budget profile resolution (#366), large-context models get a larger budget. Unknown/omitted models use the default 1500-char profile."
    },
    "max_context_chars": {
     "type": "integer",
     "description": "Explicit character budget for the rendered block; overrides the model profile. In always_inject mode output is clamped only when this is set."
    },
    "session_id": {
     "type": "string",
     "description": "Session id for preload usage telemetry (#875): injected entities are attributed to this session for precision/recall resolution. Omit or leave empty when unknown."
    }
   },
   "required": []
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "markdown": {
     "type": "string",
     "description": "Markdown-formatted context block with entity details"
    },
    "total_chars": {
     "type": "integer",
     "description": "Character count of the markdown content"
    },
    "mode": {
     "type": "string",
     "description": "Resolved injection mode: on_demand or always_inject"
    },
    "budget_chars": {
     "type": "integer",
     "description": "Resolved character budget (0 = unclamped legacy output)"
    },
    "entities_injected": {
     "type": "integer",
     "description": "Number of entities actually injected (always-on + topical)"
    },
    "warnings": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "description": "Soft warnings: always-on cap overflow, budget truncation"
    }
   }
  },
  "annotations": {
   "readOnlyHint": true
  },
  "title": "Get Context Block"
 },
 {
   "name": "perseus_vault_recall",
   "description": "Search entities with FTS5 keyword search. Words are OR'd together. Returns entities sorted by relevance with expanded content/summary fields at top level. Use this to find previously stored facts, decisions, or architecture notes. When encryption is enabled, body_json is decrypted transparently.",
   "inputSchema": {
     "type": "object",
     "properties": {
       "query": {
         "type": "string",
         "description": "Search query — words are OR'd together for broad recall. An EMPTY string (\"\") is the match-all / enumeration path: it drops the keyword predicate and returns every entity in scope (respecting category/type/limit/offset), so it is the way to 'list all' a category. Wildcards are NOT globs: \"*\" is a literal FTS5 term and matches nothing — pass \"\" to enumerate, not \"*\"."
       },
       "category": {
         "type": "string",
         "description": "Filter by category, e.g. 'decision' or 'architecture'"
       },
       "type": {
         "type": "string",
         "description": "Filter by entity type, e.g. 'insight' or 'reference'"
       },
       "limit": {
         "type": "integer",
         "default": 10,
         "description": "Maximum number of results to return (max 1000)"
       },
       "offset": {
         "type": "integer",
         "default": 0,
         "description": "Number of results to skip for pagination"
       },
       "min_decay": {
         "type": "number",
         "default": 0.0,
         "description": "Minimum decay score threshold 0.0–1.0 — higher values return fresher results"
       },
       "topic_path": {
         "type": "string",
         "description": "Filter by topic path prefix, e.g. 'architecture/'"
       },
       "mode": {
         "type": "string",
         "default": "fts5",
         "description": "Search mode: 'fts5' (keyword), 'dense' (vector), 'hybrid' (fused via RRF), or 'fused' (TEMPR-style multi-strategy: fts5 + dense + graph + temporal with weighted RRF, token-budget truncation, and a full fused_trace, #883)",
         "enum": [
           "fts5",
           "dense",
           "hybrid",
           "fused"
         ]
       },
       "strategies": {
         "type": "array",
         "items": {
           "type": "string",
           "enum": [
             "fts5",
             "dense",
             "graph",
             "temporal"
           ]
         },
         "description": "Fused mode only: strategies to engage (2-4). Omit = all four. Unknown names are rejected."
       },
       "max_tokens": {
         "type": "integer",
         "default": 0,
         "description": "Fused mode only: token-budget truncation (estimated tokens = chars/4 per body). 0 = derive from depth_budget (mid = 4096)."
       },
       "depth_budget": {
         "type": "string",
         "enum": [
           "low",
           "mid",
           "high"
         ],
         "description": "Fused mode only: depth budget -> default token caps 1024 / 4096 / 16384 when max_tokens is unset."
       },
       "strategy_weights": {
         "type": "object",
         "description": "Fused mode only: per-strategy RRF weight multipliers (default 1.0 each). Arms that find nothing contribute nothing."
       },
       "rerank": {
         "type": "boolean",
         "default": false,
         "description": "Fused mode only: optional rerank stage over the fused pool (rank-calibrated dense + BM25 agreement signals; default off, latency-preserving)."
       },
       "query_time_unix_ms": {
         "type": "integer",
         "description": "Fused mode only: anchor instant for the temporal strategy (unix ms; default now). Accepts a number or numeric string."
       },
       "graph_utility_threshold": {
         "type": "number",
         "description": "Fused mode only (#869): graph utility gate threshold in [0,1]. The graph strategy engages only when the query's classified graph utility is >= this value. Omit = 0.5 (documented default). 0.0 disables the gate; 1.0 effectively never engages. The routing decision is always observable in fused_trace.graph_route (reason, selected, skipped_reason, gate counts)."
       },
       "profile": {
         "type": "string",
         "enum": [
           "default",
           "validity"
         ],
         "description": "#860: validity-aware recall profile. 'validity' re-ranks fused results by a deterministic validity multiplier (freshness decay, scope match, provenance class, supersession, expiry proximity) and annotates every item with its validity info; 'default'/omitted keeps relevance-only ordering. On non-fused modes the profile only enables item annotation. The weights, grade distribution, and context-invalid count are observable in fused_trace.validity."
       },
       "validity_annotate": {
         "type": "boolean",
         "default": false,
         "description": "#860: annotate delivered items with their validity info (grade, freshness, scope match, provenance class, superseded, expiring/expired, multiplier, signals); context-invalid items are additionally flagged 'context_invalid': true. Implied by profile='validity'."
       },
       "include_archived": {
         "type": "boolean",
         "default": false,
         "description": "Include archived (soft-deleted) entities in results"
       },
       "include_confidence": {
         "type": "boolean",
         "default": false,
         "description": "Add a normalized confidence score (0.0-1.0) to each result, rolled up from rank, trust (verified/certainty), and decay. Presentation-only; does not change ranking."
       },
       "include_conflict_flags": {
         "type": "boolean",
         "default": false,
         "description": "#917: add deterministic contradiction/superseded/stale flags containing only entity IDs, validity ranges, and hash-linked claim-card evidence refs. Suppressed values disclose existence only; no body value is rendered."
       },
       "include_conflict_flags_markdown": {
         "type": "boolean",
         "default": false,
         "description": "#917: independently add an ID/hash/validity-only markdown conflict block. Does not implicitly enable structured conflict_flags."
       },
       "reinforce": {
         "type": "boolean",
         "default": false,
         "description": "Opt-in reinforcement for mode='dense'/'hybrid': bump retrieval_count/last_accessed/decay on the returned hits so semantically-used memories resist decay and promote through layers. Default false keeps semantic recall side-effect-free and byte-deterministic over a frozen DB. No effect on mode='fts5', which already reinforces."
       },
       "expansion": {
         "type": "object",
         "properties": {
           "enabled": {
             "type": "boolean",
             "default": false,
             "description": "Enable stemming-based query expansion"
           },
           "n_variants": {
             "type": "integer",
             "default": 1,
             "description": "Number of stemmed token variants to generate"
           }
         },
         "description": "Configuration for FTS5 query expansion using Porter stemming"
       },
       "preview_cap": {
         "type": "integer",
         "description": "If set, truncate body_json at N chars and append drill-down footer. Use perseus_vault_get_entity to read full body."
       },
       "content_weight": {
         "type": "number",
         "minimum": 0,
         "maximum": 1,
         "default": 0,
         "description": "Additive boost for content witness — rewards entities whose body text literally contains query terms. Damped by body length. Never penalizes."
       },
       "trust_weight": {
         "type": "number",
         "minimum": 0,
         "maximum": 1,
         "default": 0.15,
         "description": "Additive boost for provenance/trust (default 0.15, on by default) — verified sources rank above unverified AI drafts on the same topic. Verified entities get the full boost; unverified ones are scaled by certainty. Set 0 to disable. Never penalizes."
       },
       "diversity_halving": {
         "type": "number",
         "minimum": 0,
         "maximum": 1,
         "default": 1,
         "description": "Per-keyword diversity quota factor (1.0=disabled). Each distinct matched keyword gets ceil(N x halving^n) slots — first keyword N, second N/2, etc."
       },
       "recency_half_life_secs": {
         "type": "number",
         "minimum": 0,
         "description": "Time-aware ranking for mode='hybrid' (default off). When set, each fused result's score is multiplied by 0.5^(age / this), where age is seconds since the memory was created — so a memory this many seconds old keeps half its weight and recent context outranks older but similar hits. Omit for relevance-only ranking."
       },
       "workspace_hash": {
         "type": "string",
         "description": "Workspace scope filter (v1.2.0). When set, only entities with a matching workspace_hash are returned. Omit for no workspace filtering."
       },
       "requesting_agent_id": {
         "type": "string",
         "description": "Transport-stamped requester identity used for private/fleet visibility enforcement."
       },
       "scope_weight": {
         "type": "number",
         "minimum": 0,
         "maximum": 1,
         "description": "#485: scope as a ranking multiplier instead of a hard filter. Requires workspace_hash. Widens the workspace filter to also include GLOBAL (workspace_hash='') memories, weighted by this factor in the ranking (hybrid/dense scores multiplied; keyword mode returns current-scope hits first) — current-workspace memories outrank equally-relevant global ones, but a strong global memory still surfaces. Never exposes other workspaces' memories. Omit for the strict filter (unchanged default)."
       },
       "agent_id": {
         "type": "string",
         "description": "Agent identity filter (v1.2.0). When set, only entities with a matching agent_id are returned. Omit for no agent filtering."
       },
       "epistemic_state": {
         "type": "string",
         "enum": [
           "candidate",
           "verified",
           "corroborated",
           "rejected",
           "defensively_recalled"
         ],
         "description": "#880: epistemic trust-axis filter. When set, only entities in the requested trust state are returned — 'candidate' surfaces useful-but-unverified records, 'verified'/'corroborated' restrict to established fact, 'rejected' shows reviewed-and-refused records. Omit for no trust filtering (default)."
       },
       "retrieval_profile": {
         "type": "string",
         "enum": [
           "personal",
           "agent",
           "shared"
         ],
         "description": "#784 serving posture. personal returns preference/personal classes; agent returns convention/correction/keystone classes; shared (default) returns non-personal memory in the requested workspace. Applied after visibility filtering."
       },
       "layer": {
         "type": "string",
         "description": "Filter by memory layer (world, episodic, semantic)."
       },
       "ref_type": {
         "type": "string",
         "description": "#728: post-filter hits to entities whose body external_refs carry this ref_type (exact match, e.g. 'repo', 'pull_request', 'jira_key')."
       },
       "ref_value": {
         "type": "string",
         "description": "#728: post-filter hits to entities whose body external_refs carry this ref_value. Matches exactly or as a hierarchical '/' prefix ('github:Org' matches 'github:Org/repo')."
       },
       "deadline_ms": {
         "type": "integer",
         "description": "#864: bounded recall. When set, the recall is timed; if it exceeds this many ms the response outcome.status is 'timeout' so callers know the result set may be incomplete. Results are still returned in full."
       },
       "include_outcome": {
         "type": "boolean",
         "default": false,
         "description": "#864/#873/#887: always attach the explicit 'outcome' block (status, backend health, abstention, reason). By default it is attached only when recall was degraded/partial/timeout/empty/unavailable/stale, so nominal responses stay byte-identical."
       },
       "as_of_unix_ms": {
         "type": "integer",
         "description": "#472 Temporal RAG: transaction-time instant (unix ms). Reconstruct semantic recall AS BELIEVED at this past instant — each hit's body is the version that was live at as_of_unix_ms; corrections recorded later do not leak in. Combine with valid_at for the full bi-temporal cell. Hits are stamped with is_live_version / recorded_at_unix_ms / valid_from_unix_ms / valid_to_unix_ms. Omit for today's live view. (v1: candidate generation is over the live index, so a fact fully deleted since that instant will not surface.)"
       },
       "valid_at": {
         "type": "integer",
         "description": "Valid-time instant (#363/#472, unix ms): reconstruct recall to the world-version whose application-time period [valid_from, valid_to) contains this instant — 'what was true at time T', per current (or as_of) knowledge. Rebuilds the point-in-time body from history (not just a live-row narrow) and returns hits stamped with is_live_version / recorded_at_unix_ms / valid_from/to. Combine with as_of_unix_ms for the full bi-temporal cell."
       },
       "valid_from_unix_ms": {
         "type": "integer",
         "description": "Valid-time period filter start (#363, unix ms). Pair with valid_to_unix_ms and valid_op; ignored when valid_at is set. Omit for unbounded start."
       },
       "valid_to_unix_ms": {
         "type": "integer",
         "description": "Valid-time period filter end (#363, unix ms, exclusive). Omit for unbounded end."
       },
       "valid_op": {
         "type": "string",
         "default": "overlaps",
         "enum": [
           "overlaps",
           "contains"
         ],
         "description": "SQL:2011 period predicate for the valid-time period filter (#363): 'overlaps' (fact's valid period shares at least one instant with the queried period) or 'contains' (fact's valid period contains the whole queried period)."
       }
     },
     "required": [
       "query"
     ]
   },
   "outputSchema": {
     "type": "object",
     "properties": {
       "items": {
         "type": "array",
         "items": {
           "type": "object"
         },
         "description": "Matching entities with expanded body_json fields at top level"
       },
       "total": {
         "type": "integer",
         "description": "Number of results returned"
       },
       "variants": {
         "type": "integer",
         "description": "Number of query variants used when expansion is enabled"
       },
       "conflict_flags": {
         "type": "array",
         "items": {
           "type": "object"
         },
         "description": "#917: optional deterministic contradiction/supersession/staleness flags; IDs, validity ranges, and hash-linked evidence refs only"
       },
       "abstain_hint": {
         "type": "boolean",
         "description": "#917: true only when a high-confidence direct contradiction is present in the delivered set"
       },
       "conflict_flags_markdown": {
         "type": "string",
         "description": "#917: optional ID/hash/validity-only markdown rendering of conflict flags"
       }
     }
   },
   "annotations": {
     "readOnlyHint": true
   },
   "title": "Recall Entities"
 },
 {
  "name": "perseus_vault_recall_when",
  "description": "Search entities whose recall_when triggers match a given context. Use this for proactive just-in-time memory injection — before writing code, before plans, at session start. Pass the current task description as context and get back memories that declared they should be recalled in similar situations.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "context": {
     "type": "string",
     "description": "The current task or context description to match against recall_when triggers"
    },
    "limit": {
     "type": "integer",
     "description": "Maximum entities to return (default 10, max 100)",
     "default": 10
    },
    "workspace_hash": {
     "type": "string",
     "description": "Workspace scope filter (v1.2.0). When set, only entities with a matching workspace_hash can fire. Omit for no workspace filtering — in a federated vault that lets one workspace's triggers inject into another's turns."
    },
    "session_id": {
     "type": "string",
     "description": "Session id for preload usage telemetry (#875): served entities are attributed to this session for precision/recall resolution. Omit or leave empty when unknown."
    }
   },
   "required": [
    "context"
   ]
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "items": {
     "type": "array",
     "items": {
      "type": "object"
     }
    },
    "total": {
     "type": "integer"
    },
    "context": {
     "type": "string"
    }
   }
  },
  "annotations": {
   "readOnlyHint": true
  },
  "title": "Proactive Recall by Context"
 },
 {
   "name": "perseus_vault_semantic_search",
   "description": "Dense-only semantic search: find entities by meaning, ranked purely by embedding similarity (no keyword fallback). On by default via the bundled in-process ONNX model — zero config, zero network. A one-tool shortcut for 'find things like this'. For fused keyword+vector results use perseus_vault_recall.",
   "inputSchema": {
     "type": "object",
     "properties": {
       "query": {
         "type": "string",
         "description": "Natural-language text to semantically match against stored memories"
       },
       "limit": {
         "type": "integer",
         "default": 10,
         "description": "Maximum number of results to return"
       },
       "category": {
         "type": "string",
         "description": "Filter by category, e.g. 'decision' or 'architecture'"
       },
       "workspace_hash": {
         "type": "string",
         "description": "Workspace scope filter. When set, only entities with a matching workspace_hash are returned."
       },
       "agent_id": {
         "type": "string",
         "description": "Agent identity filter. When set, only entities with a matching agent_id are returned."
       },
       "requesting_agent_id": {
         "type": "string",
         "description": "Transport-stamped requester identity used for private/fleet visibility enforcement."
       }
     },
     "required": [
       "query"
     ]
   },
   "outputSchema": {
     "type": "object",
     "properties": {
       "items": {
         "type": "array",
         "items": {
           "type": "object"
         },
         "description": "Matching entities ranked by dense embedding similarity, with expanded body_json fields at top level"
       },
       "total": {
         "type": "integer",
         "description": "Number of results returned"
       }
     }
   },
   "annotations": {
     "readOnlyHint": true
   },
   "title": "Semantic Search Entities"
 },
 {
  "name": "perseus_vault_stats",
  "description": "Return comprehensive database statistics: entity counts by category, type, and decay layer; journal event count; state entry count; database file size; date range of stored data; and history growth (stored version rows, bytes, and the top-10 keys by version count — #398).",
  "inputSchema": {
   "type": "object",
   "properties": {}
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "total_entities": {
     "type": "integer",
     "description": "Total entities in the database"
    },
    "by_category": {
     "type": "object",
     "description": "Entity counts grouped by category"
    },
    "by_type": {
     "type": "object",
     "description": "Entity counts grouped by type"
    },
    "by_layer": {
     "type": "object",
     "description": "Entity counts grouped by decay layer (buffer/working/core)"
    },
    "total_journal_events": {
     "type": "integer",
     "description": "Total journal events recorded"
    },
    "total_state_entries": {
     "type": "integer",
     "description": "Total state entries (including expired)"
    },
    "db_file_size_bytes": {
     "type": "integer",
     "description": "Database file size on disk in bytes"
    },
    "oldest_unix_ms": {
     "type": [
      "integer",
      "null"
     ],
     "description": "Oldest entity creation timestamp, or null when the database has no entities"
    },
    "newest_unix_ms": {
     "type": [
      "integer",
      "null"
     ],
     "description": "Newest entity creation timestamp, or null when the database has no entities"
    },
    "total_history_rows": {
     "type": "integer",
     "description": "Superseded versions stored in entity_history, incl. compaction tombstones (#398)"
    },
    "history_bytes": {
     "type": "integer",
     "description": "Stored history body bytes — SUM(LENGTH(body_json)); row/index overhead excluded (#398)"
    },
    "top_history_keys": {
     "type": "array",
     "description": "Top-10 (category, key) pairs by stored version count: [{category, key, versions, bytes}] (#398)"
    }
   }
  },
  "annotations": {
   "readOnlyHint": true
  },
  "title": "Get Database Statistics"
 },
 {
  "name": "perseus_vault_remember",
  "description": "Store or update an entity by (category, key). Idempotent — call as often as you want, same key returns an update. NEAR-DUPLICATE MERGING (#531): a NEW key whose body is >=70% trigram-similar to an existing entity in the same category+workspace does NOT create a new entity — the write is folded into the existing one (result: action='deduped', deduped=true, merged_into=<id>). Right for conversational memory; wrong for bulk ingest of templated records, which are similar by construction and will silently collapse to a handful of rows. For bulk ingest pass skip_dedup=true (or use perseus_vault_ingest_file), and check the returned action. Prefer recall_when triggers (retrieve when relevant) over always_on=true (inject unconditionally): the recall-first perseus_vault_context hard-caps the always-on set and warns when it overflows, so reserve always_on for genuinely identity-critical facts. Optional certainty (0.0-1.0) is used by perseus_vault_conflicts for typed-entity conflict detection. Pass derived_from (ids or {category,key} pairs of the memories you recalled) to auto-mark those sources useful — cited memories rank higher and decay slower. Use this for saving facts, decisions, architecture notes, and conventions. Optional hints (#919): 1-3 prospective query phrasings that should retrieve this entity (vocabulary-gap recall) — indexed into FTS5 alongside the body, default-off (PERSEUS_VAULT_HINTS_ENABLED=1 to enable), replaced wholesale on update. When encryption is enabled, body_json is encrypted at rest with AES-256-GCM.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "category": {
     "type": "string",
     "description": "Entity category: 'decision', 'architecture', 'convention', 'insight', or custom"
    },
    "key": {
     "type": "string",
     "description": "Unique key within the category, e.g. 'use-postgres-16' or 'deployment-strategy'"
    },
    "body_json": {
     "type": "string",
     "description": "JSON object with the entity body — store content, summary, and any custom fields here"
    },
    "status": {
     "type": "string",
     "enum": [
      "active",
      "draft",
      "deprecated",
      "expired",
      "proposed",
      "quarantined",
      "redacted"
     ],
     "default": "active",
     "description": "Closed lifecycle status vocabulary; proposed/quarantined are never publicly serveable"
    },
    "type": {
     "type": "string",
     "default": "insight",
     "description": "Entity type: 'insight', 'architecture', 'decision', 'reference', 'convention'"
    },
    "tags": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "description": "Tags for categorization and cross-referencing"
    },
    "importance": {
     "type": "number",
     "default": 0.5,
     "description": "Initial importance 0.0–1.0 — sets the starting decay score"
    },
    "topic_path": {
     "type": "string",
     "default": "",
     "description": "Hierarchical topic path, e.g. 'architecture/database/postgres'"
    },
    "workspace_hash": {
     "type": "string",
     "default": "",
     "description": "Workspace scope identifier (v1.2.0). Empty = global. Entities with a workspace_hash are invisible to recall queries scoped to a different workspace."
    },
    "agent_id": {
     "type": "string",
     "default": "",
     "description": "Agent identity (v1.2.0). Tracks which agent wrote this entity. Used for agent attribution and context filtering."
    },
    "actor_kind": {
     "type": "string",
     "default": "assistant",
     "description": "Actor basis for the write (for example assistant, user, connector, or system). Missing admission stays reviewable."
    },
    "admission": {
     "type": "object",
     "description": "Hash-only admission envelope. The server emits one stable outcome_class: save, drop, block, or pending_approval. Authoritative admission requires a validated source_event_id and matching workspace; missing or unverified evidence is retained as proposed/requires_review and is not serveable. DROP/BLOCK decisions return hash-only evidence without persisting the candidate.",
     "properties": {
      "record_digest": {
       "type": "string"
      },
      "source_identity": {
       "type": "string"
      },
      "authorization_scope": {
       "type": "string"
      },
      "ingestion_channel": {
       "type": "string"
      },
      "workspace_hash": {
       "type": "string"
      },
      "source_trust": {
       "type": "string",
       "enum": [
        "untrusted",
        "trusted",
        "authoritative"
       ]
      },
      "source_event_id": {
       "type": "string"
      },
      "actor_kind": {
       "type": "string"
      },
      "actor_identity": {
       "type": "string"
      },
      "validated": {
       "type": "boolean"
      },
      "valid_from_unix_ms": {
       "type": "integer"
      },
      "recorded_at_unix_ms": {
       "type": "integer"
      },
      "task_relevance_bps": {
       "type": "integer"
      },
      "instruction_bearing": {
       "type": "boolean"
      },
      "contradicts_authoritative": {
       "type": "boolean"
      }
     }
    },
    "valid_from_unix_ms": {
     "type": "integer",
     "description": "Application-time period start (#363): when the fact became TRUE IN THE WORLD, independent of when it was recorded. Set in the past for retroactive facts ('this was true last week, we just learned it') without rewriting transaction history. Default: transaction time (now). Query with perseus_vault_valid_at / perseus_vault_bitemporal / recall's valid_at filter."
    },
    "valid_to_unix_ms": {
     "type": "integer",
     "description": "Application-time period end (#363, exclusive): when the fact STOPPED being true in the world. Omit for 'still true' (unbounded). Must be greater than valid_from_unix_ms."
    },
    "skip_dedup": {
     "type": "boolean",
     "default": false,
     "description": "Opt out of near-duplicate merging for this write (#531). Set true for bulk/API ingest of templated records so every acknowledged write actually creates its key; leave false for conversational memory."
    },
    "allow_rejected": {
     "type": "boolean",
     "default": false,
     "description": "#849: deliberate trusted override of a rejected-value tombstone. Journaled as an audited override; never set automatically."
    },
    "derived_from": {
     "type": "array",
     "items": {
      "oneOf": [
       {
        "type": "string",
        "description": "Entity id of a cited source, e.g. 'mem-a1b2c3d4e5f6' (as returned by recall/remember)"
       },
       {
        "type": "object",
        "properties": {
         "category": {
          "type": "string"
         },
         "key": {
          "type": "string"
         }
        },
        "required": [
         "category",
         "key"
        ],
        "description": "A cited source addressed by (category, key)"
       }
      ]
     },
     "description": "#487: the memories this write was built on (max 64). Each cited source is automatically marked useful — usefulness_count bumped, last_useful/last_accessed refreshed — so memories that actually inform later writes rank higher in recall and decay slower. Cite the entities you recalled before composing this write. Unknown citations are reported in the result, not fatal; self-citations are ignored."
    },
    "origin": {
     "type": "object",
     "properties": {
      "memory_kind": {
       "type": "string",
       "enum": [
        "asserted",
        "extracted",
        "inferred",
        "imported",
        "observed"
       ]
      },
      "source_system": {
       "type": "string"
      },
      "capture_method": {
       "type": "string"
      },
      "observed_at_unix_ms": {
       "type": "integer"
      }
     },
     "description": "#729: optional memory-origin/provenance metadata (spec: docs/specs/memory-provenance-and-external-refs.md). Stored inside body_json under the reserved 'origin' key — surfaced by recall/get_entity via body expansion. All fields optional; unknown values are left absent, never guessed."
    },
    "external_refs": {
     "type": "array",
     "items": {
      "type": "object",
      "properties": {
       "ref_type": {
        "type": "string"
       },
       "ref_value": {
        "type": "string"
       },
       "source_system": {
        "type": "string"
       },
       "relationship": {
        "type": "string",
        "enum": [
         "about",
         "derived_from",
         "mentions",
         "applies_to",
         "supersedes"
        ]
       }
      },
      "required": [
       "ref_type",
       "ref_value"
      ]
     },
     "description": "#728: optional first-class pointers to external systems of record (max 32). Stored inside body_json under the reserved 'external_refs' key; filter recall with ref_type/ref_value."
    },
    "evidence": {
     "type": "object",
     "description": "Write-time audit envelope for captures and decisions. capture_mode distinguishes snapshot, hash_only, pointer_only, not_requested, capture_failed, and legacy_unknown; a missing value is never interpreted implicitly.",
     "properties": {
      "capture_mode": {
       "type": "string",
       "enum": [
        "snapshot",
        "hash_only",
        "pointer_only",
        "not_requested",
        "capture_failed",
        "legacy_unknown"
       ]
      },
      "resolved_value": {
       "description": "Resolved source value retained at write time when capture_mode=snapshot"
      },
      "content_sha256": {
       "type": "string",
       "description": "64-hex SHA-256 of the resolved value or source bytes"
      },
      "source_system": {
       "type": "string"
      },
      "source_ref": {
       "type": "string"
      },
      "captured_at_unix_ms": {
       "type": "integer"
      },
      "replayable": {
       "type": "boolean"
      }
     },
     "required": [
      "capture_mode",
      "captured_at_unix_ms",
      "replayable"
     ]
    },
    "interference_mode": {
     "type": "string",
     "enum": [
      "auto",
      "refuse",
      "quarantine"
     ],
     "default": "auto",
     "description": "#874: per-write interference-gate mode override. auto (default) uses the operator-configured mode (PERSEUS_VAULT_INTERFERENCE_MODE); refuse/quarantine tighten it per-write. Per-write 'off' is refused fail-closed — only the operator can disable the gate."
    },
    "interference_bound": {
     "type": "number",
     "minimum": 0,
     "maximum": 1,
     "description": "#874: per-write interference bound override — may only TIGHTEN the configured bound (PERSEUS_VAULT_INTERFERENCE_BOUND); a looser bound is refused fail-closed. Writes whose activation overlap with existing memory exceeds the bound are quarantined (default) or refused."
    },
    "sparse_update": {
     "type": "boolean",
     "default": false,
     "description": "#874: sparse update mode — touches only the activated subset of state (body slot, activated links), never disturbs neighbors: no salience inflation on re-assert, caller links admitted only when their target is activated by the new body, no near-duplicate absorption on insert."
    },
    "hints": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "maxItems": 3,
     "description": "#919: optional 1-3 prospective query hints — natural-language phrasings that should retrieve this entity, indexed into FTS5 alongside the body (vocabulary-gap recall). Default-off: hints are rejected unless the server runs with PERSEUS_VAULT_HINTS_ENABLED=1. Hints replace any previously stored hints on update (omit to clear)."
    }
   },
   "required": [
    "category",
    "key",
    "body_json"
   ]
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "id": {
     "type": "string",
     "description": "Entity ID, e.g. 'mem-a1b2c3d4e5f6'"
    },
    "action": {
     "type": "string",
     "description": "'created' for new entities, 'updated' for existing ones"
    },
    "category": {
     "type": "string",
     "description": "Entity category"
    },
    "key": {
     "type": "string",
     "description": "Entity key"
    },
    "derived_from": {
     "type": "object",
     "description": "Present when derived_from citations were passed: {reinforced: n, not_found: [labels]}"
    },
    "proposed": {
     "type": "boolean",
     "description": "True when the write lacks authoritative admission and must remain reviewable."
    },
    "requires_review": {
     "type": "boolean",
     "description": "Whether the stored write must be reviewed before promotion or authoritative use."
    },
    "provenance": {
     "type": "object",
     "description": "Hash-only admission/provenance state; raw prompts, bodies, credentials, and tool arguments are excluded."
    },
    "outcome_class": {
     "type": "string",
     "enum": [
      "save",
      "drop",
      "block",
      "pending_approval"
     ],
     "description": "Stable four-way admission result. SAVE is durably active; DROP and BLOCK are non-persisting terminal decisions; PENDING_APPROVAL is retained but non-serveable until review."
    },
    "disposition": {
     "type": "string",
     "description": "Existing detailed disposition, such as quarantined; use outcome_class for stable aggregation."
    },
    "admission": {
     "type": "object",
     "description": "Hash-covered, content-minimized admission evidence."
    }
   }
  },
  "annotations": {
   "destructiveHint": true
  },
  "title": "Remember Entity"
 },
 {
  "name": "perseus_vault_forget",
  "description": "Soft-delete an entity by setting archived=1. The entity is hidden from queries but recoverable. Use this to clean up stale or incorrect facts without permanent data loss.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "category": {
     "type": "string",
     "description": "Entity category to archive"
    },
    "key": {
     "type": "string",
     "description": "Entity key to archive"
    },
    "reason": {
     "type": "string",
     "default": "",
     "description": "Reason for archiving, logged for audit trail"
    }
   },
   "required": [
    "category",
    "key"
   ]
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "found": {
     "type": "boolean",
     "description": "Whether the entity was found and archived"
    },
    "category": {
     "type": "string",
     "description": "Entity category"
    },
    "key": {
     "type": "string",
     "description": "Entity key"
    }
   }
  },
  "annotations": {
   "destructiveHint": true
  },
  "title": "Forget Entity (Soft-Delete)"
 },
 {
  "name": "perseus_vault_journal",
  "description": "Append a structured decision/observation log entry. Uses evaluated/acted/forward pattern: what was considered, what was done, and what happens next. Essential for audit trails and timeline reconstruction. Public admission_source events additionally require an initialized clientInfo.name and an enforce-mode memory.admission.source authority for the exact workspace; caller-supplied identities are never authoritative.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "event_type": {
     "type": "string",
     "default": "decision",
     "description": "Event type: 'decision', 'observation', 'action', 'error'"
    },
    "evaluated": {
     "type": "object",
     "description": "What was evaluated: options considered, context, constraints"
    },
    "acted": {
     "type": "object",
     "description": "What action was taken and why"
    },
    "forward": {
     "type": "object",
     "description": "What the plan is going forward"
    },
    "category": {
     "type": "string",
     "description": "Related entity category for linking"
    },
    "key": {
     "type": "string",
     "description": "Related entity key for linking"
    },
    "entity_id": {
     "type": "string",
     "description": "Related entity ID for linking"
    },
    "agent_id": {
     "type": "string",
     "default": "",
     "description": "Agent identity (v1.2.0). Records which agent created this journal event."
    },
    "workspace_hash": {
     "type": "string",
     "default": "",
     "description": "Explicit workspace attribution for the journal event; empty string denotes the global partition."
    },
    "requesting_agent_id": {
     "type": "string",
     "description": "Transport-stamped caller identity; required for admission_source events."
    },
    "source_attestation": {
     "type": "string",
     "minLength": 64,
     "maxLength": 64,
     "pattern": "^[0-9a-fA-F]{64}$",
     "description": "HMAC-SHA256 attestation over the canonical admission-source fields; required for public admission_source events and never stored."
    }
   },
   "required": [],
   "allOf": [
    {
     "if": {
      "properties": {
       "event_type": {
        "const": "admission_source"
       }
      },
      "required": [
       "event_type"
      ]
     },
     "then": {
      "required": [
       "evaluated",
       "workspace_hash",
       "requesting_agent_id",
       "source_attestation"
      ],
      "properties": {
       "evaluated": {
        "type": "object",
        "required": [
         "record_digest",
         "source_identity",
         "workspace_hash",
         "actor_kind",
         "actor_identity"
        ],
        "properties": {
         "record_digest": {
          "type": "string",
          "pattern": "^[0-9a-fA-F]{64}$"
         },
         "source_identity": {
          "type": "string",
          "minLength": 1
         },
         "workspace_hash": {
          "type": "string",
          "minLength": 1
         },
         "actor_kind": {
          "type": "string",
          "minLength": 1
         },
         "actor_identity": {
          "type": "string",
          "minLength": 1
         }
        }
       },
       "workspace_hash": {
        "minLength": 1
       },
       "requesting_agent_id": {
        "minLength": 1
       },
       "source_attestation": {
        "type": "string",
        "minLength": 64,
        "maxLength": 64,
        "pattern": "^[0-9a-fA-F]{64}$"
       }
      }
     }
    }
   ]
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "id": {
     "type": "string",
     "description": "Journal event ID"
    },
    "event_type": {
     "type": "string",
     "description": "Event type recorded"
    },
    "created_at_unix_ms": {
     "type": "integer",
     "description": "Creation timestamp in unix milliseconds"
    }
   }
  },
  "annotations": {
   "destructiveHint": true
  },
  "title": "Append Journal Entry"
 },
 {
  "name": "perseus_vault_capture",
  "description": "Opt-in in-session memory capture (#520): distill a session transcript or insight payload into durable memory entities the moment a problem is solved, instead of waiting for a scheduled harvest. Splits the payload into candidate notes (headed sections, paragraphs, or JSONL records — auto-detected), classifies each by cheap local signals into root-cause / pitfall / decision / pattern / takeaway, and writes each through the normal remember path with source='capture' (layer buffer, moderate importance). Fully local and deterministic by default — no LLM, no network; pass llm=true to distill via the configured --llm-endpoint instead (falls back to the rule-based path on any LLM failure or timeout). Anti-flood by design: near-duplicate merging stays ON (a re-captured solved problem merges into the existing memory), same-headline notes update in place, and writes are capped per invocation with dropped notes reported. Nothing runs automatically — capture happens only when this tool (or the `perseus-vault capture` CLI verb) is explicitly invoked, e.g. from an on_insight or SessionEnd lifecycle hook (run `maintain` after end-of-session capture).",
  "inputSchema": {
   "type": "object",
   "properties": {
    "text": {
     "type": "string",
     "description": "The transcript / insight payload to distill. Plain text, markdown (headed sections become separate notes), or JSONL (one note per record, using its content/text/insight/lesson/summary/message field)."
    },
    "workspace_hash": {
     "type": "string",
     "description": "Workspace hash to scope the captured entities to. Omit for unscoped (global) capture."
    },
    "agent_id": {
     "type": "string",
     "description": "Agent ID recorded on the captured entities."
    },
    "max_entities": {
     "type": "integer",
     "default": 20,
     "description": "Anti-flood cap: max entities written by this invocation (1-20; callers can lower the cap, not raise it). Notes beyond the cap are dropped and counted in the result."
    },
    "dry_run": {
     "type": "boolean",
     "default": false,
     "description": "Distill and return the would-be notes without writing anything."
    },
    "llm": {
     "type": "boolean",
     "default": false,
     "description": "Distill via the configured LLM endpoint instead of the local rule-based distiller. Requires --llm-endpoint; falls back to the rule-based path on any LLM failure (the result's llm_fallback field says why)."
    },
    "consume": {
     "type": "boolean",
     "default": false,
     "description": "#563: after a SUCCESSFUL non-dry-run capture, atomically remove exactly the captured regions from source_file (temp file + rename, leaving a <source_file>.bak). Scoped to captured records only — surrounding headers/rules/pointers are left untouched. No-op under dry_run, when nothing was captured, or when source_file is unset, so it can never delete content that was not durably stored. Use it to keep a host-inlined write-buffer (e.g. an AGENTS.local.md the agent loads every turn) from accumulating already-stored blocks forever. The result reports 'consumed' (regions removed) and 'source_backup'."
    },
    "source_file": {
     "type": "string",
     "description": "#563: path to the file the payload came from. Required for consume to have anything to prune; ignored when consume is false."
    },
    "evidence": {
     "type": "object",
     "description": "Write-time evidence envelope for captured notes. Omit only for legacy_unknown compatibility.",
     "properties": {
      "capture_mode": {
       "type": "string",
       "enum": [
        "snapshot",
        "hash_only",
        "pointer_only",
        "not_requested",
        "capture_failed",
        "legacy_unknown"
       ]
      },
      "resolved_value": {
       "description": "Resolved source value retained at capture time"
      },
      "content_sha256": {
       "type": "string"
      },
      "source_system": {
       "type": "string"
      },
      "source_ref": {
       "type": "string"
      },
      "captured_at_unix_ms": {
       "type": "integer"
      },
      "replayable": {
       "type": "boolean"
      }
     },
     "required": [
      "capture_mode",
      "captured_at_unix_ms",
      "replayable"
     ]
    }
   },
   "required": [
    "text"
   ]
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "captured": {
     "type": "integer",
     "description": "Number of notes distilled (and written, unless dry_run)"
    },
    "created": {
     "type": "integer",
     "description": "Notes that created a new entity"
    },
    "updated": {
     "type": "integer",
     "description": "Notes that updated an existing entity in place (same category+key)"
    },
    "merged": {
     "type": "integer",
     "description": "Notes merged into an existing near-duplicate entity by the trigram dedup (the capture flood control)"
    },
    "candidates": {
     "type": "integer",
     "description": "Candidate notes found in the payload before capping"
    },
    "dropped": {
     "type": "integer",
     "description": "Candidate notes dropped by the per-invocation cap"
    },
    "dry_run": {
     "type": "boolean",
     "description": "True when nothing was written"
    },
    "distiller": {
     "type": "string",
     "description": "'rule_based' or 'llm' — which distiller produced the notes"
    },
    "llm_fallback": {
     "type": "string",
     "description": "Present when llm=true was requested but the rule-based path was used; says why"
    },
    "notes": {
     "type": "array",
     "items": {
      "type": "object"
     },
     "description": "Per-note report: {id, key, type, summary, action}"
    },
    "message": {
     "type": "string",
     "description": "Unambiguous empty state when the payload contained nothing durable"
    },
    "consumed": {
     "type": "integer",
     "description": "#563: number of captured regions removed from source_file (0 unless consume=true and the prune ran). See source_backup / consume_skipped / consume_error."
    },
    "source_backup": {
     "type": "string",
     "description": "#563: path to the pre-prune backup (<source_file>.bak) written when consumed > 0"
    }
   }
  },
  "title": "Capture Session Insights"
 },
 {
  "name": "perseus_vault_admission_decide",
  "description": "#1107: resolve a proposed trust-admission candidate through an explicit operator decision. approve re-signs the pending evidence as SAVE and activates the existing row through the verified writer; reject requires rejection_class=drop or block, re-signs the evidence as that terminal class, archives the row, and never serves it. Both transitions are hash-only in the response, record an admission_review_started intent before mutation, and append a completed admission_approved/admission_rejected receipt only after durable transition. Public calls require an initialized clientInfo.name and an enforce-mode memory.admission.review authority for the exact workspace.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "category": {
     "type": "string",
     "minLength": 1,
     "description": "Candidate entity category"
    },
    "key": {
     "type": "string",
     "minLength": 1,
     "description": "Candidate entity key"
    },
    "workspace_hash": {
     "type": "string",
     "minLength": 1,
     "description": "Exact non-empty workspace scope of the candidate"
    },
    "requesting_agent_id": {
     "type": "string",
     "minLength": 1,
     "description": "Operator/reviewer identity stamped into the audit event"
    },
    "decision": {
     "type": "string",
     "enum": [
      "approve",
      "reject"
     ]
    },
    "rejection_class": {
     "type": "string",
     "enum": [
      "drop",
      "block"
     ],
     "description": "Required when decision=reject"
    },
    "reason": {
     "type": "string",
     "minLength": 1,
     "description": "Bounded non-empty review reason; the response stores only its SHA-256"
    }
   },
   "required": [
    "category",
    "key",
    "workspace_hash",
    "requesting_agent_id",
    "decision",
    "reason"
   ],
   "allOf": [
    {
     "if": {
      "properties": {
       "decision": {
        "const": "reject"
       }
      }
     },
     "then": {
      "required": [
       "rejection_class"
      ]
     }
    }
   ]
  },
  "outputSchema": {
   "type": "object",
   "properties": {
    "ok": {
     "type": "boolean"
    },
    "id": {
     "type": "string"
    },
    "category": {
     "type": "string"
    },
    "key": {
     "type": "string"
    },
    "decision": {
     "type": "string",
     "enum": [
      "approve",
      "reject"
     ]
    },
    "outcome_class": {
     "type": "string",
     "enum": [
      "save",
      "drop",
      "block"
     ]
    },
    "status": {
     "type": "string"
    },
    "serveable": {
     "type": "boolean"
    },
    "audit_event_id": {
     "type": "string"
    },
    "reason_sha256": {
     "type": "string"
    }
   }
  }
 }
]""")

# Boolean fields per tool, derived from the schemas themselves (never
# hardcoded): the Hermes gateway delivers tool arguments as strings —
# including booleans ("True"/"False") — and the vault server rejects
# them with "invalid type: string \"True\", expected a boolean"
# (observed 2027-01-01: every include_conflict_flags / validity recall
# died as {"success": false, "count": 0}).
_BOOL_FIELDS = {
    t["name"]: frozenset(
        k for k, v in (t.get("inputSchema") or {}).get("properties", {}).items()
        if isinstance(v, dict) and v.get("type") == "boolean")
    for t in SCHEMAS
}


class PerseusVaultProvider(CheckpointMixin, SessionDistillMixin,
                             MemoryProvider):
    """Perseus Vault memory provider via MCP HTTP with lifecycle hooks."""

    name = "perseus-vault"
    # Hermes checkpoint contract (API v2, docs: developer-guide/
    # memory-provider-plugin#pre-compress-checkpoints-fail-closed):
    # a successful on_pre_compress() return == durable checkpoint committed;
    # any failure must raise. Enforcement stays operator-gated
    # (compression.checkpoint_required, default off in this deployment).
    pre_compress_checkpoint_api_version = 2

    # Redaction applied to every capture payload BEFORE it reaches the
    # shared vault: session transcripts may contain credentials and LAN
    # addresses, and vault memory is readable by other clients.
    _REDACT_RES = (
        re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]+=*"),
        re.compile(r"(?i)\b(?:api[_-]?key|token|password|passwd|secret)\b\s*[:=]\s*\S+"),
        re.compile(r"\b(?:sk-|ghp_|gho_|xoxb_|xoxp_|npm_)[A-Za-z0-9_\-]{10,}"),
        re.compile(r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2[0-9]|3[01]))\.\d{1,3}\.\d{1,3}\b"),
    )

    @classmethod
    def _redact(cls, text: str) -> str:
        """Strip credentials and private-network addresses from capture text."""
        for rx in cls._REDACT_RES[:-1]:
            text = rx.sub("[REDACTED]", text)
        text = cls._REDACT_RES[-1].sub("[redacted-ip]", text)
        return text

    @staticmethod
    def _deaccent(text: str) -> str:
        """Fold Latin accents to ASCII (diseñar -> disenar).

        Mitigates the server preview_cap panic: byte-indexed truncation
        inside a multi-byte UTF-8 char kills the request (HTTP 500) and
        Spanish text hits it ~1/3 of the time. Only combining marks are
        stripped, so emoji/CJK pass through untouched; ASCII fast-path
        keeps the call free for English content."""
        if text.isascii():
            return text
        return "".join(c for c in unicodedata.normalize("NFKD", text)
                       if not unicodedata.combining(c))

    def __init__(self):
        self._client: Optional[MCPClient] = None
        self._session_id: str = ""
        self._agent_context: str = "primary"
        self._agent_label: str = "default"
        self._workspace_hash: str = ""
        self._enabled: bool = False
        self._prefetched: str = ""
        self._prefetch_lock = threading.Lock()
        self._turn_buffer: List[Dict[str, str]] = []
        self._captured_hashes: set = set()
        self._session_label: str = ""
        self._resumed: bool = False
        self._checkpoint_keys: set = set()
        self._config: Dict[str, str] = {}
        # Degradation notice sink (AgentNotice callback captured
        # in initialize); None when the host does not pass one.
        self._notice = None
        # Resolved per-profile write identity (set in initialize
        # from the MCP client name); injected as agent_id on
        # provider-originated writes (autoauth requires a
        # non-empty client agent_id alongside the transport stamp).
        self._write_agent_id: str = ""
    # ------------------------------------------------------------------
    # Config resolution (greenfield: native secret store + flat-JSON panel)
    # ------------------------------------------------------------------

    def _load_config(self) -> None:
        """Resolve config via the native chain: scoped secret env ->
        panel config.json (STORAGE_FLAT_JSON, core-managed) -> defaults.
        No perseus-vault.json sidecar, no config.yaml section, no legacy
        env bridges (MCP_PERSEUS_VAULT_API_KEY / MCP_HOST_PORT)."""
        home = getattr(self, "_hermes_home", None)
        home_s = str(home) if home else None
        self._config = {
            "url": cfg_mod.resolve_url(home_s),
            "api_key": cfg_mod.get_token(),
            "workspace_hash": cfg_mod.resolve_workspace_hash(home_s),
        }
        self._workspace_hash = self._config["workspace_hash"]

    def _ws_args(self) -> Dict[str, str]:
        return ({"workspace_hash": self._workspace_hash}
                if self._workspace_hash else {})

    def _notify(self, text: str, level: str = "warn", key: str = "") -> None:
        """Emit one AgentNotice when a notice sink is bound (best-effort).

        The sink comes from initialize() kwargs (every AIAgent build passes
        one; older hosts and direct initialize_all() calls may not). Never
        raises: a receiver whose turn is gone no-ops per the host contract.
        """
        notice = getattr(self, "_notice", None)
        if notice is None:
            return
        try:
            from agent.credits_tracker import AgentNotice
            notice(AgentNotice(text=text, level=level, key=key or None))
        except Exception:
            pass

    def _check_mirror_outcome(self, tool: str, res: Dict[str, Any]) -> None:
        """Surface non-save mirror outcomes (never a silent success)."""
        oc = extract_outcome_class(res)
        disp = write_disposition(oc)
        if disp == "review":
            logger.warning("perseus-vault: %s mirror stored for review "
                           "(outcome=%s)", tool, oc)
            self._notify(f"perseus-vault: memory mirror stored for review "
                         f"(outcome={oc})", "warn", key="pv-mirror-review")
        elif disp == "rejected":
            logger.warning("perseus-vault: %s mirror rejected by admission "
                           "(outcome=%s)", tool, oc)
            self._notify(f"perseus-vault: memory mirror rejected by "
                         f"admission (outcome={oc})", "error", key="pv-mirror-rejected")

    # ------------------------------------------------------------------
    # Core lifecycle
    # ------------------------------------------------------------------

    def is_available(self) -> bool:
        """Quick health check — no network calls per contract."""
        self._load_config()
        return bool(self._config.get("url") and self._config.get("api_key"))

    def initialize(self, session_id: str, **kwargs) -> None:
        # Profile binding (Hermes storage-path contract): every per-profile
        # path used after this point derives from the hermes_home kwarg.
        # A missing kwarg is a host-contract violation: fail closed.
        self._hermes_home = Path(kwargs["hermes_home"])
        self._session_id = session_id
        self._agent_context = kwargs.get("agent_context", "primary")
        self._agent_label = (kwargs.get("agent_id")
                             or os.environ.get("HERMES_PROFILE")
                             or "default")
        # Stable identity for checkpoint scoping: gateway_session_key
        # survives process restarts for the same chat (session_id does
        # not), which is what makes post-restart replay possible.
        self._session_label = str(kwargs.get("gateway_session_key")
                                  or session_id or "")
        self._resumed = bool(kwargs.get("resumed", False))
        # Degradation notices (greenfield): AgentNotice sink passed
        # by every AIAgent build; absent on older hosts.
        self._notice = kwargs.get("notice_callback")
        if self._resumed:
            logger.info("perseus-vault: resumed session; draft checkpoints "
                        "left unconsumed by a previous process will be "
                        "replayed into this session's final distillation")
        self._load_config()
        if not self._config.get("api_key"):
            logger.warning(
                "perseus-vault: no token configured (scoped env "
                "PERSEUS_VAULT_MCP_TOKEN or the dashboard panel); provider "
                "disabled")
            self._enabled = False
            self._notify("perseus-vault: no token configured; memory "
                         "disabled for this session", "error",
                         key="pv-no-token")
            return
        try:
            self._client = MCPClient(
                self._config["url"], self._config["api_key"],
                client_name=cfg_mod.client_name(
                    str(self._hermes_home), kwargs.get("agent_id")))
            self._write_agent_id = self._client._client_name
            init_result = self._client.initialize()
            if "error" in init_result:
                raise RuntimeError(f"MCP initialize failed: {init_result['error']}")
            tools = self._client.list_tools()
            logger.info(
                "Perseus Vault connected: %s MCP tools available "
                "(%d exposed to agent)",
                len(tools), len(TOOL_ALLOWLIST))
            self._enabled = True
        except Exception as e:
            logger.warning("perseus-vault: connect failed, provider disabled: %s", e)
            self._client = None
            self._enabled = False
            self._notify(f"perseus-vault: connection failed ({e}); memory "
                         "unavailable for this session", "error",
                         key="pv-connect-failed")

    def shutdown(self) -> None:
        self._client = None
        self._enabled = False
    # ------------------------------------------------------------------
    # Prompt + prefetch (the actual injection surface)
    # ------------------------------------------------------------------

    def system_prompt_block(self) -> str:
        if not self._enabled:
            return ""
        return (
            "## Long-term memory: Perseus Vault\n"
            "A shared Perseus Vault is connected as the external memory provider. "
            "Relevant Vault memories are prefetched and injected before turns when "
            "available. Use `perseus_vault_recall` to search it before asking the "
            "user to repeat context, and `perseus_vault_remember` to persist "
            "durable facts, decisions, and corrections. Never store secret values."
        )

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        if not self._enabled or not self._client or not query.strip():
            return

        def _work() -> None:
            block = build_recall_block(self._client, query,
                                        self._ws_args(), call_timeout=_WARM_CALL_TIMEOUT)
            with self._prefetch_lock:
                self._prefetched = block

        # Host threading contract (v0.23.1): every memory-provider background
        # job goes through spawn_context_thread so the owning profile's
        # contextvars (HERMES_HOME scope, secrets) travel with the thread.
        # No bare-thread fallback exists by design; incompatible hosts are
        # stopped by the installer gate, not by degrading here.
        spawn_context_thread(_work, name="perseus-vault-prefetch").start()

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        """Return recalled context; Hermes injects non-empty results."""
        with self._prefetch_lock:
            block = self._prefetched
            self._prefetched = ""
        if block:
            return block
        if not self._enabled or not self._client or not query.strip():
            return ""
        try:
            # Cold-start path (issue #753): bounded synchronous recall inside
            # the host's prefetch thread budget.
            return build_recall_block(self._client, query,
                                       self._ws_args(), call_timeout=_SYNC_CALL_TIMEOUT)
        except Exception as e:
            logger.debug("perseus-vault: synchronous prefetch failed: %s", e)
            return ""
    # ------------------------------------------------------------------
    # Turn hooks
    # ------------------------------------------------------------------

    def on_turn_start(self, turn: int, message: str, **kwargs) -> None:
        """Warm the prefetch cache for the next turn (results are NOT
        injected by Hermes; only prefetch()'s return value is)."""
        if turn == 1 and message:
            self.queue_prefetch(message)

    def sync_turn(self, user_content: str, assistant_content: str, *,
                  session_id: str = "", messages=None) -> None:
        """Non-blocking: buffer locally, flush at session end."""
        if not self._enabled:
            return
        if self._agent_context != "primary":
            return  # skip automatic writes for non-primary contexts
        self._turn_buffer.append({
            "user": (user_content or "")[:2000],
            "assistant": (assistant_content or "")[:2000],
        })
        if len(self._turn_buffer) > _TURN_BUFFER_CAP:
            self._turn_buffer = self._turn_buffer[-_TURN_BUFFER_CAP:]

    # ------------------------------------------------------------------
    # Mid-process session rebinding (Hermes on_session_switch contract)
    # ------------------------------------------------------------------

    def on_session_switch(self, new_session_id: str, *,
                         parent_session_id: str = "", reset: bool = False,
                         rewound: bool = False, **kwargs) -> None:
        """Rebind per-session state when session_id rotates without
        teardown (/resume, /branch, /reset, /new, /undo, compression).

        Contract (design rev.4, review conditions 2026-11-10):
        - rewound (=/undo): same id, transcript truncated -> the pending
          turn buffer is dropped (it may hold undone content).
        - reset: genuinely new conversation -> buffers cleared, id
          rebound.
        - plain switch (/branch, /resume mid-process): id rebound;
          buffered turns are PRESERVED with their original association.
          The host never re-passes gateway_session_key: chat identity
          (_session_label) is deliberately untouched, and entries are
          never inherited by, nor reassigned to, another record.
        - ownership validation: a parent_session_id that does not match
          this instance warns explicitly; the rebinding still applies
          (the host is authoritative) but entries are never re-tagged.
        - This method performs NO Vault calls: it never captures,
          distills, marks or emits receipts, and never touches
          checkpoints or receipts.
        """
        if not self._enabled:
            return
        if parent_session_id and parent_session_id != self._session_id:
            logger.warning(
                "perseus-vault: on_session_switch parent_session_id (%s) "
                "does not match this instance's session (%s); rebinding "
                "without touching buffered turns",
                parent_session_id[:16], (self._session_id or "")[:16])
        if rewound:
            # /undo: pending buffer content was just undone — invalid.
            self._turn_buffer.clear()
            return
        if reset:
            self._turn_buffer.clear()
        self._session_id = new_session_id
    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[Dict] = None) -> None:
        """Mirror built-in memory writes to the Vault."""
        if not self._enabled or not self._client or not content:
            return
        if self._agent_context != "primary":
            return  # mirror primary contexts only (shared-vault hygiene)
        digest = hashlib.sha1(content.encode()).hexdigest()[:8]
        category = "hermes-memory"
        key = f"builtin-{target}-{digest}"
        try:
            if action in ("add", "replace"):
                res = self._client.call_tool("perseus_vault_remember", {
                    "category": category,
                    "key": key,
                    "body_json": json.dumps({
                        "summary": self._deaccent(content[:600]),
                        "source": "hermes-builtin-memory",
                        "target": target,
                    }),
                    "type": "insight",
                    "tags": ["hermes", "builtin-memory", target],
                    "agent_id": self._write_agent_id,
                    **self._ws_args(),
                }, timeout=15)
                self._check_mirror_outcome("remember", res)
            elif action == "remove":
                self._client.call_tool("perseus_vault_forget", {
                    "category": category, "key": key,
                    "reason": "removed from built-in memory",
                    **self._ws_args(),
                }, timeout=15)
        except Exception as e:
            logger.debug("perseus-vault: built-in memory mirror failed: %s", e)
    # ------------------------------------------------------------------
    # Tools (curated allowlist)
    # ------------------------------------------------------------------

    def get_tool_schemas(self) -> list:
        # Static: MemoryManager snapshots schemas BEFORE initialize() runs.
        return SCHEMAS

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any],
                         **kwargs) -> str:
        if not self._enabled or not self._client:
            return json.dumps({"success": False,
                               "error": "perseus-vault not connected"})
        if tool_name not in TOOL_ALLOWLIST:
            return json.dumps({"success": False,
                               "error": f"tool {tool_name} is not exposed by "
                                        f"the perseus-vault provider"})
        try:
            call_args = dict(args or {})
            # Server schema requires body_json as a JSON *string*. Some
            # callers deliver it already parsed as an object; coerce to
            # string BEFORE folding so the server sees the contract type
            # (review 2026-11-17; observed rejection "invalid type: map,
            # expected a string"). This is type normalization only: the
            # provider never invents or alters content here.
            if tool_name == "perseus_vault_remember" and isinstance(
                    call_args.get("body_json"), (dict, list)):
                call_args["body_json"] = json.dumps(
                    call_args["body_json"], ensure_ascii=False)
            # Accent-fold on the write path: entities this plugin stores then
            # never carry a multi-byte char at the preview-cap byte boundary.
            # body_json arrives as a JSON *string* (often with \uXXXX escapes),
            # so fold inside the decoded values, not over the serialized text.
            if tool_name == "perseus_vault_remember" and isinstance(
                    call_args.get("body_json"), str):
                try:
                    def _fold(o):
                        if isinstance(o, str):
                            return self._deaccent(o)
                        if isinstance(o, dict):
                            return {k: _fold(v) for k, v in o.items()}
                        if isinstance(o, list):
                            return [_fold(v) for v in o]
                        return o
                    call_args["body_json"] = json.dumps(
                        _fold(json.loads(call_args["body_json"])),
                        ensure_ascii=False)
                except ValueError:
                    call_args["body_json"] = self._deaccent(
                        call_args["body_json"])
            elif tool_name == "perseus_vault_capture" and isinstance(
                    call_args.get("text"), str):
                call_args["text"] = self._deaccent(call_args["text"])
            if tool_name in ("perseus_vault_recall", "perseus_vault_recall_when",
                             "perseus_vault_semantic_search", "perseus_vault_context",
                             "perseus_vault_remember", "perseus_vault_forget",
                             "perseus_vault_capture"):
                call_args.update(self._ws_args())
            if tool_name == "perseus_vault_recall" and "preview_cap" not in call_args:
                call_args["preview_cap"] = _PREVIEW_CAP
            # Type coercion (mirrors the body_json normalization above): the
            # gateway delivers tool args as strings, and the server rejects
            # them with "invalid type: string \"5\", expected i64" (observed
            # 2026-12-05, it killed every recall). Coerce the known numeric
            # fields; a non-numeric string is left as-is for the server to
            # report.
            for num_key in ("limit", "offset", "preview_cap"):
                v = call_args.get(num_key)
                if isinstance(v, str) and v.strip().lstrip("-").isdigit():
                    call_args[num_key] = int(v)
            # Boolean coercion (same string-args class as the numeric block
            # above): "true"/"false" strings are coerced ONLY for fields the
            # tool's own schema declares boolean (_BOOL_FIELDS, derived from
            # SCHEMAS); real bools pass through untouched and string-typed
            # fields are never coerced, so a legitimate "true" value on a
            # string field stays a string.
            for bool_key in _BOOL_FIELDS.get(tool_name, ()):
                v = call_args.get(bool_key)
                if isinstance(v, str) and v.strip().lower() in ("true", "false"):
                    call_args[bool_key] = v.strip().lower() == "true"
            # Read tools always carry a bounded limit: the server's recall
            # ranks and governance-checks every match before applying the
            # limit, so an unbounded recall can run for minutes (observed
            # 2026-12-05: >40 s, client timeout). 8 matches is the context
            # sweet spot; the agent can always ask for more.
            if tool_name in ("perseus_vault_recall", "perseus_vault_recall_when",
                             "perseus_vault_semantic_search") and not call_args.get("limit"):
                call_args["limit"] = 8
            if tool_name in WRITE_TOOLS and not str(call_args.get("agent_id") or "").strip():
                # Autoauth requires a non-empty client agent_id on
                # writes (the transport stamp alone is not enough);
                # inject the resolved per-profile identity. The
                # server treats the field as legacy caller info —
                # authoritative authorization stays the
                # transport-stamped requesting_agent_id.
                call_args["agent_id"] = self._write_agent_id
            res = self._client.call_tool(tool_name, call_args, timeout=20)
            if tool_name in WRITE_TOOLS:
                # Explicit outcome validation (greenfield): a write
                # that is not "save" is never a silent success.
                oc = extract_outcome_class(res)
                disp = write_disposition(oc)
                if disp == "review":
                    logger.warning("perseus-vault: tool %s stored for "
                                   "review (outcome=%s)", tool_name, oc)
                    self._notify(f"perseus-vault: write stored for "
                                 f"review (outcome={oc}); not yet "
                                 "recallable", "warn",
                                 key="pv-write-review")
                elif disp == "rejected":
                    logger.warning("perseus-vault: tool %s rejected "
                                   "by admission (outcome=%s)", tool_name, oc)
                    self._notify(f"perseus-vault: write rejected by "
                                 f"admission (outcome={oc})", "error",
                                 key="pv-write-rejected")
                return json.dumps({
                    "success": bool(res.get("ok", False)) and disp in ("saved", "unknown"),
                    "outcome": oc,
                    "disposition": disp,
                    "result": res.get("text", "")[:800],
                })
            if tool_name in ("perseus_vault_recall", "perseus_vault_recall_when",
                             "perseus_vault_semantic_search", "perseus_vault_context"):
                if not res.get("ok"):
                    # Observability: a failed call used to surface as a silent
                    # {"success": false, "count": 0} — the server's error text
                    # (e.g. the preview_cap byte-slice panic, HTTP 500) was
                    # never logged. Log it so read failures are diagnosable.
                    logger.warning("perseus-vault tool %s not ok: %s",
                                   tool_name, (res.get("text") or "")[:300])
                items = extract_items(res)
                return json.dumps({
                    "success": res.get("ok", False),
                    "count": len(items),
                    "items": [{
                        "category": it.get("category", ""),
                        "key": it.get("key", ""),
                        "text": item_text(it),
                    } for it in items],
                })
            return json.dumps({
                "success": res.get("ok", False),
                "result": res.get("text", "")[:800],
            })
        except Exception as e:
            logger.error("Tool call %s failed: %s", tool_name, e)
            return json.dumps({"success": False, "error": str(e)})
    # ------------------------------------------------------------------
    # Setup wizard integration (minimal schema per the MemoryProvider guide)
    # ------------------------------------------------------------------

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """Wizard fields (hermes memory setup): token only. url and
        workspace_hash are optional and configured through the dashboard
        panel (perseus-vault/config.json, STORAGE_FLAT_JSON) or scoped env
        (PERSEUS_VAULT_URL / PERSEUS_VAULT_WORKSPACE); prompting for them
        on every setup run would slow the wizard for no required gain.
        No save_config override: the secret goes to .env via the core, and
        non-secrets live in the core-managed panel config."""
        return [
            {
                "key": "token",
                "description": "Perseus Vault MCP bearer token",
                "secret": True,
                "required": True,
                "env_var": "PERSEUS_VAULT_MCP_TOKEN",
                "url": "https://github.com/sowerkoku/Perseus-Continuum",
            },
        ]

    def backup_paths(self) -> List[str]:
        return [
            "~/.hermes/perseus-vault/",
            "~/.hermes/plugins/perseus-vault/",
        ]

    def get_status_config(self, provider_config: Dict[str, Any]) -> Dict[str, Any]:
        """Redacted view for `hermes memory status`."""
        self._load_config()
        return {
            "url": self._config.get("url", _DEFAULT_URL),
            "workspace_hash": self._workspace_hash or "(global)",
            "token": "set" if self._config.get("api_key") else "MISSING",
        }


def create_provider() -> PerseusVaultProvider:
    """Factory function for plugin registration."""
    return PerseusVaultProvider()
