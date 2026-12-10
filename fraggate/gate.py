"""DecisionGATE stub (pre-exec, not a sermon).

Five sequential gates: Definition, Evidence, Impact, Integrity, Responsibility.
Refuse is typed FG-GATE. No retry under a friendlier reading of the same call_id.
Destructive requires intent + the destructive flag. Export is FG-EXPORT, not a sermon.

Standalone mode (no refusal_path) keeps refused call ids only in this process's
memory. A restart or a second DecisionGate does not inherit them. Pass
refusal_path to append those ids to a JSONL file. That file is the continuity
a restarted gate and any other gate on the same path still honor. It is not a
second ledger: the hash-chained ledger remains the record of each call.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from fraggate.canon import canonical_dumps
from fraggate.constants import (
    BLOCK,
    BUILTIN_TOOLS,
    FG_ERR,
    FG_EXPORT,
    FG_GATE,
    GATE_NAMES,
    PASS,
    REVISE,
)
from fraggate.envelopes import CallEnvelope, ToolSpec, utc_now
from fraggate.errors import FragGateError, FragRefuse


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
    this object's memory: standalone mode. Set it and each refusal is appended
    as one canonical JSON line (``call_id``, ``ts``). Lines are not rewritten
    or removed. A damaged line fails the evaluation closed so the file is not
    treated as an empty log.
    """

    def __init__(self, refusal_path: str | Path | None = None) -> None:
        self._refused_call_ids: set[str] = set()
        self.refusal_path: Path | None = Path(refusal_path) if refusal_path else None

    def evaluate(self, call: CallEnvelope, spec: ToolSpec) -> GateReport:
        if self.refusal_path is None:
            return self._evaluate_body(call, spec, fd=None)
        self.refusal_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._exclusive() as fd:
                self._refused_call_ids.update(_parse_refusal_text(_read_fd(fd)))
                return self._evaluate_body(call, spec, fd=fd)
        except OSError as exc:
            raise FragGateError(
                FG_ERR,
                f"refusal log could not be read or appended ({exc.strerror or exc})",
            ) from exc

    def _evaluate_body(
        self,
        call: CallEnvelope,
        spec: ToolSpec,
        *,
        fd: int | None,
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
                self._remember_refusal(call.call_id, fd)
                raise FragRefuse(
                    FG_GATE,
                    f"DecisionGATE refused at {name}: {result.feedback}",
                    {"gate": report.to_dict()},
                )

        return GateReport(lineage=lineage, final_state=PASS)

    def _remember_refusal(self, call_id: str, fd: int | None) -> None:
        self._refused_call_ids.add(call_id)
        if fd is None:
            return
        on_disk = _parse_refusal_text(_read_fd(fd))
        self._refused_call_ids.update(on_disk)
        if call_id in on_disk:
            return
        if self.refusal_path is None:
            return
        _append_refusal_line(fd, call_id, self.refusal_path)

    @contextmanager
    def _exclusive(self) -> Iterator[int]:
        path = self.refusal_path
        if path is None:
            raise FragGateError(FG_ERR, "refusal log path is not set")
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


def _read_fd(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        block = os.read(fd, 65536)
        if not block:
            break
        chunks.append(block)
    return b"".join(chunks).decode("utf-8")


def _parse_refusal_text(text: str) -> set[str]:
    found: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise FragGateError(
                FG_ERR,
                f"refusal log line {lineno} is unreadable; refusing to treat the log as empty",
            ) from exc
        if not isinstance(data, dict):
            raise FragGateError(
                FG_ERR,
                f"refusal log line {lineno} is unreadable; refusing to treat the log as empty",
            )
        call_id = data.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise FragGateError(
                FG_ERR,
                f"refusal log line {lineno} has no call_id; refusing to treat the log as empty",
            )
        found.add(call_id)
    return found


def _flock(fd: int, *, exclusive: bool) -> None:
    try:
        import fcntl
    except ImportError as exc:
        raise FragGateError(
            FG_ERR,
            "refusal log needs a POSIX file lock; standalone memory mode does not",
        ) from exc
    fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_UN)


def _append_refusal_line(fd: int, call_id: str, path: Path) -> None:
    payload = (canonical_dumps({"call_id": call_id, "ts": utc_now()}) + "\n").encode("utf-8")
    os.lseek(fd, 0, os.SEEK_END)
    view = payload
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise FragGateError(FG_ERR, "refusal log append was short; call_id was not fully recorded")
        view = view[written:]
    os.fsync(fd)
    _fsync_dir(path.parent)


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
