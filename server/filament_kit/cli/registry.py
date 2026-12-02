"""Declarative CLI command specification and argparse builder/dispatcher."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import output


@dataclass(frozen=True)
class ArgSpec:
    """Declarative specification for a single argparse argument or flag."""

    flags: tuple[str, ...]
    kwargs: dict[str, Any] = field(default_factory=dict)
    group: str | None = None
    group_required: bool = False


@dataclass(frozen=True)
class CommandSpec:
    """Declarative specification for a CLI command or subcommand."""

    path: tuple[str, ...]
    help: str = ""
    args: tuple[ArgSpec, ...] = ()
    requires_root: bool = False
    handler: Callable[..., int] | None = None
    aliases: tuple[str, ...] = ()
    description: str | None = None
    configure: Callable[[argparse.ArgumentParser], None] | None = None


class CliParser(argparse.ArgumentParser):
    """Parser that formats usage errors and grouped top-level help per design."""

    def __init__(self, *args, top_help_fn: Callable[[], str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._top_help_fn = top_help_fn
        self.grouped_help = False

    def error(self, message: str):
        output.error(message, f"see what it takes with: {self.prog} -h")
        raise SystemExit(output.USAGE)

    def format_help(self) -> str:
        if self.grouped_help and self._top_help_fn is not None:
            return self._top_help_fn()
        return super().format_help()


def add_yes_arg(
    parser: argparse.ArgumentParser,
    help: str = "answer yes to the question this command asks (a script has no terminal to ask on)",
) -> None:
    """Add the standard `-y/--yes` confirmation flag to a parser."""
    parser.add_argument("-y", "--yes", action="store_true", help=help)


def _apply_args(parser: argparse.ArgumentParser, args: Sequence[ArgSpec]) -> None:
    """Attach declarative ``ArgSpec`` entries to an argparse parser."""
    groups: dict[str, Any] = {}
    for spec in args:
        target: Any = parser
        if spec.group:
            if spec.group not in groups:
                groups[spec.group] = parser.add_mutually_exclusive_group(
                    required=spec.group_required
                )
            target = groups[spec.group]
        target.add_argument(*spec.flags, **spec.kwargs)


def _ensure_subparsers(
    parser: argparse.ArgumentParser,
    subparsers_map: dict[int, argparse._SubParsersAction],
    dest: str,
    required: bool,
) -> argparse._SubParsersAction:
    """Get or create the subparsers action for a parser node."""
    pid = id(parser)
    if pid not in subparsers_map:
        subparsers_map[pid] = parser.add_subparsers(dest=dest, required=required)
    return subparsers_map[pid]


def _mount_spec(
    root_sub: argparse._SubParsersAction,
    spec: CommandSpec,
    parsers: dict[tuple[str, ...], argparse.ArgumentParser],
    subparsers_map: dict[int, argparse._SubParsersAction],
    handlers: dict[tuple[str, ...], CommandSpec],
) -> None:
    """Mount a single ``CommandSpec`` onto the argparse parser tree."""
    parent_sub = root_sub
    for idx in range(len(spec.path) - 1):
        prefix = spec.path[: idx + 1]
        if prefix not in parsers:
            parsers[prefix] = parent_sub.add_parser(prefix[-1], help="")
        parent_parser = parsers[prefix]
        dest = f"_sub_{idx + 1}"
        parent_sub = _ensure_subparsers(parent_parser, subparsers_map, dest, required=False)

    if spec.path in parsers:
        leaf = parsers[spec.path]
        if spec.help:
            leaf.help = spec.help  # type: ignore[attr-defined]
    else:
        kwargs: dict[str, Any] = {"help": spec.help}
        if spec.aliases:
            kwargs["aliases"] = list(spec.aliases)
        if spec.description is not None:
            kwargs["description"] = spec.description
        leaf = parent_sub.add_parser(spec.path[-1], **kwargs)
        parsers[spec.path] = leaf

    _apply_args(leaf, spec.args)
    if spec.configure is not None:
        spec.configure(leaf)
    if spec.handler is not None:
        leaf.set_defaults(_spec=spec)
        handlers[spec.path] = spec


def build_parser(
    specs: Sequence[CommandSpec],
    *,
    version: str,
    top_help_fn: Callable[[], str] | None = None,
    external_registrars: Sequence[Callable[[argparse._SubParsersAction], None]] = (),
) -> tuple[CliParser, argparse._SubParsersAction, dict[tuple[str, ...], CommandSpec]]:
    """Build the root ``CliParser`` and subparser tree from ``CommandSpec`` entries."""
    ap = CliParser(prog="spoolwarden", top_help_fn=top_help_fn)
    ap.grouped_help = True
    ap.add_argument("--version", action="version", version=f"Spoolwarden {version}", help=argparse.SUPPRESS)
    ap.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="colour on the terminal: always, never, or auto (default; NO_COLOR and TERM=dumb turn it off)",
    )
    ap.add_argument(
        "--plain",
        action="store_true",
        help="the screen-reader mode: words without glyphs, ASCII only, no colour, progress as whole lines "
        "(also SPOOLWARDEN_PLAIN=1; implied by TERM=dumb)",
    )
    ap.add_argument(
        "--no-progress",
        action="store_true",
        help="print each progress line once, as a whole line, instead of rewriting it",
    )
    ap.add_argument(
        "--numbered",
        action="store_true",
        help="menus and checklists as numbered lines, never full-screen (also SPOOLWARDEN_MENU=numbered; "
        "implied by --plain)",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="standard output is one JSON document; nothing asks (a command that would needs --yes)",
    )
    ap.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="print only what the command exists to print: errors, lists and details asked for, answers",
    )
    sub = ap.add_subparsers(dest="cmd", required=False)
    parsers: dict[tuple[str, ...], argparse.ArgumentParser] = {}
    subparsers_map: dict[int, argparse._SubParsersAction] = {}
    handlers: dict[tuple[str, ...], CommandSpec] = {}
    for spec in specs:
        _mount_spec(sub, spec, parsers, subparsers_map, handlers)
    for reg in external_registrars:
        reg(sub)
    return ap, sub, handlers


def dispatch_spec(
    args: argparse.Namespace,
    *,
    client_factory=None,
    manager_factory=None,
    sm_factory=None,
) -> int | None:
    """Invoke the matched ``CommandSpec`` handler if one was bound to ``args``."""
    spec: CommandSpec | None = getattr(args, "_spec", None)
    if spec is None or spec.handler is None:
        return None
    return spec.handler(
        args,
        client_factory=client_factory,
        manager_factory=manager_factory,
        sm_factory=sm_factory,
    )
