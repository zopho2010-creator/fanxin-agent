import asyncio
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
import chatgpt_plan as plan


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "plan.credentials"
        self.environment = patch.dict(os.environ, {"FANXIN_CHATGPT_PLAN_CREDENTIALS": str(self.path)})
        self.environment.start()
        self.value = {"access_token": "access-secret", "refresh_token": "refresh-secret",
                      "client_id": "issued-client", "scopes": [plan.PLAN_SCOPE],
                      "expires_at": time.time() + 3600, "model": "sample-model",
                      "models": [{"slug": "sample-model", "display_name": "Sample"}]}
        plan.save_credentials(self.value)
        plan._availability.update(checked_at=0.0, ok=None)

    def tearDown(self):
        plan._availability.update(checked_at=0.0, ok=None)
        self.environment.stop()
        self.directory.cleanup()

    def test_catalog_hides_models_once_the_subscription_stops_working(self):
        calls = []
        def fetch(token):
            calls.append(token)
            raise RuntimeError("无法获取该订阅可用模型")
        with patch.object(plan, "fetch_models", side_effect=fetch):
            self.assertFalse(plan.check_availability())
            self.assertEqual(plan.catalog()[1], [])
            self.assertIsNone(plan.catalog()[0][0]["default_model_id"])
            self.assertFalse(plan.check_availability())  # cached: no second network call
        self.assertEqual(len(calls), 1)
        with patch.object(plan, "fetch_models", return_value=self.value["models"]):
            self.assertFalse(plan.check_availability())
            plan._availability["checked_at"] -= plan.AVAILABILITY_TTL + 1
            self.assertTrue(plan.check_availability())  # rechecked after the TTL and restored
        self.assertEqual([m["id"] for m in plan.catalog()[1]], ["chatgpt-plan:sample-model"])

    def test_expired_login_that_cannot_renew_hides_models(self):
        self.value.update(expires_at=time.time() - 60)
        plan.save_credentials(self.value)
        with patch.object(plan.httpx, "post", return_value=httpx.Response(400, json={"error": "invalid_grant"})):
            self.assertFalse(plan.check_availability())
        self.assertEqual(plan.catalog()[1], [])

    def test_network_failures_keep_the_last_known_answer(self):
        self.value.update(expires_at=time.time() - 60)
        plan.save_credentials(self.value)
        with patch.object(plan.httpx, "post", side_effect=httpx.ConnectError("down")):
            self.assertIsNone(plan.check_availability())
        self.assertEqual(len(plan.catalog()[1]), 1)
        self.value.update(expires_at=time.time() + 3600)
        plan.save_credentials(self.value)
        plan.set_available(True)
        plan._availability["checked_at"] -= plan.AVAILABILITY_TTL + 1
        with patch.object(plan, "fetch_models", side_effect=httpx.ReadTimeout("slow")):
            self.assertTrue(plan.check_availability())
        self.assertEqual(len(plan.catalog()[1]), 1)

    def test_catalog_hides_legacy_alias_but_existing_conversations_still_resolve(self):
        providers, models = plan.catalog()
        self.assertEqual(providers[0]["id"], "chatgpt-plan")
        self.assertEqual([m["id"] for m in models], ["chatgpt-plan:sample-model"])
        self.assertEqual(providers[0]["default_model_id"], "chatgpt-plan:sample-model")
        self.assertEqual(plan.selected_model(plan.LEGACY_MODEL_ID), "sample-model")
        with self.assertRaises(RuntimeError):
            plan.selected_model("chatgpt-plan:unavailable")
        self.path.unlink()
        self.assertEqual(plan.catalog()[1], [])
        with self.assertRaisesRegex(RuntimeError, "尚未授权"):
            plan.access_credentials()

    def test_refresh_is_serialized_and_persists_rotated_tokens(self):
        self.value["expires_at"] = 1
        plan.save_credentials(self.value)
        def renew(*args, **kwargs):
            self.assertEqual(kwargs["data"]["client_id"], "issued-client")
            self.assertNotIn("scope", kwargs["data"])
            return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600})
        with patch.object(plan.httpx, "post", side_effect=renew) as post, ThreadPoolExecutor(4) as pool:
            values = list(pool.map(lambda _: plan.access_credentials(), range(4)))
        self.assertEqual(post.call_count, 1)
        self.assertTrue(all(v["access_token"] == "new-access" for v in values))
        self.assertEqual(plan.load_credentials()["refresh_token"], "new-refresh")

    def test_new_chat_default_preserves_oauth_and_legacy_routing(self):
        self.value["models"].append({"slug": "second", "display_name": "Second"})
        plan.save_credentials(self.value)
        plan.set_new_chat_model("chatgpt-plan:second")
        provider = plan.catalog()[0][0]
        self.assertEqual(provider["new_chat_model_id"], "chatgpt-plan:second")
        self.assertEqual(plan.selected_model(plan.LEGACY_MODEL_ID), "sample-model")
        stored = plan.load_credentials()
        self.assertEqual(stored.pop("new_chat_model_id"), "chatgpt-plan:second")
        self.assertEqual(stored, self.value)
        with self.assertRaises(ValueError):
            plan.set_new_chat_model("custom:second")
        self.assertEqual(plan.catalog()[0][0]["new_chat_model_id"], "chatgpt-plan:second")
        plan.set_new_chat_model("")
        self.assertIsNone(plan.catalog()[0][0]["new_chat_model_id"])

    def test_refresh_error_never_exposes_credentials(self):
        self.value["expires_at"] = 1
        plan.save_credentials(self.value)
        with patch.object(plan.httpx, "post", return_value=httpx.Response(400, text="refresh-secret")):
            with self.assertRaisesRegex(RuntimeError, "重新登录") as caught:
                plan.access_credentials()
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(plan.load_credentials()["refresh_token"], "refresh-secret")

    def test_subscription_refresh_bypasses_cache_without_inventing_quota(self):
        with patch.dict(plan._status_cache,{"expires_at":0,"payload":None}), \
             patch.object(plan,"fetch_models",return_value=self.value["models"]) as models:
            first=plan.subscription_status()
            cached=plan.subscription_status()
            self.assertEqual(models.call_count,1)
            fresh=plan.subscription_status(refresh=True)
            self.assertEqual(models.call_count,2)
        self.assertEqual(first,cached)
        self.assertEqual(fresh["connection_status"],"connected")
        self.assertFalse(fresh["quota_available"])
        self.assertIsNone(fresh["remaining_percent"])
        self.assertIsNone(fresh["reset_at"])
        self.assertNotIn("secret",str(fresh))

    def stream(self, events, status=200, effort=None):
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(status, text="\n".join("data: " + json.dumps(event) for event in events))
        real_client = httpx.AsyncClient
        async def exercise():
            with patch.object(plan.httpx, "AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw)):
                return [e async for e in plan.stream_chatgpt_plan(plan.LEGACY_MODEL_ID, {
                    "prompt": "history and current question", "image_urls": ["data:image/png;base64,aA=="],
                    "reasoning_effort": effort,
                })]
        return asyncio.run(exercise()), requests

    def test_stream_contract_images_usage_and_terminal_completion(self):
        events, requests = self.stream([
            {"type": "response.output_text.delta", "delta": "answer"},
            {"type": "response.completed", "response": {"usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}}},
        ])
        body = json.loads(requests[0].content)
        self.assertEqual(str(requests[0].url), plan.API_BASE + "/responses")
        self.assertFalse(body["store"])
        self.assertTrue(body["stream"])
        self.assertEqual(body["model"], "sample-model")
        self.assertEqual(body["input"][0]["content"][1]["type"], "input_image")
        self.assertEqual(requests[0].headers["authorization"], "Bearer access-secret")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-2]["usage"]["total_tokens"], 5)

    def test_partial_failed_and_incomplete_streams_are_not_success(self):
        for terminal in [None, {"type": "response.failed", "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}}},
                         {"type": "response.incomplete"}, {"type": "error", "error": "access-secret"}]:
            with self.subTest(terminal=terminal), self.assertRaises(RuntimeError) as caught:
                events = [{"type": "response.output_text.delta", "delta": "partial"}]
                if terminal:
                    events.append(terminal)
                self.stream(events)
            self.assertNotIn("access-secret", str(caught.exception))

    def test_default_reasoning_is_left_to_upstream(self):
        self.value['model']='gpt-6.1-sol'
        self.value['models']=[{'slug':'gpt-6.1-sol','display_name':'Sol'}]
        plan.save_credentials(self.value)
        _,requests=self.stream([{'type':'response.completed','response':{}}])
        self.assertNotIn('reasoning', json.loads(requests[0].content))

    def test_selected_reasoning_reaches_subscription_request(self):
        self.value['model'] = 'gpt-6.1-sol'
        self.value['models'] = [{'slug': 'gpt-6.1-sol', 'display_name': 'Sol', 'reasoning_levels': ['low', 'high']}]
        plan.save_credentials(self.value)
        self.assertIn('high', plan.catalog()[1][0]['reasoning_levels'])
        _, requests = self.stream([{'type': 'response.completed', 'response': {}}], effort='high')
        self.assertEqual(json.loads(requests[0].content)['reasoning'], {'effort': 'high'})
        with self.assertRaisesRegex(RuntimeError, '不支持'):
            self.stream([], effort='none')

    def test_refresh_reads_and_persists_new_model_capabilities(self):
        models = [{'slug': 'new-model', 'display_name': 'New', 'reasoning_levels': ['high', 'future_effort']}]
        with patch.object(plan, 'fetch_models', return_value=models):
            plan.refresh_catalog()
        self.assertEqual(plan.load_credentials()['models'], models)
        self.assertEqual(plan.model_reasoning_levels('new-model'), ['high', 'future_effort'])
        self.assertEqual(plan.load_credentials()['access_token'], self.value['access_token'])

    def test_total_timeout_closes_silent_upstream_and_releases_slot(self):
        async def exercise():
            closed=[]
            async def silent(model_id,payload):
                async with plan._request_slots:
                    try:
                        yield {'type':'status'}
                        await asyncio.Event().wait()
                    finally:closed.append(True)
            with patch.object(plan,'_stream_chatgpt_plan',silent):
                with self.assertRaisesRegex(RuntimeError,'响应超时'):
                    async for _ in plan.stream_chatgpt_plan(plan.LEGACY_MODEL_ID,{'timeout_seconds':0.02}):
                        pass
            self.assertEqual(closed,[True])
            self.assertFalse(plan._request_slots.locked())
        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
