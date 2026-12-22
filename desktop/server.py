"""MCP server of the Claude Desktop extension: the live widget in a chat.

`conso` shows the widget in the discussion; the widget then calls
`conso_reading`, which the model never sees, for its figures. They come from
conso-watch.py, the plugin's own watcher, so both show the same numbers.

It reads nothing until a widget asks, and rests once none has for a minute:
Claude Desktop keeps the server running all day.
"""

import importlib.util
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
UI = 'ui://conso-live/widget.html'
UI_MIME = 'text/html;profile=mcp-app'
VERSION = '0.9.0'
PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
REST = 60.0           # seconds without a request before the readings pause
FIRST = 8.0           # seconds the first request waits for the week to be read
TRUSTED_PERCENT = 5   # as the plugin: under this, a window weighs its limit badly


def load_watch():
    path = os.path.join(HERE, 'conso-watch.py')
    if not os.path.exists(path):  # run from the repository
        path = os.path.join(HERE, '..', 'scripts', 'conso-watch.py')
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location('conso_watch', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Readings:
    """The watcher's lines, folded into the one state a widget draws."""

    def __init__(self, watch):
        self.watch = watch
        self.lock = threading.Lock()
        self.state = {}
        self.weights = {}  # window -> (tokens per percent, percent it was weighed at)
        self.asked = 0.0
        self.is_running = False
        self.is_first = threading.Event()
        watch.emit = self.take

    def take(self, line):
        with self.lock:
            kind = line.pop('t')
            if kind == 'calib':
                for window, (per_percent, percent) in line.items():
                    prior = self.weights.get(window)
                    if not prior or percent >= TRUSTED_PERCENT or percent >= prior[1]:
                        self.weights[window] = (per_percent, percent)
            else:
                self.state[kind] = {**self.state.get(kind, {}), **line}

    def ask(self):
        with self.lock:
            self.asked = time.time()
            if not self.is_running:
                self.is_running = True
                threading.Thread(target=self.run, daemon=True).start()
        self.is_first.wait(FIRST)
        return self.reading(time.time())

    def run(self):
        watch = self.watch
        try:
            os.makedirs(watch.CACHE_DIR, exist_ok=True)
        except OSError:
            pass
        # Afresh each time: after a rest the transcripts have moved on.
        local = watch.Local()
        account = watch.Account(local)
        ledger = watch.Ledger(local)
        checked = kept = 0.0
        while True:
            now = time.time()
            with self.lock:
                if now - self.asked > REST:
                    self.is_running = False
                    self.is_first.clear()
                    return
            try:
                local.read()
                if now - checked >= watch.CHECK:
                    checked = now
                    account.step()
                self.take(local.reading())
            except Exception as error:  # a bad file must not end the readings
                self.take({'t': 'account', 'error': type(error).__name__})
            self.is_first.set()
            if now - kept >= watch.KEEP:
                kept = now
                try:
                    os.makedirs(watch.DATA_DIR, exist_ok=True)
                    ledger.step()
                except Exception:  # the limits do without the ledger
                    pass
            time.sleep(0.2)

    def reading(self, now):
        with self.lock:
            local = dict(self.state.get('local', {}))
            account = dict(self.state.get('account', {}))
            weights = dict(self.weights)
        limits = []
        for limit in account.get('limits') or []:
            resets = self.watch.stamp(limit.get('resetsAt'))
            is_reset = bool(resets) and resets <= now
            percent = 0 if is_reset else limit['percentUsed']
            shown = {'kind': limit['kind'], 'label': limit.get('label'), 'percent': percent,
                     'resetsAt': None if is_reset or not resets else resets}
            weight = weights.get(limit['kind'])
            if weight:
                here = (local.get('windows') or {}).get(limit['kind'], {}).get('total', 0)
                capacity = weight[0] * 100
                # This machine's count is live where the percent is minutes old.
                used = max(weight[0] * percent, here)
                shown.update(used=used, capacity=capacity, left=max(0, capacity - used))
            limits.append(shown)
        five = weights.get('five_hour')
        slope = account.get('pct_per_min')
        rate = max(slope * five[0] / 60, account.get('local_rate') or 0) if five and slope is not None else None
        return {'now': now, 'at': account.get('at'), 'error': account.get('error'), 'limits': limits,
                'windows': local.get('windows') or {}, 'rate': local.get('total') or 0,
                'sessions': local.get('sessions') or 0, 'accountRate': rate}


NAMES = {'five_hour': 'Fenêtre de 5 h', 'seven_day': 'Semaine'}


def in_words(reading):
    lines = ['Le widget est affiché dans la discussion et se met à jour seul : inutile de répéter ses chiffres.']
    for limit in reading['limits']:
        name = limit['label'] or NAMES.get(limit['kind'], limit['kind'])
        text = '%s : %g %% utilisés' % (name, round(limit['percent'], 1))
        if 'left' in limit:
            text += ', environ %d tokens restants (estimation)' % limit['left']
        lines.append(text)
    if not reading['limits']:
        lines.append("Limites pas encore connues : elles arrivent avec la prochaine réponse de Claude Code.")
    elif reading['at']:
        lines.append('Limites relevées il y a %d min.' % ((reading['now'] - reading['at']) / 60))
    return '\n'.join(lines)


READ_ONLY = {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}
NO_INPUT = {'type': 'object', 'properties': {}, 'additionalProperties': False}
TOOLS = [
    {'name': 'conso', 'title': 'Conso live', 'inputSchema': NO_INPUT, 'annotations': READ_ONLY,
     'description': "Affiche dans la discussion un widget qui suit en direct la consommation Claude de "
                    "l'utilisateur : limites d'abonnement de 5 h et de la semaine, en pourcentage et en tokens. "
                    "À utiliser quand il demande sa conso, ses limites, son usage ou combien de tokens il lui reste.",
     '_meta': {'ui': {'resourceUri': UI}, 'ui/resourceUri': UI}},
    {'name': 'conso_reading', 'title': 'Conso live : relevé', 'inputSchema': NO_INPUT, 'annotations': READ_ONLY,
     'description': 'Le relevé que le widget lit pour se mettre à jour.',
     '_meta': {'ui': {'resourceUri': UI, 'visibility': ['app']}}},
]


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def answer(method, params, readings):
    if method == 'initialize':
        asked = params.get('protocolVersion')
        return {'protocolVersion': asked if asked in PROTOCOLS else PROTOCOLS[0],
                'capabilities': {'tools': {}, 'resources': {}},
                'serverInfo': {'name': 'conso-live', 'title': 'Conso live', 'version': VERSION}}
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': TOOLS}
    if method == 'resources/list':
        return {'resources': [{'uri': UI, 'name': 'Conso live', 'mimeType': UI_MIME}]}
    if method == 'resources/templates/list':
        return {'resourceTemplates': []}
    if method == 'resources/read':
        if params.get('uri') != UI:
            raise Refused(-32002, 'Resource not found')
        with open(os.path.join(HERE, 'widget.html'), encoding='utf-8') as f:
            page = f.read()
        return {'contents': [{'uri': UI, 'mimeType': UI_MIME, 'text': page,
                              '_meta': {'ui': {'prefersBorder': False}}}]}
    if method == 'tools/call':
        name = params.get('name')
        if name not in ('conso', 'conso_reading'):
            raise Refused(-32602, 'Unknown tool')
        reading = readings.ask()
        text = in_words(reading) if name == 'conso' else 'ok'
        return {'content': [{'type': 'text', 'text': text}], 'structuredContent': reading}
    raise Refused(-32601, 'Method not found')


def main():
    out = sys.stdout
    # Nothing but the protocol may reach stdout.
    sys.stdout = sys.stderr
    writing = threading.Lock()
    readings = Readings(load_watch())

    def reply(message):
        with writing:
            out.write(json.dumps(message) + '\n')
            out.flush()

    def serve(message):
        reached = {'jsonrpc': '2.0', 'id': message['id']}
        try:
            reached['result'] = answer(message['method'], message.get('params') or {}, readings)
        except Refused as error:
            reached['error'] = {'code': error.code, 'message': str(error)}
        except Exception as error:
            reached['error'] = {'code': -32603, 'message': type(error).__name__}
        try:
            reply(reached)
        except (BrokenPipeError, ValueError):
            os._exit(0)

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        # Notifications and answers want no reply.
        if not isinstance(message, dict) or 'method' not in message or 'id' not in message:
            continue
        if message['method'] == 'tools/call':  # the first one waits for the transcripts
            threading.Thread(target=serve, args=(message,), daemon=True).start()
        else:
            serve(message)


if __name__ == '__main__':
    main()
