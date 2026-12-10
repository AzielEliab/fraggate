"""DecisionGATE stub (pre-exec, not a sermon).

Five sequential gates: Definition, Evidence, Impact, Integrity, Responsibility.
Refuse is typed FG-GATE. No retry under a friendlier reading of the same call_id.
Destructive requires intent + the destructive flag. Export is FG-EXPORT, not a sermon.

Standalone mode (no refusal_path) keeps refused call ids only in this process's
memory. A restart or a second DecisionGate does not inherit them. Pass
refusal_path to append those ids to a JSONL file so a later process can keep
the no-retry rule. The refusal log is hash-linked within the file, not
externally anchored.

A failed append is truncated back to the offset from before the write, and the
id stays refused in this process. A final line with no trailing newline is an
uncommitted tail and is dropped. A damaged line that already ends in a newline
fails closed. In durable mode, call_id length and the file size are capped.

A hash-linked whitespace-only call_id that an older writer already stored is
loaded in place. The chain is checked over the exact bytes of that line. The
line is marked legacy_blank_id and does not match or block a real id. New
writes still refuse a blank call_id.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from fraggate.canon import canonical_dumps, sha256_hex
from fraggate.constants import (
    BLOCK,
    BUILTIN_TOOLS,
    FG_ERR,
    FG_EXPORT,
    FG_GATE,
    GATE_NAMES,
    GENESIS_PREV_HASH,
    PASS,
    REFUSAL_LOG_HOLD,
    REVISE,
)
from fraggate.envelopes import CallEnvelope, ToolSpec, utc_now
from fraggate.errors import FragGateError, FragRefuse

# UUID text is 36 characters. Longer ids are refused before they are stored.
REFUSAL_CALL_ID_MAX = 128
# Byte cap for the optional refusal log. A new refusal past this cap is not written.
REFUSAL_LOG_MAX_BYTES = 1_048_576
# Mark for a hash-linked whitespace-only call_id already stored by an older writer.
# Not an id. Never inserted into the refused set, so it cannot match a real id.
LEGACY_BLANK_ID = "legacy_blank_id"


@dataclass
class GateResult:
    name: str
    state: str
    feedback: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "state": self.state, "feedback": self.feedback}


@dataclass
class GateReport:
    lineage: list[GateResult] = field(default_factory=list)
    final_state: str = PASS
    blocked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lineage": [g.to_dict() for g in self.lineage],
            "final_state": self.final_state,
            "blocked_at": self.blocked_at,
        }


class DecisionGate:
    """Kernel-embedded five-gate filter. Not the DecisionGATE product fork.

    ``refusal_path`` is optional. Omit it and refused call ids live only in
    this object's memory: standalone mode, with no length cap. Set it and each
    refusal is appended as one canonical JSON line (``call_id``, ``prev_hash``,
    ``hash``, ``ts``). The refusal log is hash-linked within the file, not
    externally anchored. Committed lines stay put. A failed append is removed,
    and the id stays in memory. A trailing partial line is not a committed id.

    ``legacy_marks`` records each loaded whitespace-only line as
    ``legacy_blank_id``. Those lines stay on the hash chain and are not refused
    ids.
    """

    def __init__(self, refusal_path: str | Path | None = None) -> None:
        self._refused_call_ids: set[str] = set()
        self.legacy_marks: tuple[str, ...] = ()
        self.refusal_path: Path | None = Path(refusal_path) if refusal_path else None

    def block_call_id(self, call_id: str) -> None:
        """Remember a refusal for the rest of this process, even if the log missed it."""
        self._refused_call_ids.add(call_id)

    def evaluate(self, call: CallEnvelope, spec: ToolSpec) -> GateReport:
        reject_non_utf8_call_id(call)
        if call_id_is_blank(call.call_id):
            raise FragRefuse(FG_ERR, "call_id is empty")
        if self.refusal_path is None:
            return self._evaluate_body(call, spec, fd=None, tip=None)
        _reject_oversize_call_id(call)
        self.refusal_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._exclusive() as fd:
                loaded, tip, marks = _load_refusal_state(fd)
                self.legacy_marks = marks
                self._refused_call_ids.update(loaded)
                return self._evaluate_body(call, spec, fd=fd, tip=tip)
        except OSError as exc:
            raise FragGateError(
                FG_ERR,
                f"refusal log could not be read or appended ({exc.strerror or exc})",
                hold=REFUSAL_LOG_HOLD,
            ) from exc

    def _evaluate_body(
        self,
        call: CallEnvelope,
        spec: ToolSpec,
        *,
        fd: int | None,
        tip: str | None,
    ) -> GateReport:
        if call.call_id in self._refused_call_ids:
            raise _already_refused(call)

        lineage: list[GateResult] = []
        for name, fn in (
            ("Definition", self._definition),
            ("Evidence", self._evidence),
            ("Impact", self._impact),
            ("Integrity", self._integrity),
            ("Responsibility", self._responsibility),
        ):
            result = fn(call, spec)
            lineage.append(result)
            if result.state in (REVISE, BLOCK):
                report = GateReport(
                    lineage=lineage,
                    final_state=result.state,
                    blocked_at=name,
                )
                self._remember_refusal(call.call_id, fd, tip)
                raise FragRefuse(
                    FG_GATE,
                    f"DecisionGATE refused at {name}: {result.feedback}",
                    {"gate": report.to_dict()},
                )

        return GateReport(lineage=lineage, final_state=PASS)

    def _remember_refusal(self, call_id: str, fd: int | None, tip: str | None) -> None:
        # Keep the id even when the append fails, so a later retry in this
        # process cannot pass on a friendlier reading.
        already = call_id in self._refused_call_ids
        self._refused_call_ids.add(call_id)
        if fd is None or self.refusal_path is None or already:
            return
        _append_refusal_line(fd, call_id, self.refusal_path, tip or GENESIS_PREV_HASH)

    @contextmanager
    def _exclusive(self) -> Iterator[int]:
        path = self.refusal_path
        if path is None:
            raise FragGateError(FG_ERR, "refusal log path is not set", hold=REFUSAL_LOG_HOLD)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            _flock(fd, exclusive=True)
            try:
                yield fd
            finally:
                _flock(fd, exclusive=False)
        finally:
            os.close(fd)

    def check_export(self, call: CallEnvelope, spec: ToolSpec) -> None:
        if spec.export and not call.allow_export:
            raise FragRefuse(
                FG_EXPORT,
                f"export side effect of {spec.name!r} requires allow_export",
                {"name": spec.name},
            )

    def _definition(self, call: CallEnvelope, spec: ToolSpec) -> GateResult:
        intent = call.intent.strip()
        if not intent:
            return GateResult(
                name="Definition",
                state=BLOCK,
                feedback="Intent is empty. No execution without operator intent.",
            )
        if spec.name not in BUILTIN_TOOLS and len(intent.split()) < 3:
            return GateResult(
                name="Definition",
                state=REVISE,
                feedback="Intent is too thin for a bound adapter tool. Say what and why.",
            )
        return GateResult(name="Definition", state=PASS, feedback="Intent is present.")

    def _evidence(self, call: CallEnvelope, spec: ToolSpec) -> GateResult:
        if spec.name in BUILTIN_TOOLS:
            return GateResult(
                name="Evidence",
                state=PASS,
                feedback="Builtin tool is grounded by the hashed registry.",
            )
        if spec.destructive and not (call.grounding or call.claims):
            return GateResult(
                name="Evidence",
                state=REVISE,
                feedback="Destructive tool requires grounding or a claim bundle.",
            )
        return GateResult(name="Evidence", state=PASS, feedback="Evidence gate passed.")

    def _impact(self, call: CallEnvelope, spec: ToolSpec) -> GateResult:
        if spec.destructive and not call.destructive:
            return GateResult(
                name="Impact",
                state=BLOCK,
                feedback="Destructive tool requires CallEnvelope.destructive=true (intent).",
            )
        return GateResult(name="Impact", state=PASS, feedback="Impact flag matches spec.")

    def _integrity(self, call: CallEnvelope, spec: ToolSpec) -> GateResult:
        if spec.name != call.tool:
            return GateResult(
                name="Integrity",
                state=BLOCK,
                feedback="Envelope tool does not match bound spec.",
            )
        return GateResult(name="Integrity", state=PASS, feedback="Spec and envelope align.")

    def _responsibility(self, call: CallEnvelope, spec: ToolSpec) -> GateResult:
        if not call.operator.strip():
            return GateResult(
                name="Responsibility",
                state=BLOCK,
                feedback="Operator is blank. Name one accountable operator.",
            )
        return GateResult(
            name="Responsibility",
            state=PASS,
            feedback=f"Operator named: {call.operator.strip()}.",
        )


def _already_refused(call: CallEnvelope) -> FragRefuse:
    report = GateReport(
        lineage=[
            GateResult(
                name="Integrity",
                state=BLOCK,
                feedback=(
                    "Same call_id was already refused. "
                    "No retry under a friendlier reading."
                ),
            )
        ],
        final_state=BLOCK,
        blocked_at="Integrity",
    )
    return FragRefuse(
        FG_GATE,
        "DecisionGATE refused: no retry under a friendlier reading",
        {"gate": report.to_dict(), "call_id": call.call_id},
    )


def call_id_is_blank(call_id: object) -> bool:
    """True when ``call_id`` is missing or only Unicode whitespace.

    New writes use this and refuse the id, so a blank id is not stored.
    ``str.strip`` treats space, U+000B, U+0085, U+2028, and U+2029 as blank.
    A hash-linked line that already contains one is loaded as
    ``legacy_blank_id`` and is not added to the refused set.
    """
    return not isinstance(call_id, str) or call_id.strip() == ""


def reject_non_utf8_call_id(call: CallEnvelope) -> None:
    """Lone surrogates cannot be stored as UTF-8. Refuse before any encode."""
    try:
        call.call_id.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise FragRefuse(
            FG_ERR,
            "call_id is not valid Unicode text and cannot be stored",
        ) from exc


def _reject_oversize_call_id(call: CallEnvelope) -> None:
    length = len(call.call_id)
    if length <= REFUSAL_CALL_ID_MAX:
        return
    raise FragRefuse(
        FG_ERR,
        f"call_id length {length} exceeds the cap of {REFUSAL_CALL_ID_MAX}",
        {"cap": REFUSAL_CALL_ID_MAX, "call_id_length": length},
    )


def _read_fd_bytes(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        block = os.read(fd, 65536)
        if not block:
            break
        chunks.append(block)
    return b"".join(chunks)


def _committed_prefix(raw: bytes) -> bytes:
    """Bytes up to the last full line. A tail with no newline is uncommitted."""
    if not raw or raw.endswith(b"\n"):
        return raw
    newline = raw.rfind(b"\n")
    if newline < 0:
        return b""
    return raw[: newline + 1]


def _load_refusal_state(fd: int) -> tuple[set[str], str, tuple[str, ...]]:
    raw = _read_fd_bytes(fd)
    committed = _committed_prefix(raw)
    ids, tip, marks = _parse_refusal_text(_decode_committed(committed))
    if len(committed) != len(raw):
        os.ftruncate(fd, len(committed))
        os.fsync(fd)
    return ids, tip, marks


def _decode_committed(committed: bytes) -> str:
    try:
        return committed.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FragGateError(
            FG_ERR,
            "refusal log has an unreadable committed line; refusing to treat the log as empty",
            hold=REFUSAL_LOG_HOLD,
        ) from exc


def _link_error(lineno: int) -> FragGateError:
    return FragGateError(
        FG_ERR,
        f"refusal log line {lineno} does not link to the previous line; refusing to treat the log as empty",
        hold=REFUSAL_LOG_HOLD,
    )


def _missing_id_error(lineno: int) -> FragGateError:
    return FragGateError(
        FG_ERR,
        f"refusal log line {lineno} has no call_id; refusing to treat the log as empty",
        hold=REFUSAL_LOG_HOLD,
    )


class _DuplicateCallId(Exception):
    """A refusal line repeated the call_id key. Last-wins would hide one of them."""


def _loads_refusal_line(line: str) -> Any:
    """Parse one refusal record. A repeated call_id key fails closed."""

    def hook(pairs: list[tuple[Any, Any]]) -> dict[str, Any]:
        if sum(1 for key, _ in pairs if key == "call_id") > 1:
            raise _DuplicateCallId()
        return dict(pairs)

    return json.loads(line, object_pairs_hook=hook)


def _exact_body_digest(line: str, digest: str) -> str | None:
    """SHA-256 of a legacy blank record's exact UTF-8 bytes with hash removed.

    Used for a legacy blank line only. A non-blank line is checked as canonical
    JSON of the parsed body. The writer hashes the body, then writes it back
    with the hash field inserted. Padding outside the JSON record is not part
    of this byte string. ``call_id`` is not rewritten first.
    """
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        return None
    raw = line.encode("utf-8")
    # A middle hash field is preceded by a comma. That same text also matches
    # the "hash":"... ", shape, so the comma form is removed first.
    mid = f',"hash":"{digest}"'.encode("ascii")
    if raw.count(mid) == 1:
        body = raw.replace(mid, b"", 1)
    elif raw.startswith(b'{"hash":"' + digest.encode("ascii") + b'",'):
        body = raw.replace(f'"hash":"{digest}",'.encode("ascii"), b"", 1)
    else:
        return None
    return hashlib.sha256(body).hexdigest()


def _legacy_blank_links(line: str, data: dict[str, Any], prev: str) -> bool:
    """True when a whitespace-only call_id still sits on the hash chain.

    The check uses the line's exact bytes. It does not rewrite ``call_id``.
    """
    link = data.get("prev_hash")
    digest = data.get("hash")
    if link != prev or not isinstance(digest, str):
        return False
    return _exact_body_digest(line, digest) == digest


def _parse_refusal_text(text: str) -> tuple[set[str], str, tuple[str, ...]]:
    found: set[str] = set()
    marks: list[str] = []
    prev = GENESIS_PREV_HASH
    # Split on LF only. U+2028, U+2029, and U+0085 are legal inside a call_id
    # and must not start a new record.
    for lineno, line in enumerate(text.split("\n"), start=1):
        line = line.strip(" \t\r")
        if not line:
            continue
        try:
            data = _loads_refusal_line(line)
        except _DuplicateCallId as exc:
            raise FragGateError(
                FG_ERR,
                f"refusal log line {lineno} repeats call_id; refusing to treat the log as empty",
                hold=REFUSAL_LOG_HOLD,
            ) from exc
        except json.JSONDecodeError as exc:
            raise FragGateError(
                FG_ERR,
                f"refusal log line {lineno} is unreadable; refusing to treat the log as empty",
                hold=REFUSAL_LOG_HOLD,
            ) from exc
        if not isinstance(data, dict):
            raise FragGateError(
                FG_ERR,
                f"refusal log line {lineno} is unreadable; refusing to treat the log as empty",
                hold=REFUSAL_LOG_HOLD,
            )
        call_id = data.get("call_id")
        # A hash-linked whitespace id from an older writer stays on the chain.
        # It is marked and is not a refused id, so it cannot block a real one.
        if isinstance(call_id, str) and call_id_is_blank(call_id):
            if _legacy_blank_links(line, data, prev):
                marks.append(LEGACY_BLANK_ID)
                prev = str(data["hash"])
                continue
            if "hash" in data or "prev_hash" in data:
                raise _link_error(lineno)
            raise _missing_id_error(lineno)
        if call_id_is_blank(call_id):
            raise _missing_id_error(lineno)
        link = data.get("prev_hash")
        digest = data.get("hash")
        if link != prev or not isinstance(digest, str):
            raise _link_error(lineno)
        body = {key: value for key, value in data.items() if key != "hash"}
        if sha256_hex(body) != digest:
            raise _link_error(lineno)
        found.add(call_id)
        prev = digest
    return found, prev, tuple(marks)


def _flock(fd: int, *, exclusive: bool) -> None:
    try:
        import fcntl
    except ImportError as exc:
        raise FragGateError(
            FG_ERR,
            "refusal log needs a POSIX file lock; standalone memory mode does not",
            hold=REFUSAL_LOG_HOLD,
        ) from exc
    fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_UN)


def _refusal_payload(call_id: str, prev_hash: str, ts: str) -> bytes:
    body = {"call_id": call_id, "prev_hash": prev_hash, "ts": ts}
    body["hash"] = sha256_hex(body)
    try:
        return (canonical_dumps(body) + "\n").encode("utf-8")
    except UnicodeEncodeError as exc:
        raise FragRefuse(
            FG_ERR,
            "call_id is not valid Unicode text and cannot be stored",
        ) from exc


def _append_refusal_line(fd: int, call_id: str, path: Path, prev_hash: str) -> None:
    if call_id_is_blank(call_id):
        raise FragRefuse(FG_ERR, "call_id is empty")
    payload = _refusal_payload(call_id, prev_hash, utc_now())
    start = os.lseek(fd, 0, os.SEEK_END)
    if start >= REFUSAL_LOG_MAX_BYTES or start + len(payload) > REFUSAL_LOG_MAX_BYTES:
        raise FragGateError(
            FG_ERR,
            (
                f"refusal log is at its {REFUSAL_LOG_MAX_BYTES}-byte cap; "
                "this refusal was not appended"
            ),
            hold=REFUSAL_LOG_HOLD,
        )
    try:
        view = payload
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.ENOSPC, "No space left on device")
            view = view[written:]
        os.fsync(fd)
    except Exception:
        try:
            _rollback_append(fd, start)
        except Exception as rollback_exc:
            raise FragGateError(
                FG_ERR,
                "refusal log append failed and the partial line could not be removed",
                hold=REFUSAL_LOG_HOLD,
            ) from rollback_exc
        raise
    _fsync_dir(path.parent)


def _rollback_append(fd: int, offset: int) -> None:
    """Drop a partial append. Caller already holds the refusal-log lock."""
    os.ftruncate(fd, offset)
    os.fsync(fd)


def _fsync_dir(path: Path) -> None:
    """Best-effort directory sync after the refusal line itself has been synced."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        return
    finally:
        os.close(fd)


assert GATE_NAMES == (
    "Definition",
    "Evidence",
    "Impact",
    "Integrity",
    "Responsibility",
)
