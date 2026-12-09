//! #AUTOAUTH: server-minted trust admission for authenticated MCP sessions.
//!
//! Opt-in policy (`PERSEUS_VAULT_ADMISSION_AUTOAUTHENTICATED=1`, default OFF):
//! for `remember` calls that arrive on an MCP session with a transport-stamped
//! identity (`requesting_agent_id`) and valid Bearer auth, the server mints the
//! `admission_source` journal event itself — HMAC-attested with the
//! server-held key — and synthesizes an authoritative `AdmissionRequest`.
//! The write then flows through the exact same governed path as a
//! client-supplied authoritative envelope (evaluate -> binding check ->
//! admitted writer), so traceability (journal receipt + hash-only provenance)
//! is identical and no new write path is introduced.
//!
//! Guarantees:
//! - The HMAC key never leaves the server; the client cannot forge it.
//! - Only transport-authenticated sessions with a captured identity qualify;
//!   CLI/unauthenticated writes keep the legacy proposed/review flow.
//! - Denials are never silent: the caller logs a structured `autoauth_denied`
//!   line and the response keeps `outcome_class=pending_approval`,
//!   `serveable=false`, with the denial reason in provenance.
//! - Revert is exact: the flag is read once per process; unsetting it and
//!   restarting restores the previous behavior byte-for-byte. Entities
//!   admitted while enabled stay active (they are real writes with durable
//!   receipts); no policy state persists in the DB.

use crate::db::Database;
use crate::models::JournalEvent;
use crate::tools::RememberArgs;
use crate::trust_admission::AdmissionRequest;
use serde_json::json;
use std::sync::OnceLock;
use uuid::Uuid;

/// Environment variable that enables the policy. Default OFF.
pub const ENABLE_ENV: &str = "PERSEUS_VAULT_ADMISSION_AUTOAUTHENTICATED";

/// Operator policy flag. Read once per process (restart to flip) so revert
/// semantics are exact and there is no partial-state window.
pub fn enabled() -> bool {
    static ENABLED: OnceLock<bool> = OnceLock::new();
    *ENABLED.get_or_init(|| {
        std::env::var(ENABLE_ENV)
            .map(|value| value.trim() == "1")
            .unwrap_or(false)
    })
}

/// Task-relevance floor for server-minted admissions. `evaluate()` suppresses
/// anything below 5000 bps; an authenticated agent writing deliberately is by
/// definition task-relevant. 9000 matches the client convention used by the
/// Hermes plugin.
const AUTOAUTH_TASK_RELEVANCE_BPS: u16 = 9000;

/// Ingestion channel marker for server-minted admissions (audit-visible).
const AUTOAUTH_INGESTION_CHANNEL: &str = "mcp-autoauth";

/// Stable denial reason codes (logged as `autoauth_denied reason=<code>`).
pub const DENY_AGENT_IDENTITY_MISSING: &str = "autoauth_agent_identity_missing";
pub const DENY_HMAC_KEY_MISSING: &str = "autoauth_hmac_key_missing";
pub const DENY_ATTESTATION_FAILED: &str = "autoauth_attestation_failed";
pub const DENY_JOURNAL_MINT_FAILED: &str = "autoauth_journal_mint_failed";
pub const DENY_CANONICALIZATION_FAILED: &str = "autoauth_canonicalization_failed";

/// Mint the server-authenticated admission source event and synthesize the
/// authoritative `AdmissionRequest` that carries it.
///
/// `body` must be the canonicalized semantic body at the point of the write
/// (before admission/provenance embedding), identical to what
/// `authoritative_source_is_bound` and the durable boundary will digest.
///
/// `Err(reason)` is a DENIAL with a stable reason code: the caller must log
/// it and fall back to the legacy proposed flow (never a silent success).
pub fn mint_admission_request(
    db: &Database,
    args: &mut RememberArgs,
    body: &str,
) -> Result<AdmissionRequest, String> {
    let requesting_agent_id = args.requesting_agent_id.trim();
    if requesting_agent_id.is_empty() || args.agent_id.trim().is_empty() {
        return Err(DENY_AGENT_IDENTITY_MISSING.to_string());
    }
    // The binding check in `authoritative_source_is_bound` compares the
    // request's actor_kind/actor_identity against the RAW write args, and
    // `evaluate()` rejects an empty actor_kind. Normalize an empty actor_kind
    // to "assistant" (the semantically correct kind for an agent write) so the
    // binding, evaluate(), and the durable boundary all see one consistent
    // non-empty value. The mutation is scoped to autoauth writes only (the
    // caller invokes this solely when a.admission.is_none() && autoauth is
    // enabled), so client-supplied envelopes are never touched.
    if args.actor_kind.trim().is_empty() {
        args.actor_kind = "assistant".to_string();
    }
    let actor_kind = args.actor_kind.trim();
    let workspace_hash = args.workspace_hash.trim();

    let record_digest = crate::tools::canonical_admission_body_digest(body)
        .map_err(|e| format!("{DENY_CANONICALIZATION_FAILED}: {e}"))?;

    // Fail fast when the server HMAC key is not configured: the source event
    // cannot be attested without it.
    let hmac_key = std::env::var(crate::trust_admission::ADMISSION_SOURCE_HMAC_KEY_ENV)
        .unwrap_or_default();
    if hmac_key.trim().is_empty() {
        return Err(DENY_HMAC_KEY_MISSING.to_string());
    }

    let binding = json!({
        "record_digest": record_digest,
        "source_identity": requesting_agent_id,
        "workspace_hash": workspace_hash,
        "actor_kind": actor_kind,
        "actor_identity": args.agent_id.trim(),
    });
    let evaluated_json = crate::tools::admission_source_binding_hash(
        &record_digest,
        requesting_agent_id,
        workspace_hash,
        actor_kind,
        args.agent_id.trim(),
    );
    let attestation_digest =
        crate::trust_admission::admission_source_attestation_digest(&binding, requesting_agent_id)
            .map_err(|e| format!("{DENY_ATTESTATION_FAILED}: {e}"))?;

    let mut acted: serde_json::Value = serde_json::from_str(&crate::tools::hash_only_public_journal_payload(
        &json!({"kind": "server_autoauth"}),
    ))
    .map_err(|e| format!("{DENY_JOURNAL_MINT_FAILED}: receipt serialization: {e}"))?;
    acted["attestation_digest"] = json!(attestation_digest);

    let now = crate::db::now_ms();
    let event = JournalEvent {
        id: format!("jrn-{}", Uuid::new_v4().simple()),
        event_type: "admission_source".to_string(),
        evaluated_json,
        acted_json: acted.to_string(),
        forward_json: crate::tools::hash_only_public_journal_payload(&json!({
            "next": "auto-admitted at write time (authenticated MCP session; server-minted source)"
        })),
        category: args.category.clone(),
        key: args.key.clone(),
        entity_id: String::new(),
        agent_id: requesting_agent_id.to_string(),
        workspace_hash: workspace_hash.to_string(),
        created_at_unix_ms: now,
    };
    let source_event_id = event.id.clone();
    db.journal_authenticated_admission_source(&event)
        .map_err(|e| format!("{DENY_JOURNAL_MINT_FAILED}: {e}"))?;

    let global = workspace_hash.is_empty();
    Ok(AdmissionRequest {
        record_digest,
        source_identity: requesting_agent_id.to_string(),
        authorization_scope: workspace_hash.to_string(),
        ingestion_channel: AUTOAUTH_INGESTION_CHANNEL.to_string(),
        workspace_hash: workspace_hash.to_string(),
        source_trust: "authoritative".to_string(),
        valid_from_unix_ms: now,
        recorded_at_unix_ms: now,
        task_relevance_bps: AUTOAUTH_TASK_RELEVANCE_BPS,
        instruction_bearing: false,
        contradicts_authoritative: false,
        source_event_id: Some(source_event_id),
        actor_kind: Some(actor_kind.to_string()),
        actor_identity: Some(args.agent_id.trim().to_string()),
        validated: true,
        scope: if global { "global".to_string() } else { String::new() },
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enabled_is_bool_and_env_gated() {
        // Smoke: the helper is callable; the OnceLock caches per process.
        let _ = enabled();
    }

    #[test]
    fn denial_reason_codes_are_stable() {
        assert_eq!(DENY_AGENT_IDENTITY_MISSING, "autoauth_agent_identity_missing");
        assert_eq!(DENY_HMAC_KEY_MISSING, "autoauth_hmac_key_missing");
        assert_eq!(DENY_ATTESTATION_FAILED, "autoauth_attestation_failed");
        assert_eq!(DENY_JOURNAL_MINT_FAILED, "autoauth_journal_mint_failed");
        assert_eq!(DENY_CANONICALIZATION_FAILED, "autoauth_canonicalization_failed");
    }

    fn temp_db() -> (crate::db::Database, String) {
        let path = std::env::temp_dir().join(format!(
            "perseus_vault-test-autoauth-{}.db",
            uuid::Uuid::new_v4()
        ));
        let path_str = path.to_str().unwrap().to_string();
        let db = crate::db::Database::open(&path_str).expect("open temp db");
        (db, path_str)
    }

    fn args_json(agent_id: &str, workspace_hash: &str) -> serde_json::Value {
        serde_json::json!({
            "category": "insight",
            "key": "autoauth-unit-test",
            "body_json": "{\"summary\":\"autoauth unit test\"}",
            "agent_id": agent_id,
            "requesting_agent_id": "unit-client-session",
            "workspace_hash": workspace_hash
        })
    }

    #[test]
    fn mint_synthesizes_an_authoritative_durable_save_request() {
        // The server HMAC key must be present for attestation. Set it to the
        // same value the cfg(test) fallback uses so no other test observes a
        // difference.
        std::env::set_var(
            crate::trust_admission::ADMISSION_SOURCE_HMAC_KEY_ENV,
            "test-admission-source-key",
        );
        let (db, path_str) = temp_db();
        let mut args: crate::tools::RememberArgs =
            serde_json::from_value(args_json("unit-agent", "")).expect("deserialize args");
        let body = "{\"summary\":\"autoauth unit test\"}";

        let request = mint_admission_request(&db, &mut args, body).expect("mint must succeed");

        // Empty actor_kind is normalized to "assistant" (and args mutated so the
        // envelope-branch binding check sees one consistent non-empty value).
        assert_eq!(args.actor_kind, "assistant");
        assert_eq!(request.actor_kind.as_deref(), Some("assistant"));
        assert_eq!(request.actor_identity.as_deref(), Some("unit-agent"));
        assert_eq!(request.source_identity, "unit-client-session");
        assert_eq!(request.workspace_hash, "");
        assert_eq!(request.scope, "global");
        assert!(!request.source_event_id.clone().unwrap().is_empty());
        assert_eq!(
            request.record_digest,
            crate::tools::canonical_admission_body_digest(body).unwrap()
        );

        // evaluate() must classify it as an authoritative, durable SAVE — the
        // exact evidence the durable boundary will accept.
        let evidence = crate::trust_admission::evaluate(&request).expect("evaluate must succeed");
        assert!(evidence.authoritative);
        assert!(evidence.durable);
        assert_eq!(evidence.outcome, "admitted");
        assert_eq!(
            evidence.outcome_class,
            Some(crate::trust_admission::AdmissionOutcomeClass::Save)
        );
        assert_eq!(evidence.source_event_id, request.source_event_id);

        // A second mint over the same identity mints a FRESH source event
        // (no identifier reuse / collision).
        let request2 = mint_admission_request(&db, &mut args, body).expect("second mint");
        assert_ne!(request.source_event_id, request2.source_event_id);

        drop(db);
        let _ = std::fs::remove_file(&path_str);
    }

    #[test]
    fn mint_denies_without_agent_identity() {
        // No env var needed: the identity check runs before the HMAC check.
        let (db, path_str) = temp_db();
        let mut args: crate::tools::RememberArgs =
            serde_json::from_value(args_json("", "")).expect("deserialize args");
        let err = mint_admission_request(&db, &mut args, "{}").unwrap_err();
        assert_eq!(err, DENY_AGENT_IDENTITY_MISSING);
        drop(db);
        let _ = std::fs::remove_file(&path_str);
    }
}
