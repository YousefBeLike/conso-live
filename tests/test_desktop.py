"""Run: python3 -m unittest discover tests"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

SERVER = os.path.join(os.path.dirname(__file__), '..', 'desktop', 'server.py')


class Desktop(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        now = time.time()
        cache = os.path.join(home.name, '.cache', 'conso-live')
        os.makedirs(cache)

        def iso(t):
            return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))
        with open(os.path.join(cache, 'limits.json'), 'w') as f:
            json.dump({'at': now, 'polled_at': now, 'limits': [
                {'kind': 'five_hour', 'percentUsed': 10, 'resetsAt': iso(now + 3600)},
                {'kind': 'seven_day', 'percentUsed': 90, 'resetsAt': iso(now - 60)}]}, f)
        project = os.path.join(home.name, '.claude', 'projects', 'p')
        os.makedirs(project)
        with open(os.path.join(project, 'S.jsonl'), 'w') as f:
            f.write(json.dumps({'timestamp': iso(now - 60), 'message': {
                'id': 'a', 'model': 'claude-opus-5', 'usage': {'input_tokens': 900, 'output_tokens': 100}}}) + '\n')
        env = {k: v for k, v in os.environ.items() if k not in ('CLAUDE_CONFIG_DIR', 'XDG_CACHE_HOME', 'XDG_DATA_HOME')}
        self.server = subprocess.Popen([sys.executable, '-I', SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       text=True, env=dict(env, HOME=home.name))
        self.addCleanup(self.server.stdout.close)
        self.addCleanup(self.server.wait)
        self.addCleanup(self.server.stdin.close)

    def ask(self, method, **params):
        self.server.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) + '\n')
        self.server.stdin.flush()
        return json.loads(self.server.stdout.readline())

    def test_the_widget_is_tied_to_its_tool(self):
        self.assertEqual(self.ask('initialize', protocolVersion='2025-06-18')['result']['protocolVersion'], '2025-06-18')
        shown, polled = self.ask('tools/list')['result']['tools']
        uri = shown['_meta']['ui']['resourceUri']
        self.assertEqual(polled['_meta']['ui']['visibility'], ['app'])
        page = self.ask('resources/read', uri=uri)['result']['contents'][0]
        self.assertEqual((page['uri'], page['mimeType']), (uri, 'text/html;profile=mcp-app'))

    def test_a_reading_weighs_the_limits(self):
        limits = {k['kind']: k for k in self.ask('tools/call', name='conso')['result']['structuredContent']['limits']}
        five = limits['five_hour']
        self.assertEqual((five['percent'], five['used'], five['capacity'], five['left']), (10, 1000, 10000, 9000))
        self.assertEqual((limits['seven_day']['percent'], limits['seven_day']['resetsAt']), (0, None))

    def test_what_it_does_not_know_is_refused(self):
        self.assertEqual(self.ask('tools/call', name='other')['error']['code'], -32602)
        self.assertEqual(self.ask('prompts/list')['error']['code'], -32601)


if __name__ == '__main__':
    unittest.main()
