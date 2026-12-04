"""Orchestrator function module with PEP 562 lazy exports."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "lambda_handler": ("functions.orchestrator.handler", "lambda_handler"),
    "JOB_HANDLERS": ("functions.orchestrator.handlers", "JOB_HANDLERS"),
    "JobExecutionError": ("functions.orchestrator.handlers", "JobExecutionError"),
    "JobWorker": ("functions.orchestrator.worker", "JobWorker"),
}

__all__ = [
    "lambda_handler",
    "JOB_HANDLERS",
    "JobExecutionError",
    "JobWorker",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
