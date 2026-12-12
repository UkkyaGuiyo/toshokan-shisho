# Checkpoint field contract

The contract for the optional record-level `checkpoint` field of the
catalog schema (schema 4.0-g1). A checkpoint record carries a dated
commitment — a deadline, a scheduled event, a preparatory stage, a
goal, or a judgment gate — as part of the catalog itself, so dated
things are surveyed and watched in the same place as every other
record.

This document is the field contract in its accepted form. The
normative implementation is the Python validator
(`src/library/phase1/schema_v2.py`); the machine-readable mirror is
`docs/specs/catalog_schema_v2.json`, whose `x-custom-constraints`
CC-10 to CC-16 state the rules JSON Schema cannot express (they are
the contract's CC-9 to CC-15; the numbers differ because the access
constraint holds CC-9 in the schema file).

## 1. Two lawful forms

The `checkpoint` field is optional. Only two forms are lawful:

- **(a) No checkpoint marker at all** — no `checkpoint` field, the
  `record_kind` axis does not carry the `checkpoint` node, and there
  is no `checkpoint_role` axis entry. The record is an ordinary
  record and nothing in this contract applies to it.
- **(b) The full checkpoint form** — the `record_kind` axis carries
  the node `checkpoint`, a CLASSIFIED `checkpoint_role` axis entry
  is present, and the `checkpoint` field is present as an object.

Anything between the two forms is rejected. An explicit
`checkpoint: null` is also rejected: the field is optional, but when
present it must be an object. A record carrying the field must have
a stored body and canonicality B.

## 2. The checkpoint object

All ten fields are always present in form (b); an absent value is a
typed absence (null where the type admits it), never a missing key.

| field | type | meaning |
|---|---|---|
| `chain_id` | non-blank string | Identity of the chain this record belongs to. Records of one chain share it; it is never reused for a different chain. |
| `chain_root_record_id` | non-blank string | The record id of the chain's root (the goal). Held by every record of the chain, the root included. |
| `due_at` | datetime or null | The deadline of the record (for `schedule`, the moment it occurs). Null only where the role table allows. |
| `planned_at` | datetime or null | The planned moment of the event itself (for `goal`, the target moment), when it is distinct from the deadline. |
| `lead_days` | integer ≥ 0 or null | How many days before `due_at` the stage's notification window opens. Held per record; the notification side never rewrites it. |
| `lifecycle` | enum | `pending` / `completed` / `cancelled` / `occurred`. `occurred` is allowed only for `schedule`; `schedule` never takes `completed`. |
| `notify_version` | positive integer | Version of the notification state. Bumped by the write path under the processing order of section 7, never by a reader. |
| `overdue_version` | positive integer or null | Version of the overdue state; required (≥ 1) for every non-gate role. Bumped only when `due_at` or `lifecycle` changes. |
| `successor_record_id` | string or null | The next record of the chain (references point forward). Null at the chain's end. |
| `gate` | object or null | The judgment-gate object. Present only on the `gate` role; null on every other role. |

Datetimes are ISO 8601 with an explicit timezone offset; naive
datetimes are rejected.

## 3. Roles

The role is read from the classification axis `checkpoint_role` —
that axis entry is the role's sole canonical home. There is no
top-level `checkpoint_role` field. The five roles:

| role | what it is |
|---|---|
| `goal` | The end point of a chain (a dated target; may carry no deadline). |
| `deadline` | A hard deadline: submission, expiry, a closing date. |
| `schedule` | A fixed event that occurs at a moment (a call, a session). |
| `pre_stage` | A preparatory step that must finish before the next stage. |
| `gate` | A point where a judgment is made once its conditions hold. |

When a record could match several roles, the discrimination order
is: gate → pre_stage → goal → deadline / schedule (a record with a
judgment structure is a gate; one whose completion enables the next
stage is a pre_stage; the chain's end is the goal; what remains is
a deadline, or a schedule when it is an event that occurs).

Role/field consistency (the role table):

| role | `due_at` | `lead_days` | `overdue_version` | `gate` |
|---|---|---|---|---|
| `deadline` | datetime | integer ≥ 0 | integer ≥ 1 | null |
| `schedule` | datetime | integer ≥ 0 | integer ≥ 1 | null |
| `pre_stage` | datetime | integer ≥ 0 | integer ≥ 1 | null |
| `goal` (with deadline) | datetime | integer ≥ 0 | integer ≥ 1 | null |
| `goal` (no deadline) | null | null | integer ≥ 1 | null |
| `gate` | datetime or null | null | null | object |

## 4. Chains

A chain is the staged path back from a goal or a deadline: the
goal, the deadline that serves it, and the pre-stages that must
complete before each step. The chain's length is per item — it is
not a fixed number of stages.

- Every record of a chain holds the same `chain_id` and the same
  `chain_root_record_id`.
- `successor_record_id` points forward, from a pre-stage to the
  stage it enables, up to the root.
- Rebuilding a chain (re-planning its stages) mints a new
  `chain_id`; the old chain's records keep theirs. A chain id is
  never reused.
- The write path checks a new stage against the chain's existing
  state (including the predecessor's actual completion) before
  registering it; the schema alone does not prove chain coherence.

## 5. Gates

A gate record's `gate` object:

| field | meaning |
|---|---|
| `start_trigger` | What fixes the observation start: `{type: "fixed", at}` or `{type: "predecessor_completion", predecessor_record_id}`. |
| `observation_start_planned_at` | For a fixed trigger, equal to `start_trigger.at`. |
| `observation_started_at` | The actual start, once fixed (null before). |
| `earliest_judgment_at` | Before the start is fixed, the earliest moment a judgment may be made. |
| `observation_period_days` | The observation window's length in days. |
| `conditions_version` | Version of the condition set; bumped when conditions change. |
| `conditions` | The condition list (below). |
| `judgments` | The judgment history (below). It lives on the record only. |

Conditions carry: `condition_id` (unique within the gate), `kind`
(`observation_count` / `predecessor_completed` / `attestation`),
`metric`, `comparator` (`eq` / `lte`), `value`, `window`
(`fixed_from_start` / `rolling`), `subject_record_id`,
`trigger_relation` (`same` / `other` — `same` is lawful only when
the gate's start trigger is the completion of that same subject
record), and `source` (`{locator, note}`).

Judgments carry: `judged_at`, `judge` (`operator` or `reviewer`),
`outcome` (`passed` / `not_passed` / `deferred`), `note_ref`, and
the `conditions_version` judged against. Day-based arithmetic on
gate datetimes (start + period) is calendar-day addition in the
operating timezone, not a fixed 24-hour multiplication.

## 6. What the schema does not decide

The schema validates one record at a time (and the index as a
whole). It does not prove that a chain is coherent, that a
predecessor actually completed, or that a notification was sent.
Those belong to the write path (registration and revision checks)
and to the patrol, which observes and reports and never writes
records itself.

## 7. Processing order and version bumps

When a checkpoint record is registered or revised, the write path
applies, in order: validation → datetime parsing and normalisation
→ comparison against the stored values → storage. The version
counters (`notify_version`, `overdue_version`,
`conditions_version`) are bumped by the write path under this
order, each under its own rule (section 2); no reader — patrol,
query, or report — ever bumps them.
