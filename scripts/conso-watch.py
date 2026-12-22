"""Watches the account's token use and prints one JSON line per reading.

Three sources:
- local: the transcripts every Claude Code session on this machine writes
  under <config>/projects, tailed as they grow, for the exact token counts of
  each response; the last seven days are read once at start, so the limits
  can be weighed in tokens at once;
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
   "requests"}: the whole discussion so far, its subagents included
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
    """The session a transcript belongs to: a subagent's is its parent's."""
    parts = os.path.relpath(path, PROJECTS).split(os.sep)
    return parts[1][:-6] if len(parts) == 2 and parts[1].endswith('.jsonl') else parts[1] if len(parts) > 1 else path


def opened(resets, length):
    """When a window opened; its reset time jitters under a second."""
    return round((resets - length) / 60.0) * 60.0


class Local:
    def __init__(self, session=None):
        self.session = session
        self.session_seen = {}  # message id -> its counts, this session's alone
        self.session_sum = [0, 0, 0, 0]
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
        for root, _dirs, files in os.walk(PROJECTS):
            for name in files:
                if not name.endswith('.jsonl'):
                    continue
                path = os.path.join(root, name)
                if path in self.offsets:
                    continue
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                is_read = now - stat.st_mtime < HISTORY or session_of(path) == self.session
                self.offsets[path] = 0 if is_read else stat.st_size
                self.changed[path] = stat.st_mtime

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
        self.is_ready.set()

    def count(self, line, path, now):
        if b'"usage"' not in line:
            return
        try:
            entry = json.loads(line)
        except ValueError:
            return
        message = entry.get('message')
        if not isinstance(message, dict) or not isinstance(message.get('usage'), dict):
            return
        usage = message['usage']
        figures = (
            int(usage.get('input_tokens') or 0),
            int(usage.get('output_tokens') or 0),
            int(usage.get('cache_read_input_tokens') or 0),
            int(usage.get('cache_creation_input_tokens') or 0),
        )
        key = message.get('id') or entry.get('requestId') or entry.get('uuid')
        if self.session and session_of(path) == self.session:
            self.count_session(key, figures)
        before = self.seen.get(key, (0, 0, 0, 0))
        after = tuple(max(a, b) for a, b in zip(before, figures))
        self.seen[key] = after
        delta = [a - b for a, b in zip(after, before)]
        total = sum(delta)
        if total <= 0:
            return
        at = stamp(entry.get('timestamp')) or now
        if now - at > HISTORY:
            return
        model = str(message.get('model') or '')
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

    def count_session(self, key, figures):
        before = self.session_seen.get(key, (0, 0, 0, 0))
        after = tuple(max(a, b) for a, b in zip(before, figures))
        if sum(after) > 0:
            self.session_seen[key] = after
            self.session_sum = [s + a - b for s, a, b in zip(self.session_sum, after, before)]

    def session_reading(self):
        entry, output, cache_read, cache_write = self.session_sum
        return {'t': 'session', 'id': self.session, 'input': entry, 'output': output,
                'cacheRead': cache_read, 'cacheWrite': cache_write, 'requests': len(self.session_seen)}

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
            return sum(e[1] for e in self.events if start <= e[0] <= end and counts(kind, e[3]))

    def reading(self):
        now = time.time()
        sessions = len({session_of(p) for p, t in list(self.changed.items()) if now - t <= ACTIVE})
        with self.lock:
            windows = {k: {'total': v[0], 'output': v[1]} for k, v in self.windows.items()}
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


def save(path, value):
    temp = '%s.%d' % (path, os.getpid())
    with open(temp, 'w') as f:
        json.dump(value, f)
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
    last = None
    last_at = 0.0
    last_sum = None
    # A session killed outright leaves its watcher to another parent.
    while os.getppid() == parent:
        local.read()
        now = time.time()
        if session and local.session_sum != last_sum:
            last_sum = local.session_sum
            emit(local.session_reading())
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
