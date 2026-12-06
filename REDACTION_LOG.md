# REDACTION LOG — how this distribution package was cut

This package was cut from a working, private installation of the
library/librarian system. The owner's conditions were:

1. **Mechanism and specifications only.** No content data: no catalog
   records, no stored bodies, no personal data, no personal examples
   or proper names, no real repository names, no external-service
   page IDs, no production identifiers, no real filesystem paths,
   no addresses, no audit-round numbers, no dates from the owner's
   actual history, no counts of the owner's records.
2. **No external-backup functionality.** No code or configuration
   copies the library to an external service, and no backup
   destination or schedule information is included. Where a design
   statement involved backups, only the generic design idea was
   kept, and only where it stands without the owner's destination
   or schedule; every such place is listed in section 4.
3. **License: The Unlicense**, decided by the owner on 2026-12-06
   (relayed via the main chat: "set a license, something
   appropriate" — The Unlicense matches the owner's
   no-rights-assertion, free-for-anyone policy). The `LICENSE` file
   at the package root carries the canonical Unlicense text, and
   the README states it. No copyright is asserted anywhere in the
   package.

Sources were read-only throughout; nothing in the source trees was
modified. Nothing has been pushed anywhere; this is a staging tree.

---

## 1. Files written fresh for this package (not cut from sources)

| Destination | Note |
|---|---|
| `README.md` | Bilingual (Japanese + English) introduction. |
| `LICENSE` | The canonical text of The Unlicense. |
| `docs/GUIDE.ja.md`, `docs/GUIDE.en.md` | Reader-facing guides written fresh, in generic terms, covering functions, explicit limits, usefulness, scenarios, adoption stages, configuration, the graded-display design note, tests, and pitfalls. The generic substance of the excluded design documents (section 5) is re-presented here. |
| `src/librarian/index_verifier.py` | Reference implementation of the formal index contract. The original engine delegated formal-index verification to a verifier module belonging to a separate indexing system that is not part of this package; the bundled verifier implements exactly the checks the engine's own documentation enumerates (duplicate record_ids, state/classification vocabularies, per-source-system record_id/locator shapes, alias types, unexpected fields). This is an addition, disclosed here, not a silent substitution. |
| `src/librarian/rules_v1.json` | A **sample** rule base with invented content in the production rule format (the original rule base is data — see section 5). Its seed rules point at the bundled sample index so the package runs end-to-end. |
| `samples/sample_index_g1.json` | Synthetic 1.0-g1 index: 12 invented records over three example source systems. |
| `samples/sample_relations.json` | Synthetic LIB-L2 relation base matching the sample index. |
| `samples/sample_catalog_v2.json` | Synthetic 2.0-g1 catalog (3 records) for the adapter; validated by `schema_v2.py` and projected by `catalog_adapter.py` in smoke tests. |
| `REDACTION_LOG.md` | This file. |

## 2. Files included (source → destination)

Library implementation sources are under the original working tree
`munou/library/` (production) and the lab tree
`impl-lab/librarian-expert-system-*/` (development). Paths below are
relative to those roots.

| Source | Destination |
|---|---|
| `munou/library/phase1/ulid_issuance.py` | `src/library/phase1/ulid_issuance.py` |
| `munou/library/phase1/revision_issuance.py` | `src/library/phase1/revision_issuance.py` |
| `munou/library/phase1/read_consistency.py` | `src/library/phase1/read_consistency.py` |
| `munou/library/phase1/schema_v2.py` | `src/library/phase1/schema_v2.py` |
| `munou/library/phase1/schema_v2.json` | `src/library/phase1/schema_v2.json` and `docs/specs/catalog_schema_v2.json` |
| `lab/phase1/tests/*.py` (25 files, synthetic fixtures) | `src/library/phase1/tests/` |
| `munou/library/phase2/stored_ingest.py` | `src/library/phase2/stored_ingest.py` |
| `munou/library/phase2/path_validation.py` | `src/library/phase2/path_validation.py` |
| `lab/phase2/pending_queue.py` | `src/library/phase2/pending_queue.py` |
| `lab/phase2/quarantine_registry.py` | `src/library/phase2/quarantine_registry.py` |
| `lab/phase2/restore_check.py` | `src/library/phase2/restore_check.py` |
| `lab/phase2/run_phase2.py` | `src/library/phase2/run_phase2.py` |
| `lab/phase2/d6d7_harness.py` | `src/library/phase2/d6d7_harness.py` |
| `lab/phase2/real_data_trial.py` | `src/library/phase2/real_data_trial.py` (generalized — see 3.4) |
| `lab/phase2/tests/*.py` (22 files, synthetic fixtures) | `src/library/phase2/tests/` |
| `munou/librarian/consult_engine.py` | `src/librarian/consult_engine.py` (see 3.2) |
| `munou/librarian/relations.py` | `src/librarian/relations.py` |
| `munou/librarian/catalog_adapter.py` | `src/librarian/catalog_adapter.py` (see 3.3) |
| `lab/work/librarian_cli.py` | `src/librarian/librarian_cli.py` (see 3.2) |
| `lab/work/visualize.py` | `src/librarian/visualize.py` |
| `lab/work/tests/test_bounded_response.py` | `src/librarian/tests/test_bounded_response.py` |
| `lab/work/tests/test_c082_evidence.py` | `src/librarian/tests/test_c082_evidence.py` |
| `lab/work/tests/test_rework_085r.py` | `src/librarian/tests/test_rework_085r.py` |
| `munou/catalog_crawler.py` | `src/crawler/catalog_crawler.py` (see 3.5) |
| `lab/phase1/SCHEMA_V2_NOTES.md` | `docs/specs/SCHEMA_V2_NOTES.md` (see 3.6) |
| `lab/pending_classification_queue_spec.md` | `docs/specs/pending_classification_queue_spec.md` (see 3.6) |
| `lab/quarantine_registry_spec.md` | `docs/specs/quarantine_registry_spec.md` (see 3.6 and section 4) |
| `lab/design_addendum_catalog_crawler_v2_*.md` | `docs/specs/design_addendum_catalog_crawler.md` (see 3.6) |

## 3. Generalizations and redactions applied

### 3.1 Global pass (all included text files)

- Audit-round identifiers (the private audit protocol's round
  numbers) were replaced by the neutral phrase "design-review"
  (English) / 「外部レビュアー」 (Japanese); the external reviewer's
  name was replaced the same way. Finding IDs (F-numbers) were
  kept: they are internal design-history labels, not personal data.
- All dates from the owner's actual history were shifted to a
  neutral synthetic range (late 2029 – early 2030), preserving
  relative order, so no real date survives. Date-bearing
  identifiers (e.g. a taxonomy version string containing a date)
  were renamed to dateless forms (`lib-tax-v1`).
- The owner's name, the private system's name, the private
  repository owner's account name, and the private home-directory
  paths were replaced with generic forms ("the operator",
  "example-org", `/home/user`).
- Role words: "the user" / 「本人」 in the sense of the system's
  owner-operator were rendered as "the operator" / 「運用者」;
  「当個体」 ("this unit", the private operator agent) as
  「本システム」.

### 3.2 Librarian engine and CLI (`consult_engine.py`, `librarian_cli.py`)

- The engine's hard-coded path to the external indexing system's
  lab directory was removed; formal-index verification now uses
  the bundled `index_verifier.py` (section 1).
- The CLI's `build-index` command was **removed**: it depended on
  the external indexing system's generator module, which is not
  part of this package. The index is documented as an input in the
  GUIDE (the format is fully specified, and a synthetic sample is
  bundled). The `consult`, `related`, and `verify-rules` commands
  are unchanged in behaviour; their default index path now points
  at the bundled sample.

### 3.3 Catalog adapter (`catalog_adapter.py`)

- The production catalog path and the crawler state directory path
  were replaced: the state directory is now read from the
  `TOSHOKAN_CRAWLER_STATE_DIR` environment variable with a
  package-relative default (`var/crawler_state`); the `__main__`
  default input is the bundled sample catalog.
- The header's production-specific facts (a production file's hash,
  the real counts of partial records, connection dates) were
  removed; the mapping documentation is unchanged in substance.
- One source-system name specific to the private installation
  (its hosted-workspace system) was renamed to the generic
  `hosted_workspace`, consistently with the crawler.

### 3.4 Trial ingest driver (`real_data_trial.py`)

- The driver's hard-coded source directory (the owner's private
  memory directory) became the `TOSHOKAN_TRIAL_SOURCE_DIR`
  environment variable with a neutral default.
- The designated source subsets named the owner's real files
  (daily logs by date; person and group files by real names).
  These were replaced with generic example names
  (`logs/log-0001.md`, `people/person-a.md`, `groups/group-a.md`,
  …). The file's role — a trial driver that ingests a designated
  subset through the capped read path — is unchanged.

### 3.5 Catalog crawler (`catalog_crawler.py`)

- The header comment (which recorded the private installation's
  policy decisions, dates, and companion file names) was rewritten
  as a generic statement of the crawler's contract.
- All absolute paths became configuration: `TOSHOKAN_STORE_DIR`,
  `TOSHOKAN_CRAWLER_STATE_DIR`, `TOSHOKAN_LIBRARY_CODE_DIR`
  environment variables with package-relative defaults.
- The private installation's hosted-workspace source system
  (`muse_space`) was generalized to `hosted_workspace` throughout:
  the fingerprint input file is now `external_fingerprints.json`,
  the anomaly codes are `EXTERNAL_FINGERPRINT_*`, and the
  companion-procedure reference points at the GUIDE.
- The store identifier string "production-store" became
  "main-store".

### 3.6 Specification documents

- Provenance headers that cited the private audit rounds and a
  companion supplement document (not included) were replaced with
  a short generic positioning line in
  `pending_classification_queue_spec.md` and
  `quarantine_registry_spec.md`.
- `SCHEMA_V2_NOTES.md`: the basis line citing the excluded frozen
  design document was replaced with a generic basis statement.
- `design_addendum_catalog_crawler.md`: revision dates were
  removed from the header; one private path prefix was replaced
  with a generic "local paths" phrase. The design content
  (conditions C086-01…07, error classes, budgets) is unchanged.
  Two example source systems in it are named by their public
  product names (a code-hosting service and a note service) as
  generic examples of remote storage types — the same usage as in
  the schema itself.

### 3.7 Test adaptation (one test)

- `src/library/phase1/tests/test_legacy_discrimination.py`
  originally asserted that the owner's real legacy index file
  (102 records) is identified as legacy. That file is the owner's
  data and is excluded (section 5). The test was repointed at the
  bundled synthetic sample index, the fixed record-count assertion
  was replaced with a non-emptiness assertion, and the comment
  claiming the file "is not user data" was corrected. All other
  tests are byte-identical to the sources apart from the global
  pass (3.1).

## 4. Condition 2 (no external backup) — statements generalized

The storage layer's **local** generational backup mechanism (part
of `revision_issuance.py` / `ulid_issuance.py` and their tests) is
a generic design that stands without any destination or schedule,
and is included as mechanism. The following places mentioned the
owner's actual external backup arrangement; only the destination
and schedule were removed, and the generic rule kept:

- `docs/specs/quarantine_registry_spec.md`, section on deletion
  scope: the sentences naming the backup destination (a specific
  hosting service), its monthly schedule, and the owner's decision
  date were removed. The generic rules remain: a library-side
  deletion does not rewrite backup history; erasing copies inside
  backups is a separate, explicitly instructed procedure; a
  "deleted" report must state this scope. Section headings that
  said "monthly backup" now say "backup".
- No other included file names a backup destination or schedule.
  The GUIDEs state explicitly that no external-backup
  functionality is included and that backup placement/scheduling
  is each operator's own decision.

## 5. Sources excluded, and why

| Source | Reason |
|---|---|
| The entire production store (catalog, stored bodies, journals, anchors, evidence) | The owner's content data itself. |
| All production state files (`*_state.json`), run logs, production result/report files (placement, ingest, connection reports; reach sweeps; production case files) | They record the owner's actual data, counts, and operations. |
| `munou/librarian/rules_v1.json` (original) | Data, not mechanism: its seed rules pin the owner's real records (including external-service page IDs and a real repository path) and carry the real approval record. Replaced by the sample rule base (section 1). |
| The legacy sample index `work/index_g0.json` and `munou/library/work/index_g0.json` | Despite living in a lab tree, it enumerates the owner's real repository files and real external-service page IDs — it is a catalog of the owner's actual materials. Replaced by the synthetic sample index. |
| `work/relations_sample.json` | Contains the owner's real record identifiers. Replaced by the synthetic sample relations. |
| `work/sessions/demo_*.jsonl` | A demo session log naming the owner's real project. |
| Production ingest drivers (`production_ingest*.py`, `full_ingest_batch1.py`, `production_verify*.py`, `production_recheck_stale.py`, `production_withdraw_*.py`) and `run_production_round.py` | One-off drivers encoding the owner's actual data layout (real directories, real record sets, one file is named after a specific excluded record's identifier). The generic ingest mechanism is in phase2. |
| `phase2/d7_daily_snapshot.py` | A measurement script hard-coding the owner's actual observation schedule and dates. The generic measurement harness (`d6d7_harness.py`) is included. |
| `design_frozen_v1_7_4.md` (the frozen design document) | Too entangled to generalize safely: it quotes the owner's own words as design inputs, legislates for specific named private files and named third parties, and carries audit citations on nearly every clause. Its generic substance is re-presented in the GUIDEs and in `SCHEMA_V2_NOTES.md`. |
| `design_addendum_body_storage_*.md` | Its examples are the owner's actual collections (named collaborators, real chat identifiers, real directory layouts and record counts). The generic rules (canonicality A/B, stored vs. in-place, fidelity) are re-presented in the GUIDEs and the schema notes. |
| `design_proposal_confidence_v24_*.md` (graded-display design, 24 audit rounds) | An audit-history document: it embeds the private review correspondence tables, external canon page identifiers, and repository specifics throughout. The design's generic content is summarized in GUIDE section 9. |
| `phase1/D1_D5_MAPPING.md`, measurement plans, audit message drafts, gate/red-team reports, fix reports, submission bundles (`.zip`), evidence directories (`evidence_*`, `f058_evidence`, `rt_scratch`, `evidence_pack_*`, `confidence_submission_staging`), benchmark data | Working and audit-trail material, not specifications; several contain or reference the owner's real catalog data. |
| `work/tests/` files that load the real legacy index or the real relations sample (`test_consult.py`, `test_f058_regressions.py`, `test_l2_relations.py`, `test_rework_003r.py`, `test_rework_087r.py`, `test_v15_revisions.py`) and `work/tests/test_catalog_crawler.py` | Bound to the excluded real data files, or to the lab-only crawler variant that this package does not ship (the package ships the production crawler). The self-contained engine tests are included. |
| The crawler's state directory and its companion fingerprint helper script | State is operational data; the helper is an agent-side procedure tied to the private environment (the fingerprint *input format* is documented in the GUIDE instead). |
| `phase1/manifest_sha256.txt`, `phase1/test_results.txt` | Hashes/logs of the private build; meaningless outside it. |

## 6. Verification performed on the staging tree

- Test suites run in the staging tree: phase1 storage tests —
  382/382 pass; phase2 storage tests — 105/105 pass; librarian
  tests — 21/21 pass.
- Smoke tests: the bundled index verifier accepts the sample
  index; the CLI answers an approved sample question with FOUND;
  the adapter validates and projects the sample 2.0 catalog;
  `schema_v2.py` validates the sample catalog as v2 with no
  problems; the crawler starts against an empty store and stops
  Fail Closed (BLOCKED: exclusion declarations unavailable), as
  designed.
- A marker sweep over the whole staging tree (owner's name,
  private system name, account names, mail domains, external
  page-ID patterns, production identifier prefixes, private paths,
  audit-round patterns, real-history date patterns, and the real
  file/person names found during the cut) was run after all edits;
  its results are reported with this log's delivery. Remaining
  occurrences of public product names (a code-hosting service, a
  note service) are generic example source-system names in the
  schema, the engine's known-systems default, and the crawler
  design's storage-type examples — they name no account, page, or
  repository of the owner's.
