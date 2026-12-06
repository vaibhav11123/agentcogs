# Security model

- Workspace auth is a bearer API key. Keys are stored hashed (`workspace_api_keys.key_hash`); plaintext appears only at creation time.
- All SQL uses asyncpg `$1` placeholders. No ORM. No string-interpolated queries.
- Ingest and admissions are rate-limited per workspace. Bench sets `INGEST_RATE_LIMIT` high; product default stays low.
- SDK failures on emit go to the outbox; they do not raise into the caller’s hot path when using `emit_event`.
- Enforce mode closes the loop: admission `busy`/`exceeded` and Redis rebuild `503` become hard stops. Monitor mode fails open on admission transport errors.
