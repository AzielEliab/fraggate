"""FragGate FG-0.1 constants.

Magic FGT1. Version 0.1.0. Paper FG-WP-0.1.
Author: Aziel Eliab.
"""

from __future__ import annotations

MAGIC = "FGT1"
VERSION = "0.1.0"
PAPER = "FG-WP-0.1"
AUTHOR = "Aziel Eliab"
HOMEPAGE = "https://aziel-runtime.vibelock.workers.dev/"
REPOSITORY = "https://github.com/AzielEliab/fraggate"

# TemporalLock-shaped genesis previous-hash (SHA-256 width). Not a product fork.
GENESIS_PREV_HASH = "0" * 64

BUILTIN_TOOLS = (
    "runtime.ping",
    "registry.list",
    "registry.verify",
    "claim.check",
    "runtime.receipt",
)

GROUNDING_KINDS = (
    "registry",
    "project_map",
    "receipt",
    "file",
    "operator",
    "search",
    "memory",
    "schema",
)

FG_HALLUC_TOOL = "FG-HALLUC-TOOL"
FG_HALLUC_FACT = "FG-HALLUC-FACT"
FG_HALLUC_ARTIFACT = "FG-HALLUC-ARTIFACT"
FG_FRAG_SCHEMA = "FG-FRAG-SCHEMA"
FG_FRAG_ORPHAN = "FG-FRAG-ORPHAN"
FG_GATE = "FG-GATE"
FG_EXPORT = "FG-EXPORT"
FG_ERR = "FG-ERR"
FRAG_LEDGER_WRITE = "FRAG-LEDGER-WRITE"
# Handler returned; the ledger append did not land.
FRAG_LEDGER_WRITE_AFTER_RUN = "FRAG-LEDGER-WRITE-AFTER-RUN"
# Handler was entered and raised; the ledger append did not land.
FRAG_LEDGER_WRITE_AFTER_RAISE = "FRAG-LEDGER-WRITE-AFTER-RAISE"

ERROR_CODES = (
    FG_HALLUC_TOOL,
    FG_HALLUC_FACT,
    FG_HALLUC_ARTIFACT,
    FG_FRAG_SCHEMA,
    FG_FRAG_ORPHAN,
    FG_GATE,
    FG_EXPORT,
    FG_ERR,
    FRAG_LEDGER_WRITE,
    FRAG_LEDGER_WRITE_AFTER_RUN,
    FRAG_LEDGER_WRITE_AFTER_RAISE,
)

GATE_NAMES = (
    "Definition",
    "Evidence",
    "Impact",
    "Integrity",
    "Responsibility",
)

PASS = "PASS"
REVISE = "REVISE"
BLOCK = "BLOCK"

STATUS_OK = "ok"
STATUS_REFUSE = "refuse"
# Handler returned and the ledger append failed. No receipt row was written.
# The same-id hold lives in this process only.
STATUS_RAN_UNRECORDED = "ran_unrecorded"
# Handler was entered and raised, and the ledger append failed.
# The same-id hold lives in this process only.
STATUS_RAN_RAISED = "ran_raised"

# Ledger field that marks a refusal-log append/read failure. Exact token, not a substring.
REFUSAL_LOG_HOLD = "refusal-log"
# Ledger field set when DecisionGATE itself refuses. Exact token.
GATE_HOLD = "gate"
# Stored call_id and error_message are cut to this many characters.
LEDGER_FIELD_MAX = 1024
