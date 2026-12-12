# Library & Librarian System — Guide (English)

This guide explains, in detail and in plain words, a personal library system made of two named parts — the **Library** (storage) and the **Librarian** (retrieval) — what it can do, what it cannot do, where it is useful, and how to adopt it. Every technical term is defined in plain words where it first appears. The Japanese version is in `GUIDE.ja.md`.

---

## 1. What this system is

This system **stores a person's materials (documents, notes, records, files) in one fixed shape, so that they can be found again reliably later**. It has three components:

1. **The Library (storage layer)** — the place that holds materials, split into a **catalog** and **bodies**. Think of the catalog as a set of cards, one per item, recording where the item is, what kind it is, how it is classified, and what state it is in. A body (the content itself) is either copied into the library, or left where it lives and pointed to.
2. **The Librarian (arrival layer)** — the program that answers "where is that document?" by looking at the catalog only. It never reads bodies. When it cannot narrow the answer down, it does not guess: it asks a follow-up question.
3. **The Catalog Crawler** — the program that compares the catalog against the actual storage locations and records differences ("the original file changed", "it is gone"). It never judges; it only detects and records.

All three are **deterministic programs**: the same input always produces the same output. They use no AI inference and no learning.

### Core ideas

- **The write side is fixed; the read side is variable.** The shape in which an item enters (identifier, canonicality, body mode, classification, grounds, version) is strictly fixed. How items are searched and displayed can change freely later. Uniform intake is what makes later retrieval reliable.
- **Absence has types.** When a field is missing, the kind of missingness is distinguished: the value `0`; an empty string that itself carries meaning; a confirmed "none"; and "unknown" (not yet known). Gaps are never filled by inference.
- **Fail Closed.** If a format is broken or a permission cannot be confirmed, processing stops as UNAVAILABLE instead of continuing on a "probably fine" basis.
- **Records vs. memory.** Verbatim material (original text, numbers, dates) is preserved exactly; when it changes, the change is a new version and the old version remains. Summaries and integrations belong to a separate "memory" layer that may be rewritten. This package is mostly the record side.

---

## 2. Glossary

| Term | Meaning |
|---|---|
| Catalog | The collection of records describing each item's location, classification, and state (JSON). The Librarian searches the catalog only. |
| Record | One catalog entry. Normally one record per item. |
| record_id | The unique identifier of a record. Identifiers of deleted records are never reused. |
| Canonicality | Where the canonical (authoritative) copy lives. **Type A**: the canonical copy is outside the library; the library holds only a locator. **Type B**: the canonical copy is inside the library; the library holds the body. |
| Body mode | How the body is held. **stored**: a copy is stored in the library. **in_place**: the original file is pointed to in place; no copy is made. **none**: locator only; the body is never read. |
| Classification axis | One viewpoint of classification, e.g. domain, owner, record_kind, route. Each axis is a hierarchy (an "abstraction ladder": a tree from concrete to abstract). |
| Seed rule | A mechanical rule of the form "items in this location get this classification", proposed and approved by a human and registered. Programs only apply rules; they never create new ones. |
| Partial record | A child record pointing at part of a larger item (a line range, a heading position). It carries a reference to its parent and information pinning the parent's version. |
| State | A record's freshness. **ACTIVE**: normal. **STALE**: the original changed relative to the catalog. **MISSING**: the original cannot be found. |
| Quarantine | A mechanism that removes a problem record from search and records it in a separate registry. Quarantined records never appear in the Librarian's answers. Release requires an operator decision. |
| Pending-classification queue | A receiving queue, separate from the formal catalog, for records whose classification cannot yet be decided. |
| Exclusion declaration | A declaration that a target is out of scope for storage and patrol. The crawler decides exclusions from the locator string alone, **before** reading any body bytes (so it never opens something it must not read). |
| Journal and anchor | The journal is the tamper-evident (hash-chained) history of identifier issuance. An anchor is a checkpoint fixing the journal's current position. |
| ULID | A time-ordered unique identifier format, used for record IDs here. |
| Revision | A version number of an item. Bodies are never overwritten; a change raises the revision and keeps the old one. |
| Generational backup | The storage layer's internal scheme: changes accumulate as "generation" folders, and a pointer names the current generation. A restore switches only after journal verification. |
| Fingerprint | A short hash computed from content. For external locations whose bodies cannot be read, change is detected by comparing fingerprints, not content. |
| Projection | Converting the catalog format into the index format the Librarian reads. Fields that cannot be converted are never guessed; they become "unknown" sentinel values. |
| Sentinel value | A reserved value meaning "unknown" (e.g. `unassigned` for an unknown owner). Distinct from blank and null, so "not checked" is never confused with "checked and unknown". |
| Graded display | A design (section 9) that labels a search result with the path by which it was reached. It is not a probability of correctness. |

---

## 3. What it can do

### 3.1 The Library (storage layer)

- **Uniform intake.** Every item is accepted in the same shape — identifier, canonicality, body mode, classification, grounds, version. Anything not matching the shape is refused (Fail Closed).
- **Two storage routes.** Bodies can be stored in the library (stored), or originals can be pointed to in place (in_place). Living files that change often suit in_place; finalized records suit stored.
- **Safe reading.** Body reads obey a per-file size cap and a cumulative read budget, and hashes are checked before and after a read to confirm the content did not change while being read (`read_consistency.py`). Reads that would exceed the caps stop.
- **Issuance guarantees.** Identifiers (ULIDs) and revision numbers are issued with journal-and-anchor verification, designed so that a process crash cannot cause duplicate issuance or rollback (`ulid_issuance.py`, `revision_issuance.py`).
- **Schema validation.** The whole catalog can be checked against a machine-readable schema (`schema_v2.json`) and validator (`schema_v2.py`). The older format (1.0-g1) is identified as legacy, and superseded versions (2.0-g1 / 3.0-g1) are identified as superseded; neither is ever silently converted. The current version is 4.0-g1.
- **Generational backup and restore verification.** The storage layer keeps generational backups, and startup verification detects residue from an interrupted restore and reports it instead of mistaking it for data (`restore_check.py`).
- **Partial records.** Parts of a large item (line ranges, heading anchors, time ranges, message ranges) can be registered as child records, pinned to the parent's version.
- **The common write window.** Every registration and revision goes through the common window (`src/window/`). The caller prepares the request and its judgment (classification, canonicality, grounds); the window executes the catalog-changing transaction. Resubmission is idempotent, commits are pinned to a generation, and an interrupted run resumes only through recovery on an officer's decision file. The specification is `docs/specs/write_window_spec.md`.
- **Checkpoints.** Dated commitments can be held as records of the catalog itself, as checkpoints — stages chained back from a deadline (catalog schema 4.0-g1, the `checkpoint` field; the five roles are goal, deadline, schedule, pre-stage, and gate). The field contract is `docs/specs/checkpoint_field_contract.md`.

### 3.2 The Librarian (arrival layer)

- **Question-driven narrowing.** Starting from a request phrase, the Librarian gathers candidates from the catalog, then asks the most discriminating question (by source system, path prefix, domain, owner, kind, or title term), narrowing step by step until it can return one record's location and metadata (`consult_engine.py`).
- **Seed rules.** Approved question phrases can be pinned directly to canonical records ("approved questions go straight to the canonical item").
- **Honest answers.** The outcome vocabulary is closed: FOUND (one record identified), AMBIGUOUS (candidates remain), NOT_FOUND (nothing matched), UNAVAILABLE (the search itself could not be performed — e.g. the index is unreadable), STALE / MISSING (the identified item's original changed or is gone). UNAVAILABLE and NOT_FOUND are never conflated.
- **Relations (LIB-L2).** Typed links between records (references / basis_for / audited_by / generated_from) can be stored with their grounds, and the neighbours of a found record can be returned (`relations.py`). A link without a stated basis is not admitted.
- **Bounded responses.** Response size is capped; over the cap, candidate lists fall back to an aggregated summary form, and reference fields (record_id, locator) are never truncated mid-value — they are kept whole or omitted whole with an explicit marker.
- **Catalog connection.** An adapter (`catalog_adapter.py`) projects a 2.0-g1 catalog into the index shape the Librarian reads. Unclassifiable axes become UNKNOWN sentinels, never guesses. If crawler state exists, quarantined records are excluded from the projection and observed STALE/MISSING states are reflected as downgrades; broken crawler state makes the adapter fail closed.

### 3.3 The Catalog Crawler

- **Periodic patrol.** It checks catalog records against the actual originals: stored bodies by hash; in-place originals by path + size + modification time (canonicality A) or by re-hashing through the capped read path (canonicality B); issuance journals by their hash chains; and it detects orphan files.
- **Exclusions first.** Exclusion declarations are applied from locator strings before any body is opened.
- **Self-declaration of exceptions.** What the crawler observes is reflected to the Librarian through the adapter (quarantine exclusions, state downgrades). Broken crawler state surfaces as the Librarian's UNAVAILABLE — infrastructure anomalies are declared, never hidden.
- **Remote locations.** Whether a remote source system is patrolled is an operator policy (`remote_policy.json`). Records in a hosted workspace are checked against agent-supplied content fingerprints instead of direct reads.

---

## 4. What it cannot do (explicit limits)

- **The Librarian does not read bodies.** It searches metadata only (titles, aliases, classification, locations). It cannot find "the document that says X" by content.
- **It does not infer classification.** A record with no applicable rule enters as unclassified. Concrete classification requires grounds (an approved rule or later verification); programs never deepen a classification by guessing.
- **It does not decide deletion or release.** Deleting, redacting, releasing from quarantine, and re-checking a STALE record are operator decisions. Programs record the decision's reference and execute the bookkeeping only.
- **The crawler does not repair.** It never fixes a changed original, restores a missing one, or clears a STALE. It only detects and records.
- **No external backup is included.** This package contains no functionality that copies the library to an external service (no periodic backup to a hosting service). The storage layer's generational backup is a local mechanism inside the store directory only. Where backups live and how they are scheduled is each operator's own design decision.
- **No network access.** The engine and CLI work offline against local files. Collecting catalogs from external services is the operator's separate responsibility.
- **No natural-language understanding.** Question phrases are matched literally against metadata terms and approved seed rules. Paraphrase handling and semantic search are out of scope (a similarity-based "suspicion" layer is a separate design and is not included in this package).
- **No checkpoint patrol or notification.** For checkpoints, this package includes the field format and its validation (schema 4.0-g1 and the field contract), but not the patrol/notification implementation that watches for a stage's arrival and reports it.

---

## 5. How it is useful — problems and scenarios

### Problems it solves

- **"I know I wrote it down somewhere, but not where."** When materials are scattered across note apps, repositories, and local files, locations and titles drift apart. A catalog in one fixed shape, plus a librarian that narrows by questions, brings the answer back to "which location, which version".
- **"Is this copy the real one?"** Canonicality (A/B) and revision pinning make it always explicit which copy is authoritative and which version a reference points at.
- **"It changed without my noticing."** The crawler's patrol detects changed or missing originals and records when the change was first observed.
- **"I must be able to trust an automated answer."** Fail Closed, typed absence, and "no guessing" are enforced mechanically, so a program's "not found" and "cannot answer" can be trusted as distinct, honest statements.

### Concrete scenarios

1. **Finding an operations rule.** "Where is the file-retention policy?" — the seed rule takes the approved phrase straight to the canonical record(s) and returns the location. No body is read; only the catalog.
2. **A file was edited after cataloging.** The next patrol observes the change and marks the record STALE. Until the operator re-verifies it, the Librarian presents the record as STALE instead of claiming it is current.
3. **Ingesting chat summaries.** A period summary of a conversation is stored as a type-B record with its body kept verbatim, classified by seed rules ("summaries go under this kind"). Material under a no-export declaration is registered in the exclusion declarations first, so neither ingest nor patrol ever opens it.
4. **Quarantine after a problem is found.** When a record turns out to be wrongly ingested, it is quarantined: it disappears from search immediately, the reason is recorded, and release happens only on the operator's decision (keep / delete / redact).

### Long-term memory, held as records

One further claim belongs in this section — an honest one, with its limits stated alongside it. It concerns long-term memory for AI.

An AI language model can only refer to what is in its **context** (the text it is currently reading). To give it a long memory, the usual method is to write summaries and hand them forward. But every summary drops detail, and a summary of a summary drops more. After enough rounds of summarizing, the original numbers, dates, and wording are gone. **Holding detailed long-term memory is, for an AI, inherently difficult.**

This system takes a different route: instead of compressing detail away into summaries, it keeps the detail itself, verbatim, as **records** in the library (see "Records vs. memory" in section 1). When something is needed later, the Librarian finds its location in the catalog, and only that record is read. Because the detail never enters the summary chain, it is not eroded by it. Fairly detailed long-term memory can be held — as records.

It also costs fewer tokens. A **token** is the unit in which a language model measures the text it reads; everything placed in its context is paid for in tokens, every time. The naive way to hold long-term memory — keeping all of it in the context, or in an always-loaded memory, from the start — costs more the more you remember, on every single read. Here, what is held at all times is only the catalog: small cards recording location, classification, and state. Bodies are read only when needed, one at a time. The amount carried is set by the size of the catalog, not by the total volume of what is remembered, so **token consumption is structurally lower than the hold-everything approach**.

In short: the drawback in claim form — detail quietly disappearing through repeated summarizing — is covered by holding the detail as records, while keeping token consumption low. Two caveats belong to this claim, and they are part of the claim, not footnotes to it:

#### Limitations / caveats

- **Caveat 1 — there is no measured figure for the savings.** There is no measured value for the token savings. What can be claimed is only an order-of-magnitude difference that follows from the structure — not a number read off a meter. This guide does not state the savings as a figure.
- **Caveat 2 — only what was ingested is covered.** This mechanism can only ever lead back to what was taken in as a record. Anything that was never recorded cannot be traced afterwards. The weak point of this mechanism is therefore not how it stores things, but ingestion gaps: material that should have been taken in, and was not.

---

## 6. Structure and data flow

```
Operator's materials (note apps / repositories / local files)
        │  (cataloging is done by the operator's own collection step)
        ▼
Library catalog (4.0-g1 JSON) ──► Storage layer (stored bodies / journals / generations)
        │                                   ▲
        │ projection (catalog_adapter.py)   │ patrol (read-only)
        ▼                                   │
Librarian index (1.0-g1 shape)      Catalog Crawler ──► own state dir
        │                                   (observed manifest / quarantine /
        ▼                                    pending queue / exclusion register)
Librarian (consult_engine.py) ◄── overlay: quarantine exclusion + state downgrades
        │
        ▼
Answers (FOUND / AMBIGUOUS / NOT_FOUND / UNAVAILABLE / STALE / MISSING)
```

Files:

| Place | Content |
|---|---|
| `src/library/phase1/` | The storage core: identifier/revision issuance, safe reading, schema validation |
| `src/library/phase2/` | Stored ingest, path validation, pending queue, quarantine registry, restore-residue check |
| `src/librarian/` | The consultation engine, relations, catalog adapter, CLI, index verifier |
| `src/window/` | The common write window (the single write path for registrations and revisions) |
| `src/crawler/` | The catalog crawler |
| `samples/` | Synthetic sample data (index, rules are in `src/librarian/rules_v1.json`, relations, 2.0 and 4.0 catalogs) |
| `docs/specs/` | The formal specifications |

---

## 7. How to adopt it — stages and steps

Proceed in order. Do not start the next stage until the previous stage's checks pass.

### Stage 0 — Run the samples (30 minutes)

1. Python 3.11+ is the only requirement (standard library only).
2. Run the test suites (section 10) and confirm all pass.
3. Run the sample consultation:
   `python3 src/librarian/librarian_cli.py consult --request 'プロジェクトの進め方ガイドはどこ'`
   (an approved sample question in Japanese: "Where is the project guide?")
   A FOUND result with the sample record means the engine, the sample index, and the sample rules are working together.

### Stage 1 — Stand up the storage layer

1. Decide the store directory layout (the crawler's defaults are under `var/`; configurable by environment variables, section 8).
2. Using `src/library/phase1/` modules, confirm you can issue identifiers and revisions and read bodies safely. The phase1 tests are the acceptance check.

### Stage 2 — Build the catalog and ingest

1. Define your classification axes and taxonomy, and write seed rules. Rules require a human's approval; keep the approval record (who, when, scope) with the rules.
2. Decide canonicality per material type: living files → in_place (B), finalized records → stored (B), items whose canonical copy lives in an external service → locator only (A).
3. Register exclusion declarations **before** ingesting anything (material under no-export declarations, derivatives that are regenerated automatically, and the like).
4. Ingest and revise through the common window only (the window executes the storage layer's issuance path): prepare a request, submit, run, and check the result. Never write catalog files by hand.

### Stage 3 — Connect the crawler

1. Place `exclusions.json` and `remote_policy.json` in the crawler state directory (without an exclusions file the crawler stops as BLOCKED — this is by design).
2. Run one patrol manually and read the observed manifest and findings.
3. Only after manual runs are stable, put patrol on a schedule. Scheduling itself is outside this package.

### Stage 4 — Connect the Librarian

1. Project the catalog with `catalog_adapter.py` and run consultations against the projection.
2. Wire the crawler state directory so the overlay (quarantine exclusion, state downgrades) takes effect.
3. Write your own rule base (use `src/librarian/rules_v1.json` as the shape reference) and get seed rules approved.

### Stage 5 — Operations

- After a STALE observation, the operator re-verifies the original and updates the catalog's check fields.
- Deletion is two-form only: full deletion, or redaction (a new version with parts masked). Both leave a tombstone (when, what, why); identifiers are never reused.
- Extending the classification dictionary (new axes, new nodes) is done by adding seed rules under approval, never by program inference.

---

## 8. Configuration (environment variables)

| Variable | Meaning | Default |
|---|---|---|
| `TOSHOKAN_STORE_DIR` | The library store directory | `<package>/var/store` |
| `TOSHOKAN_CRAWLER_STATE_DIR` | The crawler's state directory (also read by the adapter's overlay) | `<package>/var/crawler_state` |
| `TOSHOKAN_LIBRARY_CODE_DIR` | The library code directory (holding phase1/ and phase2/) | `<package>/src/library` |
| `TOSHOKAN_TRIAL_SOURCE_DIR` | Source directory for the phase2 trial ingest driver | `~/library-sources` |

---

## 9. Design note: graded display (confidence as search path)

One further design is included as a note (design only; **not implemented in this package's code**).

- Search results can carry a **grade** recording *which path reached the result*: direct match / narrowed arrival / candidate presentation. A grade is not a probability that the answer is right, and it never proves a record's identity.
- New outcome forms: **CANDIDATE_ONLY** (unconfirmed candidates are presented as such) and **MISSING_WITH_CANDIDATES** (the requested record is missing, but neighbours are shown). NEIGHBOR is an internal accounting category only and is never displayed as an outcome.
- Grades are computed from a **utility table**: measured per-axis narrowing effectiveness over the catalog. The table is versioned data bound to a catalog snapshot hash; it is never silently recomputed at search time. Measurements are taken only along the paths the current narrowing rules actually take.
- Presentation wording is non-committal: a candidate is presented as a candidate, never in wording that implies confirmation.

Adopting this design (per item: the tie-breaking rule, the graded display, the NEIGHBOR treatment) is a per-item operator decision made after a design review and a pre-adoption verification on the real catalog.

---

## 10. Running the tests

| Suite | Command | Expected |
|---|---|---|
| Storage layer phase 1 | `cd src/library/phase1/tests && python3 -m unittest discover -s . -p 'test_*.py'` | all pass (382 tests at the time of writing) |
| Storage layer phase 2 | `cd src/library/phase2 && python3 run_phase2.py` | all suites OK (105 tests) |
| Librarian | `cd src/librarian && python3 -m unittest discover -s tests -p 'test_*.py'` | all pass (21 tests) |
| Common window | `cd src/window/tests && python3 -m unittest test_window` | all pass (13 tests) |

All fixtures are synthetic. The suites include tests that deliberately break formats, kill processes mid-commit, and restore from old generations, verifying the Fail Closed behaviour.

---

## 11. Common pitfalls

- **Reading an adapter refusal as a bug.** If the crawler's state files are broken, the adapter refuses and the Librarian answers UNAVAILABLE. That is the designed self-declaration of an infrastructure anomaly. Check the state files.
- **Hand-editing the catalog.** Catalog and store files are written through the issuance path with journals and anchors. Hand edits break hash chains and verification.
- **Treating UNKNOWN as "no".** In question partitions, records whose axis value is UNKNOWN are kept on both sides. Replacing sentinels with guesses breaks the safety side of the design.
- **Deciding exclusions after reading.** Exclusion decisions must use locator strings only, before bodies are opened. An implementation that reads first and excludes later defeats the purpose.
- **Mistaking restore residue for data.** A `.restore-stage-*` directory left by an interrupted restore is residue, not data. The checker reports it; deletion requires a human decision.
- **Abbreviated CLI flags.** The CLI parser disables prefix matching (`allow_abbrev=False`): an abbreviated flag must never silently enable a mode such as test-only.
- **Judging response caps by token count.** The caps are measured on the final serialized form (character count of the emitted JSON). Measure the bytes actually sent.
- **Misdesignating the window's target store.** The common window refuses to run unless the target store matches the explicitly designated one (PRODUCTION_GUARD). That is the designed behaviour against writing to the wrong store, not a fault: when it refuses, check the designation first.

---

## 12. License

This package is released under **The Unlicense** (see the `LICENSE` file at the package root). Anyone may use it, for any purpose. No rights are asserted.
