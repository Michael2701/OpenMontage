"""Reference data with provenance: verified prices and subscriptions, read from ``production_settings.yaml``
(``pricing:`` next to ``kling.prices``, and ``subscriptions:``). Idempotent.

Only VERIFIED prices go there (with their source); changing a price = a new row with a new effective date, never an
edit of history. Budgets are not seeded: they are read from signed delegations (``control.py``).
"""
from __future__ import annotations

from lib import production_settings

from . import db

PRICING_KEYS = ("provider", "model", "unit", "price", "resource", "effective_from", "conditions", "source")
SUBSCRIPTION_KEYS = ("provider", "plan", "monthly_usd", "started_on", "source")


def _rows(setting: str, keys: tuple[str, ...], required: tuple[str, ...]) -> list[tuple]:
    out = []
    for i, r in enumerate(production_settings.get(setting) or []):
        if not isinstance(r, dict) or any(r.get(k) is None for k in required):
            raise production_settings.SettingsError(f"{setting}[{i}]: needs {', '.join(required)}")
        out.append(tuple(r.get(k) for k in keys))
    return out


def seed(con) -> None:
    pricing = _rows("pricing", PRICING_KEYS, ("provider", "unit", "price", "resource", "effective_from", "source"))
    subs = _rows("subscriptions", SUBSCRIPTION_KEYS, ("provider", "source"))
    with db.tx(con):
        for row in pricing:
            con.execute("INSERT OR IGNORE INTO pricing(provider, model, unit, price, resource, effective_from, "
                        "conditions, source) VALUES (?,?,?,?,?,?,?,?)", row)
        for row in subs:
            con.execute("INSERT OR IGNORE INTO subscription(provider, plan, monthly_usd, started_on, source) "
                        "VALUES (?,?,?,?,?)", row)
