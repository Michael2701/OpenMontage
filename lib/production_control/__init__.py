"""Controlled production: the execution authority for paid operations in owner-controlled projects.

Standalone OpenMontage (no machine policy, no ``.fcc/project.json`` around the call) is unaffected. See
``docs/PRODUCTION_CONTROL.md`` for modes, the record contract and the threat model.
"""
from .guard import Decision, authorize, billing_class, settle  # noqa: F401
from .runtime import current_decision, is_controlled  # noqa: F401
