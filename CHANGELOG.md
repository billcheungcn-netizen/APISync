# Changelog

## v1.0.0 (2026-12-28)

Initial open-source release of **APISync** (MIT License).

### Highlights
- Multi-upstream New API synchronization console (Web UI + CLI) with isolated per-upstream circuit breakers.
- Automatic mirror pricing (`ModelPrice`, `ModelRatio`, `CompletionRatio`, `tiered_expr`) with rise-first ordered writes and managed key-level rollback snapshots.
- Unified channel type decision engine (`channel_type_overrides` > auto-detect `24 Gemini` for all-image Gemini groups > preserve existing type when endpoint metadata is unknown > default `1 OpenAI`), plus inline dropdown switching in the Web console.
- Managed universal multi-upstream `/v1/videos` task plugin (`plugins/universal-video-relay.js`) supporting prefixed model mapping and automatic full refund on failure.
- AES-256-GCM encrypted credential vault, automatic key-to-group model verification, billing reconciliation, and loss quarantine.
