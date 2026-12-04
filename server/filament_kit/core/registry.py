"""Small, ordered, sealable registry for trusted in-process contributions.

Registration is a startup operation; readers use the registry after sealing.
This is not a plugin discovery or authorization mechanism.
"""
from __future__ import annotations

from typing import Generic, TypeVar

T = TypeVar("T")


class ContributionRegistry(Generic[T]):
    def __init__(self) -> None:
        self._items: dict[str, T] = {}
        self._sealed = False

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    def register(self, key: str, value: T) -> None:
        if self._sealed:
            raise RuntimeError("registry is sealed")
        if not isinstance(key, str) or not key or key.strip() != key:
            raise ValueError("invalid contribution key")
        if key in self._items:
            raise ValueError(f"duplicate contribution: {key}")
        self._items[key] = value

    def get(self, key: str) -> T:
        return self._items[key]

    def keys(self) -> tuple[str, ...]:
        return tuple(self._items)

    def values(self) -> tuple[T, ...]:
        return tuple(self._items.values())

    def seal(self) -> None:
        self._sealed = True
