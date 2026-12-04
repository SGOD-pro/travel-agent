"""Orchestrator execution engine module with PEP 562 lazy exports."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    'BudgetReservationStatus': ('functions.orchestrator.execution.budget', 'BudgetReservationStatus'),
    'ensure_execution_budget_structure': ('functions.orchestrator.execution.budget', 'ensure_execution_budget_structure'),
    'ensure_route_fallback_budget_structure': ('functions.orchestrator.execution.budget', 'ensure_route_fallback_budget_structure'),
    'reconcile_budget_entry': ('functions.orchestrator.execution.budget', 'reconcile_budget_entry'),
    'reconcile_route_fallback_attempt': ('functions.orchestrator.execution.budget', 'reconcile_route_fallback_attempt'),
    'recover_abandoned_budget_reservations': ('functions.orchestrator.execution.budget', 'recover_abandoned_budget_reservations'),
    'recover_abandoned_budget_reservations_in_session': ('functions.orchestrator.execution.budget', 'recover_abandoned_budget_reservations_in_session'),
    'reserve_budget_entry': ('functions.orchestrator.execution.budget', 'reserve_budget_entry'),
    'reserve_route_fallback_attempt': ('functions.orchestrator.execution.budget', 'reserve_route_fallback_attempt'),
    'TransactionBoundCheckpointer': ('functions.orchestrator.execution.checkpointer', 'TransactionBoundCheckpointer'),
    'AttemptsExhaustedError': ('functions.orchestrator.execution.fencing', 'AttemptsExhaustedError'),
    'DeadlineExceededError': ('functions.orchestrator.execution.fencing', 'DeadlineExceededError'),
    'ExecutionEngineError': ('functions.orchestrator.execution.fencing', 'ExecutionEngineError'),
    'ExecutionMismatchError': ('functions.orchestrator.execution.fencing', 'ExecutionMismatchError'),
    'ExecutionNotFoundError': ('functions.orchestrator.execution.fencing', 'ExecutionNotFoundError'),
    'LeaseFencingError': ('functions.orchestrator.execution.fencing', 'LeaseFencingError'),
    'ParentCancelledError': ('functions.orchestrator.execution.fencing', 'ParentCancelledError'),
    'ParentTerminalError': ('functions.orchestrator.execution.fencing', 'ParentTerminalError'),
    'StaleContextError': ('functions.orchestrator.execution.fencing', 'StaleContextError'),
    'StaleQueueMessageError': ('functions.orchestrator.execution.fencing', 'StaleQueueMessageError'),
    'TaskAlreadyTerminalError': ('functions.orchestrator.execution.fencing', 'TaskAlreadyTerminalError'),
    'TaskClaimConflictError': ('functions.orchestrator.execution.fencing', 'TaskClaimConflictError'),
    'TaskClaimResult': ('functions.orchestrator.execution.fencing', 'TaskClaimResult'),
    'TaskInRetryBackoffError': ('functions.orchestrator.execution.fencing', 'TaskInRetryBackoffError'),
    'TaskLeaseActiveError': ('functions.orchestrator.execution.fencing', 'TaskLeaseActiveError'),
    'TaskNotFoundError': ('functions.orchestrator.execution.fencing', 'TaskNotFoundError'),
    'TaskQueueMessage': ('functions.orchestrator.execution.fencing', 'TaskQueueMessage'),
    'WorkerFencingService': ('functions.orchestrator.execution.fencing', 'WorkerFencingService'),
    'WrongWorkerError': ('functions.orchestrator.execution.fencing', 'WrongWorkerError'),
    'CompletionReceiptModel': ('functions.orchestrator.execution.models', 'CompletionReceiptModel'),
    'ExecutionModel': ('functions.orchestrator.execution.models', 'ExecutionModel'),
    'OutboxEventModel': ('functions.orchestrator.execution.models', 'OutboxEventModel'),
    'TaskModel': ('functions.orchestrator.execution.models', 'TaskModel'),
    'WorkerResultModel': ('functions.orchestrator.execution.models', 'WorkerResultModel'),
    'CompletionReconciliationService': ('functions.orchestrator.execution.reconciliation', 'CompletionReconciliationService'),
    'ExecutionState': ('functions.orchestrator.execution.reconciliation', 'ExecutionState'),
    'GraphStateError': ('functions.orchestrator.execution.reconciliation', 'GraphStateError'),
    'ReceiptDeduplicationError': ('functions.orchestrator.execution.reconciliation', 'ReceiptDeduplicationError'),
    'ReceiptNotFoundError': ('functions.orchestrator.execution.reconciliation', 'ReceiptNotFoundError'),
    'ReconciliationError': ('functions.orchestrator.execution.reconciliation', 'ReconciliationError'),
    'ReconciliationResult': ('functions.orchestrator.execution.reconciliation', 'ReconciliationResult'),
    'ReconciliationRunSummary': ('functions.orchestrator.execution.reconciliation', 'ReconciliationRunSummary'),
    'TaskCompletionEvent': ('functions.orchestrator.execution.reconciliation', 'TaskCompletionEvent'),
    'WorkerResultNotFoundError': ('functions.orchestrator.execution.reconciliation', 'WorkerResultNotFoundError'),
    'ExecutionRecoveryResult': ('functions.orchestrator.execution.recovery', 'ExecutionRecoveryResult'),
    'TaskRecoveryResult': ('functions.orchestrator.execution.recovery', 'TaskRecoveryResult'),
    'TaskRecoveryRunSummary': ('functions.orchestrator.execution.recovery', 'TaskRecoveryRunSummary'),
    'TaskRecoveryService': ('functions.orchestrator.execution.recovery', 'TaskRecoveryService'),
    'OutboxBatchResult': ('functions.orchestrator.execution.relay', 'OutboxBatchResult'),
    'OutboxRelayRunSummary': ('functions.orchestrator.execution.relay', 'OutboxRelayRunSummary'),
    'OutboxRelayService': ('functions.orchestrator.execution.relay', 'OutboxRelayService'),
    'DuplicateExecutionError': ('functions.orchestrator.execution.runner', 'DuplicateExecutionError'),
    'ExecutionResumeEvent': ('functions.orchestrator.execution.runner', 'ExecutionResumeEvent'),
    'ExecutionStartEvent': ('functions.orchestrator.execution.runner', 'ExecutionStartEvent'),
    'GraphExecutionTimeoutError': ('functions.orchestrator.execution.runner', 'GraphExecutionTimeoutError'),
    'GraphRunnerError': ('functions.orchestrator.execution.runner', 'GraphRunnerError'),
    'GraphRunnerResult': ('functions.orchestrator.execution.runner', 'GraphRunnerResult'),
    'GraphRunnerService': ('functions.orchestrator.execution.runner', 'GraphRunnerService'),
    'TaskSpec': ('functions.orchestrator.execution.runner', 'TaskSpec'),
    'ControlledTransportAdapter': ('functions.orchestrator.execution.transport', 'ControlledTransportAdapter'),
    'OutboxMessage': ('functions.orchestrator.execution.transport', 'OutboxMessage'),
    'SqsTransportAdapter': ('functions.orchestrator.execution.transport', 'SqsTransportAdapter'),
    'TransportAdapter': ('functions.orchestrator.execution.transport', 'TransportAdapter'),
}

__all__ = sorted(_LAZY_ATTRS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
