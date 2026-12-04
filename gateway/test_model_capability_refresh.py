import asyncio
import json
import secrets
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import httpx
import test_usage

app = test_usage.app
providers = test_usage.providers


class CapabilityRefreshTests(unittest.TestCase):
    def setUp(self):
        app.init_db()
        self.pid = 'capability-' + secrets.token_hex(4)
        with app.db() as c:
            c.execute("INSERT INTO provider_configs(id,name,base_url,api_key,model_ids,chat_apis,created_at,updated_at) VALUES(?,?,?,?,?,?,1,1)",
                (self.pid, 'Capabilities', 'https://provider.invalid/v1', 'test-key', '["stable"]', '{"stable":"responses"}'))

    def tearDown(self):
        with app.db() as c:c.execute('DELETE FROM provider_configs WHERE id=?', (self.pid,))

    def row(self):
        with app.db() as c:return c.execute('SELECT * FROM provider_configs WHERE id=?', (self.pid,)).fetchone()

    def refresh(self, handler):
        real_client = httpx.AsyncClient
        with patch.object(providers.httpx, 'AsyncClient', side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            return asyncio.run(providers.refresh_provider_models(self.row()))

    def test_list_and_detail_capabilities_update_without_model_name_rules(self):
        requests = []
        def handler(request):
            requests.append(request.url.path)
            if request.url.path == '/v1/models':
                return httpx.Response(200, json={'data': [
                    {'id': 'stable', 'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'future_effort'}]},
                    {'id': 'new-model-2027'}, {'id': 'plain', 'reasoning_levels': []}]})
            return httpx.Response(200, json={'id': 'new-model-2027', 'capabilities': {'supported_reasoning_efforts': ['medium', 'high']}})
        result = self.refresh(handler)
        self.assertEqual(result['unknown_reasoning'], 0)
        configs = providers.provider_reasoning_configs(self.row())
        self.assertEqual(configs['stable']['levels'], ['low', 'future_effort'])
        self.assertEqual(configs['new-model-2027']['levels'], ['medium', 'high'])
        self.assertEqual(configs['plain']['levels'], [], 'explicitly unsupported stays distinct from unknown')
        self.assertEqual(configs['new-model-2027']['source'], 'model-details')
        self.assertEqual(requests, ['/v1/models', '/v1/models/new-model-2027'])
        self.refresh(lambda request: httpx.Response(200, json={'data': [{'id': 'stable', 'reasoning_levels': ['high', 'max']}]}))
        self.assertEqual(providers.provider_reasoning_configs(self.row())['stable']['levels'], ['high', 'max'])
        self.assertEqual(providers.provider_chat_apis(self.row()), {'stable': 'responses'})
        self.assertEqual(json.loads(self.row()['model_ids']), ['stable'], 'refresh never adds upstream models the user did not pick')
        self.assertIn('new-model-2027', providers.provider_reasoning_configs(self.row()), 'capabilities are kept so a later pick has them')

    def test_empty_provider_adopts_the_upstream_list(self):
        with app.db() as c:c.execute("UPDATE provider_configs SET model_ids='[]' WHERE id=?", (self.pid,))
        self.refresh(lambda request: httpx.Response(200, json={'data': [{'id': 'a'}, {'id': 'b'}]}))
        self.assertEqual(json.loads(self.row()['model_ids']), ['a', 'b'])

    def test_picked_model_without_a_stored_protocol_is_still_selectable_in_chat(self):
        with app.db() as c:c.execute("UPDATE provider_configs SET model_ids='[\"picked\",\"stable\"]' WHERE id=?", (self.pid,))
        _, models = providers.custom_provider_catalog()
        mine = {m['model']: m['chat_api'] for m in models if m['provider'] == 'custom:' + self.pid}
        self.assertEqual(mine, {'picked': 'chat_completions', 'stable': 'responses'})
        self.assertEqual(providers.provider_chat_apis(self.row()), {'stable': 'responses'}, 'stored data is not rewritten')

    def test_model_picker_endpoint_lists_without_saving_and_guards_stored_key(self):
        seen = []
        def handler(request):
            seen.append((str(request.url), request.headers.get('authorization')))
            return httpx.Response(200, json={'data': [{'id': 'm1'}, {'id': 'm2'}, {'id': ''}]})
        real_client = httpx.AsyncClient
        admin = SimpleNamespace(state=SimpleNamespace(user={"id": 1, "role": "admin"}))
        def call(**body):
            with patch.object(providers.httpx, 'AsyncClient', side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
                return asyncio.run(providers.list_upstream_models(providers.ProviderModelsQuery(**body), admin))
        before = dict(self.row())
        self.assertEqual(call(base_url='https://provider.invalid/v1', api_key='typed')['models'], [{'id': 'm1'}, {'id': 'm2'}])
        self.assertEqual(seen[-1], ('https://provider.invalid/v1/models', 'Bearer typed'))
        call(base_url='https://provider.invalid/v1/', provider_id=self.pid)
        self.assertEqual(seen[-1][1], 'Bearer test-key', 'blank key falls back to the saved one for the same address')
        call(base_url='https://elsewhere.invalid/v1', provider_id=self.pid)
        self.assertIsNone(seen[-1][1], 'the saved key is never sent to a different address')
        self.assertEqual(call(base_url='ftp://x').status_code, 400)
        self.assertEqual(dict(self.row()), before, 'listing does not modify the provider')
        handler = lambda request: httpx.Response(503)
        self.assertEqual(call(base_url='https://provider.invalid/v1').status_code, 400)
        non_admin = SimpleNamespace(state=SimpleNamespace(user={"id": 2, "role": "user"}))
        with patch.object(providers, 'admin_or_403', return_value=None):
            self.assertEqual(asyncio.run(providers.list_upstream_models(providers.ProviderModelsQuery(base_url='https://provider.invalid/v1'), non_admin)).status_code, 403)

    def test_missing_metadata_preserves_cache_but_never_calls_it_discovered(self):
        self.refresh(lambda request: httpx.Response(200, json={'data': [{'id': 'stable', 'reasoning_levels': ['low']}]}))
        requests = []
        def handler(request):
            requests.append(request.url.path)
            return httpx.Response(200, json={'data': [{'id': 'stable'}, {'id': 'unknown'}]}) if request.url.path == '/v1/models' else httpx.Response(404)
        result = self.refresh(handler)
        configs = providers.provider_reasoning_configs(self.row())
        self.assertEqual(result['unknown_reasoning'], 2)
        self.assertEqual(configs['stable']['levels'], ['low'])
        self.assertEqual(configs['stable']['status'], 'stale')
        self.assertEqual(configs['unknown']['levels'], [])
        self.assertEqual(configs['unknown']['status'], 'unknown')
        self.assertEqual(len(requests), 2, 'unimplemented detail endpoints do not trigger a request per model')

    def test_failed_discovery_preserves_previous_catalog_and_configuration(self):
        before = dict(self.row())
        with self.assertRaises(httpx.HTTPStatusError):
            self.refresh(lambda request: httpx.Response(503))
        self.assertEqual(dict(self.row()), before)

    def test_refresh_api_waits_for_provider_capabilities_and_subscription(self):
        calls = []
        async def provider(row):
            await asyncio.sleep(0)
            calls.append('provider-finished')
            return {'provider': row['name'], 'status': 'ok', 'unknown_reasoning': 1}
        with patch.object(providers, 'custom_provider_rows', return_value=[self.row()]), \
             patch.object(providers.chatgpt_plan, 'refresh_catalog') as plan, \
             patch.object(providers, 'refresh_provider_models', provider):
            result = asyncio.run(providers.api_models(SimpleNamespace(state=SimpleNamespace(user={"id": 1, "role": "admin"})), refresh=True))
        self.assertEqual(calls, ['provider-finished'])
        plan.assert_called_once_with()
        self.assertEqual(result['capability_refresh'][-1]['unknown_reasoning'], 1)

    def test_non_admin_cannot_refresh_global_catalog(self):
        request = SimpleNamespace(state=SimpleNamespace(user={"id": 1, "role": "user"}))
        with patch.object(providers, "custom_provider_rows") as rows:
            response = asyncio.run(providers.api_models(request, refresh=True))
        self.assertEqual(response.status_code, 403)
        rows.assert_not_called()

    def test_model_name_alone_does_not_create_reasoning_levels(self):
        row = {'base_url': 'https://api.deepseek.com/v1', 'reasoning_configs': '{}'}
        self.assertEqual(providers.provider_reasoning_config(row, 'deepseek-flash')['levels'], [])
        self.assertIsNone(providers.reasoning_from_model_metadata({'id': 'gpt-future'}, 'models'))
        self.assertIsNone(providers.reasoning_from_model_metadata({'reasoning_levels': ['$(command)']}, 'models'))

    def test_upstream_effort_schema_supplies_levels_and_default(self):
        first = providers.reasoning_from_model_metadata({'id': 'anything', 'effort': {
            'supported_levels': ['low', 'high', 'max'], 'default_level': 'high'}}, 'models')
        self.assertEqual(first['levels'], ['low', 'high', 'max'])
        self.assertEqual(first['default_level'], 'high')
        payload = {}
        providers.apply_provider_reasoning(payload, {'reasoning_configs': json.dumps({'anything': first})}, 'anything', '', 'responses')
        self.assertEqual(payload, {'reasoning': {'effort': 'high'}}, 'default effort comes from upstream metadata')
        changed = providers.reasoning_from_model_metadata({'id': 'anything', 'effort': {
            'supported_levels': ['medium', 'future_effort'], 'default_level': 'future_effort'}}, 'models')
        self.assertEqual(changed['levels'], ['medium', 'future_effort'])
        self.assertEqual(changed['default_level'], 'future_effort')
