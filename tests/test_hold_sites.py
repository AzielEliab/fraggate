"""Every refusal-log hold site, through DecisionGate and through FragGate."""

from __future__ import annotations

import builtins
import errno
import os
import uuid
from pathlib import Path

import pytest

from fraggate import FragGate, FragGateError, FragRefuse
from fraggate.builtins import builtin_specs
from fraggate.canon import canonical_dumps, sha256_hex
from fraggate.constants import GENESIS_PREV_HASH, REFUSAL_LOG_HOLD
from fraggate.envelopes import CallEnvelope
from fraggate.gate import DecisionGate

_PING = next(spec for spec in builtin_specs() if spec.name == "runtime.ping")
_INTENT = "Ping FragGate kernel for liveness."


def _call(call_id: str, *, intent: str) -> CallEnvelope:
    return CallEnvelope(
        tool="runtime.ping",
        intent=intent,
        operator="Aziel Eliab",
        session_id="hold",
        call_id=call_id,
    )


def _linked(call_id: str, prev: str) -> bytes:
    body = {"call_id": call_id, "prev_hash": prev, "ts": "2026-01-01T00:00:00Z"}
    body["hash"] = sha256_hex(body)
    return (canonical_dumps(body) + "\n").encode("utf-8")


def _prepare(log: Path, site: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Plant the fault. Return the intent that reaches it."""
    intent = _INTENT
    if site == "os_error":

        def fail_read(fd: int, size: int) -> bytes:
            raise OSError(errno.EIO, "read failed")

        monkeypatch.setattr("fraggate.gate.os.read", fail_read)
    elif site == "decode":
        log.write_bytes(b"\xff\n")
    elif site == "json":
        log.write_bytes(b"NOT-JSON\n")
    elif site == "not_dict":
        log.write_bytes(b"[]\n")
    elif site == "blank_id":
        log.write_bytes(b'{"call_id":" "}\n')
    elif site == "bad_link":
        first = _linked("kept", GENESIS_PREV_HASH)
        body = {"call_id": "other", "prev_hash": "f" * 64, "ts": "2026-01-01T00:00:00Z"}
        body["hash"] = sha256_hex(body)
        log.write_bytes(first + (canonical_dumps(body) + "\n").encode("utf-8"))
    elif site == "bad_hash":
        body = {"call_id": "kept", "prev_hash": GENESIS_PREV_HASH, "ts": "2026-01-01T00:00:00Z"}
        body["hash"] = "0" * 64
        log.write_bytes((canonical_dumps(body) + "\n").encode("utf-8"))
    elif site == "flock":
        real_import = builtins.__import__

        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "fcntl":
                raise ImportError("fcntl missing")
            return real_import(name, globals, locals, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", guarded)
    elif site == "cap":
        monkeypatch.setattr("fraggate.gate.REFUSAL_LOG_MAX_BYTES", 0)
        intent = ""
    elif site == "rollback":

        def fail_write(fd: int, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        def fail_truncate(fd: int, length: int) -> None:
            raise OSError(errno.EIO, "truncate failed")

        monkeypatch.setattr("fraggate.gate.os.write", fail_write)
        monkeypatch.setattr("fraggate.gate.os.ftruncate", fail_truncate)
        intent = ""
    elif site == "path_unset":
        pass
    else:
        raise AssertionError(site)
    return intent


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str, kind: str) -> None:
    log = tmp_path / "hold.jsonl"
    intent = _prepare(log, site, monkeypatch)
    call_id = f"hold-{site}"
    if kind == "gate":
        gate = DecisionGate(refusal_path=log)
        if site == "path_unset":
            gate.refusal_path = None
            with pytest.raises(FragGateError) as exc:
                with gate._exclusive():
                    pass
        else:
            with pytest.raises((FragGateError, FragRefuse)) as exc:
                gate.evaluate(_call(call_id, intent=intent), _PING)
        assert exc.value.hold == REFUSAL_LOG_HOLD
        return

    kernel = FragGate(
        session_id=f"hold-{site}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "hold-ledger.jsonl",
        refusal_path=log,
    )
    try:
        if site == "path_unset":
            kernel.gate.refusal_path = None
            with pytest.raises(FragGateError) as exc:
                with kernel.gate._exclusive():
                    pass
            assert exc.value.hold == REFUSAL_LOG_HOLD
            return
        out = kernel.call(
            kernel.envelope(
                "runtime.ping",
                intent=intent or "Ping FragGate kernel for liveness.",
                operator="" if intent == "" else "Aziel Eliab",
                call_id=call_id,
            )
        )
        assert out.status == "refuse"
        assert kernel.ledger.records()[-1].hold == REFUSAL_LOG_HOLD
    finally:
        kernel.close()


@pytest.mark.parametrize("kind", ["gate", "frag"])
@pytest.mark.parametrize(
    "site",
    [
        "os_error",
        "decode",
        "json",
        "not_dict",
        "blank_id",
        "bad_link",
        "bad_hash",
        "flock",
        "cap",
        "rollback",
        "path_unset",
    ],
)
def test_hold_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str, kind: str) -> None:
    _run(tmp_path, monkeypatch, site, kind)
