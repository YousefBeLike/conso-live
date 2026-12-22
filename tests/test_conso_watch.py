"""Run: python3 -m unittest discover tests"""
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error

SCRIPT = os.path.join(os.path.dirname(__file__), '..', 'scripts', 'conso-watch.py')


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))


class Watch(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('watch', SCRIPT)
        self.w = w = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(w)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        w.PROJECTS = os.path.join(self.root, 'projects')
        w.CACHE_DIR = self.root
        w.CACHE, w.LOCK, w.ENGINE = (os.path.join(self.root, n) for n in ('limits.json', 'limits.lock', 'engine.json'))
        w.DATA_DIR = self.root
        w.LEDGER, w.LEDGER_LOCK = (os.path.join(self.root, n) for n in ('ledger.json', 'ledger.lock'))
        w.CREDENTIALS = os.path.join(self.root, 'credentials.json')
        w.save(w.CREDENTIALS, {'claudeAiOauth': {'accessToken': 'test'}})
        self.lines = []
        w.emit = self.lines.append
        self.calls = 0
        self.answer = {}
        w.urllib.request.urlopen = self.endpoint
        # Mid-window, on a whole minute as the account's resets are.
        self.now = time.time()
        self.resets = round(self.now / 60) * 60 + 2 * 3600

    def endpoint(self, _request, timeout):
        self.calls += 1
        if isinstance(self.answer, int):
            raise urllib.error.HTTPError('', self.answer, '', {}, None)
        return io.BytesIO(json.dumps(self.answer).encode())

    def write(self, path, at, message, tokens, model='claude-opus-5'):
        path = os.path.join(self.w.PROJECTS, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'a') as f:
            f.write(json.dumps({'timestamp': iso(at), 'message': {
                'id': message, 'model': model, 'usage': {'input_tokens': tokens, 'output_tokens': 10}}}) + '\n')

    def watcher(self, session=None):
        local = self.w.Local(session)
        local.read()
        return local, self.w.Account(local)

    def engine(self, at, percent, resets=None):
        self.w.save(self.w.ENGINE, {'at': at, 'limits': [
            {'kind': 'five_hour', 'percentUsed': percent, 'resetsAt': iso(resets or self.resets)}]})

    def last(self, kind):
        return [line for line in self.lines if line['t'] == kind][-1]

    def test_a_discussion_counts_from_its_first_response(self):
        self.write('p/S.jsonl', self.now - 30 * 86400, 'a', 1000)
        self.write('p/S.jsonl', self.now, 'b', 2000)
        self.write('p/S.jsonl', self.now, 'b', 2000)  # a second block of the same response
        self.write('p/S/subagents/x.jsonl', self.now, 'c', 300)
        self.write('p/other.jsonl', self.now, 'd', 9999)
        reading = self.watcher('S')[0].tally.reading()
        self.assertEqual((reading['input'], reading['requests']), (3300, 3))

    def saved(self, path, dollars, tokens, session='S'):
        """The figure Claude Code writes in a transcript as it closes."""
        with open(os.path.join(self.w.PROJECTS, path), 'a') as f:
            f.write(json.dumps({'type': 'cost-state', 'sessionId': session, 'totalCostUSD': dollars, 'modelUsage': {
                'claude-opus-5': {'inputTokens': tokens, 'costUSD': dollars}}}, separators=(',', ':')) + '\n')

    def test_a_cost_is_the_list_price_of_each_kind_of_token(self):
        usage = {'input_tokens': 10**6, 'output_tokens': 10**6, 'cache_read_input_tokens': 10**6,
                 'cache_creation_input_tokens': 2 * 10**6, 'cache_creation': {'ephemeral_1h_input_tokens': 10**6}}
        cost = self.w.Response('a', 0, 'S', 'claude-opus-5-6[1m]', usage).cost()
        self.assertAlmostEqual(cost, 4 + 20 + 0.2 + 5 + 8)

    def test_the_better_of_two_counts_is_kept(self):
        self.write('p/S.jsonl', self.now - 900, 'a', 990)
        self.saved('p/S.jsonl', 1.0, 5000)      # it saw calls the transcript lacks
        self.write('p/S.jsonl', self.now - 600, 'b', 1990)  # then crashed: b was never saved
        self.write('p/S.jsonl', self.now - 300, 'c', 90)
        self.saved('p/S.jsonl', 1.1, 5100)
        reading = self.watcher('S')[0].tally.reading()
        self.assertEqual(reading['input'], 5000 + 2080)
        self.assertEqual(reading['baseCost'], 1.1)

    def test_the_ledger_outlives_the_transcripts(self):
        self.write('p/S.jsonl', self.now - 30 * 86400, 'a', 990)
        self.write('p/S.jsonl', self.now, 'b', 1990)
        self.w.Ledger(self.watcher()[0]).step()
        self.assertEqual(self.last('all')['tokens'], 3000)
        os.remove(os.path.join(self.w.PROJECTS, 'p/S.jsonl'))
        local = self.watcher('S')[0]
        self.assertEqual((local.tally.reading()['input'], local.tally.reading()['requests']), (2980, 2))
        self.lines.clear()
        self.w.Ledger(local).step()
        self.assertEqual((self.last('all')['tokens'], self.last('all')['today'][0]), (3000, 2000))
        self.write('p/S.jsonl', self.now, 'c', 490)  # taken up again: added to what was kept
        self.w.Ledger(local).step()
        self.assertEqual(self.last('all')['tokens'], 3500)

    def test_a_ledger_that_cannot_be_read_is_set_aside(self):
        with open(self.w.LEDGER, 'w') as f:
            f.write('{"sess')
        self.write('p/S.jsonl', self.now, 'a', 990)
        self.w.Ledger(self.watcher()[0]).step()
        self.assertEqual(self.last('all')['tokens'], 1000)
        self.assertTrue([n for n in os.listdir(self.root) if n.endswith('.broken')])

    def test_a_compaction_beside_the_transcript_counts(self):
        self.write('p/S.jsonl', self.now, 'a', 990)
        path = os.path.join(self.w.PROJECTS, 'p/S/subagents/model-calls')
        os.makedirs(path)
        with open(os.path.join(path, 'calls.jsonl.record'), 'w') as f:
            for call in ({'sent': {'model': 'claude-opus-5'}}, {'came': {'requestId': 'r', 'usage': {'input_tokens': 500}}}):
                f.write(json.dumps({'timestamp': iso(self.now), 'sessionId': 'S',
                                    'attachment': {'type': 'model_call', **call}}) + '\n')
        local = self.watcher('S')[0]
        self.assertEqual(local.tally.reading()['input'], 1490)
        self.assertEqual(sum(e[1] for e in local.events), 1500)

    def test_what_left_the_week_is_not_kept(self):
        self.write('p/S.jsonl', self.now - 8 * 86400, 'a', 1000)
        self.write('p/S.jsonl', self.now, 'b', 2000)
        self.assertEqual(len(self.watcher()[0].events), 1)

    def test_a_line_read_in_two_pieces_counts_once(self):
        self.write('p/S.jsonl', self.now, 'a', 1000)
        path = os.path.join(self.w.PROJECTS, 'p/S.jsonl')
        with open(path) as f:
            whole = f.read()
        with open(path, 'w') as f:
            f.write(whole[:40])
        local = self.w.Local('S')
        local.read()
        with open(path, 'a') as f:
            f.write(whole[40:])
        local.read()
        self.assertEqual(local.tally.reading()['input'], 1000)

    def test_a_window_is_weighed_at_the_time_of_its_reading(self):
        self.write('p/S.jsonl', self.now - 3600, 'a', 990)
        self.write('p/S.jsonl', self.now, 'b', 50000)
        account = self.watcher()[1]
        account.show({'at': self.now - 1800, 'limits': [
            {'kind': 'five_hour', 'percentUsed': 10, 'resetsAt': iso(self.resets)}]})
        self.assertEqual(self.last('calib')['five_hour'], [100, 10])

    def test_the_engine_spares_the_endpoint(self):
        self.w.save(self.w.CACHE, {'at': self.now - 60, 'polled_at': self.now - 60, 'limits': [
            {'kind': 'weekly_model_fable', 'percentUsed': 60, 'label': 'Semaine Fable'}]})
        self.engine(self.now, 46.5)
        self.watcher()[1].step()
        self.assertEqual(self.calls, 0)
        self.assertEqual({k['kind']: k['percentUsed'] for k in self.last('account')['limits']},
                         {'weekly_model_fable': 60, 'five_hour': 46.5})

    def test_a_refused_endpoint_leaves_the_engine_s_reading(self):
        self.answer = 429
        self.engine(self.now, 20)
        account = self.watcher()[1]
        account.step()
        account.step()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.last('account')['limits'][0]['percentUsed'], 20)

    def test_two_watchers_ask_once(self):
        self.answer = {'five_hour': {'utilization': 10, 'resets_at': iso(self.resets)}}
        for _ in range(2):
            self.watcher()[1].step()
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.lines), 2)

    def test_a_reset_asks_again_at_once(self):
        cache = {'at': self.now - 60, 'polled_at': self.now - 60, 'limits': [
            {'kind': 'five_hour', 'percentUsed': 90, 'resetsAt': iso(self.now - 10)}]}
        self.assertTrue(self.w.is_due(cache, self.now))
        cache['limits'][0]['resetsAt'] = iso(self.resets)
        self.assertFalse(self.w.is_due(cache, self.now))

    def test_one_model_s_week_is_read(self):
        limits = self.w.limits_of({'five_hour': None, 'limits': [
            {'kind': 'weekly_scoped', 'percent': 55, 'resets_at': iso(self.resets),
             'scope': {'model': {'display_name': 'Fable'}}}, {'kind': 'session', 'percent': 8}]})
        self.assertEqual([(k['kind'], k['label']) for k in limits], [('weekly_model_fable', 'Semaine Fable')])
        self.assertTrue(self.w.counts('weekly_model_fable', 'claude-fable-5'))
        self.assertFalse(self.w.counts('weekly_model_fable', 'claude-opus-5'))

    def test_rounding_is_no_reset(self):
        def five(percent, resets):
            return [{'kind': 'five_hour', 'percentUsed': percent, 'resetsAt': iso(resets)}]
        cache = self.w.fold({}, self.now - 400, five(7.6, self.resets), False)
        cache = self.w.fold(cache, self.now, five(7, self.resets + 1), True)
        self.assertEqual(len(cache['history']), 2)
        cache = self.w.fold(cache, self.now + 60, five(8, self.resets + 5 * 3600), True)
        self.assertEqual(len(cache['history']), 1)

    def test_a_window_rolls_at_its_reset(self):
        self.write('p/S.jsonl', self.now - 3600, 'a', 990)
        local = self.watcher()[0]
        local.open_window('five_hour', self.now - 5 * 3600 - 10)
        self.assertEqual(local.windows['five_hour'][0], 1000)
        local.roll(self.now)
        self.assertEqual(local.windows['five_hour'][0], 0)


if __name__ == '__main__':
    unittest.main()
