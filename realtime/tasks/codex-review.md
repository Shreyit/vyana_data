# Real-time pipeline review

Reviewed the six requested implementation and configuration files against [CONTRACTS.md](../CONTRACTS.md) and [WORKFLOW.md](../../docs/WORKFLOW.md). Findings are ranked by impact and ordered within each severity. This was a source review. I checked the installed NATS client exception hierarchy and relevant upstream behavior without running deletion, sending fault traffic, or modifying the stack.

## Critical

### 1. Forget can lose other users’ QuestDB rows and report success after an incomplete swap

**Location** `vyana_rt/forget.py:43–55`, `vyana_rt/worker.py:123–140`

**Failure scenario** The worker receives a successful flush and acknowledges a batch while QuestDB still has committed WAL transactions waiting to be applied. Forget can see zero rows for the target and skip a table whose WAL later makes the rows visible. When it does rebuild a table, its copy query can miss committed rows for other users that are still pending on the old table. Dropping the old table then removes the only QuestDB copy of those rows. Separately, if the process dies after creating the replacement and before copying the retained rows, a retry sees zero target rows in the empty replacement, skips the table, and can report success while the old table still holds the data. Turning off auto-create only covers the interval when the canonical table name is absent. [QuestDB WAL](https://questdb.com/docs/concepts/write-ahead-log/)

**Suggested fix** Serialize destructive maintenance. Pause and drain writers, wait for the old table’s WAL to catch up, copy and validate a replacement before publishing it, and persist the swap phase so interruption can resume or roll back. Keep the old table until the replacement copy is visible and verified. Resume ingestion only after the swap is complete.

## High

### 2. A forgotten device can still be decrypted or re-enrolled

**Location** `vyana_rt/worker.py:53–64,91–140`, `vyana_rt/keyservice.py:69–84,103–116`, `vyana_rt/forget.py:79–87`

**Failure scenario** The worker caches the DEK indefinitely. After a successful forget, an offline phone reconnects and sends another already-sealed reading with a previously unseen sequence. A running worker can decrypt and write it using the cached key. A message already pulled into a worker batch can also finish writing after the purge. If the phone resends its registration, or the key service already has that registration in a pull batch, registration can restore the key because no persistent state marks the install as revoked.

**Suggested fix** Record a durable revocation before deleting anything. Have registration, lookup, and writes enforce it, invalidate every worker’s cached DEKs, and wait for in-flight work for the install to stop before deleting plaintext. Use a durable write fence or a verified drain barrier so a delayed flush cannot recreate rows. Require a new install identity for fresh enrollment after erasure.

### 3. Retrying a failed key purge can leave a recoverable key in KV

**Location** `vyana_rt/keyservice.py:43–50,103–116,135–143`

**Failure scenario** Forget removes a version from the in-memory map, then the KV purge times out before the request commits. The delete RPC fails. A retry in the same process enumerates versions from the now-incomplete map, skips that version, and can return success. On restart, the key service loads the surviving registration and unwraps the key again. The caller also ignores the boolean success result from the stream purge.

**Suggested fix** Enumerate versions from authoritative KV state, check purge results, and verify no versions remain before acknowledging completion. Persist deletion progress and the revocation from finding 2 so repeated calls, timeouts with an uncertain outcome, and process restarts converge on the same result.

### 4. Every backend client receives key-service and broker administrator privileges

**Location** `infra/nats/nats.conf:11–20,23–29`, `vyana_rt/common.py:13–15,39–41`, `vyana_rt/keyservice.py:126–146`

**Failure scenario** A compromised backend that needs only live readings uses the shared unrestricted service identity. It can request raw DEKs for any install, subscribe to key replies, impersonate the key service, or exercise JetStream administration privileges. The config also leaves the standard and MQTT connection types unrestricted per identity. The documented dev passwords and loopback Compose bindings limit deployment exposure, but neither provides a privilege boundary between clients that can reach the broker.

**Suggested fix** Give bootstrap, key service, decrypt worker, deletion operator, and live consumers separate identities and narrow subject permissions. Restrict key replies, KV access, and admin APIs to the roles that require them. Bind phone identities to MQTT and internal identities to the standard listener. Use private network boundaries and authenticated TLS for remote internal traffic. [NATS authorization](https://docs.nats.io/learn/security/authorization)

### 5. Registration authenticates the wrapped bytes without proving install ownership or consent

**Location** `infra/nats/nats.conf:15–19`, `vyana_rt/keyservice.py:55–84`, `vyana_rt/crypto.py:53–77`

**Failure scenario** The common phone identity can register for any install subject, and the org wrapping key is public. Anyone holding the shared phone credential who knows an active install ID can submit an unowned higher key version. The key service accepts it and the worker can attribute its readings to the existing install. Also, the authenticated registration data covers only install ID and key version, so a changed consent list on an initial registration can pass unwrap and be recorded as genuine.

**Suggested fix** Bind each install to an authenticated device or account at enrollment. Authorize key rotation with the existing install identity, authenticate consent and the other registration metadata, and use an atomic create or compare-and-set for registration. Define a separate authenticated operation for consent changes. Topic matching and UUID validation can remain additional checks.

### 6. MQTT PUBACK does not confirm persistence in the stream the workers consume

**Location** `infra/nats/nats.conf:23–30`, `vyana_rt/common.py:18–20,52–64`, `vyana_rt/keyservice.py:148–149`, `vyana_rt/worker.py:163–164`

**Failure scenario** On a clean broker startup before bootstrap creates `VYANA_SEALED`, the MQTT listener can already take a registration. NATS routes the original subject and handles MQTT QoS through a separate internal store. The phone can receive PUBACK and discard its outbox entry even though the application stream was absent. Creating the stream later cannot replay that registration into the key service. The same separation matters whenever the application stream rejects a write. [NATS Server MQTT delivery path](https://github.com/nats-io/nats-server/blob/v2.15.4/server/mqtt.go#L5000-L5062)

**Suggested fix** Gate ingress readiness on the application stream and have the phone retire outbox records only after application-stream persistence is confirmed. This can be an application receipt keyed by install and sequence after a JetStream publish acknowledgement, or an ingress bridge that ties its acknowledgement to that write. Reconcile failures in that write path explicitly.

### 7. Transient key failures permanently terminate valid readings

**Location** `vyana_rt/worker.py:40,56–64,81–86,143–155,173–177`, `vyana_rt/keyservice.py:148–170`

**Failure scenario** A valid reading arrives while a key lookup takes over two seconds. The installed `nats.errors.TimeoutError` inherits from `OSError`, so the decrypt handler labels the timeout `bad_tag` and terminates the delivery. If there is no responder, the different exception escapes the batch loop and can stop the worker. A legitimate reading whose registration is delayed for roughly 90 seconds can also exhaust the unknown-key retry budget and be terminated. The phone may already have discarded the original after PUBACK.

**Suggested fix** Keep the RPC outside the cryptographic error handler. Retry timeouts, no responders, and transport errors with backoff. Stage deliveries awaiting registration durably, or route them to a monitored, replayable dead-letter path instead of terminating them on a short timer. Keep explicit revocation and verified authentication failures terminal.

### 8. Malformed input can stop a consumer or block unrelated batches

**Location** `vyana_rt/keyservice.py:55–75,160–170`, `vyana_rt/worker.py:71–89,95–128,132–140`, `vyana_rt/questdb_schema.py:73–104`, `vyana_rt/crypto.py:97–100`

**Failure scenario** A registration with a non-object body or an unhashable consent entry raises outside the rejection handler, stopping registration processing. In the worker, wrong envelope field types, invalid compressed content, or numeric overflow can also escape per-message handling. The entire gzip payload is expanded before the 500-reading check. Furthermore, an authenticated reading can carry extra data that is discarded by the QuestDB mapping but retained in the live event. If that event exceeds the broker’s payload limit, publication can fail after the database write and prevent acknowledgement. Redelivery can repeatedly hit the same input.

**Suggested fix** Validate object shape, field types and lengths, exact DEK size, and numeric ranges at the protocol boundary. Bound decompression before JSON parsing and project only canonical fields into live events. Isolate deterministic validation and encoding failures to the offending message. Retry transport failures separately and split or isolate a permanently rejected write before retrying the rest of a batch.

### 9. Forget can resurrect or corrupt plaintext files and leave derived data behind

**Location** `vyana_rt/forget.py:59–72,84–98`, `vyana_rt/archiver.py:127–153`

**Failure scenario** An archive run fetches a partition that still contains the target. Forget rewrites the existing file without taking the archiver lock. The archiver then replaces it with the older snapshot, restoring the deleted rows. Writing directly over the Parquet file also leaves it vulnerable to truncation on interruption. Even on a successful run, the CLI leaves the DuckDB marts in place until a manual rebuild. An offline cache consumer misses the one-shot Core NATS notification.

**Suggested fix** Coordinate the archive and delete paths with the same lock through the database purge and file rewrites, and use atomic file replacement. Keep a persisted deletion job until derived stores and registered caches have applied the deletion. Use a durable revocation event or a tombstone that clients reconcile on startup. [Core NATS delivery semantics](https://docs.nats.io/concepts/jetstream)

### 10. Retained MQTT registrations can outlive the crypto-shred operation

**Location** `infra/nats/nats.conf:15–19,23–30`, `vyana_rt/keyservice.py:103–113`, `vyana_rt/crypto.py:72–77`

**Failure scenario** A phone library publishes a registration with MQTT retain enabled. NATS stores another copy in its retained-message store. Forget removes the application stream records and KV registrations but never clears the retained registration. The org private key can still unwrap that copy if it is recovered, so independently retained ciphertext can still be decrypted. Backup copies of wrapped registrations have the same property.

**Suggested fix** Reject retained credential traffic at ingress and clear existing retained copies for affected installs. If crypto-shredding must hold even when backups of wrapped registrations survive, wrap through a per-install erasable key and destroy that key on deletion. [NATS retained-message storage](https://github.com/nats-io/nats-server/blob/main/server/README-MQTT.md#retained-messages)

## Medium

### 11. Redelivery can repeat live events and replace newer QuestDB values

**Location** `vyana_rt/worker.py:101–106,132–140`, `vyana_rt/questdb_schema.py:13–28`

**Failure scenario** A worker publishes a live event and crashes before JetStream receives the acknowledgement. After restart, its in-memory seen set is empty and redelivery publishes the event again, so an alert can fire twice. If a newer sequence has already corrected a reading at the same timestamp and metric, replay of the older sequence can also replace the newer value. QuestDB’s upsert keeps one row per contract key but uses write order to choose which row survives. Even an identical logical replay changes `received_at`.

**Suggested fix** Carry a stable event identifier through a durable event or outbox path, and have consumers deduplicate it. Use persistent processed-event state or an explicit correction-order rule so stale sequences cannot overwrite newer values. Keep arrival time if its meaning is the first receipt. [QuestDB upsert semantics](https://questdb.com/docs/concepts/deduplication)

### 12. The key service acknowledges registration while consent metadata can remain missing

**Location** `vyana_rt/keyservice.py:43–52,76–84,88–101,160–170`

**Failure scenario** QuestDB is unavailable when a registration arrives. The service saves the key, logs the metadata write failure, and acknowledges the registration. Continued data ingestion is possible, but the `devices` row may stay absent until a key-service restart. Resending the same key returns early without retrying the projection. A legacy KV entry lacking `registered_at` is additionally projected with a 1970 timestamp even though its registration time is unknown.

**Suggested fix** Treat the persisted registration as the source of truth and retry its QuestDB projection through a durable job or periodic reconciliation. Run synchronous QuestDB work outside the key RPC event loop. Recover known timestamps during migration or hold unresolved legacy records for reconciliation, and have downstream access deny consent when authoritative metadata is absent.

### 13. Validation can change values in QuestDB while publishing the original values live

**Location** `vyana_rt/questdb_schema.py:73–99`, `vyana_rt/worker.py:107–119,138–139`

**Failure scenario** A phone sends an integer field with a fractional value or a numeric string. Integer coercion truncates or converts it, and the reading can pass validation. QuestDB stores the coerced value while the live event carries the original type and value. A subscriber applying the contract can reject the live event or compute a different result from the warehouse. Timestamp and interval constraints outside the v1 contract can also silently drop otherwise valid readings before the container is acknowledged.

**Suggested fix** Validate the exact contract types and ranges, including finite numbers and excluding booleans from integer fields. Emit the same validated representation to QuestDB and live consumers. Specify any additional time or activity limits in the contract and give each rejection a distinct reason.

## Additional checks

The public forget paths validate install IDs before building SQL and subject filters. I found no reachable SQL injection through those paths. Use a strict full UUID match at trust boundaries and use parameter binding where available. The checked-in table definitions match the documented grains. On startup, verify existing tables actually have the required WAL and dedup configuration, since `CREATE TABLE IF NOT EXISTS` does not migrate a table with an older schema.
