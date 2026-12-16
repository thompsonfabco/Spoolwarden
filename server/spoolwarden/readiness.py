"""Public Hub readiness without opening a store or consulting the caller's session."""
from __future__ import annotations

from . import datastore_mode as dm


def probe() -> dict[str, str | bool]:
    """Only report the mode, readiness and safe recovery instructions."""
    health = dm.health_fields()
    mode = health["mode"]
    if health["state"] != "ok":
        return {"ready": False, "mode": mode, "reason": health["reason"], "action": health["action"]}
    if mode == dm.ENTERPRISE_PG:
        try:
            from .enterprise.store import datastore_probe

            datastore_probe.check_service_binding()
        except dm.DatastoreRefused:
            return {"ready": False, "mode": mode, "reason": "database_binding_mismatch",
                    "action": dm.ACTIONS["identity_mismatch"]}
        except Exception:  # No settings, driver or reachable database. Never disclose connection details.
            return {"ready": False, "mode": mode, "reason": "database_unreachable",
                    "action": "check the database connection and run `sudo spoolwarden datastore verify`"}
    return {"ready": True, "mode": mode}
