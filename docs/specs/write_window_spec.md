# The common write window — specification

Every registration and revision of the catalog goes through one
common window. The window is the only write path: callers (the
operator, clerks, other lines of work) prepare a request and its
judgment; the window executes the catalog-changing transaction.
Direct writes to the catalog file, by any route, are not a regular
operation.

This document describes the window as built and in production use.
The implementation is `src/window/` (`window_contract.py`,
`window_core.py`, `window_executor.py`, `library_cli.py`); its
tests are `src/window/tests/`.

> Contract version: requests carry `contract_version`. The value in
> use is `window/0.1`, a **provisional** placeholder — the formal
> version number has not been assigned (numbering deferred at
> design-review), and `0.1` is not the adopted formal number.

## 1. Shape of the split

- **Judgment stays with the caller.** What a record is (its kind,
  canonicality, title, provenance, the decision it rests on) is
  decided by the caller and carried in the request.
- **Execution belongs to the window.** Measuring the source,
  validating, issuing the record id, writing the record and the new
  catalog, and keeping the transaction recoverable are the window's.
- The window never invents judgment: a request that lacks a field
  is rejected, not completed by guesswork.

## 2. Lifecycle

1. **submit** — the request is validated against the contract
   (closed key sets at every level; unknown fields are rejected)
   and stored under its caller-chosen `request_id`.
   Outcomes: `ACCEPTED`, `REJECTED` (with a code), `CONFLICT`
   (the same `request_id` already holds different content).
   Resubmitting the identical request is an idempotent duplicate.
2. **run** — the executor performs the transaction (section 3).
   Outcomes: `COMMITTED`, `ALREADY_INGESTED` (the same source bytes
   are already registered under another request), `FAILED` (a
   business failure, e.g. a source fingerprint mismatch or a
   revision mismatch — the window stays usable), `BLOCKED`
   (an unresolved intent from an interrupted run forbids all new
   executions until recovery).
3. **status / result** — read-only lookups. Read-only commands
   create nothing and change nothing, not even directories.

Operations: `ingest_stored` (new stored record), `revise_stored`
(revision of a stored record, guarded by the expected revision),
`result_query` (the result of another request, as a window
operation). Record and catalog queries are pinned to a generation:
a continuation against a stale generation answers `STALE` instead
of silently reading a newer catalog.

## 3. The transaction

A run proceeds in guarded steps:

1. The source file is measured fresh (bytes and SHA-256) and
   compared with the request's expected fingerprint. A mismatch
   fails before anything is written.
2. A write-ahead intent is recorded in the window's journal, and
   the base generation and catalog hash are pinned.
3. The record is built: the executor writes the classification
   axes (route, record kind, domain) from the request's judgment,
   issues the record id inside the transaction, and assembles the
   stored body.
4. The candidate catalog (current catalog + the new or revised
   record) is validated in full. Any problem aborts the run before
   the catalog is touched.
5. The catalog is written and the commit is recorded with the new
   generation and the resulting catalog hash — a hash chain across
   generations, so a later reader can verify which catalog a
   result refers to.

If a run is interrupted after the intent is recorded, the window
is left in a recovery-required state: an `INHIBIT` marker blocks
all new executions. Recovery is never automatic and never the
caller's unilateral act — it takes an officer decision file
(`resume` or `discard`), against which the window first collates
the store's actual state (a half-committed transaction whose
record and hash check out is adopted and completed; a discard is
recorded with its reason). The decision and its basis stay in the
window's records.

## 4. The production guard

The executor refuses to run against a store that has not been
designated: the CLI requires `--store` and `--designated-store`
to resolve to the same real path, and a store carrying the
lab-copy marker is refused outright. A guard refusal is an
environment error (CLI exit code 3), distinct from a business
result (exit 0, including failures such as `ALREADY_INGESTED`)
and from a submit-time rejection or usage error (exit 2).

## 5. The request, in outline

```json
{
  "contract_version": "window/0.1",
  "request_id": "caller-chosen, stable",
  "operation": "ingest_stored",
  "origin": {
    "requester_chat": "…", "actor": "operator",
    "origin_kind": "DIRECT | SYSTEM | DELEGATED",
    "instruction_id": "… or {\"@absence\": \"NONE\"}",
    "approval_basis": "… or {\"@absence\": \"NONE\"}"
  },
  "target": {
    "source_path": "…", "resource_id": "…", "locator": "…",
    "expected_source": {"bytes": 0, "sha256": "…"}
  },
  "judgment": {
    "canonicality": "B", "body_mode": "stored",
    "record_kind": "…", "kind_rule_id": "…", "kind_rule_version": "…",
    "domain": "…", "title": "…", "aliases": [],
    "change_reason": "…", "provenance": "…"
  },
  "evidence": {"recipient": "…"}
}
```

Absence is typed: a field that does not apply carries
`{"@absence": "NONE"}` where the contract requires the key, rather
than being omitted or null. The actor must be the operator
identity pinned by the installation (a module constant in
`window_contract.py`; the bundled value is the generic `operator`).

## 6. What the window does not do

- It does not judge content: classification, canonicality, and
  provenance arrive with the request.
- It does not edit the catalog in place, delete records, or repair
  data. Recovery completes or discards a transaction; it does not
  rewrite history.
- It does not watch, notify, or schedule. Watching the catalog for
  change is a separate clerk's work; the window only writes.
