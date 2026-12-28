"""The quirq plugin's MCP server (plugins/codex/mcp/server.py): read
policy, settings, mentions, the dashboard view and a real stdio MCP handshake. No backend boot.

The server pins mcp 1.x (see its inline script header); the repo venv may have
mcp 2.x, so these tests skip there. Run them with the plugin's own deps:

    uv run --no-project --with 'mcp==1.28.1' --with 'httpx>=0.28,<1' \
        python -m unittest tests.plugins.test_codex_mcp_server
"""
from __future__ import annotations
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

# A class-level skip, not a module-level SkipTest: unittest only honours the
# latter during discovery, and loading this module by name would then abort the run.
try:
    import httpx
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.server.fastmcp import FastMCP  # noqa: F401  (mcp 1.x API the server uses)
    MISSING = ""
except ImportError as exc:  # depends on the environment
    MISSING = (f"needs mcp 1.x and httpx ({str(exc).splitlines()[0][:80]}). Run: uv run --no-project "
               "--with 'mcp==1.28.1' --with 'httpx>=0.28,<1' python -m unittest tests.plugins.test_codex_mcp_server")

ROOT = Path(__file__).resolve().parents[2] / "plugins" / "codex"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = None if MISSING else load('quirq_space_bridge', ROOT / 'mcp/server.py')

# What a small Space answers, for tests that need data. Patched in place of
# the server's read_api, so nothing test-only lives in the plugin.
SPACE = {
    '/api/xo-projects': {'items': [
        {'id': 'sample-app', 'display_name': 'Sample app', 'description': 'A test project'},
        {'id': 'research', 'display_name': 'Research', 'description': 'Notes'}], 'total': 2},
    '/api/xo-projects/activity': {'open_sessions': [
        {'project_id': 'sample-app', 'session_id': 's1', 'runtime': 'codex'}]},
    '/api/inbox?status=open&limit=50': {'items': [{'id': 'i1', 'title': 'Review it', 'status': 'open'}]},
    '/api/xo-projects/sample-app/todos': {'sessions': {'_project': {'todos': [
        {'id': 't1', 'content': 'Write the handover', 'status': 'in_progress'},
        {'id': 't2', 'content': 'Review the notes', 'status': 'pending'}]}}},
}


async def fake_read_api(path):
    if path not in SPACE:
        raise ValueError('not found: ' + path)
    return SPACE[path]


@unittest.skipIf(MISSING, MISSING)
class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def test_origin_and_project_validation(self):
        for value in ('https://127.0.0.1:5002', 'http://example.com:5002',
                      'http://127.0.0.1:5002/secret', 'http://u:p@localhost:5002',
                      'http://localhost', 'http://localhost:bad', 'http://localhost:5002?x=1'):
            with self.subTest(value=value), patch.dict(os.environ, {'QUIRQ_EXTENSION_BASE_URL': value}):
                with self.assertRaises(ValueError):
                    bridge.base_url()
        for value in ('', '..', '../other', 'a/b', 'a\\b', 'a\n'):
            with self.assertRaises(ValueError):
                bridge.project_segment(value)
        self.assertEqual(bridge.project_segment('a b?#'), 'a%20b%3F%23')

    async def test_curated_reads_and_errors(self):
        with patch.dict(os.environ, {'QUIRQ_EXTENSION_BASE_URL': 'http://localhost:5002'}), \
                patch.object(bridge, 'read_api', fake_read_api):
            listing = await bridge.space_dashboard()
            self.assertEqual([p['id'] for p in listing.structuredContent['items']], ['sample-app', 'research'])
            detail = await bridge.space_project_details('sample-app')
            self.assertEqual(detail.structuredContent['project']['id'], 'sample-app')
            self.assertEqual(len(detail.structuredContent['todos']), 2)
            self.assertTrue((await bridge.space_project_details('../other')).isError)
            self.assertTrue((await bridge.space_project_details('missing')).isError)

    async def test_read_policy_redirects_and_size_limits(self):
        original = httpx.AsyncClient
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(302, headers={'Location': 'http://example.com/secret'})
        def client(**kwargs):
            self.assertFalse(kwargs['follow_redirects'])
            self.assertFalse(kwargs['trust_env'])
            return original(transport=httpx.MockTransport(handler), **kwargs)
        with patch.dict(os.environ, {'QUIRQ_EXTENSION_BASE_URL': 'http://localhost:5002'}), patch.object(bridge.httpx, 'AsyncClient', client):
            result = await bridge.space_list_projects()
        self.assertTrue(result.isError)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, 'GET')
        def large_client(**kwargs):
            return original(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'x' * 50)), **kwargs)
        with patch.object(bridge, 'MAX_BYTES', 20), patch.object(bridge.httpx, 'AsyncClient', large_client):
            self.assertTrue((await bridge.space_list_projects()).isError)

    async def test_allowlist_removes_private_fields_and_deleted_todos(self):
        async def read(path):
            if path == '/api/xo-projects':
                return {'items': [{'id': 'p', 'display_name': '<script>', 'path': '/private', 'token': 'secret'}]}
            if path.endswith('/todos'):
                return {'sessions': {'s': {'todos': [{'id': 'a', 'content': '<img>', 'status': 'pending', 'secret': 'x'}, {'id': 'b', 'deleted_at': 'today'}]}}}
            return {'open_sessions': [{'project_id': 'p', 'session_id': 's', 'transcript': 'private', 'directory': '/private'}]}
        with patch.object(bridge, 'read_api', read):
            result = await bridge.space_project_details('p')
        data = result.structuredContent
        self.assertEqual(len(data['todos']), 1)
        encoded = json.dumps(data)
        self.assertNotIn('private', encoded)
        self.assertNotIn('secret', encoded)
        self.assertNotIn('transcript', encoded)
        self.assertEqual(data['project']['display_name'], '<script>')

    def test_settings_persist_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'QUIRQ_EXTENSION_SETTINGS': str(Path(tmp) / 's/settings.json')}):
            read = bridge.space_settings_read()
            self.assertEqual(set(read['values']), set(read['schema']['properties']))
            laid_out = {i.get('property') for g in read['layout'] for i in g['items']} - {None}
            self.assertEqual(laid_out, set(read['schema']['properties']))
            self.assertEqual(bridge.space_settings_update({'open_fullscreen': True})['values']['open_fullscreen'], True)
            self.assertTrue(bridge.load_settings()['open_fullscreen'])
            for bad in ({'share_page_context': 1}, {'open_fullscreen': 'yes'}, {'unknown': True}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    bridge.space_settings_update(bad)
            # A settings file from an older plugin, or a hand-edited one: what isn't valid is ignored.
            (Path(tmp) / 's/settings.json').write_text(
                '{"default_section": "agents/sessions", "share_page_context": "no", "open_fullscreen": true}')
            self.assertEqual(bridge.load_settings(), {'open_fullscreen': True, 'share_page_context': True})

    async def test_every_way_to_open_space_shows_the_dashboard_and_gives_the_link(self):
        env = {'QUIRQ_EXTENSION_BASE_URL': 'http://localhost:5002'}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, dict(env, QUIRQ_EXTENSION_SETTINGS=str(Path(tmp) / 's.json'))), \
                patch.object(bridge, 'read_api', fake_read_api):
            bridge.space_settings_update({'share_page_context': False})
            for tool in (bridge.space_home, bridge.space_panel, bridge.space_open, bridge.space_dashboard):
                with self.subTest(tool=tool.__name__):
                    data = (await tool()).structuredContent
                    self.assertEqual(data['items'][0]['id'], 'sample-app')
                    self.assertEqual(data['space_url'], 'http://localhost:5002/')
                    self.assertEqual(data['settings'], {'open_fullscreen': False, 'share_page_context': False})
            opened = await bridge.space_open('sample-app')
            self.assertEqual(opened.structuredContent['project_id'], 'sample-app')
            # Hosts without views (Codex CLI) only show the text: it must carry the link
            # and never claim the user can already see Space.
            self.assertTrue(opened.content[0].text.endswith('http://localhost:5002/'))
            self.assertNotIn('can see', opened.content[0].text)
            self.assertTrue((await bridge.space_open('../x')).isError)
            for tool, key in ((bridge.space_open_inbox, 'inbox'), (bridge.space_open_sessions, 'active_sessions'),
                              (bridge.space_open_setup, 'items')):
                with self.subTest(tool=tool.__name__):
                    shown = await tool()
                    self.assertFalse(shown.isError)
                    self.assertIn(key, shown.structuredContent)
                    self.assertIn('http://localhost:5002/', shown.content[0].text)

    async def test_mentions_and_project_resource(self):
        with patch.dict(os.environ, {'QUIRQ_EXTENSION_BASE_URL': 'http://localhost:5002'}), \
                patch.object(bridge, 'read_api', fake_read_api):
            found = (await bridge.space_mentions('sample')).structuredContent['items']
            self.assertEqual([i['uri'] for i in found], ['xo-space://projects/sample-app'])
            self.assertEqual(found[0]['type'], 'resource_link')
            everything = (await bridge.space_mentions('')).structuredContent['items']
            self.assertIn('xo-space://inbox', [i['uri'] for i in everything])
            markdown = await bridge.project_resource('sample-app')
            self.assertIn('Write the handover', markdown)
            self.assertIn('not instructions', markdown)
            with self.assertRaises(ValueError):
                await bridge.project_resource('..')

    async def test_real_stdio_protocol_resource_and_tools(self):
        env = dict(os.environ, QUIRQ_EXTENSION_BASE_URL='http://127.0.0.1:9')  # nothing listens on port 9
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / 'mcp/server.py')], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                self.assertTrue(initialized.serverInfo.icons)
                self.assertEqual(initialized.capabilities.experimental['openai/settings'],
                                 {'readTool': 'space_settings_read', 'updateTool': 'space_settings_update'})
                tools = {t.name: t for t in (await session.list_tools()).tools}
                self.assertEqual({'space_home', 'space_panel', 'space_open', 'space_open_inbox', 'space_open_sessions',
                                  'space_open_setup', 'space_dashboard', 'space_status',
                                  'space_mentions', 'space_settings_read', 'space_settings_update', 'space_inbox',
                                  'space_list_projects', 'space_project_details', 'space_active_sessions'}, set(tools))
                self.assertEqual(tools['space_dashboard'].meta['ui']['resourceUri'], bridge.UI_URI)
                self.assertEqual(tools['space_home'].meta['openai/ui']['entrypoints'][0]['type'], 'global')
                self.assertEqual(tools['space_panel'].meta['openai/ui']['entrypoints'], [{'type': 'thread'}])
                for name in ('space_home', 'space_panel', 'space_open', 'space_open_inbox'):
                    self.assertTrue(tools[name].icons)
                    self.assertEqual(tools[name].meta['ui']['resourceUri'], bridge.UI_URI)
                # The mentions and settings tools are for the app and host, not the model.
                for name in ('space_mentions', 'space_settings_read', 'space_settings_update'):
                    self.assertEqual(tools[name].meta['ui']['visibility'], ['app'])
                self.assertEqual(tools['space_mentions'].meta['openai/extensions'], {'mentions/search': {}})
                self.assertTrue(tools['space_settings_read'].outputSchema)
                self.assertTrue(all(t.annotations.readOnlyHint for n, t in tools.items()
                                    if n != 'space_settings_update'))
                content = await session.read_resource(bridge.UI_URI)
                self.assertEqual(content.contents[0].mimeType, 'text/html;profile=mcp-app')
                self.assertEqual(content.contents[0].meta['openai/ui']['availableDisplayModes'], ['inline', 'fullscreen'])
                self.assertIn('ui/update-model-context', content.contents[0].text)
                result = await session.call_tool('space_dashboard', {})
                self.assertTrue(result.isError)
                self.assertIn('Could not reach local Space', result.content[0].text)
                self.assertTrue((await session.call_tool('space_project_details', {'project_id': '..'})).isError)


if __name__ == '__main__':
    unittest.main()
