from __future__ import annotations

import sys
import types
import unittest
from unittest import mock

import project_guardian.planner_readiness as readiness


class PlannerReadinessRefreshRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_000.0
        self.inventory_steps = []
        self.health_steps = []
        self.inventory_calls = 0
        self.health_calls = 0

        health_module = types.ModuleType("project_guardian.ollama_health")

        def list_names(*, base_url: str):
            self.inventory_calls += 1
            self.assertEqual(base_url, "http://local.invalid")
            step = self.inventory_steps.pop(0)
            return step() if callable(step) else step

        def verify(
            base_url: str,
            model: str,
            *,
            timeout: float,
            admission_check=None,
            require_tags_success: bool = False,
        ):
            self.health_calls += 1
            self.assertEqual(
                (base_url, model, timeout),
                ("http://local.invalid", "mistral:7b", 12.0),
            )
            self.assertTrue(require_tags_success)
            self.assertIsNotNone(admission_check)
            self.assertTrue(admission_check())
            step = self.health_steps.pop(0)
            return step() if callable(step) else step

        health_module.list_ollama_installed_model_names = list_names
        health_module.normalize_ollama_base = lambda _value: "http://local.invalid"
        health_module.verify_ollama_runtime = verify

        config_module = types.ModuleType("project_guardian.ollama_model_config")
        config_module.get_canonical_ollama_model = (
            lambda *, log_once: "mistral:7b"
        )

        self.modules_patch = mock.patch.dict(
            sys.modules,
            {
                "project_guardian.ollama_health": health_module,
                "project_guardian.ollama_model_config": config_module,
            },
        )
        self.time_patch = mock.patch.object(
            readiness.time, "time", side_effect=lambda: self.now
        )
        self.interval_patch = mock.patch.object(
            readiness, "_tag_recheck_sec", return_value=120.0
        )
        self.modules_patch.start()
        self.time_patch.start()
        self.interval_patch.start()
        self.addCleanup(self.modules_patch.stop)
        self.addCleanup(self.time_patch.stop)
        self.addCleanup(self.interval_patch.stop)

        readiness._canonical_model = "mistral:7b"
        readiness._ollama_reachable = False
        readiness._model_installed = False
        readiness._installed_names = []
        readiness._startup_health_ok = False
        readiness._startup_detail = "prior_failure"
        readiness._last_tag_recheck_ts = 0.0
        readiness._latency_degraded = False
        readiness._model_refresh_generation = 0

    @staticmethod
    def health(ok: bool, detail: str):
        return types.SimpleNamespace(ok=ok, detail=detail)

    def snapshot(self):
        return readiness.snapshot_startup_dict()

    def test_old_health_success_cannot_revive_newer_missing_inventory(self) -> None:
        self.inventory_steps = [
            (["mistral:7b"], None),
            ([], None),
        ]

        def old_health_finishes_last():
            self.now += 121.0
            readiness.maybe_refresh_model_install_if_stale()
            return self.health(True, "old_health_success")

        self.health_steps = [old_health_finishes_last]

        readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertFalse(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(
            snapshot["startup_detail"], "canonical_model_not_in_ollama_tags"
        )
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 1))

    def test_old_health_failure_cannot_clobber_newer_exact_success(self) -> None:
        self.inventory_steps = [
            (["mistral:7b"], None),
            (["mistral:7b"], None),
        ]

        def old_health_finishes_last():
            self.now += 121.0
            readiness.maybe_refresh_model_install_if_stale()
            return self.health(False, "old_health_failure")

        self.health_steps = [
            old_health_finishes_last,
            self.health(True, "new_health_success"),
        ]

        readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertTrue(snapshot["model_installed"])
        self.assertTrue(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "new_health_success")
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 2))

    def test_newer_exact_failure_remains_authoritative(self) -> None:
        self.inventory_steps = [
            (["mistral:7b"], None),
            (["mistral:7b"], None),
        ]

        def old_health_finishes_last():
            self.now += 121.0
            readiness.maybe_refresh_model_install_if_stale()
            return self.health(True, "old_health_success")

        self.health_steps = [
            old_health_finishes_last,
            self.health(False, "new_health_failure"),
        ]

        readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertTrue(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "new_health_failure")
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 2))

    def test_old_inventory_completion_cannot_replace_newer_inventory(self) -> None:
        def old_inventory_finishes_last():
            self.now += 121.0
            readiness.maybe_refresh_model_install_if_stale()
            return (["mistral:7b"], None)

        self.inventory_steps = [
            old_inventory_finishes_last,
            ([], None),
        ]
        self.health_steps = [self.health(True, "old_health_success")]

        readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertFalse(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["installed_model_tags"], [])
        self.assertEqual(
            snapshot["startup_detail"], "canonical_model_not_in_ollama_tags"
        )
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 0))

    def test_normal_newer_completion_overrides_completed_old_refresh(self) -> None:
        self.inventory_steps = [
            (["mistral:7b"], None),
            (["mistral:7b"], None),
        ]
        self.health_steps = [
            self.health(True, "old_health_success"),
            self.health(False, "new_health_failure"),
        ]

        readiness.maybe_refresh_model_install_if_stale()
        self.assertTrue(self.snapshot()["startup_health_ok"])

        readiness._startup_health_ok = False
        self.now += 121.0
        readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertTrue(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "new_health_failure")
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 2))

    def test_newer_inventory_error_prevents_obsolete_probe_admission(self) -> None:
        self.inventory_steps = [
            (["mistral:7b"], None),
            ([], "tags_http_503"),
        ]
        self.health_steps = [self.health(True, "obsolete_health_success")]
        interleaved = False

        def interleave_on_log(message, *args):
            nonlocal interleaved
            if not interleaved and "Re-verifying Ollama health" in str(message):
                interleaved = True
                self.now += 121.0
                readiness.maybe_refresh_model_install_if_stale()

        with mock.patch.object(readiness.logger, "info", side_effect=interleave_on_log):
            readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertFalse(snapshot["ollama_reachable"])
        self.assertFalse(snapshot["model_installed"])
        self.assertFalse(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "tags_http_503")
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 0))

    def test_newer_exact_success_is_only_probe_admitted_after_log_pause(self) -> None:
        self.inventory_steps = [
            (["mistral:7b"], None),
            (["mistral:7b"], None),
        ]
        self.health_steps = [
            self.health(True, "new_health_success"),
            self.health(False, "obsolete_health_failure"),
        ]
        interleaved = False

        def interleave_on_log(message, *args):
            nonlocal interleaved
            if not interleaved and "Re-verifying Ollama health" in str(message):
                interleaved = True
                self.now += 121.0
                readiness.maybe_refresh_model_install_if_stale()

        with mock.patch.object(readiness.logger, "info", side_effect=interleave_on_log):
            readiness.maybe_refresh_model_install_if_stale()

        snapshot = self.snapshot()
        self.assertTrue(snapshot["ollama_reachable"])
        self.assertTrue(snapshot["model_installed"])
        self.assertTrue(snapshot["startup_health_ok"])
        self.assertEqual(snapshot["startup_detail"], "new_health_success")
        self.assertEqual((self.inventory_calls, self.health_calls), (2, 1))


if __name__ == "__main__":
    unittest.main()
