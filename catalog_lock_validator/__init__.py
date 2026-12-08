"""Simulated shared-catalog lock wait-chain validator.

Every catalog, lock, wait-edge and cache value handled by this package is
synthetic offline input. The package never connects to a database, reads a
real catalog, or executes DDL.
"""

from .analyzer import AnalysisReport, CatalogLockAnalyzer, analyze_dict
from .models import (
    CacheEvent,
    CacheStatus,
    Database,
    EdgeKind,
    EventType,
    Lock,
    LockMode,
    LockScope,
    Relation,
    Scenario,
    Target,
    Transaction,
    WaitEdge,
)

__all__ = [
    "AnalysisReport",
    "CatalogLockAnalyzer",
    "analyze_dict",
    "CacheEvent",
    "CacheStatus",
    "Database",
    "EdgeKind",
    "EventType",
    "Lock",
    "LockMode",
    "LockScope",
    "Relation",
    "Scenario",
    "Target",
    "Transaction",
    "WaitEdge",
]

__version__ = "1.0.0"
