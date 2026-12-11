# Privacy Policy

> Full privacy policy for Perseus Vault. For the product overview and install, see the [README](README.md).

Perseus Vault is a **local-first MCP server** — it runs entirely on your machine.

### Data Collection
- **No data collection.** Perseus Vault does not collect, transmit, or phone home any user data, usage statistics, or telemetry.
- All data remains in your local SQLite database file.

### Data Usage & Storage
- All memory entities, journal entries, and state are stored locally in a SQLite database at the path you specify via `--db`.
- Optional **AES-256-GCM encryption at rest** is available — when enabled, entity bodies are encrypted before storage.
- No data is shared with Perseus Computing LLC or any third party.

### Third-Party Sharing
- **None.** Perseus Vault is fully air-gapped by default. No API calls, no cloud services, no external network requests.
- The optional dense vector embeddings feature uses a locally-compiled model — no external embedding API is called.

### Data Retention
- You control retention with four distinct lifecycle operations (see
  `docs/specs/data-boundaries-retention-lifecycle.md`): soft-delete
  (`perseus_vault_forget`, content recoverable), expiry (`perseus_vault_expire`, time-based
  `status='expired'` with content retained), redaction (`perseus_vault_redact`,
  content scrubbed to hash-only, metadata kept), and physical erasure
  (`perseus_vault_erase`, removal across all derived layers with permanent re-ingest
  suppression). `perseus_vault_purge` reclaims space from archived rows.
- No automatic off-machine backup is performed.

### Contact
- **Email:** contacto@77d.cl
- **GitHub:** [sowerkoku/Perseus-Continuum](https://github.com/sowerkoku/Perseus-Continuum)

