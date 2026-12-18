from __future__ import annotations

import sys
import unittest
from contextlib import contextmanager
from types import ModuleType
from typing import Any, Iterator
from unittest.mock import Mock, patch

from project_guardian.ollama_health import list_ollama_installed_model_names


class _Response:
    def __init__(
        self,
        payload: Any = None,
        *,
        status_code: int = 200,
        error: Exception | None = None,
    ):
        self._payload = payload
        self.status_code = status_code
        self._error = error

    def json(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._payload


@contextmanager
def _requests_get(
    *,
    return_value: _Response | None = None,
    side_effect: Exception | None = None,
) -> Iterator[Mock]:
    requests = ModuleType("requests")
    get = Mock(return_value=return_value, side_effect=side_effect)
    requests.get = get  # type: ignore[attr-defined]
    with patch.dict(sys.modules, {"requests": requests}):
        yield get


class OllamaHealthTagsTypeTests(unittest.TestCase):
    def test_truthy_non_string_name_fails_closed(self) -> None:
        for bad_name in (7, True, ["private"], {"value": "private"}):
            with self.subTest(bad_name=bad_name), _requests_get(
                return_value=_Response({"models": [{"name": bad_name}]})
            ):
                names, error = list_ollama_installed_model_names(
                    "http://localhost:11434"
                )

                self.assertEqual(names, [])
                self.assertEqual(error, "tags_invalid_model_name_type")
                self.assertNotIn("private", error)

    def test_falsey_non_string_name_also_fails_closed(self) -> None:
        for bad_name in (0, False, [], {}):
            with self.subTest(bad_name=bad_name), _requests_get(
                return_value=_Response({"models": [{"name": bad_name}]})
            ):
                self.assertEqual(
                    list_ollama_installed_model_names(),
                    ([], "tags_invalid_model_name_type"),
                )

    def test_mixed_valid_and_malformed_inventory_fails_closed(self) -> None:
        payloads = (
            [{"name": "valid:latest"}, {"name": 1}],
            [{"name": ["bad"]}, {"name": "valid:latest"}],
        )
        for models in payloads:
            with self.subTest(models=models), _requests_get(
                return_value=_Response({"models": models})
            ):
                self.assertEqual(
                    list_ollama_installed_model_names(),
                    ([], "tags_invalid_model_name_type"),
                )

    def test_valid_names_preserve_trimmed_order_and_request_parameters(self) -> None:
        response = _Response(
            {
                "models": [
                    {"name": "  alpha:latest  "},
                    None,
                    {"other": "ignored"},
                    {"name": None},
                    {"name": "   "},
                    {"name": "beta:7b"},
                ]
            }
        )
        with _requests_get(return_value=response) as get:
            self.assertEqual(
                list_ollama_installed_model_names(
                    "localhost:11434/api/chat",
                    timeout=30.0,
                ),
                (["alpha:latest", "beta:7b"], None),
            )

        get.assert_called_once_with(
            "http://localhost:11434/api/tags",
            timeout=12.0,
        )

    def test_empty_models_is_success(self) -> None:
        with _requests_get(
            return_value=_Response({"models": []}, status_code=201)
        ):
            self.assertEqual(list_ollama_installed_model_names(), ([], None))

    def test_missing_models_array_error_is_preserved(self) -> None:
        for payload in ({}, {"models": None}, {"models": {}}):
            with self.subTest(payload=payload), _requests_get(
                return_value=_Response(payload)
            ):
                self.assertEqual(
                    list_ollama_installed_model_names(),
                    ([], "tags_no_models_array"),
                )

    def test_json_error_is_preserved(self) -> None:
        with _requests_get(
            return_value=_Response(error=ValueError("bad-json"))
        ):
            self.assertEqual(
                list_ollama_installed_model_names(),
                ([], "tags_json: bad-json"),
            )

    def test_http_error_is_preserved(self) -> None:
        with _requests_get(return_value=_Response(status_code=503)):
            self.assertEqual(
                list_ollama_installed_model_names(),
                ([], "tags_http_503"),
            )

    def test_request_error_is_preserved(self) -> None:
        with _requests_get(side_effect=RuntimeError("offline")):
            self.assertEqual(
                list_ollama_installed_model_names(),
                ([], "tags_unreachable: offline"),
            )


if __name__ == "__main__":
    unittest.main()
