import asyncio
import base64
import ast
import hashlib
import json
import tempfile
import time
import unittest
import uuid
import re
import urllib.parse
import zipfile
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from fastapi.responses import RedirectResponse, JSONResponse

import test_hapi_bridge
import hapi_bridge as hapi
import hapi_setup


class HostSetupTests(unittest.TestCase):
    setUp = test_hapi_bridge.HapiBridgeTests.setUp
    tearDown = test_hapi_bridge.HapiBridgeTests.tearDown
    rest = test_hapi_bridge.HapiBridgeTests.rest
    writable = test_hapi_bridge.HapiBridgeTests.writable
    add_workspace = test_hapi_bridge.HapiBridgeTests.add_workspace

    def test_public_bootstrap_routes_and_login_return_only_to_pairing(self):
        source=(hapi.Path(hapi.__file__).parent/'app.py').read_text(encoding='utf-8')
        tree=ast.parse(source)
        public=next(ast.literal_eval(n.value)for n in tree.body if isinstance(n,ast.Assign)and any(isinstance(t,ast.Name)and t.id=='PUBLIC_PATHS'for t in n.targets))
        method=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef)and n.name=='auth_middleware')
        method.decorator_list=[]
        scope={'Request':object,'PUBLIC_PATHS':public,'get_current_user':lambda r:None,'RedirectResponse':RedirectResponse,'JSONResponse':JSONResponse,'urllib':urllib,'re':re}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method],type_ignores=[])),'middleware','exec'),scope)
        for path in ['/install.ps1','/api/hapi/setup','/downloads/fanxin/windows-x64']:
            handler=AsyncMock(return_value='public')
            self.assertEqual(asyncio.run(scope['auth_middleware'](SimpleNamespace(url=SimpleNamespace(path=path)),handler)),'public')
        # Older clients print /agents?pair=…, newer ones /machines?pair=…; both return to the machines page after login.
        for path in ['/agents','/machines']:
            for code in ['ABCD-2345','https://foreign.invalid','bad-code']:
                response=asyncio.run(scope['auth_middleware'](SimpleNamespace(url=SimpleNamespace(path=path),query_params={'pair':code}),AsyncMock()))
                expected='/login?next=%2Fmachines%3Fpair%3DABCD-2345'if code=='ABCD-2345'else'/login'
                self.assertEqual(response.headers['location'],expected)

    def test_public_update_serves_only_a_manifest_file_for_the_requested_release(self):
        contents = b'updated launcher'
        with tempfile.TemporaryDirectory() as directory:
            archive = hapi.Path(directory) / 'client.zip'
            with zipfile.ZipFile(archive, 'w') as package:
                package.writestr('Start-Runner.ps1', contents)
                package.writestr('manifest.json', json.dumps([
                    {'File': 'Start-Runner.ps1', 'Hash': hashlib.sha256(contents).hexdigest().upper()}]))
            release = hashlib.sha256(archive.read_bytes()).hexdigest()
            config = {'filename': archive.name, 'bytes': archive.stat().st_size, 'sha256': release}
            with patch.dict(hapi.WINDOWS_CLIENT, config), patch.dict(hapi.os.environ, {'FANXIN_HAPI_CLIENT_DIRECTORY': directory}):
                setup = self.client.get('/api/hapi/setup').json()['client']
                self.assertIn({'name': 'Start-Runner.ps1', 'sha256': hashlib.sha256(contents).hexdigest(), 'bytes': len(contents)}, setup['files'])
                url = setup['url']
                params = {'file': 'Start-Runner.ps1', 'release': release}
                download = self.client.get(url, params=params)
                self.assertEqual(download.content, contents)
                self.assertEqual(download.headers['content-length'], str(len(contents)))
                self.assertEqual(self.client.get(url, params={**params, 'release': 'b' * 64}).status_code, 409)
                self.assertEqual(self.client.get(url, params={**params, 'file': '../Start-Runner.ps1'}).status_code, 404)
                self.assertEqual(self.client.get(url).content, archive.read_bytes())

    def pair(self):
        response = self.client.post('/cli/fanxin/pair', json={'name': '公司电脑'})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def approve(self, pair):
        return self.client.post('/api/hapi/pair/' + pair['user_code'], json={'name': '公司电脑', 'access': 'execute'})

    def test_pairing_requires_browser_approval_and_delivers_only_to_requesting_host(self):
        pair = self.pair()
        self.assertNotIn(pair['device_code'], pair['verification_uri'])
        self.assertEqual(self.client.post('/cli/fanxin/pair/poll', json={'device_code': pair['device_code']}).json(), {'state': 'pending'})
        self.client.cookies.set('who', 'user')
        self.assertEqual(self.approve(pair).status_code, 403)
        self.client.cookies.set('who', 'admin')
        self.assertEqual(self.client.post('/api/hapi/pair/' + pair['user_code'], json={'name': 'x','access':'execute'}, headers={'Origin':'https://foreign.invalid'}).status_code,403)
        approval = self.approve(pair)
        self.assertEqual(approval.status_code, 200)
        self.assertNotIn('credential', approval.text)
        self.assertEqual(self.approve(pair).status_code, 409)
        with self.bridge.db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM devices').fetchone()[0], 1)
            c.execute('UPDATE host_pairings SET last_poll=0')
        delivery = self.client.post('/cli/fanxin/pair/poll', json={'device_code':pair['device_code']})
        self.assertEqual(delivery.status_code,200,delivery.text)
        config=delivery.json()['enrollment']
        self.assertEqual(self.bridge.credential(config['credential'])['id'],config['device_id'])
        self.assertEqual(config['config_mode'],'existing','a newly paired host uses its own Claude and Codex configuration')
        with self.bridge.db() as c:
            database=json.dumps([dict(r)for r in c.execute('SELECT * FROM host_pairings')])
        self.assertNotIn(config['credential'],database)
        self.assertNotIn(pair['device_code'],database)
        self.assertEqual(delivery.headers['cache-control'],'private, no-store')
        self.assertNotIn(config['device_id'],[d['id']for d in self.client.get('/api/hapi/devices').json()['devices']])
        self.assertEqual(self.client.post('/cli/fanxin/pair/poll',json={'device_code':pair['device_code']}).status_code,429)
        self.assertEqual(self.client.delete('/api/hapi/devices/'+config['device_id']).status_code,200)
        with self.bridge.db() as c:c.execute('UPDATE host_pairings SET last_poll=0')
        self.assertEqual(self.client.post('/cli/fanxin/pair/poll',json={'device_code':pair['device_code']}).status_code,410)

    def test_pairing_expiry_guess_limits_and_invalid_input(self):
        for body in [{'name':[]},{'name':'a','owner':1},{'name':''}]:
            self.assertEqual(self.client.post('/cli/fanxin/pair',json=body).status_code,422)
        pair=self.pair()
        with self.bridge.db() as c:c.execute('UPDATE host_pairings SET expires=?',(int(time.time())-1,))
        self.assertEqual(self.approve(pair).status_code,409)
        self.assertEqual(self.client.post('/cli/fanxin/pair/poll',json={'device_code':pair['device_code']}).status_code,410)
        for _ in range(18):self.client.post('/cli/fanxin/pair',json={'name':'a'})
        self.assertEqual(self.client.post('/cli/fanxin/pair',json={'name':'a'}).status_code,429)

    def test_expired_unconnected_pairing_cleans_provisional_host(self):
        pair=self.pair();self.approve(pair).raise_for_status()
        config=self.client.post('/cli/fanxin/pair/poll',json={'device_code':pair['device_code']}).json()['enrollment']
        with self.bridge.db() as c:c.execute('UPDATE host_pairings SET expires=?',(int(time.time())-1,))
        self.pair()
        with self.assertRaises(hapi.HTTPException):self.bridge.credential(config['credential'])

    def test_scanned_agents_do_not_enable_unimplemented_execution_or_model_routes(self):
        catalogue=self.client.get('/api/hapi/agents').json()
        self.assertIn('agy',catalogue['scan_agents']);self.assertIn('dsh',catalogue['scan_agents'])
        self.assertEqual(set(catalogue['agents']),{'codex','claude','dsh','agy'})
        self.assertEqual(catalogue['agents']['agy']['native'], 'agySessionId')
        self.assertEqual(catalogue['agents']['dsh']['native'], 'dshSessionId')
        denied = self.client.post(self.rest('machines/machine-one/spawn'),
                                  headers={'X-Request-ID': str(uuid.uuid4())},
                                  json={'agent': 'dsh', 'directory': 'E:/projects/one'})
        self.assertEqual(denied.status_code, 403, 'DSH requires an explicit workspace assignment')
        for engine in ['opencode','cursor']:
            response=self.client.post(self.rest('machines/machine-one/spawn'),headers={'X-Request-ID':str(uuid.uuid4())},json={'agent':engine,'directory':'E:/projects/one'})
            self.assertEqual(response.status_code,422)
            self.assertEqual(self.client.get(self.rest('machines/machine-one/'+engine+'-models')).status_code,404)

    def test_dsh_attaches_only_selected_active_host_workspaces(self):
        self.enable_scan()
        base = f'/api/hapi/devices/{self.device_id}'
        actions = base + '/agent-actions'
        scan = self.client.post(actions, json={'action': 'scan'}).json()
        entries = self.scan_entries()
        next(e for e in entries if e['agent'] == 'dsh').update(found=True, path='C:/tools/dsh.cmd')
        self.client.post('/cli/fanxin/manager', headers={'Authorization': 'Bearer ' + self.token},
                         json={'id': scan['id'], 'state': 'completed', 'result': entries}).raise_for_status()
        with self.bridge.db() as c:
            c.execute('UPDATE devices SET manager_protocol=4 WHERE id=?', (self.device_id,))
        task = self.client.post(actions, json={'action': 'find-workspaces', 'agent': 'dsh'}).json()
        endpoint = base + '/agent-workspaces/' + task['id']
        self.assertEqual(self.client.get(endpoint).json(), {'state': 'completed', 'candidates': ['E:/projects/one']})
        self.client.post(endpoint, json={'selected': [0]}).raise_for_status()
        self.assertEqual(json.loads(self.bridge.device(self.device_id)['agent_workspaces'])['dsh'], [self.workspace_id])
        retry = self.client.post(actions, json={'action': 'find-workspaces', 'agent': 'dsh'}).json()
        with self.bridge.db() as c:
            c.execute("UPDATE workspaces SET state='archived' WHERE id=?", (self.workspace_id,))
        self.assertEqual(self.client.post(base + '/agent-workspaces/' + retry['id'], json={'selected': [0]}).status_code, 409)

    def test_delete_blocks_active_tasks_and_cleans_credentials_and_associations(self):
        self.detail['session']['thinking']=True
        with patch.object(self.bridge,'hub',new=AsyncMock(return_value=(200,{'sessions':[self.detail['session']]}))):
            for path in [f'/api/hapi/devices/{self.device_id}',f'/api/hapi/devices/{self.device_id}/workspaces/{self.workspace_id}']:
                response=self.client.delete(path)
                self.assertEqual(response.status_code,409)
                self.assertEqual(response.json()['detail']['sessions'][0]['id'],'session-one')
        self.detail['session']['thinking']=False
        with patch.object(self.bridge,'hub',new=AsyncMock(return_value=(200,{'sessions':[]}))):
            self.assertEqual(self.client.delete(f'/api/hapi/devices/{self.device_id}').status_code,200)
        self.assertFalse((self.root/'hapi-enrollments'/(self.device_id+'.json')).exists())
        with self.bridge.db() as c:
            for table in ['devices','session_index','workspaces','operations']:
                self.assertEqual(c.execute('SELECT count(*) FROM '+table).fetchone()[0],0)
        with self.assertRaises(hapi.HTTPException):self.bridge.credential(self.token)

    def test_nested_delete_cannot_fall_back_to_parent_and_restore_is_new_authorization(self):
        child=self.add_workspace(self.device_id,'E:/projects/one/nested').json()['id']
        with patch.object(self.bridge,'hub',new=AsyncMock(return_value=(200,{'sessions':[]}))):
            self.assertEqual(self.client.delete(f'/api/hapi/devices/{self.device_id}/workspaces/{child}').status_code,200)
        with self.assertRaises(hapi.HTTPException):self.bridge.project(self.device,'E:/projects/one/nested/file')
        self.assertEqual(self.bridge.project(self.device,'E:/projects/one/other'),'E:/projects/one/other')

    def test_deleted_history_cutoff_blocks_unseen_old_sessions_after_reauthorization(self):
        with patch.object(self.bridge,'hub',new=AsyncMock(return_value=(200,{'sessions':[]}))):
            self.client.delete(f'/api/hapi/devices/{self.device_id}/workspaces/{self.workspace_id}').raise_for_status()
        new_id=self.add_workspace(self.device_id,'E:/projects/one').json()['id']
        with self.bridge.db() as c:c.execute("UPDATE workspaces SET state='active' WHERE id=?",(new_id,))
        old={'id':'unseen-old','createdAt':1,'metadata':self.detail['session']['metadata']}
        fresh={**old,'id':'new-session','createdAt':int(time.time()*1000)+1000}
        self.assertFalse(self.bridge.visible_session(self.device,old))
        self.assertTrue(self.bridge.visible_session(self.device,fresh))

    def test_configuration_apply_holds_new_execution_until_runner_registration(self):
        with patch.object(self.bridge,'hub',new=AsyncMock(return_value=(200,{'sessions':[]}))):
            response=self.client.post('/cli/fanxin/apply',headers={'Authorization':'Bearer '+self.token})
            self.assertEqual(response.status_code,200)
        response=self.client.post(self.rest('machines/machine-one/spawn'),json={'agent':'codex','directory':'E:/projects/one'})
        self.assertEqual(response.status_code,409)

    def enable_scan(self):
        with self.bridge.db() as c:c.execute('UPDATE devices SET manager_seen=?,manager_protocol=2 WHERE id=?',(int(time.time()),self.device_id))

    def scan_entries(self):
        return [{'agent':engine,'found':engine=='codex','path':'C:/tools/codex.exe'if engine=='codex'else'', 'version':'0.154.0'if engine=='codex'else'', 'version_status':'ok'if engine=='codex'else'missing'}for engine in hapi.SCAN_AGENTS]

    def test_scan_only_rejects_install_login_old_clients_and_other_owners(self):
        endpoint=f'/api/hapi/devices/{self.device_id}/agent-actions'
        self.assertEqual(self.client.post(endpoint,json={'action':'scan'}).status_code,409)
        self.enable_scan()
        for body in [{'agent':'agy','action':'install'},{'agent':'codex','action':'login'},{'action':'scan','command':'arbitrary'}]:
            self.assertEqual(self.client.post(endpoint,json=body).status_code,422)
        self.assertEqual(self.client.post(endpoint,json={'action':'scan'}).status_code,200)
        self.assertEqual(self.client.post(endpoint,json={'action':'scan'}).status_code,409)
        self.client.cookies.set('who','other-admin')
        self.assertEqual(self.client.get(endpoint).status_code,404)
        self.assertEqual(self.client.post(endpoint,json={'action':'scan'}).status_code,404)

    def test_scan_results_are_scoped_validated_and_preserved_after_failure(self):
        self.enable_scan();endpoint=f'/api/hapi/devices/{self.device_id}/agent-actions'
        task=self.client.post(endpoint,json={'action':'scan'}).json()['id']
        headers={'Authorization':'Bearer '+self.token}
        self.assertEqual(self.client.post('/cli/fanxin/manager',headers=headers,json={'id':task,'state':'running'}).status_code,200)
        bad=self.scan_entries();bad[0]['path']='secret\nlog'
        self.assertEqual(self.client.post('/cli/fanxin/manager',headers=headers,json={'id':task,'state':'completed','result':bad}).status_code,422)
        self.assertEqual(self.client.post('/cli/fanxin/manager',headers=headers,json={'id':task,'state':'completed','result':self.scan_entries()}).status_code,200)
        result=self.client.get(endpoint).json()
        codex=next(e for e in result['scan']['agents']if e['agent']=='codex')
        self.assertEqual(codex['name'],'Codex');self.assertEqual(codex['version'],'0.154.0')
        self.assertEqual(self.client.post('/cli/fanxin/manager',headers=headers,json={'id':task,'state':'completed','result':self.scan_entries()}).status_code,404)
        new=self.client.post(endpoint,json={'action':'scan'}).json()['id']
        self.client.post('/cli/fanxin/manager',headers=headers,json={'id':new,'state':'failed'}).raise_for_status()
        self.assertEqual(self.client.get(endpoint).json()['scan'],result['scan'])
        # A scan saved before an agent was removed (Gemini CLI) still loads.
        with self.bridge.db() as c:
            row=c.execute('SELECT payload FROM agent_scans WHERE device=?',(self.device_id,)).fetchone()
            c.execute('UPDATE agent_scans SET payload=? WHERE device=?',(json.dumps(json.loads(row[0])+[{'agent':'gemini','found':True}]),self.device_id))
        stale=self.client.get(endpoint);self.assertEqual(stale.status_code,200,stale.text)
        self.assertNotIn('gemini',[e['agent'] for e in stale.json()['scan']['agents']])

    def test_scan_report_cannot_update_another_hosts_task(self):
        self.enable_scan();endpoint=f'/api/hapi/devices/{self.device_id}/agent-actions'
        task=self.client.post(endpoint,json={'action':'scan'}).json()['id']
        other,token=test_hapi_bridge.HapiBridgeTests.new_host(self)
        self.assertEqual(self.client.post('/cli/fanxin/manager',headers={'Authorization':'Bearer '+token},json={'id':task,'state':'completed','result':self.scan_entries()}).status_code,404)
        self.assertEqual(self.client.get(endpoint).json()['actions'][0]['state'],'pending')

    def test_folders_found_in_agent_history_belong_to_the_machine(self):
        self.enable_scan()
        device = f'/api/hapi/devices/{self.device_id}'
        actions = device + '/agent-actions'
        manager = '/cli/fanxin/manager'
        auth = {'Authorization': 'Bearer ' + self.token}
        inventory = self.scan_entries()
        inventory[1] = {**inventory[1], 'found': True, 'path': 'C:/tools/claude.exe'}
        scan = self.client.post(actions, json={'action': 'scan'}).json()
        self.client.post(manager, headers=auth, json={'id': scan['id'], 'state': 'completed', 'result': inventory}).raise_for_status()
        self.assertEqual(self.client.post(actions, json={'action': 'find-workspaces', 'agent': 'codex'}).status_code, 409)
        with self.bridge.db() as c:
            c.execute('UPDATE devices SET manager_protocol=3 WHERE id=?', (self.device_id,))

        for agent, paths, selected in (
                ('codex', ['E:/projects/one', 'E:/projects/do-not-sync'], [0]),
                ('claude', ['E:/projects/claude'], [0])):
            task = self.client.post(actions, json={'action': 'find-workspaces', 'agent': agent})
            task.raise_for_status()
            task_id = task.json()['id']
            endpoint = f'{device}/agent-workspaces/{task_id}'
            self.assertEqual(self.client.get(endpoint).json(), {'state': 'pending', 'candidates': []})
            self.assertEqual(self.client.post(endpoint, json={'selected': selected}).status_code, 409)
            self.client.post(manager, headers=auth, json={'id': task_id, 'state': 'completed', 'result': paths}).raise_for_status()
            self.assertEqual(self.client.get(endpoint).json()['candidates'], paths)
            self.assertEqual(self.client.post(endpoint, json={'selected': [99]}).status_code, 409)
            self.client.post(endpoint, json={'selected': selected}).raise_for_status()
            self.client.post(endpoint, json={'selected': selected}).raise_for_status()
            self.assertEqual(self.client.get(endpoint).json(), {'state': 'applied', 'candidates': []})

        device_data = next(d for d in self.client.get('/api/hapi/devices').json()['devices'] if d['id'] == self.device_id)
        workspaces = {w['path']: w for w in device_data['workspaces']}
        self.assertEqual(set(workspaces), {'E:/projects/one', 'E:/projects/claude'})
        # Only the selected folders are registered, and each is open to every Harness on the machine:
        # a Bot picks the machine, the Harness and the folder.
        both = sorted([self.workspace_id, workspaces['E:/projects/claude']['id']])
        self.assertEqual(device_data['agent_workspaces'], {agent: both for agent in hapi.AGENTS})
        self.assertEqual(workspaces['E:/projects/claude']['state'], 'pending')
        response = self.client.post(self.rest('machines/machine-one/spawn'),
                                    headers={'X-Request-ID': str(uuid.uuid4())},
                                    json={'agent': 'claude', 'directory': 'E:/projects/do-not-sync'})
        self.assertIn(response.status_code, (403, 422), response.text)


    def served_release(self):
        """Serve a one-file client archive and return (patches, release) for the one-click update tests."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        archive = hapi.Path(directory.name) / 'client.zip'
        with zipfile.ZipFile(archive, 'w') as package:
            package.writestr('Start-Runner.ps1', b'launcher')
            package.writestr('manifest.json', json.dumps([{'File': 'Start-Runner.ps1', 'Hash': hashlib.sha256(b'launcher').hexdigest().upper()}]))
        release = hashlib.sha256(archive.read_bytes()).hexdigest()
        config = {'filename': archive.name, 'bytes': archive.stat().st_size, 'sha256': release}
        for patcher in (patch.dict(hapi.WINDOWS_CLIENT, config), patch.dict(hapi.os.environ, {'FANXIN_HAPI_CLIENT_DIRECTORY': directory.name})):
            patcher.start()
            self.addCleanup(patcher.stop)
        return release

    def test_one_click_client_update_is_gated_scoped_and_reported(self):
        release = self.served_release()
        hub = patch.object(self.bridge, 'hub', new=AsyncMock(return_value=(200, {'sessions': []})))
        hub.start()
        self.addCleanup(hub.stop)
        endpoint = f'/api/hapi/devices/{self.device_id}/agent-actions'
        manager = '/cli/fanxin/manager'
        auth = {'Authorization': 'Bearer ' + self.token}
        old = 'a' * 64

        def device_row():
            return next(d for d in self.client.get('/api/hapi/devices').json()['devices'] if d['id'] == self.device_id)

        # An old client (protocol 4, no release report) cannot be updated remotely and is told so.
        with self.bridge.db() as c:
            c.execute('UPDATE devices SET manager_seen=?,manager_protocol=4 WHERE id=?', (int(time.time()), self.device_id))
        self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '4'}).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'unknown')
        self.assertEqual(self.client.post(endpoint, json={'action': 'update-client'}).status_code, 409)

        # Protocol 5 reports its release and whether it runs as a sign-in task.
        foreground = {**auth, 'X-Fanxin-Manager-Protocol': '5', 'X-Fanxin-Client-Release': old}
        self.client.get(manager, headers=foreground).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'manual')
        self.assertEqual(self.client.post(endpoint, json={'action': 'update-client'}).status_code, 409)

        background = {**foreground, 'X-Fanxin-Client-Background': '1'}
        self.client.get(manager, headers=background).raise_for_status()
        row = device_row()
        self.assertEqual((row['client_update'], row['client_latest'], row['client_release']), ('available', release, old))
        for body in ({'action': 'update-client', 'url': 'https://evil.invalid/x.ps1'}, {'action': 'update-client', 'agent': 'codex'}):
            self.assertEqual(self.client.post(endpoint, json=body).status_code, 422)
        self.client.cookies.set('who', 'other-admin')
        self.assertEqual(self.client.post(endpoint, json={'action': 'update-client'}).status_code, 404)
        self.client.cookies.set('who', 'admin')

        task = self.client.post(endpoint, json={'action': 'update-client'})
        self.assertEqual(task.status_code, 200, task.text)
        task_id = task.json()['id']
        self.assertEqual(self.client.post(endpoint, json={'action': 'update-client'}).status_code, 409)

        # The manager receives the action with the served release as its only parameter; protocol 4 never sees it.
        actions = self.client.get(manager, headers=background).json()['actions']
        self.assertEqual([(a['action'], a['release']) for a in actions], [('update-client', release)])
        self.assertEqual(self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '4'}).json()['actions'], [])
        self.assertEqual(self.client.post(manager, headers=auth, json={'id': task_id, 'state': 'completed', 'result': []}).status_code, 422)
        self.client.post(manager, headers=auth, json={'id': task_id, 'state': 'running'}).raise_for_status()
        self.client.post(manager, headers=auth, json={'id': task_id, 'state': 'failed', 'error': 'Update stopped: package hash mismatch'}).raise_for_status()
        last = self.client.get(endpoint).json()['update']
        self.assertEqual((last['state'], last['error']), ('failed', 'Update stopped: package hash mismatch'))

        # After the new client reports the served release the host is current and refuses another update.
        self.client.get(manager, headers={**background, 'X-Fanxin-Client-Release': release}).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'current')
        self.assertEqual(self.client.post(endpoint, json={'action': 'update-client'}).status_code, 409)
        # A malformed release header is ignored rather than stored.
        self.client.get(manager, headers={**background, 'X-Fanxin-Client-Release': 'not-a-hash'}).raise_for_status()
        self.assertEqual(device_row()['client_release'], release)

    def test_node_client_updates_its_scripts_from_the_page(self):
        hub = patch.object(self.bridge, 'hub', new=AsyncMock(return_value=(200, {'sessions': []})))
        hub.start()
        self.addCleanup(hub.stop)
        endpoint = f'/api/hapi/devices/{self.device_id}/agent-actions'
        manager = '/cli/fanxin/manager'
        auth = {'Authorization': 'Bearer ' + self.token}
        version, files = hapi.client_scripts()

        def device_row():
            return next(d for d in self.client.get('/api/hapi/devices').json()['devices'] if d['id'] == self.device_id)

        # A Node client from before (protocol 11) is updated by hand once; the page says so instead of offering it.
        self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '11', 'X-Fanxin-Client-Release': 'b' * 64,
                                          'X-Fanxin-Client-Background': '1'}).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'manual')
        refused = self.client.post(endpoint, json={'action': 'update-client'})
        self.assertEqual(refused.status_code, 409)
        self.assertIn('安装命令', refused.json()['detail'])

        # Protocol 12 reports its scripts' version and restarts itself after an update, task or not.
        background = {**auth, 'X-Fanxin-Manager-Protocol': '12', 'X-Fanxin-Client-Scripts': 'a' * 64}
        self.client.get(manager, headers={**background, 'X-Fanxin-Client-Scripts': 'not-a-hash'}).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'unknown')
        self.client.get(manager, headers=background).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'available')
        task = self.client.post(endpoint, json={'action': 'update-client'})
        self.assertEqual(task.status_code, 200, task.text)
        actions = self.client.get(manager, headers=background).json()['actions']
        self.assertEqual([(a['action'], a.get('scripts')) for a in actions], [('update-client', version)])

        # The files come with their hashes, only for a machine's own credential.
        self.assertEqual(self.client.get('/cli/fanxin/client-scripts').status_code, 401)
        served = self.client.get('/cli/fanxin/client-scripts', headers=auth).json()
        self.assertEqual(served['version'], version)
        self.assertEqual([f['name'] for f in served['files']], list(hapi.CLIENT_SCRIPTS))
        for f in served['files']:
            self.assertEqual(hashlib.sha256(base64.b64decode(f['data'])).hexdigest(), f['sha256'])
        self.client.post(manager, headers=auth, json={'id': task.json()['id'], 'state': 'completed'}).raise_for_status()

        # The restarted client reports the served version: current, nothing more to update.
        self.client.get(manager, headers={**background, 'X-Fanxin-Client-Scripts': version}).raise_for_status()
        self.assertEqual(device_row()['client_update'], 'current')
        self.assertEqual(self.client.post(endpoint, json={'action': 'update-client'}).status_code, 409)

    def test_agent_quotas_are_readable_for_the_bound_machine_only(self):
        quotas = {'accounts': [{'agent': 'codex', 'available': True, 'status': 'ok', 'planLabel': 'Plus', 'buckets': [
            {'id': 'primary', 'label': '5 小时', 'usedPercent': 12, 'remainingPercent': 88, 'resetsAt': 1795525200}], 'updatedAt': 1}], 'fetchedAt': 1}
        hub = AsyncMock(return_value=(200, quotas))
        with patch.object(self.bridge, 'hub', new=hub):
            ok = self.client.get(self.rest('machines/machine-one/agent-quotas'), params={'refresh': '1'})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()['accounts'][0]['buckets'][0]['remainingPercent'], 88)
            self.assertEqual(hub.await_args.args[2], '/api/machines/machine-one/agent-quotas')
            self.assertEqual(hub.await_args.kwargs['params'], {'refresh': '1'})
            # another machine, an unknown route and an unlisted query field are all refused before the hub is asked
            calls = hub.await_count
            self.assertEqual(self.client.get(self.rest('machines/other-machine/agent-quotas')).status_code, 404)
            self.assertEqual(self.client.get(self.rest('machines/machine-one/agent-quotas'), params={'token': 'x'}).status_code, 422)
            self.assertEqual(hub.await_count, calls)

    def test_the_old_claude_usage_reader_is_gone(self):
        # Every subscription is read through /api/subscriptions; the separate Claude Code reader was removed.
        usage = f'/api/hapi/devices/{self.device_id}/claude-usage'
        self.assertIn(self.client.get(usage).status_code, {404, 405})
        self.assertIn(self.client.post(usage, json={}).status_code, {404, 405})
        with self.bridge.db() as c:
            self.assertIsNone(c.execute("SELECT name FROM sqlite_master WHERE name='claude_usage'").fetchone())

    def test_the_client_reports_claude_usage_itself_and_is_asked_to_read_now(self):
        hub = patch.object(self.bridge, 'hub', new=AsyncMock(return_value=(200, {'sessions': []})))
        hub.start()
        self.addCleanup(hub.stop)
        report, manager = '/cli/fanxin/subscriptions', '/cli/fanxin/manager'
        auth = {'Authorization': 'Bearer ' + self.token}
        reading = {'five_hour': {'utilization': 49, 'resets_at': 1795429800}, 'seven_day': {'utilization': 91, 'resets_at': 1795525200},
                   'seven_day_opus': None, 'seven_day_sonnet': None, 'subscription_type': 'pro'}
        # Only a known subscription, only percentages, reset times and the plan; nothing without the machine's credential.
        self.assertEqual(self.client.post(report, json={'harness': 'claude', 'reading': reading}).status_code, 401)
        for bad in ({'harness': 'codex', 'reading': reading}, {'harness': 'claude', 'reading': {**reading, 'email': 'a@b'}},
                    {'harness': 'claude', 'reading': {**reading, 'five_hour': {'utilization': 140, 'resets_at': 1}}},
                    {'harness': 'claude', 'error': 'x' * 201}, {'harness': 'claude'}):
            self.assertEqual(self.client.post(report, headers=auth, json=bad).status_code, 422, bad)
        # Asked to read now: the next poll says so (protocol 11 only) until the reading comes in.
        self.bridge.subscriptions_wanted[self.device_id] = time.time()
        self.assertTrue(self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '11'}).json().get('read_subscriptions'))
        self.assertNotIn('read_subscriptions', self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '10'}).json())
        self.assertEqual(self.client.post(report, headers=auth, json={'harness': 'claude', 'reading': reading}).status_code, 200)
        self.assertNotIn('read_subscriptions', self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '11'}).json())
        with self.bridge.db() as c:
            stored = json.loads(c.execute('SELECT payload FROM subscription_readings WHERE device=? AND harness=?', (self.device_id, 'claude')).fetchone()[0])
        self.assertEqual(stored['reading']['seven_day']['utilization'], 91)
        self.client.post(report, headers=auth, json={'harness': 'claude', 'error': 'Not logged in'}).raise_for_status()

    def test_a_host_with_several_copies_of_an_agent_lets_the_owner_choose_one(self):
        hub = patch.object(self.bridge, 'hub', new=AsyncMock(return_value=(200, {'sessions': []})))
        hub.start()
        self.addCleanup(hub.stop)
        actions = f'/api/hapi/devices/{self.device_id}/agent-actions'
        paths = f'/api/hapi/devices/{self.device_id}/agent-paths'
        manager = '/cli/fanxin/manager'
        auth = {'Authorization': 'Bearer ' + self.token}
        npm = {'path': 'C:\\Users\\me\\AppData\\Roaming\\npm\\codex.cmd', 'version': '0.157.1', 'version_status': 'ok'}
        desktop = {'path': 'C:\\Program Files\\WindowsApps\\OpenAI.Codex_1\\app\\resources\\codex.exe', 'version': '', 'version_status': 'failed'}
        newer = {'path': 'D:\\tools\\codex.exe', 'version': '0.160.0', 'version_status': 'ok'}

        def scan(codex_extra):
            with self.bridge.db() as c:
                c.execute('UPDATE devices SET manager_seen=?,manager_protocol=7 WHERE id=?', (int(time.time()), self.device_id))
            task = self.client.post(actions, json={'action': 'scan'})
            self.assertEqual(task.status_code, 200, task.text)
            inventory = self.scan_entries()
            if codex_extra is not None:
                inventory[0] = {**inventory[0], **codex_extra}
            return self.client.post(manager, headers=auth, json={'id': task.json()['id'], 'state': 'completed', 'result': inventory}), inventory

        # Candidates are validated: exact keys, a Windows program path, at most six, no duplicates, only Codex and Claude Code.
        for bad in ([], [npm] * 2, [{**npm, 'path': '//server/codex'}], [{**npm, 'path': 'bin/codex'}], [{**npm, 'path': '/usr/bin/'}], [{**npm, 'path': 'C:\\x\\codex.sh'}], [{**npm, 'extra': 1}],
                    [{**npm, 'version': 'v1'}], [{**npm, 'version_status': 'great'}], [npm] + [{**newer, 'path': f'D:\\{n}\\codex.exe'} for n in range(6)], 'codex'):
            response, _ = scan({'candidates': bad})
            self.assertEqual(response.status_code, 422, bad)
            with self.bridge.db() as c:
                c.execute("UPDATE agent_actions SET state='failed' WHERE device=?", (self.device_id,))
        other = self.scan_entries()
        other[3] = {**other[3], 'candidates': [npm]}
        task = self.client.post(actions, json={'action': 'scan'}).json()['id']
        self.assertEqual(self.client.post(manager, headers=auth, json={'id': task, 'state': 'completed', 'result': other}).status_code, 422, 'only Codex and Claude Code are choosable')
        with self.bridge.db() as c:
            c.execute("UPDATE agent_actions SET state='failed' WHERE device=?", (self.device_id,))

        done, _ = scan({'candidates': [npm, desktop, newer], 'path': npm['path'], 'version': npm['version'], 'version_status': 'ok'})
        self.assertEqual(done.status_code, 200, done.text)
        codex = next(a for a in self.client.get(actions).json()['scan']['agents'] if a['agent'] == 'codex')
        self.assertEqual([c['path'] for c in codex['candidates']], [npm['path'], desktop['path'], newer['path']])
        self.assertEqual(self.client.get(actions).json()['selected_paths'], {}, 'automatic until someone chooses')

        # Only a copy the host itself reported, only for Codex or Claude Code, only for the owner, never one that cannot run.
        self.assertEqual(self.client.post(paths, json={'agent': 'codex', 'path': 'C:\\evil\\codex.exe'}).status_code, 409)
        self.assertEqual(self.client.post(paths, json={'agent': 'codex', 'path': desktop['path']}).status_code, 409, 'a copy whose version check failed')
        self.assertEqual(self.client.post(paths, json={'agent': 'agy', 'path': newer['path']}).status_code, 422)
        self.assertEqual(self.client.post(paths, json={'agent': 'codex'}).status_code, 422)
        self.assertEqual(self.client.post(paths, json={'agent': 'codex', 'path': 'not a path'}).status_code, 422)
        self.assertEqual(self.client.post(paths, json={'agent': 'codex', 'path': newer['path'], 'cmd': 'x'}).status_code, 422)
        self.client.cookies.set('who', 'other-admin')
        self.assertEqual(self.client.post(paths, json={'agent': 'codex', 'path': newer['path']}).status_code, 404)
        self.client.cookies.set('who', 'admin')

        before = self.client.get(manager, headers=auth).json()
        self.assertEqual((before['agent_paths'], len(before['agent_paths_revision'])), ({}, 64))
        chosen = self.client.post(paths, json={'agent': 'codex', 'path': newer['path'].upper()})
        self.assertEqual(chosen.status_code, 200, chosen.text)
        self.assertEqual(chosen.json()['selected_paths'], {'codex': newer['path']}, 'the spelling the host reported is what is stored')
        after = self.client.get(manager, headers=auth).json()
        self.assertEqual(after['agent_paths'], {'codex': newer['path']})
        self.assertNotEqual(after['agent_paths_revision'], before['agent_paths_revision'], 'a choice changes the revision, which is how the host knows to restart its Runner')
        self.assertEqual(self.client.get(actions).json()['selected_paths'], {'codex': newer['path']})

        # The choice survives a rescan and can be cleared back to automatic.
        again, _ = scan({'candidates': [npm, newer], 'path': npm['path'], 'version': npm['version'], 'version_status': 'ok'})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(self.client.get(actions).json()['selected_paths'], {'codex': newer['path']})
        cleared = self.client.post(paths, json={'agent': 'codex', 'path': None})
        self.assertEqual(cleared.json()['selected_paths'], {})
        self.assertEqual(self.client.get(manager, headers=auth).json()['agent_paths_revision'], before['agent_paths_revision'])

        # With a single copy that copy can be pinned too.
        single, _ = scan({'path': npm['path'], 'version': '0.157.1', 'version_status': 'ok'})
        self.assertEqual(single.status_code, 200)
        self.assertEqual(self.client.post(paths, json={'agent': 'codex', 'path': npm['path']}).status_code, 200)

    def test_agent_login_link_code_and_end(self):
        hub = patch.object(self.bridge, 'hub', new=AsyncMock(return_value=(200, {'sessions': []})))
        hub.start()
        self.addCleanup(hub.stop)
        hapi_setup.LOGINS.clear()
        start = f'/api/hapi/devices/{self.device_id}/login'
        manager, report = '/cli/fanxin/manager', '/cli/fanxin/login'
        auth = {'Authorization': 'Bearer ' + self.token}
        nine = {**auth, 'X-Fanxin-Manager-Protocol': '9'}
        seen = lambda protocol: c.execute('UPDATE devices SET manager_seen=?,manager_protocol=? WHERE id=?', (int(time.time()), protocol, self.device_id))

        # Only Claude Code, Codex and Antigravity, and only a client that knows how.
        with self.bridge.db() as c:
            seen(8)
        self.assertEqual(self.client.post(start, json={'agent': 'claude'}).status_code, 409)
        with self.bridge.db() as c:
            seen(9)
        for bad in ({'agent': 'bash'}, {'agent': 'claude', 'command': 'rm'}, {}):
            self.assertEqual(self.client.post(start, json=bad).status_code, 422, bad)
        first = self.client.post(start, json={'agent': 'claude'}).json()
        aid = first['id']
        self.assertEqual((first['state'], first['link'], first['needs_code']), ('pending', None, True))
        status = f'{start}/{aid}'

        # Protocol 9 machines are handed the sign-in; older ones never see it.
        self.assertEqual([(a['action'], a['agent']) for a in self.client.get(manager, headers=nine).json()['actions']], [('agent-login', 'claude')])
        self.assertEqual(self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '8'}).json()['actions'], [])
        self.client.post(manager, headers=auth, json={'id': aid, 'state': 'running'}).raise_for_status()

        # Only the provider's own sign-in page is taken from the machine.
        for bad in ('https://claude.ai.evil.com/oauth', 'https://user@claude.ai/oauth', 'http://claude.ai/oauth', 'https://evil.com/?claude.ai'):
            self.assertEqual(self.client.post(report, headers=auth, json={'id': aid, 'event': 'link', 'link': bad}).status_code, 422, bad)
        self.assertEqual(self.client.post(report, headers=auth, json={'id': aid, 'event': 'link', 'link': 'https://claude.ai/oauth/authorize?x=1', 'user_code': 'AB-CD'}).status_code, 422)
        self.assertEqual(self.client.post(report, headers=auth, json={'id': aid, 'event': 'link', 'link': 'https://claude.ai/oauth/authorize?x=1'}).status_code, 200)
        view = self.client.get(status).json()
        self.assertEqual((view['state'], view['link'], view['code_submitted']), ('running', 'https://claude.ai/oauth/authorize?x=1', False))

        # The pasted code goes to the machine once, and is not kept.
        self.assertEqual(self.client.post(f'{status}/code', json={'code': 'bad\ncode'}).status_code, 422)
        self.assertEqual(self.client.post(f'{status}/code', json={'code': ' abc#def '}).status_code, 200)
        handed = [a for a in self.client.get(manager, headers=nine).json()['actions'] if a['id'] == aid]
        self.assertEqual(handed[0]['code'], 'abc#def')
        self.assertNotIn('code', [a for a in self.client.get(manager, headers=nine).json()['actions'] if a['id'] == aid][0])
        self.assertTrue(self.client.get(status).json()['code_submitted'])
        self.assertEqual(self.client.post(f'{status}/code', json={'code': 'again'}).status_code, 409)
        with self.bridge.db() as c:
            self.assertNotIn('abc#def', json.dumps([dict(r) for r in c.execute('SELECT * FROM agent_actions')]))

        # A sign-in takes minutes: it neither blocks a scan nor is timed out by the other tasks' three minutes.
        with self.bridge.db() as c:
            c.execute('UPDATE agent_actions SET created_at=? WHERE id=?', (int(time.time()) - 300, aid))
        with self.bridge.db() as c:
            seen(9)
        self.assertEqual(self.client.post(f'/api/hapi/devices/{self.device_id}/agent-actions', json={'action': 'scan'}).status_code, 200)
        self.assertIn(aid, [a['id'] for a in self.client.get(manager, headers=nine).json()['actions']])
        self.client.post(manager, headers=auth, json={'id': aid, 'state': 'completed'}).raise_for_status()
        self.assertEqual(self.client.get(status).json()['state'], 'completed')

        # Codex: the machine must report its one-time code; nothing is pasted back.
        codex = self.client.post(start, json={'agent': 'codex'}).json()['id']
        self.client.post(manager, headers=auth, json={'id': codex, 'state': 'running'}).raise_for_status()
        self.assertEqual(self.client.post(report, headers=auth, json={'id': codex, 'event': 'link', 'link': 'https://auth.openai.com/codex/device'}).status_code, 422)
        self.assertEqual(self.client.post(report, headers=auth, json={'id': codex, 'event': 'link', 'link': 'https://auth.openai.com/codex/device?next=x', 'user_code': 'ABCD-12345'}).status_code, 422)
        self.assertEqual(self.client.post(report, headers=auth, json={'id': codex, 'event': 'link', 'link': 'https://auth.openai.com/codex/device', 'user_code': 'ABCD-12345'}).status_code, 200)
        view = self.client.get(f'{start}/{codex}').json()
        self.assertEqual((view['user_code'], view['needs_code']), ('ABCD-12345', False))
        self.assertEqual(self.client.post(f'{start}/{codex}/code', json={'code': 'x'}).status_code, 409)
        self.client.post(manager, headers=auth, json={'id': codex, 'state': 'failed', 'error': 'device-auth-disabled'}).raise_for_status()
        self.assertIn('设备码登录', self.client.get(f'{start}/{codex}').json()['error'])

        # Starting again replaces the sign-in in progress; cancelling ends it for the machine too.
        agy = self.client.post(start, json={'agent': 'agy'}).json()['id']
        again = self.client.post(start, json={'agent': 'agy'}).json()['id']
        self.assertEqual(self.client.get(f'{start}/{agy}').json()['error'], '已取消')
        self.assertEqual(self.client.delete(f'{start}/{again}').json()['state'], 'failed')
        self.assertNotIn(again, [a['id'] for a in self.client.get(manager, headers=nine).json()['actions']])

        # Nobody else may see or drive it.
        self.client.cookies.set('who', 'other-admin')
        self.assertEqual(self.client.get(f'{start}/{codex}').status_code, 404)
        self.assertEqual(self.client.post(start, json={'agent': 'claude'}).status_code, 404)
        self.client.cookies.set('who', 'admin')

    def test_folders_listed_and_made_by_the_machine_and_its_fanxin_folder(self):
        hub = patch.object(self.bridge, 'hub', new=AsyncMock(return_value=(200, {'sessions': []})))
        hub.start()
        self.addCleanup(hub.stop)
        base, manager = f'/api/hapi/devices/{self.device_id}/folders', '/cli/fanxin/manager'
        auth = {'Authorization': 'Bearer ' + self.token}
        ten = {**auth, 'X-Fanxin-Manager-Protocol': '11'}
        # Folder requests are agent_actions rows, reported through /cli/fanxin/manager like every other action.
        done = lambda task, result: self.client.post(manager, headers=auth, json={'id': task, 'state': 'completed', 'result': result})
        failed = lambda task, error: self.client.post(manager, headers=auth, json={'id': task, 'state': 'failed', 'error': error})
        seen = lambda protocol: c.execute('UPDATE devices SET manager_seen=?,manager_protocol=? WHERE id=?', (int(time.time()), protocol, self.device_id))

        # Only a protocol 11 client browses; paths are local and absolute, names are plain folder names.
        with self.bridge.db() as c:
            seen(10)
        self.assertEqual(self.client.post(f'{base}/list', json={}).status_code, 409)
        with self.bridge.db() as c:
            seen(11)
        for bad in ({'path': 'relative'}, {'path': '//server/share'}, {'path': 'C:/x', 'other': 1}):
            self.assertEqual(self.client.post(f'{base}/list', json=bad).status_code, 422, bad)
        for bad in ('a/b', '..', 'x.', ' x', 'a:b', ''):
            self.assertEqual(self.client.post(f'{base}/make', json={'path': 'C:/work', 'name': bad}).status_code, 422, bad)
        listed = self.client.post(f'{base}/list', json={'path': 'C:/work'}).json()['id']
        made = self.client.post(f'{base}/make', json={'path': 'C:/work', 'name': 'New one'}).json()['id']

        # The machine is handed both; an older one sees neither.
        actions = self.client.get(manager, headers=ten).json()['actions']
        self.assertEqual([(a['action'], a['path'], a.get('name')) for a in actions], [('list-folders', 'C:/work', None), ('make-folder', 'C:/work', 'New one')])
        self.assertEqual(self.client.get(manager, headers={**auth, 'X-Fanxin-Manager-Protocol': '10'}).json()['actions'], [])
        # A pending folder request does not block other work for the machine.
        self.assertEqual(self.client.post(f'/api/hapi/devices/{self.device_id}/agent-actions', json={'action': 'scan'}).status_code, 200)

        # What it reports is checked before anyone sees it.
        bad_entries = [{'name': 'x', 'path': 'relative'}], [{'name': 'x', 'path': 'C:/x', 'blocked': 'other'}], [{'name': 'x', 'path': 'C:/x', 'secret': 1}]
        for entries in bad_entries:
            self.assertEqual(done(listed, {'path': 'C:/work', 'parent': 'C:/', 'entries': entries}).status_code, 422)
        listing = {'path': 'C:/work', 'parent': 'C:/', 'home': 'C:/Users/me', 'entries': [{'name': 'repo', 'path': 'C:/work/repo', 'git': True, 'branch': 'main'}]}
        self.assertEqual(done(listed, listing).status_code, 200)
        self.assertEqual(self.client.get(f'{base}/{listed}').json(), {'state': 'completed', 'result': listing, 'error': None})
        self.assertEqual(done(listed, listing).status_code, 404, 'answered once')
        self.assertEqual(self.client.get(manager, headers=ten).json()['actions'][0]['action'], 'make-folder', 'the answered one is not handed out again')
        self.assertEqual(failed(made, 'nonsense').status_code, 422)
        failed(made, 'exists').raise_for_status()
        self.assertEqual(self.client.get(f'{base}/{made}').json()['error'], '已经有同名的文件夹')

        with self.bridge.db() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM agent_scans WHERE device=? AND payload LIKE '%repo%'", (self.device_id,)).fetchone(),
                              'a folder listing is not taken for a scan result')
        # Another person's machine cannot be browsed.
        self.client.cookies.set('who', 'other-admin')
        self.assertEqual(self.client.post(f'{base}/list', json={}).status_code, 404)
        self.assertEqual(self.client.get(f'{base}/{listed}').status_code, 404)
        self.client.cookies.set('who', 'admin')

        # The machine's Fanxin folder: registered once from what the client reports, then validated like any folder,
        # and never removable.
        self.client.get(manager, headers={**ten, 'X-Fanxin-Home-Folder': 'C:/Users/me/NotFanxin'})
        self.client.get(manager, headers={**ten, 'X-Fanxin-Home-Folder': 'C:/Users/me/Fanxin'})
        self.client.get(manager, headers={**ten, 'X-Fanxin-Home-Folder': 'D:/Other/Fanxin'})
        spaces = self.client.get(f'/api/hapi/devices/{self.device_id}/workspaces').json()['workspaces']
        fanxin = [w for w in spaces if w['kind'] == 'fanxin']
        self.assertEqual([(w['path'], w['state']) for w in fanxin], [('C:/Users/me/Fanxin', 'pending')])
        self.assertEqual({w['kind'] for w in spaces if w['id'] != fanxin[0]['id']}, {'project'})
        removed = self.client.delete(f"/api/hapi/devices/{self.device_id}/workspaces/{fanxin[0]['id']}", headers={'X-Request-ID': str(uuid.uuid4())})
        self.assertEqual(removed.status_code, 403)

if __name__=='__main__':unittest.main()
