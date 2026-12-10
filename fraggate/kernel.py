"""FragGate FG-0.1 kernel.

Pipeline:
operator intent → CallEnvelope → Registry.require(tool) → Schema check →
DecisionGATE → handler (or dry-run) → Claim.validate → ResultEnvelope →
Ledger.append
"""

from __future__ import annotations

import weakref
from pathlib import Path
from typing import Any, Iterable, Mapping

from fraggate.builtins import builtin_specs, dispatch_builtin, kernel_grounding
from fraggate.claims import validate_artifact, validate_claims
from fraggate.constants import (
    BUILTIN_TOOLS,
    FG_ERR,
    FG_FRAG_ORPHAN,
    FG_GATE,
    FG_HALLUC_FACT,
    FRAG_LEDGER_WRITE,
    FRAG_LEDGER_WRITE_AFTER_RAISE,
    FRAG_LEDGER_WRITE_AFTER_RUN,
    GATE_HOLD,
    MAGIC,
    PAPER,
    REFUSAL_LOG_HOLD,
    STATUS_OK,
    STATUS_REFUSE,
    VERSION,
)
from fraggate.envelopes import (
    Artifact,
    CallEnvelope,
    Claim,
    GroundingRef,
    ResultEnvelope,
    ToolSpec,
    new_id,
)
from fraggate.errors import FragGateError, FragRefuse
from fraggate.gate import DecisionGate, reject_non_utf8_call_id
from fraggate.ledger import Ledger
from fraggate.registry import Handler, Registry

_SESSIONS: weakref.WeakValueDictionary[str, "FragGate"] = weakref.WeakValueDictionary()


class FragGate:
    """One kernel per operator session. Tools attach only through registration."""

    def __init__(
        self,
        *,
        session_id: str,
        operator: str,
        ledger_path: str | Path,
        refusal_path: str | Path | None = None,
    ) -> None:
        session_id = str(session_id).strip()
        operator = str(operator).strip()
        if not session_id:
            raise FragGateError(FG_ERR, "session_id is required")
        if not operator:
            raise FragGateError(FG_ERR, "operator is required")
        existing = _SESSIONS.get(session_id)
        if existing is not None:
            raise FragGateError(
                FG_ERR,
                "no second kernel for the same operator session",
                {"session_id": session_id},
            )
        self.session_id = session_id
        self.operator = operator
        self.magic = MAGIC
        self.version = VERSION
        self.paper = PAPER
        self.registry = Registry()
        self.ledger = Ledger(ledger_path)
        # None: refused call ids stay in this kernel's memory only.
        # A path: append-only JSONL shared by a restart and other kernels.
        self.refusal_path = Path(refusal_path) if refusal_path else None
        self.gate = DecisionGate(refusal_path=self.refusal_path)
        self._closed = False
        for spec in builtin_specs():
            self.registry.bind(spec, self._builtin_handler, adapter=None)
        self.registry.snapshot_digest()
        _SESSIONS[session_id] = self

    def close(self) -> None:
        self._closed = True
        if _SESSIONS.get(self.session_id) is self:
            del _SESSIONS[self.session_id]

    @classmethod
    def session_bound(cls, session_id: str) -> bool:
        return session_id in _SESSIONS

    def bind_adapter(
        self,
        adapter_id: str,
        tools: Iterable[ToolSpec | Mapping[str, Any]],
        handler: Handler,
    ) -> dict[str, Any]:
        """Attach an existing Lock (or any adapter) without a private runtime."""
        self._ensure_open()
        adapter_id = str(adapter_id).strip()
        if not adapter_id:
            raise FragGateError(FG_ERR, "adapter_id is required")
        before = self.registry.digest()
        bound: list[str] = []
        for raw in tools:
            spec = raw if isinstance(raw, ToolSpec) else ToolSpec.from_dict(raw)
            spec.adapter = adapter_id
            self.registry.bind(spec, handler, adapter=adapter_id)
            bound.append(spec.name)
        after = self.registry.snapshot_digest()
        return {
            "adapter": adapter_id,
            "bound": bound,
            "digest_before": before,
            "digest_after": after,
            "digest_changed": before != after,
        }

    def unbind_adapter(self, adapter_id: str) -> dict[str, Any]:
        self._ensure_open()
        before = self.registry.digest()
        after = self.registry.unbind_adapter(adapter_id)
        return {
            "adapter": adapter_id,
            "digest_before": before,
            "digest_after": after,
            "digest_changed": before != after,
        }

    def call(self, envelope: CallEnvelope | Mapping[str, Any]) -> ResultEnvelope:
        """Only public execution path. Always appends the ledger."""
        self._ensure_open()
        call: CallEnvelope | None = None
        digest = self.registry.digest()
        hold: str | None = None
        handler_returned = False
        handler_raised = False
        try:
            call = CallEnvelope.from_dict(envelope)
            reject_non_utf8_call_id(call)
            if self._ledger_blocks_call(call.call_id):
                self.gate.block_call_id(call.call_id)
            if call.session_id != self.session_id:
                raise FragRefuse(
                    FG_ERR,
                    "CallEnvelope.session_id does not match this kernel session",
                    {"envelope": call.session_id, "kernel": self.session_id},
                )
            bound = self.registry.require(call.tool)
            if bound.handler is None:
                raise FragRefuse(
                    FG_FRAG_ORPHAN,
                    f"orphan tool {call.tool!r}: bound without handler",
                    {"name": call.tool},
                )
            self.registry.check_args(bound.spec, call.args)
            gate_report = self.gate.evaluate(call, bound.spec)
            self.gate.check_export(call, bound.spec)
            if call.dry_run:
                raw: Any = {
                    "dry_run": True,
                    "tool": call.tool,
                    "args": call.args,
                    "would_invoke": True,
                }
            else:
                try:
                    raw = bound.handler(call.tool, call.args, call)
                except Exception:
                    handler_raised = True
                    raise
                handler_returned = True
            result, claims, artifacts, extra_grounding = self._normalize_handler(raw)
            if call.claims:
                claims = list(call.claims) + claims
            if claims:
                validate_claims(claims, allow_search=call.allow_search)
            for artifact in artifacts:
                validate_artifact(artifact, where="result.artifacts")
            grounding = kernel_grounding(self) + list(call.grounding) + extra_grounding
            if any(g.kind == "search" for g in grounding) and not call.allow_search:
                raise FragRefuse(
                    FG_HALLUC_FACT,
                    "search grounding refused without allow_search",
                )
            envelope_out = ResultEnvelope.ok(
                call,
                result,
                claims=claims,
                grounding=grounding,
                artifacts=artifacts,
                gate=gate_report.to_dict(),
                registry_digest=digest,
            )
        except FragRefuse as exc:
            if exc.code == FG_GATE:
                hold = GATE_HOLD
            envelope_out = ResultEnvelope.refuse(
                call,
                exc.code,
                exc.message,
                details=exc.details,
                gate=(exc.details or {}).get("gate"),
                registry_digest=digest,
                tool=getattr(call, "tool", None) if call else _peek_tool(envelope),
                session_id=self.session_id,
                call_id=getattr(call, "call_id", None) if call else _peek_call_id(envelope),
            )
        except Exception as exc:  # noqa: BLE001 — kernel must ledger every call
            if getattr(exc, "hold", None) == REFUSAL_LOG_HOLD:
                hold = REFUSAL_LOG_HOLD
            envelope_out = ResultEnvelope.refuse(
                call,
                FG_ERR,
                str(exc),
                registry_digest=digest,
                session_id=self.session_id,
                tool=_peek_tool(envelope) if call is None else call.tool,
            )

        try:
            record = self.ledger.append(
                call_id=envelope_out.call_id,
                session_id=envelope_out.session_id or self.session_id,
                tool=envelope_out.tool,
                status=envelope_out.status,
                error_code=envelope_out.error_code,
                registry_digest=digest,
                payload=envelope_out.to_dict(),
                error_message=envelope_out.error_message,
                hold=hold,
            )
        except OSError as exc:
            refused_id = envelope_out.call_id or (call.call_id if call is not None else "")
            if refused_id:
                self.gate.block_call_id(refused_id)
            reason = getattr(exc, "strerror", None) or str(exc)
            memory_hold = (
                " This hold is in memory only: a restart or a fresh kernel runs this id again."
            )
            if handler_returned:
                # The handler returned. Callers must not retry under a new id.
                # A later process does not see this id, because no row was written.
                return ResultEnvelope.ran_unrecorded(
                    call,
                    FRAG_LEDGER_WRITE_AFTER_RUN,
                    (
                        "handler ran and its receipt wasn't recorded; "
                        "do not retry under a new id."
                        + memory_hold
                    ),
                    details={"reason": reason, "handler_ran": True},
                    registry_digest=digest,
                    session_id=self.session_id,
                    tool=envelope_out.tool,
                    call_id=refused_id or None,
                )
            if handler_raised:
                return ResultEnvelope.ran_raised(
                    call,
                    FRAG_LEDGER_WRITE_AFTER_RAISE,
                    (
                        "the handler was entered and raised; its receipt wasn't recorded; "
                        "do not retry under a new id."
                        + memory_hold
                    ),
                    details={"reason": reason, "handler_raised": True},
                    registry_digest=digest,
                    session_id=self.session_id,
                    tool=envelope_out.tool,
                    call_id=refused_id or None,
                )
            return ResultEnvelope.refuse(
                call,
                FRAG_LEDGER_WRITE,
                "ledger write failed; this call_id stays refused in this process",
                details={"reason": reason},
                registry_digest=digest,
                session_id=self.session_id,
                tool=envelope_out.tool,
                call_id=refused_id or None,
            )
        envelope_out.ledger_hash = record.hash
        envelope_out.registry_digest = digest
        if envelope_out.status == STATUS_OK:
            envelope_out.grounding = list(envelope_out.grounding) + [
                GroundingRef(kind="receipt", ref=record.hash, digest=record.hash)
            ]
        return envelope_out

    def envelope(
        self,
        tool: str,
        *,
        intent: str,
        args: Mapping[str, Any] | None = None,
        operator: str | None = None,
        **flags: Any,
    ) -> CallEnvelope:
        return CallEnvelope(
            tool=tool,
            intent=intent,
            operator=operator if operator is not None else self.operator,
            session_id=self.session_id,
            args=dict(args or {}),
            dry_run=bool(flags.get("dry_run", False)),
            allow_export=bool(flags.get("allow_export", False)),
            allow_search=bool(flags.get("allow_search", False)),
            destructive=bool(flags.get("destructive", False)),
            call_id=str(flags["call_id"]) if flags.get("call_id") else new_id(),
        )

    def _builtin_handler(self, name: str, args: dict[str, Any], call: CallEnvelope) -> dict[str, Any]:
        if name not in BUILTIN_TOOLS:
            raise FragRefuse(FG_FRAG_ORPHAN, f"orphan builtin name {name!r}")
        return dispatch_builtin(self, name, args, call)

    def _normalize_handler(
        self, raw: Any
    ) -> tuple[dict[str, Any], list[Claim], list[Artifact], list[GroundingRef]]:
        if raw is None:
            return {}, [], [], []
        if isinstance(raw, ResultEnvelope):
            raise FragRefuse(FG_ERR, "handler must not emit a ResultEnvelope; the kernel does")
        if not isinstance(raw, dict):
            raise FragRefuse(FG_ERR, "handler must return an object")
        claims_raw = raw.get("claims") if "claims" in raw else None
        artifacts_raw = raw.get("artifacts") if "artifacts" in raw else None
        grounding_raw = raw.get("grounding") if "grounding" in raw else None
        if claims_raw is None and artifacts_raw is None and grounding_raw is None:
            return raw, [], [], []
        result = raw.get("result")
        if result is None:
            result = {
                k: v
                for k, v in raw.items()
                if k not in {"claims", "artifacts", "grounding"}
            }
        if not isinstance(result, dict):
            raise FragRefuse(FG_ERR, "handler result must be an object")
        claims = [c if isinstance(c, Claim) else Claim.from_dict(c) for c in (claims_raw or [])]
        artifacts = [
            a if isinstance(a, Artifact) else Artifact.from_dict(a) for a in (artifacts_raw or [])
        ]
        grounding = [
            g if isinstance(g, GroundingRef) else GroundingRef.from_dict(g)
            for g in (grounding_raw or [])
        ]
        return result, claims, artifacts, grounding

    def _ledger_blocks_call(self, call_id: str) -> bool:
        """Durable mode: a refusal-class receipt keeps the id refused.

        FG-GATE always holds. FG-ERR holds only when ``hold`` is the refusal-log
        marker. Other FG-ERR receipts, such as a wrong session, do not.
        Memory-only mode does not consult the ledger.
        """
        if self.refusal_path is None:
            return False
        for rec in self.ledger.records():
            if rec.call_id != call_id or rec.status != STATUS_REFUSE:
                continue
            if rec.hold == GATE_HOLD or rec.error_code == FG_GATE:
                return True
            if rec.error_code == FG_ERR and _refusal_log_failure(rec.hold):
                return True
        return False

    def _ensure_open(self) -> None:
        if self._closed:
            raise FragGateError(FG_ERR, "kernel session is closed")


def _refusal_log_failure(hold: str | None) -> bool:
    """True only for the structured refusal-log marker, not for message text."""
    return hold == REFUSAL_LOG_HOLD


def _peek_tool(envelope: Any) -> str:
    if isinstance(envelope, CallEnvelope):
        return envelope.tool
    if isinstance(envelope, Mapping):
        return str(envelope.get("tool") or "")
    return ""


def _peek_call_id(envelope: Any) -> str | None:
    if isinstance(envelope, CallEnvelope):
        return envelope.call_id
    if isinstance(envelope, Mapping) and envelope.get("call_id"):
        return str(envelope["call_id"])
    return None


__all__ = ["FragGate"]
