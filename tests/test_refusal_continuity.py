"""SEC-053: standalone refusal continuity.

Default DecisionGATE keeps refused call ids in memory for that instance only.
An optional append-only refusal log is what a restart and a second instance honor.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from fraggate import FragGate, FragGateError, FragRefuse, ToolSpec
from fraggate.builtins import builtin_specs
from fraggate.canon import canonical_dumps, sha256_hex, sha256_text
from fraggate.constants import (
    FG_ERR,
    FG_GATE,
    FRAG_LEDGER_WRITE,
    FRAG_LEDGER_WRITE_AFTER_RAISE,
    FRAG_LEDGER_WRITE_AFTER_RUN,
    GATE_HOLD,
    GENESIS_PREV_HASH,
    LEDGER_FIELD_MAX,
    REFUSAL_LOG_HOLD,
)
from fraggate.envelopes import CallEnvelope
from fraggate.gate import (
    LEGACY_BLANK_ID,
    REFUSAL_CALL_ID_MAX,
    DecisionGate,
    _exact_body_digest,
    _refusal_payload,
    call_id_is_blank,
)
from fraggate.human import view_for
from fraggate.kernel import _refusal_log_failure
from fraggate.ledger import Ledger

_PING = next(spec for spec in builtin_specs() if spec.name == "runtime.ping")
_INTENT = "Ping FragGate kernel for liveness."


def _kernel(tmp_path: Path, name: str, *, refusal_path: Path | None) -> FragGate:
    return FragGate(
        session_id=f"{name}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / f"{name}.jsonl",
        refusal_path=refusal_path,
    )


def _refuse_then_retry(kernel: FragGate, call_id: str, *, operator: str):
    return kernel.call(
        kernel.envelope(
            "runtime.ping",
            intent=_INTENT,
            operator=operator,
            call_id=call_id,
        )
    )


def test_standalone_refusals_stay_in_memory(tmp_path: Path) -> None:
    """Without a refusal log, a new kernel does not inherit refused call ids."""
    call_id = str(uuid.uuid4())
    first = _kernel(tmp_path, "mem-a", refusal_path=None)
    try:
        refused = _refuse_then_retry(first, call_id, operator="")
        assert refused.status == "refuse"
        assert refused.error_code == FG_GATE
        retry = _refuse_then_retry(first, call_id, operator="Aziel Eliab")
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
    finally:
        first.close()

    second = _kernel(tmp_path, "mem-b", refusal_path=None)
    try:
        fresh = _refuse_then_retry(second, call_id, operator="Aziel Eliab")
        assert fresh.status == "ok"
        assert fresh.error_code is None
    finally:
        second.close()


def test_durable_refusal_survives_restart(tmp_path: Path) -> None:
    """A new kernel on the same refusal log still refuses that call id."""
    call_id = str(uuid.uuid4())
    log = tmp_path / "refusals.jsonl"
    first = _kernel(tmp_path, "restart-a", refusal_path=log)
    try:
        refused = _refuse_then_retry(first, call_id, operator="")
        assert refused.status == "refuse"
        assert refused.error_code == FG_GATE
    finally:
        first.close()

    second = _kernel(tmp_path, "restart-b", refusal_path=log)
    try:
        retry = _refuse_then_retry(second, call_id, operator="Aziel Eliab")
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
        assert "friendlier" in (retry.error_message or "").lower() or "already refused" in (
            retry.error_message or ""
        ).lower()
    finally:
        second.close()


def test_durable_refusal_is_shared_by_two_live_instances(tmp_path: Path) -> None:
    """A second gate already open on the log sees a refusal appended by the first."""
    call_id = str(uuid.uuid4())
    log = tmp_path / "shared.jsonl"
    left = _kernel(tmp_path, "live-a", refusal_path=log)
    right = _kernel(tmp_path, "live-b", refusal_path=log)
    try:
        refused = _refuse_then_retry(left, call_id, operator="")
        assert refused.status == "refuse"
        assert refused.error_code == FG_GATE
        retry = _refuse_then_retry(right, call_id, operator="Aziel Eliab")
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
    finally:
        left.close()
        right.close()


def test_refusal_log_is_append_only(tmp_path: Path) -> None:
    """Loading and a second refusal only append. Prior lines stay byte-for-byte."""
    log = tmp_path / "append.jsonl"
    first_id = str(uuid.uuid4())
    second_id = str(uuid.uuid4())
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragRefuse) as first_refuse:
        gate.evaluate(
            CallEnvelope(
                tool="runtime.ping",
                intent="",
                operator="Aziel Eliab",
                session_id="append",
                call_id=first_id,
            ),
            _PING,
        )
    assert first_refuse.value.code == FG_GATE
    first_bytes = log.read_bytes()
    assert first_bytes.endswith(b"\n")
    reloaded = DecisionGate(refusal_path=log)
    assert log.read_bytes() == first_bytes

    with pytest.raises(Exception) as already:
        reloaded.evaluate(
            CallEnvelope(
                tool="runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                session_id="append",
                call_id=first_id,
            ),
            _PING,
        )
    assert getattr(already.value, "code", None) == FG_GATE
    assert log.read_bytes() == first_bytes

    with pytest.raises(FragRefuse) as second_refuse:
        gate.evaluate(
            CallEnvelope(
                tool="runtime.ping",
                intent="",
                operator="Aziel Eliab",
                session_id="append",
                call_id=second_id,
            ),
            _PING,
        )
    assert second_refuse.value.code == FG_GATE
    grown = log.read_bytes()
    assert grown.startswith(first_bytes)
    assert grown != first_bytes
    lines = [json.loads(line) for line in grown.decode("utf-8").splitlines() if line.strip()]
    assert [line["call_id"] for line in lines] == [first_id, second_id]
    assert all(set(line) == {"call_id", "hash", "prev_hash", "ts"} for line in lines)
    assert lines[0]["prev_hash"] == GENESIS_PREV_HASH
    assert lines[1]["prev_hash"] == lines[0]["hash"]


def test_damaged_refusal_log_does_not_pass(tmp_path: Path) -> None:
    """An unreadable line fails closed. The log is not treated as empty."""
    log = tmp_path / "damaged.jsonl"
    log.write_text('{"call_id":"kept"}\nNOT-JSON\n', encoding="utf-8")
    kernel = _kernel(tmp_path, "reader", refusal_path=log)
    try:
        out = kernel.call(
            kernel.envelope(
                "runtime.ping",
                intent=_INTENT,
                call_id=str(uuid.uuid4()),
            )
        )
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
    finally:
        kernel.close()

    with pytest.raises(FragGateError) as exc:
        DecisionGate(refusal_path=log).evaluate(
            CallEnvelope(
                tool="runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                session_id="damaged",
                call_id=str(uuid.uuid4()),
            ),
            _PING,
        )
    assert exc.value.code == FG_ERR


def test_second_process_keeps_the_refusal(tmp_path: Path) -> None:
    """A separate interpreter opened on the same log still refuses the call id."""
    call_id = str(uuid.uuid4())
    log = tmp_path / "proc.jsonl"
    first = _kernel(tmp_path, "proc-a", refusal_path=log)
    try:
        refused = _refuse_then_retry(first, call_id, operator="")
        assert refused.error_code == FG_GATE
    finally:
        first.close()

    script = """
import sys
from fraggate import FragGate

log, ledger, call_id = sys.argv[1:]
kernel = FragGate(
    session_id="proc-b",
    operator="Aziel Eliab",
    ledger_path=ledger,
    refusal_path=log,
)
try:
    out = kernel.call(
        kernel.envelope(
            "runtime.ping",
            intent="Ping FragGate kernel for liveness.",
            call_id=call_id,
        )
    )
    print(out.status)
    print(out.error_code or "")
finally:
    kernel.close()
"""
    env = os.environ.copy()
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-c", script, str(log), str(tmp_path / "proc-b.jsonl"), call_id],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    status, code = proc.stdout.splitlines()
    assert status == "refuse"
    assert code == FG_GATE


def _call(call_id: str, *, intent: str, operator: str = "Aziel Eliab") -> CallEnvelope:
    return CallEnvelope(
        tool="runtime.ping",
        intent=intent,
        operator=operator,
        session_id="cap",
        call_id=call_id,
    )


def _committed_line(call_id: str, prev: str = GENESIS_PREV_HASH) -> bytes:
    body = {"call_id": call_id, "prev_hash": prev, "ts": "2026-01-01T00:00:00Z"}
    body["hash"] = sha256_hex(body)
    return (canonical_dumps(body) + "\n").encode("utf-8")


def test_partial_append_is_rolled_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A short write or ENOSPC must not leave a line that bricks later calls."""
    log = tmp_path / "partial.jsonl"
    kept = "kept-id"
    kernel = _kernel(tmp_path, "partial-ledger", refusal_path=log)
    try:
        refused = _refuse_then_retry(kernel, kept, operator="")
        assert refused.status == "refuse"
        assert refused.error_code == FG_GATE
        before = log.read_bytes()
        assert before.endswith(b"\n")
        real_write = os.write

        def short_then_enospc(fd: int, data: bytes) -> int:
            if data:
                real_write(fd, data[:1])
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("fraggate.gate.os.write", short_then_enospc)
        failed = _refuse_then_retry(kernel, "partial-victim", operator="")
        assert failed.status == "refuse"
        assert failed.error_code == FG_ERR
        assert log.read_bytes() == before
        assert b"partial-victim" not in log.read_bytes()
        err = next(rec for rec in kernel.ledger.records() if rec.error_code == FG_ERR)
        assert err.status == "refuse"
        kernel.ledger.verify()

        monkeypatch.undo()
        ok = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT))
        assert ok.status == "ok"
        again = _refuse_then_retry(kernel, kept, operator="Aziel Eliab")
        assert again.status == "refuse"
        assert again.error_code == FG_GATE
    finally:
        kernel.close()


def test_torn_tail_is_recovered(tmp_path: Path) -> None:
    """A final line with no newline is uncommitted. Earlier ids stay refused."""
    log = tmp_path / "torn.jsonl"
    kept = "kept-id"
    committed = _committed_line(kept)
    log.write_bytes(committed + b'{"call_id":"torn-id"')
    kernel = _kernel(tmp_path, "torn-ledger", refusal_path=log)
    try:
        retry = _refuse_then_retry(kernel, kept, operator="Aziel Eliab")
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
        assert log.read_bytes() == committed
        fresh = kernel.call(
            kernel.envelope("runtime.ping", intent=_INTENT, call_id="torn-id")
        )
        assert fresh.status == "ok"
    finally:
        kernel.close()


def test_mid_file_damage_still_fails_closed(tmp_path: Path) -> None:
    """Corruption before the final newline is not treated as a torn tail."""
    log = tmp_path / "mid.jsonl"
    original = (
        _committed_line("kept-id")
        + b"NOT-JSON\n"
        + _committed_line("later-id")
    )
    log.write_bytes(original)
    kernel = _kernel(tmp_path, "mid-ledger", refusal_path=log)
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id="other-id"))
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
        assert "unreadable" in (out.error_message or "")
        assert log.read_bytes() == original
    finally:
        kernel.close()


def test_oversize_call_id_is_refused(tmp_path: Path) -> None:
    """call_id past the cap is refused and is not stored in the refusal log."""
    log = tmp_path / "oversize.jsonl"
    huge = "a" * (REFUSAL_CALL_ID_MAX + 1)
    kernel = _kernel(tmp_path, "oversize-ledger", refusal_path=log)
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=huge))
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
        assert "cap" in (out.error_message or "")
        assert str(REFUSAL_CALL_ID_MAX) in (out.error_message or "")
        assert not log.exists() or huge.encode("utf-8") not in log.read_bytes()
        rec = kernel.ledger.records()[-1]
        assert rec.status == "refuse"
        assert rec.error_code == FG_ERR
        kernel.ledger.verify()
        ok = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT))
        assert ok.status == "ok"
    finally:
        kernel.close()

    passed = DecisionGate().evaluate(_call(huge, intent=_INTENT), _PING)
    assert passed.final_state == "PASS"


def test_refusal_log_at_cap_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A log already at its byte cap refuses a new append instead of growing."""
    log = tmp_path / "capped.jsonl"
    kernel = _kernel(tmp_path, "capped-ledger", refusal_path=log)
    try:
        first = _refuse_then_retry(kernel, "first-id", operator="")
        assert first.error_code == FG_GATE
        before = log.read_bytes()
        monkeypatch.setattr("fraggate.gate.REFUSAL_LOG_MAX_BYTES", len(before))
        blocked = _refuse_then_retry(kernel, "second-id", operator="")
        assert blocked.status == "refuse"
        assert blocked.error_code == FG_ERR
        assert "not appended" in (blocked.error_message or "")
        assert "cap" in (blocked.error_message or "")
        assert log.read_bytes() == before
        rec = next(row for row in kernel.ledger.records() if row.call_id == "second-id")
        assert rec.status == "refuse"
        assert rec.error_code == FG_ERR
        kernel.ledger.verify()
        ok = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id="still-ok"))
        assert ok.status == "ok"
        assert log.read_bytes() == before
        friendlier = _refuse_then_retry(kernel, "second-id", operator="Aziel Eliab")
        assert friendlier.status == "refuse"
        assert friendlier.error_code == FG_GATE
        assert log.read_bytes() == before
    finally:
        kernel.close()


def test_failed_append_keeps_the_id_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ENOSPC while appending must not let a friendlier retry of that id pass."""
    log = tmp_path / "enospc.jsonl"
    ledger = tmp_path / "enospc-ledger.jsonl"
    call_id = "retry-me"
    kernel = FragGate(
        session_id=f"enospc-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        def fail_write(fd: int, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("fraggate.gate.os.write", fail_write)
        failed = _refuse_then_retry(kernel, call_id, operator="")
        assert failed.status == "refuse"
        assert failed.error_code == FG_ERR
        assert call_id.encode("utf-8") not in log.read_bytes()
        monkeypatch.undo()
        friendlier = kernel.call(
            kernel.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                call_id=call_id,
            )
        )
        assert friendlier.status == "refuse"
        assert friendlier.error_code == FG_GATE
        assert call_id.encode("utf-8") not in log.read_bytes()
        kernel.ledger.verify()
    finally:
        kernel.close()

    again = FragGate(
        session_id=f"enospc-next-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        held = again.call(
            again.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                call_id=call_id,
            )
        )
        assert held.status == "refuse"
        assert held.error_code == FG_GATE
    finally:
        again.close()


def test_memory_mode_accepts_a_long_call_id(tmp_path: Path) -> None:
    """The 128-character cap is durable-mode only. Memory mode matches the base."""
    long_id = "m" * (REFUSAL_CALL_ID_MAX + 40)
    kernel = _kernel(tmp_path, "memory-long", refusal_path=None)
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=long_id))
        assert out.status == "ok"
        assert out.error_code is None
        assert out.call_id == long_id
    finally:
        kernel.close()


def test_call_id_length_boundary(tmp_path: Path) -> None:
    """128 is accepted in durable mode. 129 is refused. Memory mode accepts 129."""
    at_cap = "a" * REFUSAL_CALL_ID_MAX
    over = "b" * (REFUSAL_CALL_ID_MAX + 1)
    memory = _kernel(tmp_path, "boundary-memory", refusal_path=None)
    try:
        assert memory.call(memory.envelope("runtime.ping", intent=_INTENT, call_id=over)).status == "ok"
    finally:
        memory.close()

    log = tmp_path / "boundary.jsonl"
    durable = _kernel(tmp_path, "boundary-durable", refusal_path=log)
    try:
        accepted = durable.call(durable.envelope("runtime.ping", intent=_INTENT, call_id=at_cap))
        assert accepted.status == "ok"
        refused = durable.call(durable.envelope("runtime.ping", intent=_INTENT, call_id=over))
        assert refused.status == "refuse"
        assert refused.error_code == FG_ERR
        assert "cap" in (refused.error_message or "")
        assert over.encode("utf-8") not in (log.read_bytes() if log.exists() else b"")
    finally:
        durable.close()


def test_line_that_fits_the_cap_exactly_is_appended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line whose end offset equals the cap is kept. One byte over is not."""
    ts = "2026-01-01T00:00:00Z"
    monkeypatch.setattr("fraggate.gate.utc_now", lambda: ts)
    payload = _refusal_payload("exact-id", GENESIS_PREV_HASH, ts)
    monkeypatch.setattr("fraggate.gate.REFUSAL_LOG_MAX_BYTES", len(payload))
    log = tmp_path / "exact.jsonl"
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragRefuse):
        gate.evaluate(_call("exact-id", intent=""), _PING)
    assert log.read_bytes() == payload

    with pytest.raises(FragGateError) as blocked:
        gate.evaluate(_call("past-id", intent=""), _PING)
    assert blocked.value.code == FG_ERR
    assert log.read_bytes() == payload
    with pytest.raises(FragRefuse) as retry:
        gate.evaluate(_call("past-id", intent=_INTENT), _PING)
    assert retry.value.code == FG_GATE
    assert log.read_bytes() == payload


def test_lone_surrogate_call_id_is_refused(tmp_path: Path) -> None:
    """A lone surrogate is FG-ERR and still leaves a ledger receipt."""
    bad = "id-\ud800"
    kernel = _kernel(tmp_path, "surrogate", refusal_path=None)
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=bad))
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
        assert "Unicode" in (out.error_message or "")
        kernel.ledger.verify()
        rec = kernel.ledger.records()[-1]
        assert rec.status == "refuse"
        assert rec.error_code == FG_ERR
        again = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=bad))
        assert again.status == "refuse"
        assert again.error_code == FG_ERR
    finally:
        kernel.close()


@pytest.mark.parametrize("mark", ["\u2028", "\u2029", "\u0085"])
def test_unicode_line_separator_stays_inside_one_record(tmp_path: Path, mark: str) -> None:
    """U+2028, U+2029, and U+0085 in a call_id must not break the log or the ledger."""
    call_id = f"x{mark}y"
    log = tmp_path / f"sep-{ord(mark):04x}.jsonl"
    ledger = tmp_path / f"sep-ledger-{ord(mark):04x}.jsonl"
    first = FragGate(
        session_id=f"sep-a-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        refused = first.call(
            first.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="",
                call_id=call_id,
            )
        )
        assert refused.status == "refuse"
        assert refused.error_code == FG_GATE
    finally:
        first.close()

    second = FragGate(
        session_id=f"sep-b-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        second.ledger.verify()
        assert any(rec.call_id == call_id for rec in second.ledger.records())
        other = second.call(second.envelope("runtime.ping", intent=_INTENT, call_id="plain-id"))
        assert other.status == "ok"
        held = second.call(
            second.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                call_id=call_id,
            )
        )
        assert held.status == "refuse"
        assert held.error_code == FG_GATE
    finally:
        second.close()


def test_wrong_session_is_not_a_permanent_refusal(tmp_path: Path) -> None:
    """An FG-ERR for the wrong session does not block a corrected retry of that id."""
    call_id = "session-retry"
    log = tmp_path / "session.jsonl"
    ledger = tmp_path / "session-ledger.jsonl"
    session = f"sess-{uuid.uuid4()}"
    kernel = FragGate(
        session_id=session,
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        wrong = kernel.call(
            CallEnvelope(
                tool="runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                session_id="other-session",
                call_id=call_id,
            )
        )
        assert wrong.status == "refuse"
        assert wrong.error_code == FG_ERR
        assert "session" in (wrong.error_message or "")
    finally:
        kernel.close()

    corrected = FragGate(
        session_id=session,
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        ok = corrected.call(corrected.envelope("runtime.ping", intent=_INTENT, call_id=call_id))
        assert ok.status == "ok"
    finally:
        corrected.close()


def test_memory_mode_does_not_read_ledger_refusals(tmp_path: Path) -> None:
    """A memory-only kernel does not inherit durable refuse receipts from a shared ledger."""
    call_id = "ledger-only"
    ledger = tmp_path / "shared-ledger.jsonl"
    log = tmp_path / "shared-log.jsonl"
    durable = _kernel(tmp_path, "durable-src", refusal_path=log)
    # Point this kernel at the shared ledger by reconstructing; _kernel uses its own ledger name.
    durable.close()
    durable = FragGate(
        session_id=f"src-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        refused = _refuse_then_retry(durable, call_id, operator="")
        assert refused.error_code == FG_GATE
    finally:
        durable.close()

    memory = FragGate(
        session_id=f"mem-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=None,
    )
    try:
        ok = memory.call(memory.envelope("runtime.ping", intent=_INTENT, call_id=call_id))
        assert ok.status == "ok"
    finally:
        memory.close()


def test_rollback_failure_names_the_partial_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the rollback itself fails, the error says the partial line could not be removed."""
    log = tmp_path / "rollback.jsonl"

    def fail_write(fd: int, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    def fail_truncate(fd: int, length: int) -> None:
        raise OSError(errno.EIO, "truncate failed")

    monkeypatch.setattr("fraggate.gate.os.write", fail_write)
    monkeypatch.setattr("fraggate.gate.os.ftruncate", fail_truncate)
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragGateError) as exc:
        gate.evaluate(_call("roll-id", intent=""), _PING)
    assert exc.value.code == FG_ERR
    assert "partial line could not be removed" in exc.value.message


def test_broken_prev_hash_link_fails_closed(tmp_path: Path) -> None:
    """A line whose hash matches its own body but not the previous line is refused."""
    log = tmp_path / "unlink.jsonl"
    first = _committed_line("kept-id")
    broken_body = {
        "call_id": "other-id",
        "prev_hash": "f" * 64,
        "ts": "2026-01-01T00:00:00Z",
    }
    broken_body["hash"] = sha256_hex(broken_body)
    broken = (canonical_dumps(broken_body) + "\n").encode("utf-8")
    original = first + broken
    log.write_bytes(original)
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragGateError) as exc:
        gate.evaluate(_call("fresh-id", intent=_INTENT), _PING)
    assert exc.value.code == FG_ERR
    assert "does not link" in exc.value.message
    assert log.read_bytes() == original


def test_failed_append_blocks_a_fresh_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new kernel refuses the id from the ledger alone, with no same-kernel retry."""
    call_id = "fresh-kernel-hold"
    log = tmp_path / "fresh.jsonl"
    ledger = tmp_path / "fresh-ledger.jsonl"
    first = FragGate(
        session_id=f"fresh-a-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:

        def fail_write(fd: int, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("fraggate.gate.os.write", fail_write)
        failed = _refuse_then_retry(first, call_id, operator="")
        assert failed.status == "refuse"
        assert failed.error_code == FG_ERR
        stored = first.ledger.records()[-1]
        assert stored.hold == REFUSAL_LOG_HOLD
        assert stored.error_message
        assert "refusal log" in stored.error_message
    finally:
        first.close()

    second = FragGate(
        session_id=f"fresh-b-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=log,
    )
    try:
        held = second.call(
            second.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                call_id=call_id,
            )
        )
        assert held.status == "refuse"
        assert held.error_code == FG_GATE
        assert call_id.encode("utf-8") not in log.read_bytes()
    finally:
        second.close()


def test_refusal_log_failure_marker() -> None:
    """The hold marker is exact. Message text that mentions a refusal log does not count."""
    assert _refusal_log_failure(REFUSAL_LOG_HOLD) is True
    assert _refusal_log_failure(None) is False
    assert _refusal_log_failure("") is False
    assert _refusal_log_failure("gate") is False
    assert _refusal_log_failure("refusal log could not be read or appended") is False
    assert _refusal_log_failure("operator note: refusal log") is False


def test_gate_receipt_blocks_a_new_kernel_without_the_log(tmp_path: Path) -> None:
    """An FG-GATE ledger receipt holds the id even when the refusal log does not."""
    call_id = "gate-only"
    ledger = tmp_path / "gate-only.jsonl"
    memory = FragGate(
        session_id=f"gate-mem-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=None,
    )
    try:
        refused = _refuse_then_retry(memory, call_id, operator="")
        assert refused.error_code == FG_GATE
    finally:
        memory.close()

    durable = FragGate(
        session_id=f"gate-dur-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger,
        refusal_path=tmp_path / "empty-log.jsonl",
    )
    try:
        held = durable.call(
            durable.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                call_id=call_id,
            )
        )
        assert held.status == "refuse"
        assert held.error_code == FG_GATE
    finally:
        durable.close()


def test_ledger_bounds_long_fields(tmp_path: Path) -> None:
    """A multi-megabyte error_message or call_id is stored within the documented cap."""
    huge_message = "v" * (2 * 1024 * 1024)
    huge_id = "c" * (2 * 1024 * 1024)
    path = tmp_path / "bounded.jsonl"
    ledger = Ledger(path)
    ledger.append(
        call_id=huge_id,
        session_id="s",
        tool="runtime.ping",
        status="refuse",
        error_code=FG_ERR,
        registry_digest="d",
        payload={"note": "small"},
        error_message=huge_message,
    )
    ledger.verify()
    rec = ledger.records()[-1]
    assert len(rec.call_id) <= LEDGER_FIELD_MAX
    assert len(rec.error_message or "") <= LEDGER_FIELD_MAX
    assert f"sha256:{sha256_text(huge_message)}" in (rec.error_message or "")
    assert f"sha256:{sha256_text(huge_id)}" in rec.call_id
    assert path.stat().st_size < 20_000
    reloaded = Ledger(path)
    reloaded.verify()
    assert reloaded.records()[-1].error_message == rec.error_message


def _pad_record_bytes(line: bytes) -> bytes:
    """CRLF, trailing space and tab, plus blank CR/space/tab lines."""
    body = line[:-1] if line.endswith(b"\n") else line
    return body + b" \t\r\n" + b"\r\n" + b" \n" + b"\t\n"


def test_refusal_log_ignores_crlf_and_blank_padding(tmp_path: Path) -> None:
    log = tmp_path / "padded-log.jsonl"
    kept = "padded-id"
    log.write_bytes(_pad_record_bytes(_committed_line(kept)))
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragRefuse) as exc:
        gate.evaluate(_call(kept, intent=_INTENT), _PING)
    assert exc.value.code == FG_GATE


def test_ledger_ignores_crlf_and_blank_padding(tmp_path: Path) -> None:
    path = tmp_path / "padded-ledger.jsonl"
    kernel = FragGate(
        session_id=f"pad-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=path,
        refusal_path=None,
    )
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT))
        assert out.status == "ok"
    finally:
        kernel.close()
    path.write_bytes(_pad_record_bytes(path.read_bytes()))
    again = FragGate(
        session_id=f"pad-b-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=path,
        refusal_path=None,
    )
    try:
        again.ledger.verify()
        assert len(again.ledger) == 1
    finally:
        again.close()


@pytest.mark.parametrize("call_id", [" ", "\u2028", "\u2029", "\u0085", "\u000b"])
def test_whitespace_call_id_is_not_written(tmp_path: Path, call_id: str) -> None:
    """Blank ids are refused before a line is written, and the log still loads."""
    assert call_id_is_blank(call_id) is True
    log = tmp_path / "blank.jsonl"
    kernel = FragGate(
        session_id=f"blank-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "blank-ledger.jsonl",
        refusal_path=log,
    )
    try:
        refused = kernel.call(
            kernel.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="",
                call_id=call_id,
            )
        )
        assert refused.status == "refuse"
        assert refused.error_code == FG_ERR
        assert "empty" in (refused.error_message or "")
        assert not log.exists()
        loaded = DecisionGate(refusal_path=log)
        passed = loaded.evaluate(_call("after-blank", intent=_INTENT), _PING)
        assert passed.final_state == "PASS"
        later = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id="after-blank"))
        assert later.status == "ok"
    finally:
        kernel.close()


def test_constants_and_gate_hold_are_pinned(tmp_path: Path) -> None:
    assert LEDGER_FIELD_MAX == 1024
    assert REFUSAL_LOG_HOLD == "refusal-log"
    assert GATE_HOLD == "gate"
    kernel = FragGate(
        session_id=f"pin-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "pin.jsonl",
        refusal_path=tmp_path / "pin-log.jsonl",
    )
    try:
        refused = _refuse_then_retry(kernel, "pin-id", operator="")
        assert refused.error_code == FG_GATE
        assert kernel.ledger.records()[-1].hold == GATE_HOLD
    finally:
        kernel.close()


def test_both_appends_fail_is_coded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A full disk on both appends is FRAG-LEDGER-WRITE, not a raw OSError."""
    call_id = "dual-fail"
    log = tmp_path / "dual.jsonl"
    kernel = FragGate(
        session_id=f"dual-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "dual-ledger.jsonl",
        refusal_path=log,
    )
    try:

        def fail_write(fd: int, data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("fraggate.gate.os.write", fail_write)

        def fail_ledger(self, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("fraggate.ledger.Ledger.append", fail_ledger)
        out = kernel.call(
            kernel.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="",
                call_id=call_id,
            )
        )
        assert out.status == "refuse"
        assert out.error_code == FRAG_LEDGER_WRITE
        assert not log.exists() or log.read_bytes() == b""
        assert call_id.encode("utf-8") not in (log.read_bytes() if log.exists() else b"")
        monkeypatch.undo()
        loaded = DecisionGate(refusal_path=log)
        assert loaded.evaluate(_call("after-dual", intent=_INTENT), _PING).final_state == "PASS"
        retry = kernel.call(
            kernel.envelope(
                "runtime.ping",
                intent=_INTENT,
                operator="Aziel Eliab",
                call_id=call_id,
            )
        )
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
    finally:
        kernel.close()


def _echo_spec() -> ToolSpec:
    return ToolSpec(
        name="echo.say",
        version="0.1.0",
        description="Echo text",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    )


@pytest.mark.parametrize("durable", [False, True])
def test_ok_call_is_ran_unrecorded_when_ledger_append_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durable: bool
) -> None:
    """A handler that already ran is ran_unrecorded, and the same id does not run again."""
    calls = {"n": 0}

    def handler(name: str, args: dict, call: CallEnvelope) -> dict:
        calls["n"] += 1
        return {"echo": args["text"]}

    call_id = "ok-ledger-hold"
    kernel = FragGate(
        session_id=f"ok-hold-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "ok-ledger.jsonl",
        refusal_path=tmp_path / "ok-log.jsonl" if durable else None,
    )
    kernel.bind_adapter("echo", [_echo_spec()], handler)
    try:

        def fail_append(self, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Ledger, "append", fail_append)
        failed = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id=call_id,
            )
        )
        assert failed.status == "ran_unrecorded"
        assert failed.status != "refuse"
        assert failed.error_code == FRAG_LEDGER_WRITE_AFTER_RUN
        assert failed.error_code != FRAG_LEDGER_WRITE
        assert "handler ran" in (failed.error_message or "")
        assert "wasn't recorded" in (failed.error_message or "")
        assert "do not retry under a new id" in (failed.error_message or "")
        assert "in memory only" in (failed.error_message or "")
        assert "fresh kernel" in (failed.error_message or "")
        assert failed.details.get("handler_ran") is True
        assert failed.ledger_hash is None
        assert calls["n"] == 1
        ledger_file = tmp_path / "ok-ledger.jsonl"
        if ledger_file.exists():
            assert call_id.encode("utf-8") not in ledger_file.read_bytes()
        view = view_for(failed)
        assert view.heading.startswith("Ran, unrecorded.")
        assert "Refused" not in view.heading
        assert "new id" in view.heading
        assert "fresh kernel" in " ".join(view.paragraphs)
        monkeypatch.undo()
        retry = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id=call_id,
            )
        )
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
        assert calls["n"] == 1
    finally:
        kernel.close()


@pytest.mark.parametrize("durable", [False, True])
def test_ran_unrecorded_hold_is_memory_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durable: bool
) -> None:
    """No receipt row was written, so a fresh kernel runs the same id again."""
    calls = {"n": 0}

    def handler(name: str, args: dict, call: CallEnvelope) -> dict:
        calls["n"] += 1
        return {"echo": args["text"]}

    call_id = "memory-hold"
    ledger_path = tmp_path / "memory-ledger.jsonl"
    refusal_path = tmp_path / "memory-log.jsonl" if durable else None

    def fail_append(self, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Ledger, "append", fail_append)
    first = FragGate(
        session_id=f"mem-hold-a-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger_path,
        refusal_path=refusal_path,
    )
    first.bind_adapter("echo", [_echo_spec()], handler)
    try:
        failed = first.call(
            first.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id=call_id,
            )
        )
        assert failed.status == "ran_unrecorded"
        assert "in memory only" in (failed.error_message or "")
        assert "fresh kernel" in (failed.error_message or "")
        assert calls["n"] == 1
    finally:
        first.close()
    monkeypatch.undo()

    second = FragGate(
        session_id=f"mem-hold-b-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger_path,
        refusal_path=refusal_path,
    )
    second.bind_adapter("echo", [_echo_spec()], handler)
    try:
        again = second.call(
            second.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id=call_id,
            )
        )
        assert again.status == "ok"
        assert calls["n"] == 2
    finally:
        second.close()


@pytest.mark.parametrize("durable", [False, True])
def test_wrong_session_stays_refused_when_ledger_append_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durable: bool
) -> None:
    """A wrong-session refusal whose ledger append fails stays FG-GATE on retry."""
    calls = {"n": 0}

    def handler(name: str, args: dict, call: CallEnvelope) -> dict:
        calls["n"] += 1
        return {"echo": args["text"]}

    call_id = "session-ledger-hold"
    kernel = FragGate(
        session_id=f"sess-hold-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "sess-ledger.jsonl",
        refusal_path=tmp_path / "sess-log.jsonl" if durable else None,
    )
    kernel.bind_adapter("echo", [_echo_spec()], handler)
    try:

        def fail_append(self, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Ledger, "append", fail_append)
        failed = kernel.call(
            CallEnvelope(
                tool="echo.say",
                intent="Say the text back now.",
                operator="Aziel Eliab",
                session_id="other-session",
                args={"text": "hi"},
                call_id=call_id,
            )
        )
        assert failed.status == "refuse"
        assert failed.error_code == FRAG_LEDGER_WRITE
        assert calls["n"] == 0
        monkeypatch.undo()
        retry = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id=call_id,
            )
        )
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
        assert calls["n"] == 0
    finally:
        kernel.close()


@pytest.mark.parametrize("bad", ["é\ud800", "\ud800\u2028"])
@pytest.mark.parametrize("durable", [False, True])
def test_mixed_surrogate_call_id_is_ledgered(tmp_path: Path, bad: str, durable: bool) -> None:
    """A lone surrogate beside other characters is FG-ERR and still one verifiable record."""
    ledger_path = tmp_path / "mixed-ledger.jsonl"
    kernel = FragGate(
        session_id=f"mixed-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger_path,
        refusal_path=tmp_path / "mixed-log.jsonl" if durable else None,
    )
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=bad))
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
        assert len(kernel.ledger) == 1
        kernel.ledger.verify()
    finally:
        kernel.close()

    reopened = FragGate(
        session_id=f"mixed-re-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=ledger_path,
        refusal_path=None,
    )
    try:
        reopened.ledger.verify()
        assert len(reopened.ledger) == 1
    finally:
        reopened.close()


def test_hash_linked_blank_call_id_loads_as_legacy(tmp_path: Path) -> None:
    """A #15-shaped hash-linked whitespace call_id loads and does not block a real id."""
    log = tmp_path / "linked-blank.jsonl"
    body = {"call_id": " ", "prev_hash": GENESIS_PREV_HASH, "ts": "2026-01-01T00:00:00Z"}
    body["hash"] = sha256_hex(body)
    raw = (canonical_dumps(body) + "\n").encode("utf-8")
    log.write_bytes(raw)
    gate = DecisionGate(refusal_path=log)
    passed = gate.evaluate(_call("later-id", intent=_INTENT), _PING)
    assert passed.final_state == "PASS"
    assert gate.legacy_marks == (LEGACY_BLANK_ID,)
    assert " " not in gate._refused_call_ids
    assert LEGACY_BLANK_ID not in gate._refused_call_ids
    assert "later-id" not in gate._refused_call_ids
    assert log.read_bytes() == raw
    with pytest.raises(FragRefuse) as exc:
        gate.evaluate(_call(" ", intent=_INTENT), _PING)
    assert exc.value.code == FG_ERR
    assert "empty" in exc.value.message
    assert log.read_bytes() == raw


def test_ledger_keeps_text_at_the_field_cap(tmp_path: Path) -> None:
    """A value of exactly LEDGER_FIELD_MAX characters is stored unchanged."""
    text = "a" * LEDGER_FIELD_MAX
    path = tmp_path / "cap.jsonl"
    ledger = Ledger(path)
    ledger.append(
        call_id=text,
        session_id="s",
        tool="runtime.ping",
        status="ok",
        error_code=None,
        registry_digest="d",
        payload={"note": "small"},
        error_message=text,
    )
    rec = ledger.records()[-1]
    assert rec.call_id == text
    assert rec.error_message == text
    assert "sha256:" not in rec.call_id
    ledger.verify()


def test_ledger_append_rolls_back_when_fsync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed fsync truncates the ledger back to the pre-append offset."""
    path = tmp_path / "fsync.jsonl"
    ledger = Ledger(path)
    ledger.append(
        call_id="first",
        session_id="s",
        tool="runtime.ping",
        status="ok",
        error_code=None,
        registry_digest="d",
        payload={"note": "one"},
    )
    before = path.read_bytes()
    real_fsync = os.fsync

    def fail_once(fd: int) -> None:
        raise OSError(errno.EIO, "fsync failed")

    monkeypatch.setattr("fraggate.ledger.os.fsync", fail_once)
    with pytest.raises(OSError):
        ledger.append(
            call_id="second",
            session_id="s",
            tool="runtime.ping",
            status="ok",
            error_code=None,
            registry_digest="d",
            payload={"note": "two"},
        )
    assert path.read_bytes() == before
    monkeypatch.setattr("fraggate.ledger.os.fsync", real_fsync)
    reloaded = Ledger(path)
    reloaded.verify()
    assert len(reloaded) == 1
    assert reloaded.records()[-1].call_id == "first"


_BLANK_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "refusal-blank-id-15.jsonl"
_LEGACY_BLANK_IDS = (" ", "\u000b", "\u0085", "\u2028", "\u2029")
_KEPT_FROM_15 = "kept-from-15"


def _copy_fixture(tmp_path: Path, name: str, raw: bytes | None = None) -> Path:
    log = tmp_path / name
    log.write_bytes(_BLANK_FIXTURE.read_bytes() if raw is None else raw)
    return log


def test_fixture_blank_id_line_from_15_loads_on_both_kernels(tmp_path: Path) -> None:
    """DecisionGate and FragGate load the #15 blank-id fixture without breaking the chain."""
    raw = _BLANK_FIXTURE.read_bytes()
    lines = [ln for ln in raw.split(b"\n") if ln]
    assert len(lines) == len(_LEGACY_BLANK_IDS) + 1
    parsed = [json.loads(ln) for ln in lines]
    prev = GENESIS_PREV_HASH
    for blank, row, line in zip(_LEGACY_BLANK_IDS, parsed, lines):
        assert row["call_id"] == blank
        assert row["prev_hash"] == prev
        assert _exact_body_digest(line.decode("utf-8"), row["hash"]) == row["hash"]
        prev = row["hash"]
    assert parsed[-1]["call_id"] == _KEPT_FROM_15
    assert parsed[-1]["prev_hash"] == prev

    log = _copy_fixture(tmp_path, "legacy.jsonl")
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragRefuse) as kept:
        gate.evaluate(_call(_KEPT_FROM_15, intent=_INTENT), _PING)
    assert kept.value.code == FG_GATE
    assert gate.legacy_marks == (LEGACY_BLANK_ID,) * len(_LEGACY_BLANK_IDS)
    assert log.read_bytes() == raw
    for blank in _LEGACY_BLANK_IDS:
        assert blank not in gate._refused_call_ids
    assert LEGACY_BLANK_ID not in gate._refused_call_ids
    assert _KEPT_FROM_15 in gate._refused_call_ids
    assert gate.evaluate(_call("fresh-real-id", intent=_INTENT), _PING).final_state == "PASS"
    assert gate.evaluate(_call(LEGACY_BLANK_ID, intent=_INTENT), _PING).final_state == "PASS"
    with pytest.raises(FragRefuse) as blank_write:
        gate.evaluate(_call(" ", intent=_INTENT), _PING)
    assert blank_write.value.code == FG_ERR
    assert "empty" in blank_write.value.message
    assert log.read_bytes() == raw

    kernel = FragGate(
        session_id=f"legacy-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "legacy-ledger.jsonl",
        refusal_path=log,
    )
    try:
        kept_out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=_KEPT_FROM_15))
        assert kept_out.status == "refuse"
        assert kept_out.error_code == FG_GATE
        assert kernel.gate.legacy_marks == (LEGACY_BLANK_ID,) * len(_LEGACY_BLANK_IDS)
        fresh = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id="kernel-fresh-id"))
        assert fresh.status == "ok"
        marker = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id=LEGACY_BLANK_ID))
        assert marker.status == "ok"
        for blank in _LEGACY_BLANK_IDS:
            assert blank not in kernel.gate._refused_call_ids
        assert LEGACY_BLANK_ID not in kernel.gate._refused_call_ids
    finally:
        kernel.close()
    assert log.read_bytes() == raw


def test_legacy_blank_chain_uses_exact_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rehashing a rewritten blank id does not decide the legacy line."""
    real = sha256_hex

    def rewritten(value):
        if isinstance(value, dict) and isinstance(value.get("call_id"), str) and value["call_id"].strip() == "":
            return "f" * 64
        return real(value)

    monkeypatch.setattr("fraggate.gate.sha256_hex", rewritten)
    log = _copy_fixture(tmp_path, "exact.jsonl")
    gate = DecisionGate(refusal_path=log)
    assert gate.evaluate(_call("after-exact", intent=_INTENT), _PING).final_state == "PASS"
    assert gate.legacy_marks == (LEGACY_BLANK_ID,) * len(_LEGACY_BLANK_IDS)
    assert _KEPT_FROM_15 in gate._refused_call_ids


def test_padded_legacy_blank_line_keeps_exact_record_bytes(tmp_path: Path) -> None:
    """CRLF and blank padding around a #15 line are not part of the hashed bytes."""
    padded = b"".join(_pad_record_bytes(line + b"\n") for line in _BLANK_FIXTURE.read_bytes().split(b"\n") if line)
    log = _copy_fixture(tmp_path, "padded-legacy.jsonl", padded)
    gate = DecisionGate(refusal_path=log)
    assert gate.evaluate(_call("after-pad", intent=_INTENT), _PING).final_state == "PASS"
    assert gate.legacy_marks == (LEGACY_BLANK_ID,) * len(_LEGACY_BLANK_IDS)
    assert _KEPT_FROM_15 in gate._refused_call_ids
    for blank in _LEGACY_BLANK_IDS:
        assert blank not in gate._refused_call_ids


def test_tampered_legacy_blank_line_fails_on_both_kernels(tmp_path: Path) -> None:
    """A whitespace id whose body bytes no longer match its hash fails closed."""
    raw = _BLANK_FIXTURE.read_bytes()
    first, rest = raw.split(b"\n", 1)
    assert b'"call_id":" "' in first
    tampered = first.replace(b'"call_id":" "', b'"call_id":"  "', 1) + b"\n" + rest
    log = _copy_fixture(tmp_path, "tampered.jsonl", tampered)
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragGateError) as exc:
        gate.evaluate(_call("after-tamper", intent=_INTENT), _PING)
    assert exc.value.code == FG_ERR
    assert exc.value.hold == REFUSAL_LOG_HOLD
    assert "does not link" in exc.value.message

    kernel = FragGate(
        session_id=f"tamper-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "tamper-ledger.jsonl",
        refusal_path=log,
    )
    try:
        out = kernel.call(kernel.envelope("runtime.ping", intent=_INTENT, call_id="after-tamper"))
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
        assert kernel.ledger.records()[-1].hold == REFUSAL_LOG_HOLD
    finally:
        kernel.close()


def test_legacy_blank_tip_links_the_next_refusal(tmp_path: Path) -> None:
    """The next refusal links to the legacy line's hash, and that line stays as written."""
    first = _BLANK_FIXTURE.read_bytes().split(b"\n", 1)[0]
    log = tmp_path / "tip.jsonl"
    log.write_bytes(first + b"\n")
    gate = DecisionGate(refusal_path=log)
    refused = CallEnvelope(
        tool="runtime.ping",
        intent="",
        operator="Aziel Eliab",
        session_id="hold",
        call_id="appended-after-legacy",
    )
    with pytest.raises(FragRefuse):
        gate.evaluate(refused, _PING)
    assert gate.legacy_marks == (LEGACY_BLANK_ID,)
    stored = [ln for ln in log.read_bytes().split(b"\n") if ln.strip()]
    assert stored[0] == first
    opened = [json.loads(ln) for ln in stored]
    assert opened[0]["call_id"] == " "
    assert opened[1]["call_id"] == "appended-after-legacy"
    assert opened[1]["prev_hash"] == opened[0]["hash"]
    assert opened[1]["prev_hash"] != GENESIS_PREV_HASH


@pytest.mark.parametrize("durable", [False, True])
def test_dry_run_ledger_failure_stays_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durable: bool
) -> None:
    """A dry run does not invoke the handler, so a ledger failure stays a refuse."""
    calls = {"n": 0}

    def handler(name: str, args: dict, call: CallEnvelope) -> dict:
        calls["n"] += 1
        return {"echo": args["text"]}

    kernel = FragGate(
        session_id=f"dry-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "dry-ledger.jsonl",
        refusal_path=tmp_path / "dry-log.jsonl" if durable else None,
    )
    kernel.bind_adapter("echo", [_echo_spec()], handler)
    try:

        def fail_append(self, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Ledger, "append", fail_append)
        failed = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                dry_run=True,
                call_id="dry-ledger-hold",
            )
        )
        assert failed.status == "refuse"
        assert failed.error_code == FRAG_LEDGER_WRITE
        assert calls["n"] == 0
    finally:
        kernel.close()


@pytest.mark.parametrize("durable", [False, True])
def test_handler_exception_ledger_failure_is_ran_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durable: bool
) -> None:
    """A handler that raises was entered. The status says raised, and the hold is in memory only."""
    calls = {"n": 0}

    def handler(name: str, args: dict, call: CallEnvelope) -> dict:
        calls["n"] += 1
        raise FragRefuse(FG_ERR, "handler blew up")

    kernel = FragGate(
        session_id=f"blew-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "blew-ledger.jsonl",
        refusal_path=tmp_path / "blew-log.jsonl" if durable else None,
    )
    kernel.bind_adapter("echo", [_echo_spec()], handler)
    try:

        def fail_append(self, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Ledger, "append", fail_append)
        failed = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id="blew-ledger-hold",
            )
        )
        assert failed.status == "ran_raised"
        assert failed.status != "ran_unrecorded"
        assert failed.error_code == FRAG_LEDGER_WRITE_AFTER_RAISE
        assert "was entered and raised" in (failed.error_message or "")
        assert "wasn't recorded" in (failed.error_message or "")
        assert "new id" in (failed.error_message or "")
        assert "in memory only" in (failed.error_message or "")
        assert "fresh kernel" in (failed.error_message or "")
        assert failed.details.get("handler_raised") is True
        assert calls["n"] == 1
        view = view_for(failed)
        assert view.heading.startswith("Raised, unrecorded.")
        assert "Refused" not in view.heading
    finally:
        kernel.close()


@pytest.mark.parametrize("durable", [False, True])
def test_claim_failure_after_handler_is_ran_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, durable: bool
) -> None:
    """A handler that returned, then failed claims, still ran. Do not report a clean refuse."""
    calls = {"n": 0}

    def handler(name: str, args: dict, call: CallEnvelope) -> dict:
        calls["n"] += 1
        return {"result": {"echo": args["text"]}, "claims": [{"statement": "said it"}]}

    kernel = FragGate(
        session_id=f"claim-{durable}-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "claim-ledger.jsonl",
        refusal_path=tmp_path / "claim-log.jsonl" if durable else None,
    )
    kernel.bind_adapter("echo", [_echo_spec()], handler)
    try:

        def fail_append(self, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Ledger, "append", fail_append)
        failed = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id="claim-ledger-hold",
            )
        )
        assert failed.status == "ran_unrecorded"
        assert failed.error_code == FRAG_LEDGER_WRITE_AFTER_RUN
        assert failed.error_code != FRAG_LEDGER_WRITE
        assert calls["n"] == 1
        monkeypatch.undo()
        retry = kernel.call(
            kernel.envelope(
                "echo.say",
                intent="Say the text back now.",
                args={"text": "hi"},
                call_id="claim-ledger-hold",
            )
        )
        assert retry.status == "refuse"
        assert retry.error_code == FG_GATE
        assert calls["n"] == 1
    finally:
        kernel.close()


def test_legacy_blank_wrong_prev_hash_fails_closed(tmp_path: Path) -> None:
    """A legacy blank line whose prev_hash skips the chain fails closed.

    The body hash matches the exact bytes. Dropping the prev-link check in
    ``_legacy_blank_links`` would load this line.
    """
    wrong_prev = "f" * 64
    body = {"call_id": " ", "prev_hash": wrong_prev, "ts": "2026-01-01T00:00:00Z"}
    digest = sha256_hex(body)
    stored = dict(body)
    stored["hash"] = digest
    line = canonical_dumps(stored)
    assert wrong_prev != GENESIS_PREV_HASH
    assert _exact_body_digest(line, digest) == digest
    raw = (line + "\n").encode("utf-8")
    log = tmp_path / "wrong-prev.jsonl"
    log.write_bytes(raw)
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragGateError) as exc:
        gate.evaluate(_call("after-wrong-prev", intent=_INTENT), _PING)
    assert exc.value.code == FG_ERR
    assert exc.value.hold == REFUSAL_LOG_HOLD
    assert "does not link" in exc.value.message
    assert gate.legacy_marks == ()
    assert log.read_bytes() == raw

    kernel = FragGate(
        session_id=f"wrong-prev-{uuid.uuid4()}",
        operator="Aziel Eliab",
        ledger_path=tmp_path / "wrong-prev-ledger.jsonl",
        refusal_path=log,
    )
    try:
        out = kernel.call(
            kernel.envelope("runtime.ping", intent=_INTENT, call_id="after-wrong-prev")
        )
        assert out.status == "refuse"
        assert out.error_code == FG_ERR
        assert kernel.ledger.records()[-1].hold == REFUSAL_LOG_HOLD
    finally:
        kernel.close()


def _line_with_repeated_call_id(first: str, second: str, prev: str) -> bytes:
    """Canonical record of ``second``, with an earlier ``call_id`` key inserted.

    ``json.loads`` keeps ``second``. The stored hash matches that last-wins body.
    """
    body = {"call_id": second, "prev_hash": prev, "ts": "2026-01-01T00:00:00Z"}
    digest = sha256_hex(body)
    stored = dict(body)
    stored["hash"] = digest
    canonical = canonical_dumps(stored)
    prefix = '{"call_id":' + json.dumps(first) + ","
    assert canonical.startswith('{"call_id":')
    return (prefix + canonical[1:] + "\n").encode("utf-8")


def test_repeated_call_id_key_fails_closed(tmp_path: Path) -> None:
    """A line with two call_id keys fails closed. Last-wins must not load it."""
    import hashlib

    # Last key is whitespace. The hash matches the exact bytes with the hash
    # field removed, so the legacy path would accept it and hide victim-id.
    body_bytes = (
        b'{"call_id":"victim-id","call_id":" ","prev_hash":"'
        + GENESIS_PREV_HASH.encode("ascii")
        + b'","ts":"2026-01-01T00:00:00Z"}'
    )
    digest = hashlib.sha256(body_bytes).hexdigest()
    legacy = (
        b'{"call_id":"victim-id","call_id":" ","hash":"'
        + digest.encode("ascii")
        + b'","prev_hash":"'
        + GENESIS_PREV_HASH.encode("ascii")
        + b'","ts":"2026-01-01T00:00:00Z"}\n'
    )
    assert _exact_body_digest(legacy.decode("utf-8").rstrip("\n"), digest) == digest
    log = tmp_path / "dup-blank.jsonl"
    log.write_bytes(legacy)
    gate = DecisionGate(refusal_path=log)
    with pytest.raises(FragGateError) as exc:
        gate.evaluate(_call("after-dup", intent=_INTENT), _PING)
    assert exc.value.code == FG_ERR
    assert "repeats call_id" in exc.value.message
    assert exc.value.hold == REFUSAL_LOG_HOLD
    assert "victim-id" not in gate._refused_call_ids
    assert gate.legacy_marks == ()

    # Last key is a real id. Canonical rehash of the last-wins body matches,
    # so skipping the duplicate check would refuse only that last id.
    real = _line_with_repeated_call_id("first-id", "second-id", GENESIS_PREV_HASH)
    real_log = tmp_path / "dup-real.jsonl"
    real_log.write_bytes(real)
    real_gate = DecisionGate(refusal_path=real_log)
    with pytest.raises(FragGateError) as real_exc:
        real_gate.evaluate(_call("after-dup-real", intent=_INTENT), _PING)
    assert "repeats call_id" in real_exc.value.message
    assert "second-id" not in real_gate._refused_call_ids
    assert "first-id" not in real_gate._refused_call_ids
