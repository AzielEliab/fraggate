"""Local JSONL ledger. Previous-hash chained. TemporalLock-shaped, not a fork."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from fraggate.canon import canonical_dumps, sha256_hex, sha256_text
from fraggate.constants import GENESIS_PREV_HASH, LEDGER_FIELD_MAX, MAGIC, PAPER, VERSION
from fraggate.envelopes import utc_now
from fraggate.errors import FragGateError
from fraggate.constants import FG_ERR


def _bound_field(value: str) -> str:
    """Keep a stored ledger string within LEDGER_FIELD_MAX.

    Longer text keeps a prefix and ``sha256:`` of the full string.
    """
    if len(value) <= LEDGER_FIELD_MAX:
        return value
    suffix = f" sha256:{sha256_text(value)}"
    keep = LEDGER_FIELD_MAX - len(suffix)
    if keep < 1:
        return suffix[-LEDGER_FIELD_MAX:]
    return value[:keep] + suffix


def _disk_text(value: str) -> str:
    """UTF-8 text, or an ASCII escape when the string holds a lone surrogate."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    return value


def _utf8_ready(value: Any) -> Any:
    if isinstance(value, str):
        return _disk_text(value)
    if isinstance(value, Mapping):
        return {_disk_text(str(key)): _utf8_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_utf8_ready(item) for item in value]
    return value


def _record_hash(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "hash"}
    return sha256_hex(body)


@dataclass(frozen=True)
class LedgerRecord:
    seq: int
    prev_hash: str
    hash: str
    ts: str
    call_id: str
    session_id: str
    tool: str
    status: str
    error_code: str | None
    registry_digest: str
    payload_digest: str
    error_message: str | None = None
    hold: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "magic": MAGIC,
            "version": VERSION,
            "paper": PAPER,
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
            "ts": self.ts,
            "call_id": self.call_id,
            "session_id": self.session_id,
            "tool": self.tool,
            "status": self.status,
            "error_code": self.error_code,
            "registry_digest": self.registry_digest,
            "payload_digest": self.payload_digest,
        }
        if self.error_message:
            payload["error_message"] = self.error_message
        if self.hold:
            payload["hold"] = self.hold
        return payload


class Ledger:
    """Append-only JSONL. Mandatory on success and refuse."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._records: list[LedgerRecord] = []
        if self.path.is_file():
            self._load()

    def __len__(self) -> int:
        return len(self._records)

    @property
    def tip(self) -> str:
        if not self._records:
            return GENESIS_PREV_HASH
        return self._records[-1].hash

    def records(self) -> tuple[LedgerRecord, ...]:
        return tuple(self._records)

    def _load(self) -> None:
        text = self.path.read_text(encoding="utf-8")
        # LF only. U+2028, U+2029, and U+0085 stay inside the record.
        for line in text.split("\n"):
            line = line.strip(" \t\r")
            if not line:
                continue
            data = json.loads(line)
            message = data.get("error_message")
            hold = data.get("hold")
            self._records.append(
                LedgerRecord(
                    seq=int(data["seq"]),
                    prev_hash=str(data["prev_hash"]),
                    hash=str(data["hash"]),
                    ts=str(data["ts"]),
                    call_id=str(data["call_id"]),
                    session_id=str(data["session_id"]),
                    tool=str(data["tool"]),
                    status=str(data["status"]),
                    error_code=data.get("error_code"),
                    registry_digest=str(data.get("registry_digest") or ""),
                    payload_digest=str(data.get("payload_digest") or ""),
                    error_message=str(message) if message else None,
                    hold=str(hold) if hold else None,
                )
            )
        self.verify()

    def verify(self) -> None:
        prev = GENESIS_PREV_HASH
        for i, rec in enumerate(self._records):
            if rec.prev_hash != prev:
                raise FragGateError(
                    FG_ERR,
                    f"ledger link broken at seq {rec.seq}: prev_hash {rec.prev_hash} != {prev}",
                )
            expected = _record_hash(rec.to_dict())
            if rec.hash != expected:
                raise FragGateError(
                    FG_ERR,
                    f"ledger hash mismatch at seq {rec.seq}: {rec.hash} != {expected}",
                )
            if rec.seq != i + 1:
                raise FragGateError(FG_ERR, f"ledger seq gap at index {i}: {rec.seq}")
            prev = rec.hash

    def append(
        self,
        *,
        call_id: str,
        session_id: str,
        tool: str,
        status: str,
        error_code: str | None,
        registry_digest: str,
        payload: Mapping[str, Any],
        error_message: str | None = None,
        hold: str | None = None,
    ) -> LedgerRecord:
        prev = self.tip
        seq = len(self._records) + 1
        ts = utc_now()
        call_id = _bound_field(_disk_text(call_id))
        session_id = _disk_text(session_id)
        tool = _disk_text(tool)
        if error_code is not None:
            error_code = _disk_text(error_code)
        registry_digest = _disk_text(registry_digest)
        if error_message:
            error_message = _bound_field(_disk_text(error_message))
        else:
            error_message = None
        if hold:
            hold = _disk_text(hold)
        else:
            hold = None
        payload_digest = sha256_hex(_utf8_ready(dict(payload)))
        unsigned = {
            "magic": MAGIC,
            "version": VERSION,
            "paper": PAPER,
            "seq": seq,
            "prev_hash": prev,
            "ts": ts,
            "call_id": call_id,
            "session_id": session_id,
            "tool": tool,
            "status": status,
            "error_code": error_code,
            "registry_digest": registry_digest,
            "payload_digest": payload_digest,
        }
        if error_message:
            unsigned["error_message"] = error_message
        if hold:
            unsigned["hold"] = hold
        digest = sha256_hex(unsigned)
        record = LedgerRecord(
            seq=seq,
            prev_hash=prev,
            hash=digest,
            ts=ts,
            call_id=call_id,
            session_id=session_id,
            tool=tool,
            status=status,
            error_code=error_code,
            registry_digest=registry_digest,
            payload_digest=payload_digest,
            error_message=error_message,
            hold=hold,
        )
        line = canonical_dumps(record.to_dict())
        start = self.path.stat().st_size if self.path.is_file() else 0
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            try:
                fd = os.open(self.path, os.O_RDWR)
            except OSError:
                raise
            try:
                os.ftruncate(fd, start)
                os.fsync(fd)
            except OSError:
                pass
            finally:
                os.close(fd)
            raise
        self._records.append(record)
        return record
