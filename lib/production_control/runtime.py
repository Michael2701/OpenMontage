"""The `BaseTool.execute` control wrapper (ADR-0019).

Installed by ``BaseTool.__init_subclass__`` beneath the asset cache and above Backlot instrumentation, so every route
that runs a tool's ``execute`` — registry, selectors, project CLIs, scripts, ``python -c``, renamed wrappers — passes
it. Free and delegating tools run untouched (only the ``production`` context key is stripped and propagated).
"""
from __future__ import annotations

import contextvars
import functools
from pathlib import Path
from typing import Any, Callable

_CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar("om_production_ctx", default=None)
_DECISION: contextvars.ContextVar[Any] = contextvars.ContextVar("om_production_decision", default=None)
# Set by the broker for exactly one authorized call: {"tool": name, "decision": Decision, "used": bool}
_BROKER_EXEC: contextvars.ContextVar[dict | None] = contextvars.ContextVar("om_broker_exec", default=None)
# (id(tool instance), inputs) of the authorized call executing: only its own super().execute(<the same inputs>) is
# the same operation; any other re-entrant call is evaluated on its own (audit A info-7)
_ACTIVE_INSTANCE: contextvars.ContextVar[tuple | None] = contextvars.ContextVar("om_active_instance", default=None)


def note_provider_job(job_id: str | None, credits: float | None = None, **extra: Any) -> None:
    """Called by a paid tool right after the provider accepted a submission: the job id (and any cost the provider
    reported) are written into the instrument's store before polling. Recovery and resume use only these facts."""
    d = _DECISION.get()
    if d is None or not getattr(d, "op_id", "") or not getattr(d, "store_path", ""):
        return
    try:
        from .store import Store
        st = Store(Path(d.store_path))
        try:
            facts = {"provider_job": job_id, **extra}
            if isinstance(credits, (int, float)) and not isinstance(credits, bool) and credits >= 0:
                facts["provider_credits"] = float(credits)
            st.note(d.op_id, **facts)
        finally:
            st.close()
    except Exception:
        pass


def current_decision() -> Any:
    """The control decision of the paid call currently executing (None in standalone mode or outside a call)."""
    return _DECISION.get()


def is_controlled() -> bool:
    d = _DECISION.get()
    return d is not None and str(getattr(d, "mode", "")).startswith("controlled")


def _refusal(tool: Any, decision: Any) -> Any:
    from tools.base_tool import ToolResult

    return ToolResult(success=False, error=decision.text(),
                      data={"production_control": decision.as_dict(), "provider_submitted": False})


def control_execute(fn: Callable) -> Callable:
    if getattr(fn, "_production_controlled", False):
        return fn

    @functools.wraps(fn)
    def wrapper(self: Any, inputs: Any, *args: Any, **kwargs: Any):
        from . import guard

        ctx = None
        if isinstance(inputs, dict) and guard.CONTEXT_KEY in inputs:
            ctx = inputs[guard.CONTEXT_KEY]
            inputs = {k: v for k, v in inputs.items() if k != guard.CONTEXT_KEY}
            if not isinstance(ctx, dict):
                ctx = {"_malformed": True}
        token = _CTX.set(ctx) if ctx is not None else None
        try:
            if guard.billing_class(self) != "paid":
                return fn(self, inputs, *args, **kwargs)
            cur = _CTX.get() or {}
            act = _ACTIVE_INSTANCE.get()
            if act is not None and act[0] == id(self) and act[1] == inputs:
                # a subclass's execute() calling super().execute(): the same, already authorized operation
                return fn(self, inputs, *args, **kwargs)
            bx = _BROKER_EXEC.get()
            if bx is not None:
                # inside the broker: exactly the one call the broker authorized runs; anything nested is refused
                if bx["used"] or bx["tool"] != getattr(self, "name", ""):
                    from .guard import Decision
                    d = Decision(False, gate="G-NESTED", tool=getattr(self, "name", ""), mode="controlled/broker",
                                 reasons=["a nested paid call inside an authorized operation needs its own "
                                          "authorization"])
                    return _refusal(self, d)
                bx["used"] = True
                dt = _DECISION.set(bx["decision"])
                ai = _ACTIVE_INSTANCE.set((id(self), dict(inputs) if isinstance(inputs, dict) else inputs))
                try:
                    return fn(self, inputs, *args, **kwargs)
                finally:
                    _ACTIVE_INSTANCE.reset(ai)
                    _DECISION.reset(dt)
            if cur.get("_malformed"):
                d = guard.Decision(False, gate="G-CONTEXT", tool=getattr(self, "name", ""), mode="unresolved",
                                   reasons=["inputs['production'] must be a mapping"])
                return _refusal(self, d)
            d = guard.authorize(self, inputs, cur)
            if d.gate == "STANDALONE":
                return fn(self, inputs, *args, **kwargs)
            if d.gate == "FORWARD":
                from . import broker
                return broker.forward(self, inputs, cur, d)
            if not d.allowed:
                return _refusal(self, d)
            dt = _DECISION.set(d)
            ai = _ACTIVE_INSTANCE.set((id(self), dict(inputs) if isinstance(inputs, dict) else inputs))
            try:
                result = fn(self, inputs, *args, **kwargs)
            except BaseException as exc:
                guard.settle(d, exc=exc, tool=self)
                raise
            finally:
                _ACTIVE_INSTANCE.reset(ai)
                _DECISION.reset(dt)
            guard.settle(d, result=result, tool=self)
            try:
                if isinstance(getattr(result, "data", None), dict):
                    result.data.setdefault("production_control", {"op_id": d.op_id, "authority": d.authority,
                                                                  "unit": d.unit, "operation": d.operation,
                                                                  "mode": d.mode, "resume": d.resume})
            except Exception:
                pass
            return result
        finally:
            if token is not None:
                _CTX.reset(token)

    wrapper._production_controlled = True  # type: ignore[attr-defined]
    return wrapper
