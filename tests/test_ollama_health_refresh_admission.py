from __future__ import annotations

import sys
import unittest
from types import ModuleType
from unittest import mock

from project_guardian import ollama_health


class _Response:
    def __init__(self, status_code: int, payload=None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


class OllamaHealthRefreshAdmissionTests(unittest.TestCase):
    def run_probe(self, get, post, **kwargs):
        requests = ModuleType("requests")
        requests.get = get
        requests.post = post
        with mock.patch.dict(sys.modules, {"requests": requests}), mock.patch(
            "project_guardian.planner_readiness.should_short_circuit_verify_ollama_for_bad_tag",
            return_value=(False, ""),
        ):
            return ollama_health.verify_ollama_runtime(
                "http://local.invalid",
                "mistral:7b",
                timeout=12.0,
                **kwargs,
            )

    def test_refresh_tags_http_error_never_authorizes_generation(self) -> None:
        get = mock.Mock(return_value=_Response(503))
        post = mock.Mock()

        result = self.run_probe(
            get,
            post,
            admission_check=lambda: True,
            require_tags_success=True,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.detail, "tags_http_503")
        post.assert_not_called()

    def test_newer_commit_during_tags_get_prevents_chat_post(self) -> None:
        admitted = True

        def get_tags(*args, **kwargs):
            nonlocal admitted
            admitted = False
            return _Response(200, {"models": [{"name": "mistral:7b"}]})

        post = mock.Mock()
        result = self.run_probe(
            mock.Mock(side_effect=get_tags),
            post,
            admission_check=lambda: admitted,
            require_tags_success=True,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.detail, "probe_superseded")
        post.assert_not_called()

    def test_newer_commit_after_chat_prevents_generate_fallback(self) -> None:
        admitted = True

        def chat_404(*args, **kwargs):
            nonlocal admitted
            admitted = False
            return _Response(404)

        post = mock.Mock(side_effect=chat_404)
        result = self.run_probe(
            mock.Mock(return_value=_Response(200)),
            post,
            admission_check=lambda: admitted,
            require_tags_success=True,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.detail, "probe_superseded")
        self.assertEqual(post.call_count, 1)

    def test_current_refresh_can_use_supported_generate_fallback(self) -> None:
        post = mock.Mock(side_effect=[_Response(404), _Response(200)])
        result = self.run_probe(
            mock.Mock(return_value=_Response(200)),
            post,
            admission_check=lambda: True,
            require_tags_success=True,
        )

        self.assertTrue(result.ok)
        self.assertTrue(result.prefer_generate)
        self.assertEqual(result.detail, "generate_fallback_ok")
        self.assertEqual(post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
