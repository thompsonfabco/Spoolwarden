"""Environmental history and monitoring belongs to one optional Hub module."""
from ...alerts import AlertType
from ...event_kinds import Kind
from ...core.plugins import HubPlugin, ModuleMeta
from ...telemetry import MetricSpec
from .metrics import CONTACT, METRIC

BATTERY_KIND = "extension.environment_monitoring.battery_low"  # Stable event and alert subscription name.


def _routes(page):
    from .hub import routes
    return routes(page)


def _low_message(event):
    return "Environmental sensor battery warning", "An enrolled sensor reported a low battery. Check its detector history."


# Opt-in registration leaves current Hub modes and existing humidity alerts intact.
PLUGIN = HubPlugin(meta=ModuleMeta(name="environment_monitoring", title="Environment monitoring",
                                   description="Storage observations and manual drying history",
                                   depends=("server",), opt_in=True), hub_routes=(_routes,),
                   event_specs=(Kind(BATTERY_KIND, ("warn",), ()),),
                   alert_types=(AlertType(BATTERY_KIND, "Environmental sensor battery warning",
                                          (BATTERY_KIND,), hub_only=True, message=_low_message),),
                   telemetry_metrics=(MetricSpec(METRIC, "%", 0, 100), MetricSpec(CONTACT, "flag", 0, 1)), trusted=True)
