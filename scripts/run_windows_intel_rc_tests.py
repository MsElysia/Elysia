#!/usr/bin/env python3
"""Run the RC-required Windows intelligence pytest slice.

Excludes known-legacy tests/test_task_execution.py (GuardianCore singleton
failures outside the Windows intel path). Does not start Ollama, BATs,
providers, or autonomy.
"""
from __future__ import annotations

import subprocess
import sys

RC_REQUIRED = [
    "tests/test_tool_registry_key_persistence.py",
    "tests/test_windows_sync_status.py",
    "tests/test_retrieval_independent_review.py",
    "tests/test_retrieval_evidence_ranking.py",
    "tests/test_memory_integrity_windows.py",
    "tests/test_memory_snapshot_count_guard.py",
    "tests/test_memory_write_verification.py",
    "tests/test_conversation_memory_precedence.py",
    "tests/test_document_ingestion_workflow.py",
    "tests/test_document_repeated_mention_excerpt.py",
    "tests/test_ea11a_local_chat_circuit.py",
    "tests/test_offline_context_renderer_parity.py",
    "tests/test_local_memory_chat_pilot.py",
    "tests/test_capability_awareness.py",
    "tests/test_boot_tool_stub_alignment.py",
    "tests/test_capability_composition.py",
    "tests/test_local_documents_search.py",
    "tests/test_structured_field_extraction.py",
    "tests/test_extract_records.py",
    "tests/test_adaptive_replan.py",
    "tests/test_composition_outcome_feedback.py",
    "tests/test_comparable_outcome_learning.py",
    "tests/test_conversation_continuity.py",
    "tests/test_pending_execution_identity_fence.py",
    "tests/test_conversation_persisted_message_admission.py",
    "tests/test_plan_review_calculator_completion_admission.py",
    "tests/test_plan_review_read_only_storage.py",
    "tests/test_offline_plan_exchange.py",
    "tests/test_plan_review_exchange_route.py",
    "tests/test_operator_task_state.py",
    "tests/test_task_step_completion.py",
    "tests/test_document_task_execution.py",
    "tests/test_contained_startup.py",
    "tests/test_contained_http_probe_guard.py",
    "tests/test_restricted_runtime_adapter.py",
    # Disposable expected-RED project grammar baseline, test-only PR.
    "tests/test_fact_associative_tag_recall.py",
    "tests/test_control_panel_restricted_runtime.py",
    "tests/test_dashboard_plan_progress.py",
    "tests/test_windows_promotion_preflight.py",
    "tests/test_windows_ops_recovery.py",
]


def main() -> int:
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "--noconftest",
        "-q",
        "-rs",
        "-p",
        "no:cacheprovider",
        # Preserve Windows symlink privilege cases as unverified outside privileged hosts.
        "-k",
        "not symlink_escape_skipped and not directory_symlink_escape_skipped",
        *RC_REQUIRED,
    ]
    print("+", " ".join(cmd), flush=True)
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
