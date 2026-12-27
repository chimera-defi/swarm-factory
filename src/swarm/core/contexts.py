"""Typed context foundation: structural protocols and frozen contexts for strangler-fig migration.

This module imports only the standard library so it can be adopted by core, boxes and the
composition root without creating cycles. Protocols are structural: existing modules need not
inherit from them, and adapters can wrap legacy namespaces until their callers move over.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable


@runtime_checkable
class RoutingProto(Protocol):
    """Configuration, lane settings and installation lookups."""

    def load(self, *args: Any, **kwargs: Any) -> Mapping[str, Any]: ...
    def lane(self, name: str) -> Mapping[str, Any]: ...


@runtime_checkable
class BoxProto(Protocol):
    """A sandbox provider that prepares a tree, runs one job and cleans up."""

    def prepare(self, *args: Any, **kwargs: Any) -> Any: ...
    def run_job(self, *args: Any, **kwargs: Any) -> Any: ...
    def cleanup(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class HistoryProto(Protocol):
    """The job history reader/writer."""

    def rows(self, path: Any, since: Any = None) -> Sequence[Any]: ...
    def append(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class TelemetryProto(Protocol):
    """The event store: record an event, query a read-only view."""

    def record(self, event: Mapping[str, Any]) -> Any: ...
    def query(self, view: str, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class ProofProto(Protocol):
    """Whether work is on main, and recording that it landed."""

    def landed(self, repo: Any, ref: str) -> bool: ...
    def record(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class RebaseProto(Protocol):
    """Moving a branch onto a new base."""

    def restack(self, repo: Any, branch: str) -> Any: ...


@runtime_checkable
class NotifyProto(Protocol):
    """Outgoing messages to sessions, the bus and the operator."""

    def send(self, *args: Any, **kwargs: Any) -> Any: ...
    def post_bus(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class ExecProto(Protocol):
    """Running a command."""

    def run(self, cmd: Sequence[str], *args: Any, **kwargs: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class RunnerContext:
    """Everything the queue runner needs from the outside."""

    routing: RoutingProto
    boxes: BoxProto
    history: HistoryProto
    telemetry: TelemetryProto
    proof: ProofProto
    rebase: RebaseProto
    notify: NotifyProto
    exec: ExecProto
    root: Any = None
    tool: Any = None
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BoxContext:
    """One job's sandbox view."""

    lane: str
    job_id: str
    tree_path: Any
    box: BoxProto
    exec: ExecProto
    branch: str = ""
    env: Mapping[str, str] = field(default_factory=dict)
    extra_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LandingContext:
    """What the landing pass needs from the outside."""

    root: Any
    proof: ProofProto
    rebase: RebaseProto
    history: HistoryProto
    notify: NotifyProto
    exec: ExecProto
    routing: RoutingProto
    telemetry: TelemetryProto | None = None


_ALIASES: dict[str, tuple[str, ...]] = {
    "routing": ("routing",),
    "boxes": ("boxes", "box", "sandbox"),
    "history": ("history", "sr"),
    "telemetry": ("telemetry",),
    "proof": ("proof", "lp"),
    "rebase": ("rebase",),
    "notify": ("notify", "done_push", "recipient"),
    "exec": ("exec", "run_cmd"),
}


def _pick(run_mod: Any, names: tuple[str, ...]) -> Any:
    for name in names:
        if hasattr(run_mod, name):
            value = getattr(run_mod, name)
            if value is not None:
                return value
    raise AttributeError(f"legacy run module has none of {names!r}")


def _exec_of(value: Any) -> ExecProto:
    if callable(value) and not hasattr(value, "run"):
        return value
    return value


def from_run_module(run_mod: Any) -> RunnerContext:
    """Adapt a legacy `_run` module or namespace into a RunnerContext.

    Missing helpers become small forwarding callables so a partially wired legacy module is
    readable through the same typed surface while callers migrate.
    """
    picked = {name: _pick(run_mod, aliases) for name, aliases in _ALIASES.items()}
    picked["exec"] = _exec_of(picked["exec"])
    return RunnerContext(
        routing=picked["routing"],
        boxes=picked["boxes"],
        history=picked["history"],
        telemetry=picked["telemetry"],
        proof=picked["proof"],
        rebase=picked["rebase"],
        notify=picked["notify"],
        exec=picked["exec"],
        root=getattr(run_mod, "ROOT", None),
        tool=getattr(run_mod, "tool", None),
        config=getattr(run_mod, "config", None) or {},
    )
