"""Simulated Core Banking service (`:8020`, Build Plan §3.3)."""

from __future__ import annotations

from bank.core.server import create_core_app
from bank.core.store import CORE_METADATA, CoreStore

__all__ = ["CORE_METADATA", "CoreStore", "create_core_app"]
