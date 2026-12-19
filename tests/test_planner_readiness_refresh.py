from __future__ import annotations

import sys
import types
import unittest
from unittest import mock

import project_guardian.planner_readiness as readiness


class PlannerReadinessRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_000.0
        self.inventory = ([], None)
        self.inventory_calls = 0
        self.health_calls = 0
        self.health_result = types.SimpleNamespace(ok=True, detail="health_ok")

        health_module = types.ModuleType("project_guardian.ollama_health")

        def list_names(*, base_url: str):
            self.inventory_calls += 1
            self.assertEqual(base_url, "http://local.invalid")
            return self.inventory

        def verify(
            base_url: str,
            model: str,
            *,
            timeout: float,
            admission_check=None,
            require_tags_success: bool = False,
        ):
            self.health_calls += 1
            self.assertEqual((base_url, model, timeout), ("http://local.invalid", "mistral:7b", 12.0))
            self.assertTrue(require_tags_success)
            self.assertIsNotNone(admission_check)
            self.assertTrue(admission_check())
            return self.health_result

        health_module.list_ollama_installed_model_names = list_names
        health_module.normalize_ollama_base = lambda _value: "http://local.invalid"
        health_module.verify_ollama_runtime = verify

        config_module = types.ModuleType("project_guardian.ollama_model_config")
        config_module.get_canonical_ollama_model = lambda *, log_once: "mistral:7b"

        self.modules_patch = mock.patch.dict(
            sys.modules,
            {
                "project_guardian.ollama_health": health_module,
                "project_guardian.ollama_model_config": config_module,
            },
        )
        self.time_patch = mock.patch.object(readiness.time, "time", side_effect=lambda: self.now)
        self.interval_patch = mock.patch.object(readiness, "_tag_recheck_sec", return_value=120.0)
        self.modules_patch.start()
        self.time_patch.start()
        self.interval_patch.start()
        self.addCleanup(self.modules_patch.stop)
        self.addCleanup(self.time_patch.stop)
        self.addCleanup(self.interval_patch.stop)

        self._reset_readiness_state()

    def _reset_readiness_state(self) -> None:
        self.now = 1_000.0
        self.inventory = ([], None)
        self.inventory_calls = 0
        self.health_calls = 0
        self.health_result = types.SimpleNamespace(ok=True, detail="health_ok")
        readiness._canonical_model = "mistral:7b"
        readiness._ollama_reachable = False
        readiness._model_installed = False
        readiness._installed_names = []
        readiness._startup_health_ok = False
        readiness._startup_detail = "prior_failure"
        readiness._last_tag_recheck_ts = 0.0
        readiness._latency_degraded = False

    def test_inventory_error_fails_closed_and_never_generates(self) -> None:
        readiness._ollama_reachable = True
        readiness._model_installed = True
        readiness._installed_names = ["mistral:7b"]
        self.inventory = (["partial:tag"], "inventory_error:" + ("x" * 500))

        self.assertEqual(readiness.compute_readiness_label(), "unavailable")

        snapshot = readiness.snapshot_startup_dict()
        self.assertFalse(snapshot["ollama_reachable"])
        self.assertFalse(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["installed_model_tags"], [])
        self.assertTrue(snapshot["startup_detail"].startswith("inventory_error:"))
        self.assertLessEqual(len(snapshot["startup_detail"]), 300)
        self.assertEqual(self.inventory_calls, 1)
        self.assertEqual(self.health_calls, 0)

    def test_inventory_error_clears_stale_health_for_prior_state_permutation(self) -> None:
        readiness._startup_health_ok = True
        readiness._startup_detail = "old_health_ok"
        self.inventory = ([], "timeout")

        readiness.maybe_refresh_model_install_if_stale()

        snapshot = readiness.snapshot_startup_dict()
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "timeout")
        self.assertEqual(self.health_calls, 0)

    def test_non_due_refresh_makes_no_calls(self) -> None:
        readiness._last_tag_recheck_ts = 950.0
        readiness._installed_names = ["old:tag"]

        readiness.maybe_refresh_model_install_if_stale()

        self.assertEqual(self.inventory_calls, 0)
        self.assertEqual(self.health_calls, 0)
        self.assertEqual(readiness._installed_names, ["old:tag"])

    def test_missing_or_near_tag_is_honest_and_does_not_generate(self) -> None:
        for names in ([], ["mistral:latest"], ["mistral:7b-q4"]):
            with self.subTest(names=names):
                self._reset_readiness_state()
                self.inventory = (list(names), None)

                readiness.maybe_refresh_model_install_if_stale()

                snapshot = readiness.snapshot_startup_dict()
                self.assertTrue(snapshot["ollama_reachable"])
                self.assertFalse(snapshot["model_installed"])
                self.assertFalse(snapshot["startup_health_ok"])
                self.assertEqual(snapshot["installed_model_tags"], list(names))
                self.assertEqual(snapshot["startup_detail"], "canonical_model_not_in_ollama_tags")
                self.assertEqual(self.health_calls, 0)

    def test_later_exact_match_runs_existing_health_path_and_recovers(self) -> None:
        self.inventory = ([], "timeout")
        readiness.maybe_refresh_model_install_if_stale()
        self.assertEqual(self.health_calls, 0)

        self.now += 121.0
        self.inventory = (["mistral:7b"], None)
        self.health_result = types.SimpleNamespace(ok=True, detail="synthetic_health_ok")
        readiness.maybe_refresh_model_install_if_stale()

        snapshot = readiness.snapshot_startup_dict()
        self.assertTrue(snapshot["ollama_reachable"])
        self.assertTrue(snapshot["model_installed"])
        self.assertTrue(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "synthetic_health_ok")
        self.assertEqual(self.inventory_calls, 2)
        self.assertEqual(self.health_calls, 1)
        self.assertEqual(readiness.compute_readiness_label(), "ready")

    def test_exact_match_health_failure_is_coherent(self) -> None:
        self.inventory = (["mistral:7b"], None)
        self.health_result = types.SimpleNamespace(ok=False, detail="")

        readiness.maybe_refresh_model_install_if_stale()

        snapshot = readiness.snapshot_startup_dict()
        self.assertTrue(snapshot["ollama_reachable"])
        self.assertTrue(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "recheck_health_fail")
        self.assertEqual(self.health_calls, 1)
        self.assertEqual(readiness.compute_readiness_label(), "unavailable")


if __name__ == "__main__":
    unittest.main()
