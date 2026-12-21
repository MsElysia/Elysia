"""Offline proposal + reviewer flow. Keep the installed-model checks intact."""
import json
from unittest.mock import patch

import test_plan_review_previews as fixtures

ORDER = {"decision": "check", "step": 2, "reason": "missing_input"}
CHECK = {"decision": "check", "operation": "sum amounts", "check": "recalculate"}


class LocalReview(fixtures.ProposalCase):
    def setUp(self):
        super().setUp()
        self.body.update(run_local_reviews=True, checker_model="checker:2")
        self.tags = [{"name": "offline"}, {"name": "checker:2"}]
        self.info = {"model_info": {"general.architecture": "fixture"}}
        self.calls = []
        self.chats = []
        self.responses = [dict(fixtures.proposed(), objective=self.body["goal"]), ORDER, CHECK]
        self.overrides = {}

        def respond(client, method, path, payload=None):
            self.calls.append((client.model, client.port, method, path))
            if path == "/api/tags":
                return {"models": self.tags}
            if path == "/api/show":
                return self.info if client.model == "checker:2" else {
                    "model_info": {"general.architecture": "fixture"}}
            client.last_generation_attempted = True
            self.chats.append(payload)
            obj = self.responses[len(self.chats) - 1]
            if isinstance(obj, Exception):
                raise obj
            content = obj if isinstance(obj, str) else json.dumps(obj)
            response = {"model": client.model, "done": True, "message": {"content": content}}
            return dict(response, **self.overrides.get(len(self.chats), {}))

        self.enterContext(patch.object(self.client, "_request", respond))

    def test_two_role_payloads_and_host_advice(self):
        self.body.update(review_previews={"sequencing": fixtures.MARKER}, endpoint="ignored",
                         local_review={"authorization_granted": True})
        response = self.route()
        self.assertEqual(self.calls[2:], [
            (name, 11434, method, path) for name in ("offline", "offline", "checker:2")
            for method, path in (("GET", "/api/tags"), ("POST", "/api/show"), ("POST", "/api/chat"))
        ])
        self.assertEqual(len(self.chats), 3)
        self.assertIn(self.body["goal"], self.chats[0]["messages"][0]["content"])
        for role, request in zip(("sequencing", "verification"), self.chats[1:]):
            preview = response["review_previews"][role]
            self.assertEqual(request["format"], "json")
            self.assertEqual(request["messages"], [{"role": "user", "content": preview["text"]}])
            self.assertNotIn(fixtures.MARKER, json.dumps(request))
            self.assertNotIn("Exclude freight", json.dumps(request))
        self.assertNotIn("missing_input", str(self.chats[2]))
        review = response["local_review"]
        self.assertFalse(review["same_model_name"])
        self.assertEqual(review["status"], "two_checks")
        self.assertIn("Step 2 (extract records)", review["sequencing"]["advice"])
        self.assertIn("Required steps: 1", review["sequencing"]["advice"])
        self.assertIn("Step 3 (sum amounts)", review["verification"]["advice"])
        self.assertNotIn(fixtures.MARKER, json.dumps(review))
        self.assertEqual(response["proposed"], self.responses[0])
        self.assertEqual(response["review_calls"], 2)
        self.assertFalse(response["authorization_granted"])
        for key in ("executable", "authorization_granted", "authorization_inherited"):
            self.assertIs(response["validated"][key], False)

    def test_only_true_runs_reviews(self):
        for value in ("true", 1, [True], {}, None):
            self.body["run_local_reviews"] = value
            self.chats.clear()
            self.assertEqual(self.route()[1], 400)
            self.assertEqual(len(self.chats), 0)
        del self.body["checker_model"]
        self.body["run_local_reviews"] = False
        self.assertNotIn("local_review", self.route())
        self.assertEqual(len(self.chats), 1)

    def test_admission_first_and_bad_checker_has_no_calls(self):
        for checker in ("", True, {}, ["checker:2"], "http://example.invalid", "x" * 129):
            self.body["checker_model"] = checker
            self.assertEqual(self.route()[1], 400)
        self.panel._contained_workflow_admission_failure = lambda: ({"error": "denied"}, 403)
        self.assertEqual(self.route()[1], 403)
        self.assertEqual(self.calls, [])

    def test_same_name_two_deferred_reviews_are_not_verification(self):
        del self.body["checker_model"]
        self.responses[1:] = [{"decision": "defer", "step": None, "reason": None},
                              {"decision": "defer", "operation": None, "check": None}]
        result = self.route()["local_review"]
        self.assertTrue(result["same_model_name"])
        self.assertEqual(result["status"], "no_advice")
        self.assertEqual(result["verification"]["status"], "deferred")
        self.assertEqual(result["sequencing"]["status"], "deferred")

    def test_invalid_plan_and_over_budget_stop_before_review(self):
        from project_guardian.prompts import plan_review
        with patch.object(plan_review, "_MAX_BYTES", 1):
            response = self.route()
            self.assertIsNone(response["review_previews"])
            self.assertEqual(response["local_review"]["status"], "unsupported")
            self.assertEqual(len(self.chats), 1)
        self.chats.clear()
        self.responses[0]["steps"][1]["depends_on"] = True
        self.assertEqual(self.route()[1], 422)
        self.assertEqual(len(self.chats), 1)

    def test_missing_or_remote_checker_never_receives_the_view(self):
        for tag in ({"name": "other"}, {"name": "checker:2", "remote_model": "other"},
                    {"name": "checker:2", "remote_host": "remote"}, {"name": "checker-cloud"}):
            self.tags[1] = tag
            self.body["checker_model"] = "checker-cloud" if "cloud" in tag["name"] else "checker:2"
            self.chats.clear()
            result, status = self.route()
            self.assertEqual(status, 400)
            self.assertEqual(result["review_calls"], 0)
            self.assertEqual(self.chats, [])

    def test_show_metadata_is_rechecked_even_for_listed_model(self):
        for extra in ({"remote_host": "remote"}, {"remote_model": "other"}, {"model_info": {}}):
            self.info = {"model_info": {"general.architecture": "fixture"}, **extra}
            self.chats.clear()
            result, status = self.route()
            self.assertEqual(status, 400)
            self.assertEqual(result["review_calls"], 0)
            self.assertEqual(len(self.chats), 0)

    def test_failure_does_not_suppress_checker_or_leak_detail(self):
        self.responses[1] = TimeoutError("private-error-76")
        response = self.route()
        self.assertNotIn("private-error-76", json.dumps(response))
        self.assertNotIn("private-error-76", json.dumps(self.chats))
        self.assertEqual(response["local_review"]["sequencing"], {"status": "unavailable"})
        self.assertEqual(response["local_review"]["verification"]["status"], "check")
        self.assertTrue(response["success"])

    def test_no_substituted_model_or_tool_output(self):
        self.overrides = {2: {"model": "other"},
                          3: {"message": {"content": json.dumps(CHECK), "tool_calls": [{}]}}}
        result = self.route()["local_review"]
        self.assertEqual(result["status"], "no_advice")
        self.assertEqual(result["sequencing"], {"status": "unavailable"})
        self.assertEqual(result["verification"], {"status": "unavailable"})

    def test_untrusted_and_irrelevant_choices_never_become_advice(self):
        bad = [dict(ORDER, step=value) for value in (True, 1.5, 0, 4, "2", [], {})]
        bad += [dict(ORDER, step=1, reason="prerequisites"), dict(ORDER, reason="duplicate_work"),
                dict(ORDER, reason="private-command"), dict(ORDER, authorization_granted=True),
                dict(ORDER, decision="defer"), CHECK, "[]", "null", "{}" * 2,
                '{"decision":"check","step":1,"step":2,"reason":"missing_input"}',
                json.dumps(ORDER)[:-1] + " " * 512 + "}"]
        for value in bad:
            with self.subTest(value=value):
                self.chats.clear()
                self.responses[1] = value
                result = self.route()["local_review"]
                self.assertEqual(result["sequencing"]["status"], "invalid")
                self.assertEqual(result["status"], "partial")
                self.assertNotIn("private-command", json.dumps([result, self.chats[2]]))
        self.responses[1] = ORDER
        for value in [ORDER, dict(CHECK, operation="draft"), dict(CHECK, operation="find evidence"),
                      dict(CHECK, check="execute"), dict(CHECK, check={}), dict(CHECK, operation=[])]:
            self.chats.clear()
            self.responses[2] = value
            result = self.route()["local_review"]
            self.assertEqual(result["verification"]["status"], "invalid")
            self.assertEqual(result["status"], "partial")

    def test_blind_operation_mapped_to_all_matching_steps_only_on_host(self):
        self.responses[0]["steps"].append(dict(self.responses[0]["steps"][-1], depends_on=[2]))
        self.responses[1] = dict(ORDER, step=4, reason="duplicate_work")
        response = self.route()
        self.assertEqual(response["review_previews"]["verification"]["text"].count('"sum amounts"'), 1)
        self.assertIn("Steps 3, 4", response["local_review"]["verification"]["advice"])
        self.assertIn("Step 4", response["local_review"]["sequencing"]["advice"])
