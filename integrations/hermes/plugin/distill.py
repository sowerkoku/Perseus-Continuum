"""Perseus Vault plugin: session-end distillation (the only distill path).

Extracted verbatim from the monolith provider as a mixin. Safe-consumption
order: read draft checkpoints -> evidence -> distill -> VERIFY persistence
-> only then mark consumed; crash-safe via the content-keyed distillation
receipt. Scoped capture only for primary agent contexts; never a global
consolidate (that is the server cron's nightly job).
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Dict, List

from .config import SESSION_CAPTURE_MAX_CHARS

logger = logging.getLogger(__name__)


class SessionDistillMixin:
    """End-of-session capture/distill mixed into the provider class."""

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        """Final distillation for the session (primary contexts only).

        Safe-consumption order (review condition 2): read draft
        checkpoints -> use them as evidence -> distill -> VERIFY
        persistence -> only then mark checkpoints consumed. A crash
        between distillation and marking is recovered idempotently
        through the content-keyed distillation receipt. No global
        consolidate — that is the server cron's nightly job."""
        if not self._enabled or not self._client:
            return
        if self._agent_context != "primary":
            return  # cron/subagent sessions would pollute shared memory
        checkpoints, ck_state = self._draft_checkpoints()
        already, rc_state = self._consumed_checkpoint_keys()
        if ck_state != "complete" or rc_state != "complete":
            # R3 fail-closed, explicit tri-state: a recovery is
            # processed ONLY when provably COMPLETE. FAILED or
            # TRUNCATED on either lookup aborts the cycle: no
            # capture, no receipts, no marking, buffer untouched.
            # Nothing is lost — the next session-end re-reads fully.
            logger.warning(
                "perseus-vault: recovery incomplete (checkpoints=%s, "
                "receipts=%s) — aborting consumption cycle; state "
                "preserved for a later retry", ck_state, rc_state)
            return
        # Transient 'no_match' band (authorized 2026-11-08): fires ONLY
        # when ALL hold — the listing is empty, the server itself
        # reported diagnostic 'no_match', ZERO receipts exist, and BOTH
        # listings completed (FAILED/TRUNCATED aborted above; transport
        # errors yield saw_no_match=False and never re-enter). At most
        # two additional scoped reads, one second apart. Nothing is
        # marked consumed by retries alone: the decision below is the
        # same normal path; if every read stays empty the behavior is
        # unchanged fail-closed (no capture, no receipts, no marking).
        if (not checkpoints and not already and self._session_label
                and ck_state == "complete" and rc_state == "complete"
                and getattr(self, "_draft_initial_diagnostic", None)
                == "no_match"):
            for attempt in range(self._NO_MATCH_RETRIES):
                # one second between reads, including before the first
                time.sleep(self._NO_MATCH_RETRY_DELAY)
                found, probe_state, saw_no_match = self._probe_draft_listing()
                logger.warning(
                    "perseus-vault: empty+no_match checkpoint listing "
                    "with zero receipts — scoped re-read %d/%d: %d found "
                    "(state=%s)", attempt + 1, self._NO_MATCH_RETRIES,
                    len(found), probe_state)
                if found:
                    checkpoints, ck_state = found, probe_state
                    break
                if probe_state != "complete" or not saw_no_match:
                    break
        fresh = [(k, b) for (k, b) in checkpoints if k and k not in already]
        entries = []
        for t in self._turn_buffer:
            if t["user"]:
                entries.append(("USER", t["user"]))
            if t["assistant"]:
                entries.append(("ASSISTANT", t["assistant"]))
        text_parts: List[str] = []
        processed: List[Any] = []   # EXACTLY what enters this capture (R1)
        total = 0
        for ck_key, ck_body in fresh:
            chunk = f"[checkpoint {ck_key[:24]}] {ck_body['evidence']}"
            if total + len(chunk) > SESSION_CAPTURE_MAX_CHARS:
                if total:
                    # Stop here: the REMAINDER stays draft and is
                    # recovered by a later session-end (partial capture
                    # resumes, nothing is silently consumed).
                    break
                # Oversized single item: include it truncated (its full
                # body remains durable in the Vault entity itself).
                chunk = chunk[:SESSION_CAPTURE_MAX_CHARS]
            text_parts.append(chunk)
            total += len(chunk)
            processed.append((ck_key, ck_body))
        for role, content in entries:
            if not isinstance(content, str) or not content.strip():
                continue
            chunk = f"{role}: {self._redact(content.strip())}"
            if total + len(chunk) > SESSION_CAPTURE_MAX_CHARS:
                break
            text_parts.append(chunk)
            total += len(chunk)
        if not text_parts:
            # Nothing new to distill. Only items whose consume-receipt
            # was CONFIRMED earlier are safe to mark consumed; any
            # unprocessed draft stays available for a later session-end.
            self._mark_checkpoints_consumed(
                [(k, b) for (k, b) in checkpoints if k in already])
            return
        # Session-keyed preamble: the capture distiller derives keys from
        # headlines, so a constant preamble collided across every session
        # (interference >=0.9 -> write-quarantine flood).
        transcript = self._deaccent(
            f"[session {self._session_id[:12]}] Session transcript to distill "
            "into durable memories "
            "(facts, decisions, corrections, lessons only; skip chit-chat; "
            "never include secret values):\n\n" + "\n\n".join(text_parts))
        digest = hashlib.sha1(transcript.encode()).hexdigest()[:12]
        if digest not in self._captured_hashes:
            try:
                res = self._client.call_tool(
                    "perseus_vault_capture",
                    {"text": transcript, "max_entities": 5,
                     "agent_id": getattr(self, "_write_agent_id", "") or self._agent_label},
                    timeout=15)
            except Exception as e:
                logger.warning("perseus-vault session capture failed: %s", e)
                return
            if not res.get("ok"):
                logger.warning("perseus-vault session capture rejected: %s",
                               (res.get("text", "") or "")[:200])
                return
            # Persistence VERIFIED -> receipts for PROCESSED items only,
            # then consumption marking for receipt-CONFIRMED items only
            # (R1: unprocessed fresh checkpoints are never consumed;
            # R2: unconfirmed receipts never count as persisted).
            self._captured_hashes.add(digest)
            confirmed = self._write_consume_receipts(processed)
        else:
            confirmed = []
        retryable = [(k, b) for (k, b) in checkpoints if k in already]
        if confirmed or retryable:
            self._mark_checkpoints_consumed(confirmed + retryable)
        self._turn_buffer.clear()

