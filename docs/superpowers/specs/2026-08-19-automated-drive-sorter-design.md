# Automated Azure Drive Sorter Design

**Status:** Proposed design for review  
**Date:** 2026-08-19  
**Behavioural reference:** `Manual_ZIP_Inspector_Extractor.ipynb` (must remain unchanged)  
**Local workspace:** `/sorter`  
**Google Drive remote:** `gdrive`

## 1. Purpose and scope

The Azure Drive Sorter is a continuously running, crash-resumable service that discovers archive work in Google Drive, stages only a disk-safe amount of data locally, validates and extracts archives, deduplicates and organises their contents, performs optional media analysis, uploads results, verifies the remote results, cleans the local workspace, and continues automatically.

The steady-state flow is:

```text
Google Drive intake
  -> discover archive jobs
  -> persistent SQLite queue
  -> disk-space safety check
  -> download one safe batch/archive set
  -> inspect and integrity-test
  -> extract
  -> deduplicate / organise / media process
  -> upload results
  -> verify remote results
  -> clean local workspace
  -> continue automatically
```

This specification defines the complete target architecture. The first implementation must use synthetic local fixtures only. It must not process the real Google Drive queue, upload to Drive, or move, rename, overwrite, or delete Drive content.

## 2. Non-negotiable invariants

1. Google Drive source objects are immutable. No source deletion, move, rename, overwrite, or metadata mutation is permitted without a separately recorded human approval for the exact operation and target set.
2. Discovery is read-only and idempotent. Repeated listings cannot create duplicate active jobs.
3. A multipart archive set is one logical job and is never partially processed.
4. At most the disk-safe admitted work is downloaded. Free-space checks are repeated before download and extraction.
5. Local cleanup never occurs until the required remote verification has succeeded or the job has been explicitly abandoned by an operator.
6. Every state transition is committed durably before the next externally visible action begins.
7. Crash recovery may repeat an idempotent action but must never silently skip required validation or verification.
8. Ambiguous, unsupported, encrypted, corrupt, or policy-sensitive work enters the exception/review queue rather than guessing.
9. Application code never embeds Google credentials, rclone configuration, secrets, or approval tokens.
10. Notebook source remains unchanged and is used only as a behavioural and safety reference.
11. Development and automated tests use synthetic local fixtures and fake adapters. Real remote writes are disabled by configuration and policy guard.
12. Detailed diagnostics go to structured log and report files; console and systemd journal output remains concise.

## 3. Architectural approach

Use a modular Python service with a durable SQLite control plane, a single admission controller for disk safety, isolated worker processes for risky archive/media operations, a storage adapter boundary, and a FastAPI-based browser dashboard. Run the scheduler/worker and web dashboard as separate systemd services that share the database but not in-memory state.

SQLite is appropriate for the initial single-host deployment because it provides transactional state and simple recovery without another managed service. The design deliberately confines database writes to short transactions, uses WAL mode, and uses leases so multiple processes cannot process the same job. If write contention or multi-host execution is later required, the repository interfaces allow migration to PostgreSQL.

## 4. Component boundaries

### 4.1 Configuration and policy

Loads validated configuration from a root-owned environment file plus non-secret application configuration. It defines workspace paths, remote names, intake/output roots, concurrency, disk reserves, archive limits, allowed formats, verification policy, and feature gates. Policy is immutable during a job attempt and its effective version is recorded with the attempt.

### 4.2 Storage adapters

Provide discovery, metadata, download, upload, and verification operations without exposing rclone command construction to business logic. Initial adapters are:

- `LocalStorageAdapter` for synthetic fixtures and tests.
- `RcloneStorageAdapter` for the `gdrive` remote, disabled for writes until explicitly enabled.
- `ReadOnlyStorageAdapter` wrapper that rejects every mutation, used for discovery and all development environments.

### 4.3 Discovery service

Lists configured intake prefixes, normalises remote object metadata, identifies archive candidates, groups multipart sets, and upserts jobs. It never downloads content and never writes to Drive.

### 4.4 Queue repository and scheduler

Persist jobs, parts, attempts, artifacts, leases, events, exceptions, approvals, and verification results. The scheduler selects the oldest eligible job whose complete set fits admission constraints. It does not perform archive or storage work itself.

### 4.5 Admission and workspace manager

Owns allocation under `/sorter`. It reserves disk capacity transactionally, creates job-scoped directories, enforces path containment, records actual usage, and safely cleans terminal workspaces.

### 4.6 Archive engine

Inspects, validates, integrity-tests, and extracts one logical archive set behind a format-neutral interface. Format drivers are isolated for ZIP, 7z, and RAR. Drivers return structured manifests and never choose organisational destinations.

### 4.7 Content pipeline

Consumes the extracted manifest, calculates content identity, detects duplicates, applies organisation rules, invokes media processors, and produces an immutable output manifest plus a review manifest.

### 4.8 Publication service

Uploads staged output into a job-specific, non-overwriting remote prefix, verifies remote objects, and atomically marks publication complete in SQLite. It cannot delete or alter source objects.

### 4.9 Review service

Surfaces exceptional cases and records human decisions with actor, timestamp, reason, scope, and before/after policy. Approval records are narrow, expiring where appropriate, and never inferred from a UI click unrelated to the affected objects.

### 4.10 Dashboard

Provides read-mostly operational views, responsive review workflows, job controls, health status, storage capacity, logs, manifests, and explicit approvals. It communicates with services through repository/service interfaces rather than editing SQLite directly.

## 5. Storage adapter design

The domain-facing interface uses opaque object identifiers and POSIX-style remote paths:

```text
list(prefix, cursor) -> page[RemoteObject]
stat(object_ref) -> RemoteObject
open_download(object_ref, local_partial_path, progress) -> TransferReceipt
upload(local_path, destination_ref, immutable=True, progress) -> TransferReceipt
hash(object_ref, algorithms) -> RemoteHashes
list_tree(prefix) -> iterator[RemoteObject]
```

`RemoteObject` contains adapter name, stable remote ID when available, path, size, modification time, MIME type, hashes advertised by the provider, and a generation/revision token. Job identity uses stable ID plus revision when available; otherwise it uses normalised path, size, and modification time. Discovery records all observed fields so later changes are detectable.

The rclone adapter invokes `rclone` with an argument array, never a shell string. It uses `--config` supplied by configuration, machine-readable output where available, bounded retries, explicit timeouts, and per-job log files. Transfers write to `.partial-<uuid>` local files, validate byte counts/hashes, then atomically promote locally. The adapter must classify errors into retryable transport, authentication, quota/rate-limit, not-found/revision-changed, conflict, and permanent policy errors.

To minimise Azure-to-Google outbound transfer:

- Discovery uses remote metadata only.
- Archive central-directory range reads may be added only when supported and proven cheaper; the baseline downloads each admitted archive set once.
- Extracted content is hashed locally and uploaded once.
- Existing destination objects are compared using metadata/provider hashes before upload when reliable.
- Upload retries resume where rclone supports it and never restart completed verified objects unnecessarily.
- Thumbnails, logs, and internal intermediates are not uploaded unless policy requires them.

Remote writes require all of: production mode, a configured output prefix distinct from intake, a write-enabled adapter, and an approval-backed deployment feature gate. Tests cannot enable this gate.

## 6. Archive discovery and multipart grouping

Discovery recognises case-insensitive candidate patterns and validates them using complete folder listings:

- Single ZIP: `.zip`
- Traditional split ZIP: `.z01`, `.z02`, ... with terminal `.zip`
- Numeric split ZIP: `.zip.001`, `.zip.002`, ...
- 7z: `.7z` and `.7z.001`, `.7z.002`, ...
- RAR: `.rar` with `.r00`, `.r01`, ... and modern `.part01.rar`, `.part02.rar`, ...

Grouping occurs within one remote parent folder unless policy explicitly allows another scope. A canonical, case-folded basename and scheme identify the set. Sequence numbers must be contiguous from the scheme's required starting index. Every part becomes a `job_part`; the job is eligible only when the set appears complete and stable across two discovery passes separated by the configured stability interval.

Ambiguities enter review, including mixed naming schemes, duplicate sequence numbers, missing parts, inconsistent revisions, multiple terminal ZIPs, part-size changes between scans, and unknown extensions that resemble split archives. The system never concatenates files blindly. The archive driver receives the native first/terminal entry expected by its tool.

Google Takeout archives named as numbered independent ZIPs are independent jobs unless inspection proves they are a technical split set. Similar names alone must not merge archives.

## 7. Archive engine

The engine defines:

```text
probe(parts) -> ArchiveDescriptor
list_members(parts, limits) -> ArchiveManifest
integrity_test(parts, limits) -> TestResult
extract(parts, destination, limits, progress) -> ExtractionManifest
```

ZIP uses a Python driver for safe member inspection and extraction where possible, preserving the notebook's ZIP64, CRC, path traversal, symlink, encryption, temporary-file, and verified-copy behaviours. Split ZIP, 7z, and RAR use vetted command-line backends invoked without a shell and inside a restricted worker boundary. Tool versions and exit codes are recorded.

The engine does not install tools at runtime. Required executables are provisioned by deployment, pinned, health-checked at startup, and absent tools cause affected jobs to enter review. Password-protected archives are never brute-forced; they wait for an explicitly supplied secret stored outside logs and SQLite plaintext.

## 8. Job queue and state machine

### 8.1 States

```text
discovered
  -> awaiting_stability
  -> ready
  -> admitted
  -> downloading
  -> downloaded
  -> inspecting
  -> inspected
  -> integrity_testing
  -> validated
  -> extracting
  -> extracted
  -> processing
  -> processed
  -> awaiting_publication
  -> uploading
  -> uploaded
  -> verifying_remote
  -> verified
  -> cleaning
  -> completed
```

Side states are `retry_wait`, `review_required`, `blocked`, `cancelled`, and `failed_terminal`. `cancelled` means no new work starts; cleanup follows policy and remote content is untouched.

### 8.2 Transition rules

- Each transition checks the expected current state and lease owner in one transaction.
- An `attempt` records each pass through an external action.
- Retryable failures transition to `retry_wait` with exponential backoff and jitter.
- Policy, ambiguity, unsupported format, password, integrity, or safety failures transition to `review_required`.
- Exhausted retries become `failed_terminal` but retain manifests and workspace until reviewed.
- `completed` requires remote verification and successful cleanup.
- In development/local-only mode, publication is represented by a local fake adapter; it must never be confused with production verification.

## 9. SQLite schema

SQLite uses WAL mode, `foreign_keys=ON`, a busy timeout, UTC timestamps, explicit migrations, and periodic integrity checks/backups. Large logs and manifests live as files with database references; high-value summaries remain queryable.

### `jobs`

- `id TEXT PRIMARY KEY` (UUID)
- `job_key TEXT NOT NULL UNIQUE`
- `archive_kind TEXT NOT NULL`
- `multipart_scheme TEXT`
- `source_adapter TEXT NOT NULL`
- `source_parent TEXT NOT NULL`
- `display_name TEXT NOT NULL`
- `state TEXT NOT NULL`
- `priority INTEGER NOT NULL DEFAULT 100`
- `discovered_at TEXT NOT NULL`
- `stable_at TEXT`
- `next_attempt_at TEXT`
- `policy_version TEXT NOT NULL`
- `estimated_download_bytes INTEGER`
- `estimated_extract_bytes INTEGER`
- `reserved_bytes INTEGER NOT NULL DEFAULT 0`
- `review_reason TEXT`
- `created_at TEXT NOT NULL`
- `updated_at TEXT NOT NULL`
- `version INTEGER NOT NULL DEFAULT 0`

Indexes cover `(state, next_attempt_at, priority, discovered_at)` and `source_parent`.

### `job_parts`

- `id TEXT PRIMARY KEY`
- `job_id TEXT NOT NULL REFERENCES jobs(id)`
- `sequence_number INTEGER`
- `role TEXT NOT NULL`
- `remote_id TEXT`
- `remote_path TEXT NOT NULL`
- `size_bytes INTEGER NOT NULL`
- `modified_at TEXT`
- `revision TEXT`
- `provider_hash_json TEXT NOT NULL DEFAULT '{}'`
- `observed_at TEXT NOT NULL`
- `local_path TEXT`
- `local_hash_sha256 TEXT`
- `download_status TEXT NOT NULL`
- unique `(job_id, remote_path)` and `(job_id, sequence_number, role)` where applicable

### `attempts`

- `id TEXT PRIMARY KEY`
- `job_id TEXT NOT NULL REFERENCES jobs(id)`
- `stage TEXT NOT NULL`
- `attempt_number INTEGER NOT NULL`
- `status TEXT NOT NULL`
- `worker_id TEXT`
- `started_at TEXT NOT NULL`
- `finished_at TEXT`
- `error_class TEXT`
- `error_code TEXT`
- `error_summary TEXT`
- `detail_path TEXT`
- unique `(job_id, stage, attempt_number)`

### `leases`

- `job_id TEXT PRIMARY KEY REFERENCES jobs(id)`
- `worker_id TEXT NOT NULL`
- `acquired_at TEXT NOT NULL`
- `heartbeat_at TEXT NOT NULL`
- `expires_at TEXT NOT NULL`
- `boot_id TEXT NOT NULL`

### `artifacts`

- `id TEXT PRIMARY KEY`
- `job_id TEXT NOT NULL REFERENCES jobs(id)`
- `kind TEXT NOT NULL`
- `local_path TEXT`
- `remote_path TEXT`
- `size_bytes INTEGER NOT NULL`
- `sha256 TEXT`
- `media_type TEXT`
- `status TEXT NOT NULL`
- `metadata_json TEXT NOT NULL DEFAULT '{}'`
- `created_at TEXT NOT NULL`
- unique `(job_id, kind, local_path)` where non-null

### `duplicate_groups` and `duplicate_members`

Groups record algorithm, canonical artifact, disposition, review status, and reclaimable bytes. Members reference artifacts and store exact/perceptual similarity evidence. No duplicate is deleted automatically.

### `publications`

Records job, artifact, destination path, transfer receipt, expected size/hash, observed remote size/hash/revision, status, attempt count, and verification timestamp. Destination path is unique.

### `events`

Append-only state/audit events with job, type, severity, actor, timestamp, correlation ID, and compact JSON payload.

### `review_items`, `review_decisions`, and `approvals`

Review items contain category, severity, blocking flag, evidence paths, status, and resolution. Decisions record actor, action, rationale, and timestamp. Approvals separately record action type, exact target scope, expiration, authorising actor, and revocation. Approval scope cannot use an unrestricted wildcard for destructive remote actions.

### `workspace_reservations`

Records job, requested/reserved/observed bytes, filesystem device, creation/expiry timestamps, and release status.

### `schema_migrations` and `service_heartbeats`

Track migration history and health of scheduler, workers, dashboard, and discovery processes.

## 10. Disk-space management

All mutable job data lives under `/sorter/work/jobs/<job-id>/` with `incoming/`, `inspect/`, `extracted/`, `processed/`, `upload/`, `reports/`, and `tmp/`. Database and durable service logs live outside job cleanup roots under `/sorter/state/` and `/sorter/logs/`.

Admission estimates:

```text
required = download_bytes
         + bounded_estimated_uncompressed_bytes
         + processing_working_set
         + upload_staging_bytes
         + safety_reserve
```

The safety reserve is the greater of a configured fixed floor and percentage of filesystem capacity. The scheduler admits only when `free - active_reservations - required >= reserve`. It limits concurrent admitted jobs even when nominal space is available. Unknown expanded size requires a conservative policy limit or review.

Checks occur before admission, before each part download, before extraction, and during extraction based on observed growth. Drivers enforce per-job maximum members, maximum single-file size, maximum expanded bytes, maximum compression ratio, and maximum nesting. Crossing a limit stops the worker without deleting diagnostic evidence.

The service never relies solely on sparse-file reservation. Reservations are database accounting; real filesystem usage is measured. A periodic reconciler detects orphan workspaces and reservation drift.

## 11. Extraction safety

- Resolve every output beneath a pre-opened job extraction root.
- Reject absolute paths, drive-letter paths, UNC paths, null bytes, traversal, and platform-normalisation escapes.
- Reject symlinks, hard links, devices, FIFOs, sockets, and other special entries by default.
- Treat encrypted archives as review-required unless a secret is explicitly supplied.
- Integrity-test before extraction when the format supports it.
- Enforce file count, total bytes, single-file bytes, path length, nesting, and compression-ratio limits.
- Extract in an unprivileged worker with no Google Drive credentials and no access outside its job workspace.
- Apply CPU, memory, process, file-descriptor, and time limits.
- Write partial files exclusively, verify expected size, fsync where required, and atomically promote.
- Never follow links during traversal or cleanup.
- Record every member and disposition in a manifest.
- Treat archive bombs, malformed headers, tool crashes, or inconsistent listings as review-required.

## 12. Deduplication and organisation pipeline

Processing is manifest-driven and non-destructive:

1. Classify file type by signature/MIME, retaining the original extension and path as evidence.
2. Calculate SHA-256 for every regular file during the first unavoidable full read; reuse the digest for verification.
3. Group exact duplicates by size then SHA-256.
4. Select a proposed canonical member using deterministic policy: valid media, richest metadata, highest quality, then stable lexical tie-break.
5. Preserve all members in local evidence until publication is verified. Exact duplicates are omitted from the proposed publication only when policy allows; the manifest retains provenance for every omitted member.
6. Detect filename/path collisions independently of content duplicates.
7. Apply organisation rules to a virtual destination manifest, not by mutating sources.
8. Route uncertain dates, conflicting metadata, near-duplicates, and unsupported files to review.

Perceptual image hashes and optional video fingerprints produce review suggestions, never automatic deletions. The default publication policy keeps one exact-content object plus provenance metadata, but enabling omission of duplicates from remote output requires user approval. Original Google Drive archives remain untouched in all cases.

Organisation rules must be versioned and deterministic. A safe baseline is `type/year/month/filename`, with `unknown-date` and `other` fallbacks. The final naming policy, metadata precedence, and duplicate disposition are approval decisions before production publication.

## 13. Media-processing hooks

Media processors implement `supports(file_fact)` and `inspect(local_path) -> MediaFacts`. Initial optional hooks include:

- Images: dimensions, format, orientation, EXIF capture time, timezone evidence, camera/device, perceptual hash, thumbnail.
- Videos: container, codecs, duration, dimensions, rotation, creation-time evidence, thumbnail, optional fingerprint.
- Google Takeout: associate JSON sidecars with media using exact filename/path rules plus documented fallbacks.
- Live/motion media: identify related still/video pairs without merging originals.

Processors run in restricted workers, have timeouts, cannot write outside a job workspace, and return facts rather than choosing destinations. Metadata conflicts retain every source and confidence score. Thumbnails are local dashboard artifacts and are not uploaded by default.

## 14. Upload and remote verification

Publication uses a dedicated output prefix that must not overlap the intake prefix. The output layout includes a job-scoped staging namespace and a final immutable namespace. Because Google Drive lacks general atomic directory promotion, the database publication manifest is authoritative: objects become visible as a completed result only after every required object verifies.

For each artifact:

1. Re-stat the source parts and ensure their revisions still match discovery.
2. Select a deterministic destination path and fail on an unapproved conflict.
3. Check whether an identical remote destination already exists using reliable size/hash metadata.
4. Upload once through rclone with bounded retry and a unique transfer identity.
5. Stat the remote object and compare size, revision, and provider hash when available.
6. When provider hashes are absent or incomparable, download verification is avoided by default to minimise egress; instead use rclone's supported post-transfer verification plus size/revision and mark the assurance level. High-assurance byte-for-byte re-download is an explicit policy because it adds outbound cost.
7. Record verification evidence transactionally.
8. Mark the job `verified` only after every required object passes the configured assurance level.

Remote cleanup, source movement, and replacement are entirely outside the automated workflow. A future archival action requires a separately designed approval workflow.

## 15. Cleanup rules

- Clean only paths resolved beneath `/sorter/work/jobs/<validated-job-id>`.
- Never use user-controlled paths, unresolved variables, symlink-following traversal, or broad globs as cleanup roots.
- `incoming`, extraction, processing, and upload staging remain until remote verification succeeds.
- On `completed`, preserve compact reports/manifests and remove bulk workspace content.
- On retryable failure, preserve only artifacts needed to resume safely; partial transfers may remain when the adapter can validate and resume them.
- On review or terminal failure, preserve evidence subject to a configurable retention quota.
- Cleanup is its own durable state and is idempotent.
- Failed cleanup never changes a verified job back to unverified; it creates an operational alert and retries.
- An orphan reconciler may quarantine unknown directories but may not delete them automatically until their age and ownership are proven.

## 16. Crash and reboot recovery

At startup the recovery coordinator:

1. Records the current OS boot ID and service instance ID.
2. Expires leases whose heartbeat/boot ID is stale.
3. Reconciles non-terminal jobs with workspace contents, transfer receipts, manifests, and publications.
4. Demotes an interrupted state to the safest resumable checkpoint; it never advances based only on files existing.
5. Validates partial downloads before resume or restarts the individual part.
6. Re-runs integrity checks if their evidence is incomplete.
7. Reuses extracted/processed manifests only when inputs, policy version, tool version, sizes, and hashes match.
8. Re-verifies uploaded objects before skipping upload.
9. Rebuilds expired reservations from actual workspace size.
10. Emits recovery events and routes contradictions to review.

Workers heartbeat leases during long operations. External actions carry idempotency keys. SQLite transactions never remain open during network transfers or archive processing.

## 17. Logging and observability

Use structured JSON logs with UTC timestamp, level, service, job ID, attempt ID, stage, event code, correlation ID, and safe message. Detailed per-attempt logs live under `/sorter/logs/jobs/<job-id>/`; service logs rotate by size/time with retention limits. Console/journal logs contain startup, health, state changes, warnings, and concise failures only.

Never log credentials, rclone config contents, passwords, access tokens, raw EXIF location unless policy permits it, or full sensitive filenames at normal verbosity. The database event stream is an audit record, not a replacement for detailed logs.

Metrics include queue depth by state, oldest-ready age, stage durations, retry counts, bytes downloaded/uploaded, disk free/reserved/used, dedup savings, review backlog, worker heartbeat age, and remote API error rates. Health endpoints distinguish liveness, readiness, degraded remote access, and write-disabled safety mode.

## 18. Exception and review queue

Review categories include incomplete/ambiguous multipart set, encrypted archive, unsupported format/tool, corrupt archive, unsafe member, resource-limit violation, source revision change, destination conflict, verification mismatch, metadata/date conflict, near-duplicate, policy change, cleanup anomaly, and exhausted retry.

Each review item presents evidence, recommended safe actions, and impact. Allowed actions are category-specific: retry, wait for stability, supply secret, split/merge grouping override, skip job, choose destination, keep all duplicates, choose canonical copy, or abandon local workspace. Destructive Drive actions are not available in the initial dashboard.

Bulk decisions require an explicit preview of exact affected jobs and a confirmation. All decisions are reversible until publication where feasible and are audit logged.

## 19. Mobile-friendly web dashboard

The dashboard uses FastAPI server-rendered pages with progressive enhancement rather than requiring a heavy single-page application initially. It must work on narrow mobile screens and remain useful without JavaScript for core review actions.

Views:

- Overview: service health, disk capacity, active job, queue counts, review count, and write-disabled banner.
- Jobs: filterable state list, archive set/parts, estimates, progress, attempts, and manifests.
- Active job: stage timeline, transfer/extraction progress, concise logs, pause/cancel request.
- Review: evidence, safe options, explicit confirmation, and audit history.
- Results: output manifest, duplicate groups, organisation preview, media facts, publication assurance.
- Settings: read-only effective policy initially; secrets are never displayed.

Mutations use authentication, CSRF protection, POST-only actions, optimistic concurrency/version checks, and role checks. The dashboard never shells out or writes SQLite directly. Live progress uses server-sent events or polling from persisted state, so reconnects and service restarts are harmless.

## 20. systemd services

Initial deployment units:

- `drive-sorter-discovery.service` and timer: periodic read-only remote discovery.
- `drive-sorter-worker.service`: long-running scheduler/admission/worker coordinator; restart on failure with backoff.
- `drive-sorter-web.service`: dashboard bound to localhost or a protected reverse proxy.
- `drive-sorter-maintenance.service` and timer: database backup/check, log retention, reservation/orphan reconciliation, and metrics snapshot.

Units run as a dedicated unprivileged `drive-sorter` user, use an explicit working directory, restrictive umask, `NoNewPrivileges`, private temporary space where compatible, filesystem write allowlists limited to `/sorter/state`, `/sorter/work`, and `/sorter/logs`, and read-only application code. The archive worker receives no rclone credentials; only discovery/download/publication components get the minimum adapter capability required.

Startup ordering requires mounted `/sorter`, validated configuration, database migration, and health checks. Graceful stop ceases admissions, requests worker cancellation at safe boundaries, persists state, and releases or expires leases correctly.

## 21. Security boundaries

- Trust boundary 1: Google Drive names, metadata, and bytes are untrusted input.
- Trust boundary 2: archive tools parse adversarial data and run isolated without remote credentials.
- Trust boundary 3: the dashboard accepts untrusted browser input and exposes only authenticated, authorised actions.
- Trust boundary 4: rclone credentials are readable only by the storage-transfer service account.
- Trust boundary 5: SQLite and manifests are trusted control data but validated against filesystem/remote evidence after crashes.

Command invocations use fixed executable paths and argument arrays. Remote paths are data, never shell fragments. All local paths pass containment checks. Uploaded filenames are normalised by a versioned policy while original names remain in manifests. Dependencies and archive tools are pinned and scanned. Network egress is limited to required Google/Azure endpoints where operationally possible.

The development profile enforces local adapters, synthetic fixture roots, and remote-write denial in code and configuration. A production mode cannot be enabled solely through the dashboard.

## 22. Test strategy

Development follows test-driven development: write a failing test, verify the expected failure, implement the smallest behaviour, then run focused and broader tests. No test may use the real `gdrive` remote unless it belongs to a separately approved, read-only integration suite; no automated test may perform a destructive remote action.

### Unit tests

- State transitions, leases, retry/backoff, idempotency, and migrations.
- Multipart grouping for complete, incomplete, ambiguous, and changing sets.
- Disk estimates, reservations, concurrency admission, and low-space stops.
- Path traversal and special-member rejection across formats.
- Destination naming, exact duplicate grouping, metadata precedence, and organisation rules.
- Storage error classification and remote-write feature gates.
- Cleanup containment and terminal-state prerequisites.

### Synthetic archive fixtures

Generate small local fixtures for valid ZIP/ZIP64, split sets supported by provisioned tools, corruption, missing parts, encrypted archives, traversal, absolute paths, symlinks, high compression ratio, excessive count, duplicate files, collisions, Unicode/case edge cases, images/videos with controlled metadata, and Takeout-style sidecars. Fixtures contain no real user data and destructive tests operate only inside per-test temporary directories.

### Adapter contract tests

Run the same suite against an in-memory/fake adapter and `LocalStorageAdapter`: pagination, revision changes, partial transfers, retry classification, conflicts, upload receipts, hash availability, and verification levels. Rclone command construction is tested with a fake executable that records argument arrays.

### Integration tests

- SQLite plus worker restart at every state boundary.
- Process termination during download, extraction, processing, upload, verification, and cleanup.
- Disk exhaustion simulated by policy/quota adapters, not by filling `/sorter`.
- Multiple worker contenders and lease expiry.
- End-to-end local intake to local verified output.
- Dashboard authentication, CSRF, concurrency conflicts, mobile viewport, and review decisions.

### Security tests

Use malicious archive corpora created locally, property-based path tests, dependency scanning, secret/log redaction tests, command-injection path cases, and cleanup boundary tests. Never execute payloads embedded in fixtures.

### Acceptance gates

Before enabling real Drive discovery: local end-to-end and recovery tests pass. Before enabling real read-only discovery: inspect the exact rclone commands and remote scope. Before enabling production upload: approve the destination root, verification assurance, collision policy, dedup disposition, cost limits, and rollback procedure. Destructive source actions require a future separate design and approval.

## 23. Phased implementation order

### Phase 0: Repository and safety baseline

Establish package layout, pinned development dependencies, configuration validation, local-only safety profile, logging, SQLite migrations, and synthetic-fixture tooling. No Google Drive access.

### Phase 1: Durable queue and local vertical slice

Implement storage contracts with `LocalStorageAdapter`, discovery, single ZIP grouping, SQLite jobs/parts/events, state transitions, leases, disk reservations, safe ZIP inspection/extraction, local publication/verification, cleanup, and crash-recovery tests. This phase must produce a continuously runnable local pipeline using synthetic fixtures.

### Phase 2: Read-only Google Drive discovery and downloads

Implement `RcloneStorageAdapter` list/stat/download behind read-only enforcement. Validate pagination, stable identity, rate limits, revisions, transfer receipts, and egress-aware behaviour. Production Drive queue processing remains disabled; operators review discovery results only.

### Phase 3: Multipart and additional archive formats

Add grouping and drivers for traditional/numeric split ZIP, 7z, and RAR with isolated tools, strict limits, integrity tests, and synthetic fixtures. Unsupported/encrypted cases flow to review.

### Phase 4: Deduplication, organisation, and media facts

Add SHA-256 identity, duplicate groups, deterministic virtual organisation, image/video metadata hooks, Takeout sidecars, previews, and review decisions. No automatic source deletion.

### Phase 5: Dashboard and operational controls

Deliver authenticated mobile-friendly overview, job/review/result pages, persisted progress, pause/cancel requests, metrics, and audit history.

### Phase 6: Controlled publication

After explicit approval of the Drive output root and policies, enable non-overwriting uploads to a dedicated prefix, remote verification, publication recovery, and cost monitoring. Start with a separately approved synthetic canary, not the real archive queue.

### Phase 7: systemd hardening and unattended operation

Install hardened units, rotation, backups, maintenance, alerts, graceful restart, boot recovery, and runbooks. Conduct failure-injection soak tests before processing any real queue.

### Phase 8: Real queue pilot

Requires a new explicit approval. Process a small, named, non-sensitive archive set with conservative limits and human review, then evaluate evidence before widening scope.

## 24. Specification self-review

### Contradictions resolved

- Continuous automation is compatible with human review because ordinary cases advance automatically while exceptional or policy-sensitive cases block individually.
- Minimising outbound transfer does not weaken verification silently: verification has recorded assurance levels, and costly re-download is an explicit policy.
- Cleanup follows verification, but verified publication records and compact reports persist outside the cleanup root.
- Multiple archive formats do not imply unsafe generic extraction; each format has a bounded driver behind one interface.
- SQLite supports separate services through short WAL transactions and leases; multi-host scaling is explicitly out of scope.

### Missing-requirement check

The design covers Google Drive intake through `gdrive`, persistent SQLite state, batching/disk protection, ZIP/7z/RAR/multipart formats, deduplication, organisation, media hooks, verified publication, cleanup, reboot recovery, continuous systemd operation, mobile dashboard, exceptional human review, immutable sources, synthetic TDD fixtures, modular boundaries, and notebook preservation.

### Unsafe-behaviour check

Remote writes are multiply gated; remote destructive operations are absent. Archive parsing is isolated and bounded. Cleanup is contained and post-verification. Ambiguity fails closed into review. Development cannot access a write-capable remote adapter. No real queue is processed by the design stage.

### Scope check

The target is too broad for one implementation plan. Each numbered phase must receive its own reviewed implementation plan and independently testable delivery. Phase 1 is the first implementation slice after this specification is approved.

## 25. Decisions requiring owner approval before production use

1. Exact Google Drive intake and dedicated output prefixes; they must not overlap.
2. Whether exact duplicates are omitted from published output or all copies are retained by default.
3. Final organisation hierarchy and metadata/date precedence.
4. Acceptable remote-verification assurance versus re-download egress cost.
5. Permitted 7z/RAR backend packages and licensing posture.
6. Disk reserve, maximum archive expansion, concurrency, retention, and cost limits based on the Azure host size.
7. Dashboard authentication method and exposure boundary (private network, VPN, or reverse proxy).
8. A separate explicit approval before enabling any Google Drive write or processing a real queue item.

