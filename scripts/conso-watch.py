"""Watches the account's token use and prints one JSON line per reading.

Four sources:
- local: the transcripts every Claude Code session on this machine writes
  under <config>/projects, tailed as they grow, for the exact token counts of
  each response; the last seven days are read once at start, so the limits
  can be weighed in tokens at once;
- ledger: what every discussion used since it began, kept in a file of the data
  folder, so it outlives the application and Claude Code's own clean-up of old
  transcripts;
- engine: the five-hour and weekly percentages Claude Code gets with every
  response, which each session's module writes to a file of the cache folder;
- account: the subscription's usage endpoint on api.anthropic.com, read when
  no session has answered for five minutes, and twice an hour for the limits
  the engine leaves out (one model's week).

Every session runs its own watcher, but they share one reading of the limits,
its recent history and any back-off through a cache file, so ten open
sessions cost the endpoint what one does.

Usage: conso-watch.py [--session <id>]

Lines printed:
  {"t": "hello", "engine": path the module writes the engine's limits to}
  {"t": "session", "id", "input", "output", "cacheRead", "cacheWrite",
   "requests", "since", "closedCost", "openCost", "baseCost"}: the whole
   discussion since it began, its subagents included; the costs are those up to
   Claude Code's last saved figure, since then, and that figure itself
  {"t": "all", "tokens", "cost", "since", "discussions", "today": [tokens,
   cost], "month": [tokens, cost]}: every discussion of this machine
  {"t": "local", "total": tok/s, "output": tok/s, "sessions": n,
   "windows": {"<window>": {"total": tokens, "output": tokens}, ...}}
  {"t": "account", "limits": [{"kind", "percentUsed", "resetsAt", "label"}],
   "at": when read, "pct_per_min": slope | null, "local_rate": tok/s | null,
   "error": why the endpoint's last answer failed | null}
  {"t": "calib", "<window>": [tokens per percent, percent it was weighed at], ...}

A window's tokens are this machine's since the window opened, counting only
the window's model where it is one model's. When a window's reset time
passes, its count starts again from zero at once, and the account is read
again a few seconds later.
"""

import datetime
import fcntl
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

CONFIG = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
PROJECTS = os.path.join(CONFIG, 'projects')
CREDENTIALS = os.path.join(CONFIG, '.credentials.json')
USAGE_URL = 'https://api.anthropic.com/api/oauth/usage'
CACHE_DIR = os.path.join(os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache'), 'conso-live')
CACHE = os.path.join(CACHE_DIR, 'limits.json')
LOCK = os.path.join(CACHE_DIR, 'limits.lock')
DATA_DIR = os.path.join(os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share'), 'conso-live')
LEDGER = os.path.join(DATA_DIR, 'ledger.json')
LEDGER_LOCK = os.path.join(DATA_DIR, 'ledger.lock')
ENGINE = os.path.join(CACHE_DIR, 'engine.json')

TICK = 0.1            # seconds between local readings: 10 per second
RESCAN = 2.0          # seconds between looks for new transcript files
QUIET = 3600.0        # a file unchanged this long is checked at rescans only
HISTORY = 7 * 86400   # seconds of responses kept, the longest window
TAU = 15.0            # seconds the local rate takes to fall to a third
FRESH = 30.0          # a response newer than this moves the rate
IDLE = 20.0           # with no response for this long, the rate falls fast
IDLE_TAU = 2.0
STEADY = 0.25          # seconds between lines that only move the rate
PRUNE = 60.0           # seconds between clean-ups of what left the history
KEEP = 60.0            # seconds between savings of the ledger
ACTIVE = 45.0         # a session whose transcript grew this recently is active
POLL = 300.0          # seconds the limits stand before the endpoint is asked
POLL_EXTRA = 1800.0   # seconds between readings of what only the endpoint has
CHECK = 2.0           # seconds between looks at the shared reading
AFTER_RESET = 5.0     # seconds after a reset before the account is read again
MAX_BACKOFF = 3600.0
SLOPE_SPAN = 300.0    # seconds of account readings a slope needs at least
SLOPE_KEEP = 900.0    # seconds of account readings kept
SLOPE_STEP = 30.0     # seconds between the readings kept
# Length of each window, and the model names it counts (None: every model).
WINDOWS = {
    'five_hour': (5 * 3600, None),
    'seven_day': (7 * 86400, None),
    'seven_day_opus': (7 * 86400, 'opus'),
    'seven_day_sonnet': (7 * 86400, 'sonnet'),
}
SCOPED = 'weekly_model_'  # one model's week, its name after
MIN_PERCENT = 1.0     # below this a window is too new to weigh


def window_of(kind):
    """A window's length and the model name it counts; None if not weighed."""
    if kind.startswith(SCOPED):
        return 7 * 86400, kind[len(SCOPED):]
    return WINDOWS.get(kind)


out = threading.Lock()


def emit(payload):
    with out:
        try:
            sys.stdout.write(json.dumps(payload) + '\n')
            sys.stdout.flush()
        except BrokenPipeError:
            os._exit(0)  # the session ended; from either thread


def stamp(text):
    try:
        return datetime.datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    except (AttributeError, ValueError):
        return None


def session_of(path):
    """The session a transcript belongs to: a subagent's is its parent's.

    A session run over SSH has a folder of its own, its subagents beside it.
    """
    parts = os.path.relpath(path, PROJECTS).split(os.sep)
    if parts[0].startswith('ssh-'):
        return parts[0][4:]
    return parts[1].split('.')[0] if len(parts) > 1 else path


# Dollars per million tokens, as Claude Code prices them: input, output, cache
# read. Writing the cache costs 1.25 times the input for five minutes, twice
# for an hour. The first name a model's starts with; the last ones are the
# families, for a model newer than this list.
PRICES = (
    ('claude-fable-5-2', (8, 40, 0.2)), ('claude-mythos-5-2', (8, 40, 0.2)),
    ('claude-fable-5-1', (10, 50, 0.25)), ('claude-mythos-5-1', (10, 50, 0.25)),
    ('claude-fable-5', (10, 50, 1)), ('claude-mythos-5', (10, 50, 1)),
    ('claude-opus-5-6', (4, 20, 0.2)), ('claude-opus-5-5', (4, 20, 0.2)),
    ('claude-opus-5', (5, 25, 0.5)), ('claude-opus-4', (5, 25, 0.5)),
    ('claude-sonnet-5-6', (2, 10, 0.1)), ('claude-sonnet-5-5', (2, 10, 0.1)),
    ('claude-sonnet-5', (2, 10, 0.2)), ('claude-sonnet-4', (3, 15, 0.3)),
    ('claude-haiku-5-5', (0.1, 0.5, 0.01)), ('claude-haiku-4-5', (1, 5, 0.1)),
    ('claude-fable', (8, 40, 0.2)), ('claude-opus', (4, 20, 0.2)),
    ('claude-sonnet', (2, 10, 0.1)), ('claude-haiku', (0.1, 0.5, 0.01)),
)
WEB_SEARCH = 0.01     # dollars a search
LONG_PROMPT = 100000  # tokens past which Claude Haiku 5.5 costs five times more


def plain(model):
    """A model's name without its context size or its date."""
    return re.sub(r'(\[[^]]*\]|-20\d{6})', '', model or '')


class Response:
    """One line of a transcript that reports what a response used."""

    __slots__ = ('key', 'at', 'session', 'model', 'figures', 'searches', 'is_fast')

    def __init__(self, key, at, session, model, usage):
        self.key = key
        self.at = at
        self.session = session
        self.model = plain(model)
        written = int(usage.get('cache_creation_input_tokens') or 0)
        hour = int((usage.get('cache_creation') or {}).get('ephemeral_1h_input_tokens') or 0)
        self.figures = (int(usage.get('input_tokens') or 0), int(usage.get('output_tokens') or 0),
                        int(usage.get('cache_read_input_tokens') or 0), max(0, written - hour), hour)
        self.searches = int((usage.get('server_tool_use') or {}).get('web_search_requests') or 0)
        self.is_fast = usage.get('speed') == 'fast'

    def cost(self):
        price = next((p for name, p in PRICES if self.model.startswith(name)), None)
        if not price:
            return 0.0
        entry, output, read, minutes, hour = self.figures
        dollars = (entry * price[0] + output * price[1] + read * price[2]
                   + minutes * price[0] * 1.25 + hour * price[0] * 2) / 1e6
        if self.is_fast:
            dollars *= 2
        if self.model.startswith('claude-haiku-5-5') and entry + read + minutes + hour > LONG_PROMPT:
            dollars *= 5
        return dollars + self.searches * WEB_SEARCH


def response_of(line, asked):
    """The response a transcript's line reports, or None.

    Compactions and web calls are not in the transcript but in a record beside
    it, the model asked on one line and the use on the next: `asked` holds it.
    """
    if b'"usage"' not in line and b'"model_call"' not in line:
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    at = stamp(entry.get('timestamp'))
    call = entry.get('attachment')
    if isinstance(call, dict) and call.get('type') == 'model_call':
        if isinstance(call.get('sent'), dict):
            asked['model'] = call['sent'].get('model')
        came = call.get('came')
        if not isinstance(came, dict) or not isinstance(came.get('usage'), dict):
            return None
        return Response(came.get('requestId') or entry.get('uuid'), at, entry.get('sessionId'), asked.get('model'), came['usage'])
    message = entry.get('message')
    if not isinstance(message, dict) or not isinstance(message.get('usage'), dict):
        return None
    return Response(message.get('id') or entry.get('requestId') or entry.get('uuid'), at, entry.get('sessionId'),
                    str(message.get('model') or ''), message['usage'])


def whole_lines(path, offset):
    """The complete lines a file gained, each with the offset after it."""
    with open(path, 'rb') as f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b'\n'):
                return
            offset += len(line)
            yield line, offset


def add(target, key, figures):
    row = target.setdefault(key, [0] * len(figures))
    for i, value in enumerate(figures):
        row[i] += value


class Tally:
    """What one discussion used since it began, from two incomplete accounts.

    The transcripts lack the subagents whose own were not kept on this machine;
    the figure Claude Code saves as it closes lacks what came before a crash.
    Between two saved figures, whichever counted more is right.
    """

    STATE = b'{"type":"cost-state"'
    TIME = re.compile(rb'"timestamp":"([^"]+)"')

    def __init__(self, session, state=None):
        self.session = session
        self.state = state or {
            'offsets': {}, 'recent': {}, 'open': {}, 'closed': {}, 'base': {}, 'days': {}, 'extras': [],
            'requests': 0, 'since': None, 'until': 0, 'mark': 0, 'first': None, 'head': None}
        self.asked = {}

    def update(self, paths):
        """Takes in what the discussion's files gained; whether there was any."""
        state = self.state
        news = []
        for path in paths:
            name = os.path.relpath(path, PROJECTS)
            offset = state['offsets'].get(name, 0)
            try:
                size = os.stat(path).st_size
                if size == offset:
                    continue
                if size < offset:  # rewritten: what was counted stays counted
                    offset = 0
                at = state['until']
                last = []
                for line, offset in whole_lines(path, offset):
                    if line.startswith(self.STATE):
                        times = [stamp(t.decode()) for text in last for t in self.TIME.findall(text)[-1:]]
                        at = max([at] + [t for t in times if t])
                        news.append((at, len(news), None, json.loads(line)))
                        last = []
                        continue
                    last = last[-7:] + [line]
                    found = response_of(line, self.asked)
                    if found:
                        at = found.at = found.at or at
                        news.append((at, len(news), found, None))
            except (OSError, ValueError):
                continue
            state['offsets'][name] = offset
        for at, _order, found, saved in sorted(news, key=lambda n: n[:2]):
            if found:
                self.take(found)
            else:
                self.close(at, saved)
            state['until'] = max(state['until'], at)
        return bool(news)

    def take(self, found):
        # A discussion begun from another one carries its history: not its own.
        if found.session and found.session != self.session:
            return
        state = self.state
        cost = found.cost()
        figures = found.figures[:3] + (found.figures[3] + found.figures[4],)
        before = state['recent'].pop(found.key, None)
        if before is None and sum(figures) > 0:
            state['requests'] += 1
            state['since'] = min(state['since'] or found.at, found.at)
            state['first'] = state['first'] or found.key
        after = [max(a, b) for a, b in zip(before or [0] * 5, figures + (cost,))]
        state['recent'][found.key] = after
        while len(state['recent']) > 300:
            del state['recent'][next(iter(state['recent']))]
        delta = [a - b for a, b in zip(after, before or [0] * 5)]
        if sum(delta) > 0:
            add(state['open'], found.model, delta)
            self.dated(found.at, sum(delta[:4]), delta[4])

    def dated(self, at, tokens, cost):
        add(self.state['days'], time.strftime('%Y-%m-%d', time.localtime(at)), [tokens, cost])

    def close(self, at, saved):
        """Claude Code saved its own figure: the better of the two is kept."""
        state = self.state
        engine = {}
        for model, use in (saved.get('modelUsage') or {}).items():
            add(engine, plain(model), [int(use.get(k) or 0) for k in (
                'inputTokens', 'outputTokens', 'cacheReadInputTokens', 'cacheCreationInputTokens')] + [use.get('costUSD') or 0])
        base, state['base'] = state['base'], engine
        mark, state['mark'] = state['mark'], at
        if saved.get('sessionId') not in (None, self.session):
            return
        # A figure lower than the last one began again from nothing.
        if sum(sum(row[:4]) for row in engine.values()) < sum(sum(row[:4]) for row in base.values()):
            base = {}
        for model in set(engine) | set(state['open']):
            zero = [0] * 5
            logged = state['open'].get(model, zero)
            grown = [a - b for a, b in zip(engine.get(model, zero), base.get(model, zero))]
            best = [max(a, b) for a, b in zip(logged, grown)]
            add(state['closed'], model, best)
            missing = [a - b for a, b in zip(best, logged)]
            if sum(missing[:4]) > 0 or missing[4] > 0:
                self.dated(at, sum(missing[:4]), missing[4])
                state['extras'].append([mark or state['since'] or at, at, sum(missing[:4]), missing[1], model])
        state['open'] = {}
        if state['head'] is None:
            state['head'] = {'days': json.loads(json.dumps(state['days'])), 'extras': len(state['extras'])}

    def figures(self):
        """Input, output, cache read, cache written, dollars."""
        rows = list(self.state['closed'].values()) + list(self.state['open'].values())
        return [sum(row[i] for row in rows) for i in range(5)]

    def reading(self):
        entry, output, cache_read, cache_write, cost = self.figures()
        opened_cost = sum(row[4] for row in self.state['open'].values())
        return {'t': 'session', 'id': self.session, 'input': entry, 'output': output,
                'cacheRead': cache_read, 'cacheWrite': cache_write, 'requests': self.state['requests'],
                'since': self.state['since'], 'closedCost': cost - opened_cost, 'openCost': opened_cost,
                'baseCost': sum(row[4] for row in self.state['base'].values())}


class Ledger(threading.Thread):
    """Keeps every discussion's tally on disk; one watcher at a time writes it."""

    def __init__(self, local):
        super().__init__(daemon=True)
        self.local = local
        self.shown = None

    def run(self):
        while True:
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                self.step()
            except Exception:  # a full disk or a bad file must not end the thread
                pass
            time.sleep(KEEP)

    def step(self):
        with open(LEDGER_LOCK, 'w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                is_mine = True
            except BlockingIOError:
                is_mine = False
            sessions = kept_sessions()
            if is_mine and self.update(sessions):
                save(LEDGER, {'version': 1, 'sessions': sessions}, is_lasting=True)
        self.show(sessions)

    def update(self, sessions):
        files = {}
        for path in transcripts():
            files.setdefault(session_of(path), []).append(path)
        is_changed = False
        now = time.time()
        for session, paths in files.items():
            tally = Tally(session, sessions.get(session))
            if tally.update(paths):
                is_changed = True
                sessions[session] = tally.state
                tally.state['extras'] = [e for e in tally.state['extras'] if now - e[1] <= HISTORY]
                if now - tally.state['until'] > 86400:
                    tally.state['recent'] = {}
        return is_changed

    def show(self, sessions):
        days = {}
        extras = []
        since = None
        count = 0
        families = {}
        for state in sessions.values():
            if state['requests']:
                families.setdefault(state['first'], []).append(state)
        for family in families.values():
            # Copies of one discussion share its beginning: counted once.
            family.sort(key=lambda s: sum(d[0] for d in s['days'].values()), reverse=True)
            for i, state in enumerate(family):
                head = (state['head'] or {}) if i else {}
                for day, (tokens, cost) in state['days'].items():
                    before = (head.get('days') or {}).get(day, (0, 0))
                    add(days, day, [tokens - before[0], cost - before[1]])
                if not i:
                    extras += state['extras']
                count += 1
                since = min(since or state['since'], state['since'])
        self.local.extras = extras
        if not count:
            return
        today = time.strftime('%Y-%m-%d')
        month = time.strftime('%Y-%m-%d', time.localtime(time.time() - 29 * 86400))
        line = {'t': 'all', 'tokens': sum(d[0] for d in days.values()), 'cost': sum(d[1] for d in days.values()),
                'since': since, 'discussions': count, 'today': days.get(today, [0, 0]),
                'month': [sum(d[i] for day, d in days.items() if day >= month) for i in (0, 1)]}
        if line != self.shown:
            self.shown = line
            emit(dict(line))


def kept_sessions():
    """The ledger's discussions. One that cannot be read is set aside, never
    written over: it may be all that is left of transcripts since deleted."""
    try:
        with open(LEDGER) as f:
            return json.load(f)['sessions']
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError):
        os.replace(LEDGER, '%s.%d.broken' % (LEDGER, time.time()))
        return {}


def transcripts():
    for root, _dirs, files in os.walk(PROJECTS):
        for name in files:
            if name.endswith(('.jsonl', '.jsonl.record')):
                yield os.path.join(root, name)


def opened(resets, length):
    """When a window opened; its reset time jitters under a second."""
    return round((resets - length) / 60.0) * 60.0


class Local:
    def __init__(self, session=None):
        self.session = session
        # Taken up where the ledger left it: old transcripts may be gone.
        self.tally = Tally(session, (load(LEDGER).get('sessions') or {}).get(session)) if session else None
        self.own = []  # this session's files
        self.extras = []  # (from, to, total, output, model) no transcript has
        self.asked = {}
        self.lock = threading.Lock()
        self.offsets = {}
        self.changed = {}  # path -> when it last grew
        self.partial = {}
        # Counted so far per message id: a response is written once per block.
        self.seen = {}
        self.events = []  # (time, total, output, model), in no order
        self.starts = {}  # window -> when it opened
        self.windows = {}  # window -> [total, output] since it opened
        self.total_rate = 0.0
        self.output_rate = 0.0
        self.last_event = 0.0  # when the rate last took a response in
        self.ticked = time.time()
        self.scanned = 0.0
        self.pruned = time.time()
        self.is_ready = threading.Event()

    def scan(self, now):
        """Finds transcript files; one untouched for a week is read from its end."""
        self.scanned = now
        for path in transcripts():
            if path in self.offsets:
                continue
            try:
                stat = os.stat(path)
            except OSError:
                continue
            self.offsets[path] = 0 if now - stat.st_mtime < HISTORY else stat.st_size
            self.changed[path] = stat.st_mtime
        self.own = [path for path in self.offsets if session_of(path) == self.session]

    def read(self):
        now = time.time()
        is_rescan = now - self.scanned >= RESCAN
        if is_rescan:
            self.scan(now)
        for path, offset in list(self.offsets.items()):
            if not is_rescan and now - self.changed.get(path, 0) > QUIET:
                continue
            try:
                stat = os.stat(path)
            except OSError:
                del self.offsets[path]
                self.changed.pop(path, None)
                self.partial.pop(path, None)
                continue
            size = stat.st_size
            if size < offset:
                offset = 0
                self.partial.pop(path, None)
            if size == offset:
                continue
            try:
                with open(path, 'rb') as f:
                    f.seek(offset)
                    # Line by line: a transcript can weigh hundreds of megabytes.
                    while offset < size:
                        line = f.readline(size - offset)
                        if not line:
                            break
                        offset += len(line)
                        line = self.partial.pop(path, b'') + line
                        if line.endswith(b'\n'):
                            self.count(line, path, now)
                        else:
                            self.partial[path] = line
            except OSError:
                continue
            self.offsets[path] = offset
            # When the session wrote, not when this read it: a week read at
            # start leaves only the sessions still at work active.
            self.changed[path] = stat.st_mtime

        # The rate decays smoothly between responses instead of stepping, and
        # falls to nothing within seconds once no session answers any more.
        tau = TAU if now - self.last_event < IDLE else IDLE_TAU
        decay = math.exp(-(now - self.ticked) / tau)
        self.total_rate *= decay
        self.output_rate *= decay
        if self.total_rate < 0.5:
            self.total_rate = self.output_rate = 0.0
        self.ticked = now
        if now - self.pruned >= PRUNE:
            self.pruned = now
            with self.lock:
                self.events = [e for e in self.events if now - e[0] <= HISTORY]
        self.roll(now)
        if self.tally:
            self.tally.update(self.own)
        self.is_ready.set()

    def count(self, line, path, now):
        found = response_of(line, self.asked)
        if not found:
            return
        key = found.key
        figures = found.figures[:3] + (found.figures[3] + found.figures[4],)
        before = self.seen.get(key, (0, 0, 0, 0))
        after = tuple(max(a, b) for a, b in zip(before, figures))
        self.seen[key] = after
        delta = [a - b for a, b in zip(after, before)]
        total = sum(delta)
        if total <= 0:
            return
        at = found.at or now
        if now - at > HISTORY:
            return
        model = found.model
        with self.lock:
            self.events.append((at, total, delta[1], model))
            for kind, start in self.starts.items():
                if at >= start and counts(kind, model):
                    figures = self.windows.setdefault(kind, [0, 0])
                    figures[0] += total
                    figures[1] += delta[1]
        if now - at < FRESH:
            self.total_rate += total / TAU
            self.output_rate += delta[1] / TAU
            self.last_event = now

    def open_window(self, kind, start):
        """Counts the window's tokens again from when it opened."""
        with self.lock:
            if self.starts.get(kind) == start:
                return
            self.starts[kind] = start
            figures = [0, 0]
            for e in self.events:
                if e[0] >= start and counts(kind, e[3]):
                    figures[0] += e[1]
                    figures[1] += e[2]
            self.windows[kind] = figures

    def roll(self, now):
        """Starts a window's count again once its reset time has passed."""
        for kind, start in list(self.starts.items()):
            length = window_of(kind)[0]
            if now >= start + length:
                self.open_window(kind, start + length * math.floor((now - start) / length))

    def spent(self, start, end, kind=None):
        """This machine's tokens between two times, a window's model's alone."""
        with self.lock:
            logged = sum(e[1] for e in self.events if start <= e[0] <= end and counts(kind, e[3]))
        return logged + self.unlogged(start, end, kind)[0]

    def unlogged(self, start, end, kind):
        """Tokens no transcript has, spread over the time they were used in."""
        total = output = 0
        for begun, ended, tokens, written, model in self.extras:
            if counts(kind, model) and ended > start and begun < end:
                share = (min(ended, end) - max(begun, start)) / (ended - begun) if ended > begun else 1
                total += int(tokens * share)
                output += int(written * share)
        return total, output

    def reading(self):
        now = time.time()
        sessions = len({session_of(p) for p, t in list(self.changed.items()) if now - t <= ACTIVE})
        with self.lock:
            figures = [(k, v[0], v[1], self.starts[k]) for k, v in self.windows.items()]
        windows = {}
        for kind, total, output, start in figures:
            more = self.unlogged(start, now, kind)
            windows[kind] = {'total': total + more[0], 'output': output + more[1]}
        return {'t': 'local', 'total': self.total_rate, 'output': self.output_rate,
                'sessions': sessions, 'windows': windows}


def counts(kind, model):
    family = (window_of(kind) or (0, None))[1] if kind else None
    return family is None or family in model.lower()


def load(path):
    try:
        with open(path) as f:
            value = json.load(f)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path, value, is_lasting=False):
    temp = '%s.%d' % (path, os.getpid())
    with open(temp, 'w') as f:
        json.dump(value, f)
        if is_lasting:  # whole on the disk before it takes the old one's place
            f.flush()
            os.fsync(f.fileno())
    os.replace(temp, path)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def limits_of(body):
    """Every window the endpoint reports, one model's week under its name."""
    limits = []
    for kind, window in body.items():
        if isinstance(window, dict) and is_number(window.get('utilization')):
            limit = {'kind': kind, 'percentUsed': window['utilization']}
            if window.get('resets_at'):
                limit['resetsAt'] = window['resets_at']
            limits.append(limit)
    for window in body.get('limits') or []:
        if not isinstance(window, dict) or window.get('kind') != 'weekly_scoped' or not is_number(window.get('percent')):
            continue
        name = ((window.get('scope') or {}).get('model') or {}).get('display_name')
        if not name or any(k['kind'] == 'seven_day_' + name.lower() for k in limits):
            continue
        limit = {'kind': SCOPED + name.lower(), 'percentUsed': window['percent'], 'label': 'Semaine ' + name}
        if window.get('resets_at'):
            limit['resetsAt'] = window['resets_at']
        limits.append(limit)
    return limits


def fold(cache, at, limits, is_whole):
    """The shared reading with a newer one in it.

    The endpoint's is whole; the engine's knows some windows and leaves the
    others as they were.
    """
    before = {limit['kind']: limit for limit in cache.get('limits') or []}
    after = {} if is_whole else dict(before)
    for limit in limits:
        after[limit['kind']] = limit
    # The five-hour percent over the last minutes, for the account's rate.
    history = [h for h in cache.get('history') or [] if 0 <= at - h[0] <= SLOPE_KEEP]
    five = after.get('five_hour')
    if five:
        was = before.get('five_hour') or five
        moved = abs((stamp(five.get('resetsAt')) or 0) - (stamp(was.get('resetsAt')) or 0))
        # Another window; the endpoint's whole percents may sit under the engine's.
        if moved > 60 or five['percentUsed'] < was['percentUsed'] - 1:
            history = []
        if len(history) > 1 and at - history[-2][0] < SLOPE_STEP:
            history.pop()
        history.append([at, float(five['percentUsed'])])
    # The two every plan has come first; the others keep their order.
    ranks = list(WINDOWS)[:2]
    ordered = sorted(after.values(), key=lambda k: ranks.index(k['kind']) if k['kind'] in ranks else len(ranks))
    return dict(cache, at=at, limits=ordered, history=history)


def is_due(cache, now):
    """Whether to ask the endpoint: the limits are old, or a window was reset."""
    if now < cache.get('next_at', 0) <= now + MAX_BACKOFF:
        return False
    at = cache.get('at', 0)
    if not 0 <= now - at < POLL or not 0 <= now - cache.get('polled_at', 0) < POLL_EXTRA:
        return True
    for limit in cache.get('limits') or []:
        resets = stamp(limit.get('resetsAt'))
        if resets and at < resets + AFTER_RESET <= now:
            return True
    return False


class Account(threading.Thread):
    def __init__(self, local):
        super().__init__(daemon=True)
        self.local = local
        self.shown = None  # the shared reading this watcher last printed

    def run(self):
        while True:
            try:
                os.makedirs(CACHE_DIR, exist_ok=True)
                self.step()
            except Exception as error:  # a bad cache or a full disk must not end the thread
                emit({'t': 'account', 'error': type(error).__name__})
            time.sleep(CHECK)

    def step(self):
        now = time.time()
        cache = load(CACHE)
        engine = self.engine(now)
        if engine[0] > cache.get('at', 0) or is_due(cache, now):
            # One watcher at a time; the others wait for what it writes.
            with open(LOCK, 'w') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                cache = load(CACHE)
                if engine[0] > cache.get('at', 0):
                    cache = fold(cache, engine[0], engine[1], False)
                    save(CACHE, cache)
                if is_due(cache, now):
                    cache = self.fetch(cache, now)
                    save(CACHE, cache)
        # Weighing the limits needs the week of transcripts read first.
        mark = (cache.get('at'), cache.get('error'), self.local.is_ready.is_set())
        if mark != self.shown:
            self.shown = mark
            self.show(cache)

    def engine(self, now):
        """The limits a session last got with a response, and when."""
        reading = load(ENGINE)
        at = reading.get('at')
        limits = [limit for limit in reading.get('limits') or []
                  if isinstance(limit, dict) and limit.get('kind') and is_number(limit.get('percentUsed'))]
        return (at, limits) if limits and is_number(at) and at <= now + CHECK else (0, [])

    def fetch(self, cache, now):
        backoff = cache.get('backoff') or POLL
        try:
            with open(CREDENTIALS) as f:
                token = json.load(f)['claudeAiOauth']['accessToken']
            request = urllib.request.Request(USAGE_URL, headers={
                'Authorization': 'Bearer ' + token,
                'anthropic-beta': 'oauth-2025-04-20',
                'User-Agent': 'conso-live',
            })
            with urllib.request.urlopen(request, timeout=15) as response:
                limits = limits_of(json.loads(response.read().decode()))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            if isinstance(error, urllib.error.HTTPError):
                reason = 'http-%d' % error.code
                if error.code == 429:
                    backoff = min(MAX_BACKOFF, backoff * 2)
                    try:
                        backoff = max(backoff, min(MAX_BACKOFF, float(error.headers.get('Retry-After') or 0)))
                    except ValueError:
                        pass
            elif isinstance(error, (KeyError, TypeError)) or getattr(error, 'filename', None) == CREDENTIALS:
                reason = 'no-credentials'
            else:
                reason = 'network'
            return dict(cache, error=reason, next_at=now + backoff, backoff=backoff)
        return dict(fold(cache, now, limits, True), polled_at=now, error=None, next_at=0, backoff=POLL)

    def show(self, cache):
        # The last good reading is still shown after a failure, with its age.
        limits = cache.get('limits')
        if not limits:
            if cache.get('error'):
                emit({'t': 'account', 'error': cache['error']})
            return
        at = cache.get('at', 0)
        payload = {'t': 'account', 'limits': limits, 'at': at, 'error': cache.get('error'),
                   'pct_per_min': None, 'local_rate': None}
        if not self.local.is_ready.is_set():
            emit(payload)
            return

        # Each window weighed by this machine's tokens from its opening to the
        # reading; a window reset since the reading is left to roll.
        calibration = {}
        for limit in limits:
            kind = limit['kind']
            window = window_of(kind)
            resets = stamp(limit.get('resetsAt'))
            if not window or not resets or resets <= time.time():
                continue
            start = opened(resets, window[0])
            self.local.open_window(kind, start)
            spent = self.local.spent(start, at, kind)
            if limit['percentUsed'] >= MIN_PERCENT and spent > 0:
                calibration[kind] = [spent / limit['percentUsed'], limit['percentUsed']]
        if calibration:
            emit(dict(calibration, t='calib'))

        history = cache.get('history') or []
        if history and at - history[0][0] >= SLOPE_SPAN:
            first = history[0]
            payload['pct_per_min'] = max(0.0, history[-1][1] - first[1]) / ((at - first[0]) / 60.0)
            # This machine over the same span, so the two compare.
            payload['local_rate'] = self.local.spent(first[0], at) / (at - first[0])
        emit(payload)


def main():
    session = sys.argv[sys.argv.index('--session') + 1] if '--session' in sys.argv[:-1] else None
    parent = os.getppid()
    os.makedirs(CACHE_DIR, exist_ok=True)
    emit({'t': 'hello', 'engine': ENGINE})
    local = Local(session)
    Account(local).start()
    Ledger(local).start()
    last = None
    last_at = 0.0
    last_sum = None
    # A session killed outright leaves its watcher to another parent.
    while os.getppid() == parent:
        local.read()
        now = time.time()
        if session:
            whole = local.tally.reading()
            if whole != last_sum:
                last_sum = dict(whole)
                emit(whole)
        reading = local.reading()
        # Rounded so a rate at rest prints nothing more.
        shown = (reading['sessions'], json.dumps(reading['windows'], sort_keys=True),
                 round(reading['total']), round(reading['output']))
        if shown != last and (last is None or shown[:2] != last[:2] or now - last_at >= STEADY):
            emit(reading)
            last = shown
            last_at = now
        time.sleep(TICK)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
