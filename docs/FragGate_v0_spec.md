# FragGate v0 field spec (FG-0.1)

Normative types for the FG-0.1 kernel. Paper: [FG-WP-0.1](FG-WP-0.1.md). Magic `FGT1`. Version `0.1.0`. Author: Aziel Eliab. Suite designs (not kernel types): [docs/designs/](designs/README.md) — [SEC-FEAT-1.0](designs/SEC-FEAT-1.0.md), [AZL-WP-1.1](designs/AZL-WP-1.1.md), [AZL-VOL-1.0](designs/AZL-VOL-1.0.md).

Canonical encoding: UTF-8 JSON, `sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False`. Hashes are SHA-256 lowercase hex of those bytes.

## CallEnvelope

Only legal execution input. Rule 1.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `magic` | string | yes | Must be `FGT1` |
| `version` | string | yes | `0.1.x` |
| `paper` | string | no | `FG-WP-0.1` (emitted on `to_dict`) |
| `call_id` | string | yes | UUID; reused after a gate refuse is still a refuse in that DecisionGATE instance. Standalone mode keeps the id in memory only and does not cap its length. With `refusal_path`, longer than 128 characters is `FG-ERR`. That log keeps the id across restart and other instances on the file |
| `session_id` | string | yes | Must match the kernel session |
| `operator` | string | yes | Blank → DecisionGATE `FG-GATE` (Responsibility) |
| `intent` | string | yes | Blank → DecisionGATE `FG-GATE` (Definition) |
| `tool` | string | yes | Registered name |
| `args` | object | yes | Must satisfy `ToolSpec.input_schema` |
| `dry_run` | bool | no | Default false. Handler is not invoked |
| `allow_export` | bool | no | Default false. Required if spec.export |
| `allow_search` | bool | no | Default false. Required for `kind=search` |
| `destructive` | bool | no | Default false. Required if spec.destructive |
| `grounding` | GroundingRef[] | no | Call-level locators |
| `claims` | Claim[] | no | Validated if present |
| `ts` | string | yes | UTC ISO-8601, `Z` |

## ResultEnvelope

Only legal assertion output. Rule 2. Produced by the kernel, never by a handler.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `magic` | string | yes | `FGT1` |
| `version` | string | yes | `0.1.0` |
| `paper` | string | yes | `FG-WP-0.1` |
| `call_id` | string | yes | Echo of the call |
| `session_id` | string | yes | Echo of the session |
| `tool` | string | yes | Echo of the tool (may be empty if envelope never parsed) |
| `status` | string | yes | `ok`, `refuse`, `ran_unrecorded`, or `ran_raised`. `ran_unrecorded` means the handler returned and the ledger append failed. `ran_raised` means the handler was entered and raised, and the append failed. Both holds are in memory only: a restart or a fresh kernel runs that id again. Neither status is a ledger row |
| `result` | object | yes | Handler payload on success; empty on refuse and on `ran_unrecorded` |
| `error_code` | string \| null | yes | One of the FG-* codes on refuse. `FRAG-LEDGER-WRITE-AFTER-RUN` on `ran_unrecorded`. `FRAG-LEDGER-WRITE-AFTER-RAISE` on `ran_raised` |
| `error_message` | string \| null | yes | Typed refuse text |
| `details` | object | yes | Gate report, schema errors, etc. |
| `claims` | Claim[] | yes | Validated claims |
| `grounding` | GroundingRef[] | yes | At least registry + operator on success; receipt after ledger |
| `artifacts` | Artifact[] | yes | Invented artifacts refuse the call |
| `gate` | object \| null | yes | DecisionGATE lineage |
| `ledger_hash` | string \| null | yes | Hash of the mandatory append |
| `registry_digest` | string \| null | yes | Digest at call time |
| `dry_run` | bool | yes | Echo |
| `ts` | string | yes | UTC ISO-8601, `Z` |

## ToolSpec

Hashed with canonical JSON of the identity fields. The hash is the tool.

| Field | Type | Required | In hash | Notes |
| --- | --- | --- | --- | --- |
| `name` | string | yes | yes | Unique in the registry |
| `version` | string | yes | yes | Adapter or builtin version |
| `description` | string | yes | yes | What the tool does |
| `input_schema` | object | yes | yes | JSON Schema subset |
| `output_schema` | object \| null | no | yes | Optional |
| `destructive` | bool | no | yes | Default false |
| `export` | bool | no | yes | Default false; needs `allow_export` |
| `adapter` | string \| null | no | yes | `null` for builtins |
| `spec_hash` | string | emitted | no | SHA-256 of identity fields |

**Registry digest** = SHA-256 of canonical `{name: spec_hash}` sorted by name.

Builtins (`adapter=null`): `runtime.ping`, `registry.list`, `registry.verify`, `claim.check`, `runtime.receipt`.

## GroundingRef

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `kind` | string | yes | One of: `registry`, `project_map`, `receipt`, `file`, `operator`, `search`, `memory`, `schema` |
| `ref` | string | yes | Locator (digest, path, name, URL, id) |
| `digest` | string \| null | no | Optional content hash |
| `note` | string | no | Human hint; not a fact |

`kind=search` is invalid unless the CallEnvelope has `allow_search=true`.

## Claim

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `statement` | string | yes | What is being asserted |
| `facts` | Fact[] | no | Each Fact requires ≥1 GroundingRef |
| `artifacts` | Artifact[] | no | See Artifact |
| `grounding` | GroundingRef[] | no | Claim-level locators; required if `facts` is empty |

### Fact

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `text` | string | yes | The fact |
| `grounding` | GroundingRef[] | yes | Length ≥ 1 |

### Artifact

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `id` | string | yes | Local name |
| `kind` | string | yes | `file`, `receipt`, `export`, … |
| `digest` | string \| null | no | Required unless `ref` is set |
| `ref` | string \| null | no | Required unless `digest` is set |
| `invented` | bool | no | If true → `FG-HALLUC-ARTIFACT` |

An artifact with neither `digest` nor `ref` is invented. Invented artifacts are errors, not drafts.

## DecisionGATE report

| Field | Type | Notes |
| --- | --- | --- |
| `lineage` | `{name, state, feedback}[]` | Definition → Evidence → Impact → Integrity → Responsibility |
| `final_state` | string | `PASS`, `REVISE`, or `BLOCK` |
| `blocked_at` | string \| null | First failing gate |

`REVISE` and `BLOCK` both refuse the call as `FG-GATE`. The same `call_id` cannot later pass in that DecisionGATE instance.

## Refusal log (optional)

Standalone FragGate keeps refused `call_id` values in memory only. A new process, or a second `DecisionGate` that was not given a path, does not inherit them.

When `refusal_path` is set, each refusal appends one line of canonical JSON:

| Field | Type | Notes |
| --- | --- | --- |
| `call_id` | string | The refused id. In this file, at most 128 characters. No operator text, intent, or args |
| `prev_hash` | string | Previous line's `hash`. The first line uses 64 zero hex characters |
| `hash` | string | SHA-256 of the canonical JSON body without `hash`. Exact line bytes, with the `hash` field removed, are the check for a legacy blank line only |
| `ts` | string | UTC ISO-8601, `Z` |

The refusal log is hash-linked within the file, not externally anchored.

Correction (2026-12-10). Exact line bytes apply to a legacy blank line. A non-blank refusal line is hashed as canonical JSON of the body with `hash` removed.

Records are split on LF only. U+2028, U+2029, and U+0085 inside a `call_id` stay in that record.

Committed lines stay as written. Writers take a POSIX file lock for the whole read-and-append. If an append fails, the file is truncated back to the pre-append offset and synced under that same lock, and the id stays refused for the rest of that process. A final line with no trailing newline is an uncommitted tail: it is dropped, and earlier ids are kept. A damaged line that already ends with a newline fails closed (`FG-ERR`) so the log is not treated as empty. In durable mode, `call_id` over 128 characters is `FG-ERR` and is not stored. Memory-only mode does not apply that cap. The file cap is 1048576 bytes; a new refusal that would pass the cap is `FG-ERR` and is not written. A new `call_id` that is empty after `str.strip` (space, U+000B, U+0085, U+2028, U+2029) is `FG-ERR` and is not written. Migration from #15 (`446e8178`): a hash-linked line already stored with a whitespace-only `call_id` still loads. The loader verifies the chain over the exact bytes of that line, marks the line `legacy_blank_id`, and does not let that mark match or block a real id. A whitespace-only line that does not link still fails closed. A `call_id` that is not valid Unicode text is `FG-ERR`. If the ledger append fails before the handler runs, the result is `FRAG-LEDGER-WRITE` (status `refuse`) and the id stays refused in this process. If the handler returned and the append fails, the result is status `ran_unrecorded` with code `FRAG-LEDGER-WRITE-AFTER-RUN`: the handler ran and its receipt wasn't recorded. If the handler was entered and raised, the result is status `ran_raised` with code `FRAG-LEDGER-WRITE-AFTER-RAISE`. Callers must not retry that call under a new id. The same `call_id` stays refused in this process only. This hold is in memory only: a restart or a fresh kernel runs that id again. No ledger row is written. Removing the file drops the ids. The `fraggate` command does not set a refusal log. Without a POSIX lock the durable path fails closed; memory-only mode does not need one.

## Ledger record

Local JSONL, previous-hash chained. TemporalLock-shaped, not a product fork.

| Field | Type | Notes |
| --- | --- | --- |
| `magic` | string | `FGT1` |
| `version` | string | `0.1.0` |
| `paper` | string | `FG-WP-0.1` |
| `seq` | integer | 1-based |
| `prev_hash` | string | Genesis is 64 zero hex chars |
| `hash` | string | SHA-256 of the record without `hash` |
| `ts` | string | UTC |
| `call_id` | string | Stored at most 1024 characters. Longer text keeps a prefix and `sha256:` of the full string |
| `session_id` | string | |
| `tool` | string | |
| `status` | string | `ok` or `refuse` |
| `error_code` | string \| null | |
| `error_message` | string | Present on a refusal, at most 1024 characters, same prefix-and-`sha256:` rule. Omitted on success and on older records |
| `hold` | string | Optional. `refusal-log` is the only marker that makes an `FG-ERR` keep the `call_id` refused. Other text, including a message that merely contains those words, does not |
| `registry_digest` | string | Digest at append time |
| `payload_digest` | string | Canonical hash of the ResultEnvelope |

Append is mandatory on success and on refuse. Lines are split on LF only, same as the refusal log, so U+2028, U+2029, and U+0085 inside a field do not break the next load.

## Pipeline order

1. Parse CallEnvelope (`FG-ERR` if magic/session/tool missing).
2. `Registry.require(tool)` → `FG-HALLUC-TOOL` or `FG-FRAG-ORPHAN` / silent digest `FG-FRAG-SCHEMA`.
3. Schema check → `FG-FRAG-SCHEMA`.
4. DecisionGATE → `FG-GATE`.
5. Export flag → `FG-EXPORT`.
6. Handler or dry-run.
7. `Claim.validate` → `FG-HALLUC-FACT` / `FG-HALLUC-ARTIFACT`.
8. ResultEnvelope.
9. Ledger.append (attempted on every call). When the handler returned and the append fails, the caller gets `ran_unrecorded` / `FRAG-LEDGER-WRITE-AFTER-RUN` and no row is written. When the handler was entered and raised, the caller gets `ran_raised` / `FRAG-LEDGER-WRITE-AFTER-RAISE`. Callers must not retry under a new id. Both holds are in memory only: a restart or a fresh kernel runs that id again. When the handler did not run, a failed append is `FRAG-LEDGER-WRITE` with status `refuse`.
