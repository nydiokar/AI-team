"""Blocking store calls that existed when ASYNC-BLOCKING landed. It only shrinks:
python scripts/quality/check_async_blocking.py --reduce"""

# fmt: off
ENTRIES: list[tuple[str, str, str]] = [
    ("src/orchestrator.py", "TaskOrchestrator._task_worker", "_record_quota_pause"),
    ("src/orchestrator.py", "TaskOrchestrator._task_worker", "_record_transient_pause"),
    ("src/orchestrator.py", "TaskOrchestrator._task_worker", "session_store.get"),
    ("src/orchestrator.py", "TaskOrchestrator._task_worker", "session_store.get"),
    ("src/orchestrator.py", "TaskOrchestrator._task_worker", "session_store.get"),
    ("src/orchestrator.py", "TaskOrchestrator._task_worker", "session_store.save"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.insert_snapshot"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.insert_snapshot"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.set_adapter_status"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.set_adapter_status"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.set_adapter_status"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.upsert_bucket"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.upsert_bucket"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.upsert_principal"),
    ("src/services/quota_window_coordinator.py", "QuotaWindowCoordinator._observe_adapter", "store.upsert_principal"),
    ("src/services/quota_window_coordinator.py", "_ingest_claude_quota_observation", "store.add_event"),
    ("src/services/quota_window_coordinator.py", "ingest_worker_quota_observation", "store.add_event"),
    ("src/services/quota_window_coordinator.py", "ingest_worker_quota_observation", "store.add_event"),
    ("src/services/quota_window_coordinator.py", "ingest_worker_quota_observation", "store.add_event"),
    ("src/services/quota_window_coordinator.py", "ingest_worker_quota_observation", "store.set_adapter_status"),
    ("src/services/quota_window_coordinator.py", "ingest_worker_quota_observation", "store.set_adapter_status"),
]
