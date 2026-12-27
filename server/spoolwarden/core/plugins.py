"""Declarative plugin descriptors, discovery, dependency checks, and boot activation.

What lives here & how to extend:
    Defines the immutable specification dataclasses (``HubPlugin``, ``ModuleMeta``,
    ``RouteSpec``, ``OpSpec``, ``CommandSpec``, etc.) plus discovery and
    topological activation helpers.

    Built-in modules under ``spoolwarden.plugins.*`` should expose a module-level
    ``PLUGIN: HubPlugin`` (or ``get_plugin() -> HubPlugin``). External plugins
    may register via the ``spoolwarden.plugins`` entry-point group, but are
    always marked ``trusted=False`` and cannot claim security-critical provider
    ports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import importlib
from importlib import metadata as importlib_metadata
from pathlib import Path
import pkgutil
from typing import Any

from spoolwarden.core.constants import BodyLimit
from spoolwarden.core.hooks import CoreProviderRegistry, _PluginRegistryView

_BUILTIN_PLUGINS_PREFIX = "spoolwarden.plugins."
_ENTRY_POINT_GROUP = "spoolwarden.plugins"
_CORE_MODULE_DEPENDENCIES = frozenset({"server", "spoolman"})


@dataclass(frozen=True)
class ModuleMeta:
    """Declarative metadata and system/package requirements for a plugin module."""

    name: str
    title: str
    description: str
    units: tuple[str, ...] = ()
    depends: tuple[str, ...] = ()
    apt: tuple[str, ...] = ()
    apt_lean: tuple[str, ...] = ()
    needs_text: str = ""
    optional_ai: bool = False
    opt_in: bool = False


@dataclass(frozen=True)
class CommandSpec:
    """CLI subcommand specification contributed by a plugin."""

    path: tuple[str, ...]
    help: str
    handler: Callable[..., Any]
    args: tuple[dict[str, Any], ...] = ()
    requires_root: bool = False


@dataclass(frozen=True)
class AccessRule:
    """Declarative access policy for a helper operation or API endpoint."""

    min_role: str | None = None
    allow_local_setup: bool = True
    step_up: bool = False
    allow_setup_code: bool = True


@dataclass(frozen=True)
class OpSpec:
    """Privileged helper operation specification."""

    name: str
    schema: dict[str, Any]
    access: AccessRule
    handler: Callable[..., Any]
    audit_event: str = ""


@dataclass(frozen=True)
class RouteSpec:
    """HTTP API route specification with explicit auth policy and body limit."""

    method: str
    path: str
    handler: Callable[..., Any]
    auth_policy: str = "paired"
    body_limit: int = BodyLimit.STANDARD_JSON


@dataclass(frozen=True)
class HubTabSpec:
    """Web Hub UI tab registration metadata."""

    tab_id: str
    title: str
    group: str
    js_entry: str = ""
    css_files: tuple[str, ...] = ()
    order: int = 100


@dataclass(frozen=True)
class SettingFieldSpec:
    """Single declarative setting field for the Hub settings UI."""

    key: str
    label_key: str
    kind: str
    default: Any = None
    options: tuple[Any, ...] = ()
    requires_restart: bool = False


@dataclass(frozen=True)
class SettingGroupSpec:
    """Grouped settings section contributed by a plugin."""

    group_id: str
    title_key: str
    fields: tuple[SettingFieldSpec, ...] = ()


@dataclass(frozen=True)
class ApplyHookSpec:
    """System-apply hook declaring systemd units, apt packages, and apply callback."""

    name: str
    units: tuple[str, ...] = ()
    apt: tuple[str, ...] = ()
    apt_lean: tuple[str, ...] = ()
    apply_fn: Callable[..., Any] | None = None


@dataclass(frozen=True)
class HubPlugin:
    """Top-level declarative plugin bundle discovered and activated at boot."""

    meta: ModuleMeta
    commands: tuple[CommandSpec, ...] = ()
    helper_ops: tuple[OpSpec, ...] = ()
    api_routes: tuple[RouteSpec, ...] = ()
    hub_routes: tuple[Any, ...] = ()
    hub_tabs: tuple[HubTabSpec, ...] = ()
    setting_groups: tuple[SettingGroupSpec, ...] = ()
    apply_hooks: tuple[ApplyHookSpec, ...] = ()
    static_dir: Path | None = None
    trusted: bool = False
    on_activate: Callable[[_PluginRegistryView], None] | None = None
    config_validators: tuple[Callable[[dict], None], ...] = ()  # trusted configuration checks
    maintenance_tasks: tuple[Any, ...] = ()  # bounded Hub-owned periodic maintenance
    health_checks: tuple[Any, ...] = ()  # stable, public-safe operational health checks
    order_parsers: tuple[tuple[str, Callable[[str], list[dict]]], ...] = ()  # trusted order formats
    inventory_backends: tuple[Any, ...] = ()  # trusted compatible inventory transports
    slicer_exports: tuple[Any, ...] = ()  # trusted profile export generators
    printer_factories: tuple[tuple[str, Callable[[Any, dict], Any]], ...] = ()  # trusted provider factories
    klipper_adapters: tuple[Any, ...] = ()  # trusted stateless filament-system adapters
    hardware_readers: tuple[Any, ...] = ()  # trusted polling sources for module-owned metrics
    station_telemetry: tuple[Any, ...] = ()  # trusted station push policies for module-owned metrics
    device_capabilities: tuple[Any, ...] = ()  # advisory device capability declarations
    telemetry_metrics: tuple[Any, ...] = ()  # declared operational sample definitions
    event_specs: tuple[Any, ...] = ()  # stable non-security event schemas
    monthly_metrics: tuple[Any, ...] = ()  # non-sensitive aggregate analytics contributions
    usage_readers: tuple[tuple[str, Callable[[str, float], list[dict]]], ...] = ()  # printer usage history
    rule_actions: tuple[Any, ...] = ()  # trusted operational action specifications
    rule_executors: tuple[Any, ...] = ()  # explicitly authorized, module-owned action dispatch
    alert_types: tuple[Any, ...] = ()  # namespaced operational notification definitions
    alert_predicates: tuple[tuple[str, Callable[[dict, dict], bool]], ...] = ()  # alert eligibility checks
    report_contributors: tuple[tuple[str, Callable[[dict, object], list[str]]], ...] = ()  # diagnostic sections


def _clone_with_trust(plugin: HubPlugin, *, trusted: bool) -> HubPlugin:
    return HubPlugin(
        meta=plugin.meta,
        commands=plugin.commands,
        helper_ops=plugin.helper_ops,
        api_routes=plugin.api_routes,
        hub_routes=plugin.hub_routes,
        hub_tabs=plugin.hub_tabs,
        setting_groups=plugin.setting_groups,
        apply_hooks=plugin.apply_hooks,
        static_dir=plugin.static_dir,
        trusted=trusted,
        on_activate=plugin.on_activate,
        config_validators=plugin.config_validators if trusted else (),
        maintenance_tasks=plugin.maintenance_tasks if trusted else (),
        health_checks=plugin.health_checks if trusted else (),
        order_parsers=plugin.order_parsers if trusted else (),
        inventory_backends=plugin.inventory_backends if trusted else (),
        slicer_exports=plugin.slicer_exports if trusted else (),
        printer_factories=plugin.printer_factories if trusted else (),
        klipper_adapters=plugin.klipper_adapters if trusted else (),
        hardware_readers=plugin.hardware_readers if trusted else (),
        station_telemetry=plugin.station_telemetry if trusted else (),
        device_capabilities=plugin.device_capabilities if trusted else (),
        telemetry_metrics=plugin.telemetry_metrics if trusted else (),
        event_specs=plugin.event_specs if trusted else (),
        monthly_metrics=plugin.monthly_metrics if trusted else (),
        usage_readers=plugin.usage_readers if trusted else (),
        rule_actions=plugin.rule_actions if trusted else (),
        rule_executors=plugin.rule_executors if trusted else (),
        alert_types=plugin.alert_types if trusted else (),
        alert_predicates=plugin.alert_predicates if trusted else (),
        report_contributors=plugin.report_contributors if trusted else (),
    )


def _require_exact_hub_plugin(candidate: Any, source: str) -> HubPlugin:
    if type(candidate) is not HubPlugin:
        raise TypeError(
            f"{source} must provide an exact HubPlugin instance, got {type(candidate).__name__}"
        )
    return candidate


def _extract_plugin(obj: Any) -> HubPlugin | None:
    if hasattr(obj, "PLUGIN"):
        return _require_exact_hub_plugin(getattr(obj, "PLUGIN"), "PLUGIN attribute")
    factory = getattr(obj, "get_plugin", None)
    if callable(factory):
        return _require_exact_hub_plugin(factory(), "get_plugin()")
    if callable(obj) and not isinstance(obj, type):
        return _require_exact_hub_plugin(obj(), "entry-point callable")
    return None


def discover_plugins(
    package_name: str = "spoolwarden.plugins",
    include_entry_points: bool = True,
) -> dict[str, HubPlugin]:
    """Discover built-in and optional external plugins.

    Why: Only modules imported directly from ``spoolwarden.plugins.*`` receive
    ``trusted=True``. External entry-point plugins are always forced to
    ``trusted=False``, tampered ``HubPlugin`` subclasses are rejected, and
    duplicate ``meta.name`` collisions raise ``ValueError``.
    """
    discovered: dict[str, HubPlugin] = {}

    try:
        pkg = importlib.import_module(package_name)
    except ModuleNotFoundError:
        pkg = None

    if pkg is not None and hasattr(pkg, "__path__"):
        prefix = f"{package_name}."
        for mod_info in pkgutil.iter_modules(pkg.__path__, prefix=prefix):
            module = importlib.import_module(mod_info.name)
            plugin = _extract_plugin(module)
            if plugin is None:
                continue
            # Why: Trust is derived strictly from the built-in package namespace,
            # never self-asserted by the plugin object.
            is_builtin = mod_info.name.startswith(_BUILTIN_PLUGINS_PREFIX)
            normalized = _clone_with_trust(plugin, trusted=is_builtin)
            if normalized.meta.name in discovered:
                raise ValueError(f"Duplicate plugin name {normalized.meta.name!r}")
            discovered[normalized.meta.name] = normalized

    if include_entry_points:
        for ep in importlib_metadata.entry_points(group=_ENTRY_POINT_GROUP):
            loaded = ep.load()
            if isinstance(loaded, HubPlugin):
                plugin: HubPlugin | None = _require_exact_hub_plugin(
                    loaded, "entry-point plugin"
                )
            else:
                plugin = _extract_plugin(loaded)
            if plugin is None:
                continue
            # Why: External entry points are untrusted by invariant.
            untrusted = _clone_with_trust(plugin, trusted=False)
            if untrusted.meta.name in discovered:
                raise ValueError(f"Duplicate plugin name {untrusted.meta.name!r}")
            discovered[untrusted.meta.name] = untrusted

    return discovered


def validate_plugin_dependencies(
    plugins: dict[str, HubPlugin],
    enabled_names: Iterable[str],
) -> list[str]:
    """Return human-readable dependency errors for the requested enabled plugins."""
    enabled_list = list(dict.fromkeys(enabled_names))
    enabled_set = set(enabled_list)
    errors: list[str] = []

    for name in enabled_list:
        plugin = plugins.get(name)
        if plugin is None:
            errors.append(f"Enabled plugin {name!r} was not discovered.")
            continue
        for dep in plugin.meta.depends:
            if dep in _CORE_MODULE_DEPENDENCIES and dep not in plugins:
                continue
            if dep not in plugins:
                errors.append(f"Plugin {name!r} depends on unknown plugin {dep!r}.")
            elif dep not in enabled_set:
                errors.append(f"Plugin {name!r} depends on {dep!r}, which is not enabled.")

    # Detect dependency cycles (including self-cycles) among enabled plugins.
    state: dict[str, int] = {}  # 0/absent = unvisited, 1 = visiting, 2 = visited
    reported_cycles: set[tuple[str, ...]] = set()

    def visit_plugin(name: str, stack: list[str]) -> None:
        cur = state.get(name, 0)
        if cur == 2:
            return
        if cur == 1:
            idx = stack.index(name)
            cycle_nodes = [*stack[idx:], name]
            canon = tuple(sorted(cycle_nodes[:-1]))
            if canon not in reported_cycles:
                reported_cycles.add(canon)
                errors.append(f"dependency cycle: {' -> '.join(cycle_nodes)}")
            return
        plugin = plugins.get(name)
        if plugin is None:
            return
        state[name] = 1
        stack.append(name)
        for dep in plugin.meta.depends:
            if dep in enabled_set and dep in plugins:
                visit_plugin(dep, stack)
        stack.pop()
        state[name] = 2

    for name in enabled_list:
        if name in plugins and state.get(name, 0) == 0:
            visit_plugin(name, [])

    return errors


def _topological_order(
    plugins: dict[str, HubPlugin],
    enabled_names: list[str],
) -> list[str]:
    """Sort enabled plugin names so dependencies precede dependents."""
    enabled_set = set(enabled_names)
    state: dict[str, int] = {}  # 0/absent = unvisited, 1 = visiting, 2 = visited
    order: list[str] = []

    def visit(name: str, stack: list[str]) -> None:
        cur = state.get(name, 0)
        if cur == 2:
            return
        if cur == 1:
            cycle = " -> ".join([*stack, name])
            raise ValueError(f"Cyclic plugin dependency detected: {cycle}")
        state[name] = 1
        stack.append(name)
        for dep in plugins[name].meta.depends:
            if dep in enabled_set and dep in plugins:
                visit(dep, stack)
        stack.pop()
        state[name] = 2
        order.append(name)

    for name in enabled_names:
        visit(name, [])

    return order


def activate_plugins(
    plugins: dict[str, HubPlugin],
    enabled_names: Iterable[str],
    registry: CoreProviderRegistry,
    *,
    seal: bool = True,
) -> list[HubPlugin]:
    """Validate dependencies, activate plugins in topological order, and seal registry."""
    if registry.is_sealed:
        raise RuntimeError("CoreProviderRegistry is sealed")

    enabled_list = list(dict.fromkeys(enabled_names))
    errors = validate_plugin_dependencies(plugins, enabled_list)
    if errors:
        raise ValueError("; ".join(errors))

    for name in enabled_list:
        _require_exact_hub_plugin(plugins[name], f"plugin {name!r}")

    ordered_names = _topological_order(plugins, enabled_list)
    activated: list[HubPlugin] = []
    from spoolwarden.event_kinds import forget_contributed_kinds
    forget_contributed_kinds()

    try:
        for name in ordered_names:
            plugin = plugins[name]
            if plugin.on_activate is not None:
                view = _PluginRegistryView(
                    registry,
                    plugin_id=plugin.meta.name,
                    trusted=plugin.trusted,
                )
                plugin.on_activate(view)
            activated.append(plugin)
    finally:
        if seal and not registry.is_sealed:
            registry.seal()

    return activated


def bootstrap_core_providers(
    registry: CoreProviderRegistry | None = None,
) -> CoreProviderRegistry:
    """Discover built-in plugins, activate them into ``registry``, and seal idempotently."""
    from spoolwarden.core.hooks import get_providers

    target = registry if registry is not None else get_providers()
    if target.is_sealed:
        return target
    discovered = discover_plugins(include_entry_points=False)
    activate_plugins(discovered, discovered.keys(), target, seal=True)
    return target

def enabled_trusted_plugins(cfg: dict | None = None) -> tuple[HubPlugin, ...]:
    """Return enabled built-in descriptors in deterministic order, never external entry points.

    Imports are local because module metadata is assembled during configuration imports.
    """
    from spoolwarden import config, modules

    on = modules.enabled(config.load() if cfg is None else cfg)
    return tuple(plugin for name, plugin in sorted(discover_plugins(include_entry_points=False).items())
                 if name in on and plugin.trusted)
