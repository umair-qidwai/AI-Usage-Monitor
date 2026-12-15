"""Browser-free subscription quota sources and private on-disk snapshots."""

import asyncio
import json
import os
import shlex
import signal
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

WINDOWS = ('five_hour', 'weekly')
FIELDS = tuple(f'{window}_{field}' for window in WINDOWS for field in ('used', 'remaining', 'reset'))
POLL_SECONDS = 300
CLAUDE_CACHE_SECONDS = 300


class UsageError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def state_dir():
    default = Path(os.getenv('XDG_STATE_HOME') or Path.home() / '.local/state') / 'ai-usage-monitor'
    return Path(os.getenv('AI_USAGE_STATE_DIR') or default).expanduser()


def read_snapshot(path):
    try:
        with path.open() as f:
            value = json.loads(f.read(8192))
        if isinstance(value, dict):
            snapshot = {k: v for k in (*FIELDS, 'last_provider_update', 'last_detected_change')
                        if (v := value.get(k)) is None
                        or (isinstance(v, str) and k.endswith(('_reset', '_update', '_change')))
                        or (k.endswith(('_used', '_remaining')) and isinstance(v, (int, float))
                            and not isinstance(v, bool) and 0 <= v <= 100)}
            if isinstance(cached := value.get('cached_windows'), list):
                return {**snapshot, 'cached_windows': [window for window in WINDOWS if window in cached]}
            return snapshot
    except (OSError, ValueError):
        pass
    return {}


def save_snapshot(path, new, previous):
    if any(new.get(k) != previous.get(k) for k in FIELDS):
        new['last_detected_change'] = new['last_provider_update']
    else:
        new['last_detected_change'] = previous.get('last_detected_change')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.', delete=False, mode='w') as output:
        tmp = Path(output.name)
        try:
            json.dump(new, output, allow_nan=False)
            output.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def obj(value):
    return value if isinstance(value, dict) else {}


def normalized(windows):
    result = dict.fromkeys(FIELDS)
    for name, used, reset in windows:
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        result[f'{name}_used'] = used
        result[f'{name}_remaining'] = 100 - used
        if type(reset) in (float, int) and 0 <= reset < 253402300800:
            try:
                result[f'{name}_reset'] = datetime.fromtimestamp(reset, timezone.utc).isoformat()
            except (OverflowError, ValueError, OSError):
                pass
    if all(result[f'{name}_used'] is None for name in WINDOWS):
        raise ValueError('No recognized plan quota windows')
    return result


def parse_codex(result):
    limits = obj(obj(result.get('rateLimitsByLimitId')).get('codex')) or obj(result.get('rateLimits'))
    windows = []
    for key in ('primary', 'secondary'):
        window = obj(limits.get(key))
        minutes = window.get('windowDurationMins')
        if isinstance(minutes, (float, int)) and not isinstance(minutes, bool):
            for name, length in zip(WINDOWS, (300, 10080)):
                if abs(minutes - length) <= length * .05:
                    windows.append((name, window.get('usedPercent'), window.get('resetsAt')))
    return normalized(windows)


def parse_claude(payload):
    limits = obj(obj(payload).get('rate_limits'))
    windows = (obj(limits.get(key)) for key in ('five_hour', 'seven_day'))
    return normalized((name, row.get('used_percentage'), row.get('resets_at'))
                      for name, row in zip(WINDOWS, windows))


def claude_statusline():
    try:
        values = parse_claude(json.load(sys.stdin))
    except ValueError:
        return
    path = state_dir() / 'claude.json'
    previous = read_snapshot(path)
    cached = [w for w in WINDOWS if values[f'{w}_used'] is None and previous.get(f'{w}_used') is not None]
    merged = {**values, **{key: previous.get(key) for key in FIELDS
                           if any(key.startswith(w + '_') for w in cached)}}
    # Claude can redraw its statusline without a new provider response.
    changed = any(merged[k] != previous.get(k) for k in FIELDS)
    if changed or cached != previous.get('cached_windows', []):
        observed_at = utc_now() if changed else previous.get('last_provider_update')
        try:
            save_snapshot(path, {**merged, 'cached_windows': cached, 'last_provider_update': observed_at}, previous)
        except OSError:
            print('AI Usage Monitor: could not write Claude quota cache', file=sys.stderr)
    print(' | '.join(f'{label}: {values[name + "_remaining"]:.0f}% left'
                     for label, name in zip(('5h', '7d'), WINDOWS)
                     if values[name + '_remaining'] is not None))


def classify(error):
    message = str(error).lower()
    if any(part in message for part in ('429', 'too many requests', 'rate limited', 'rate limit exceeded')):
        return UsageError('rate_limited', 'Codex rate-limited quota reads.')
    if any(part in message for part in ('403', 'forbidden', 'access denied')):
        return UsageError('blocked', 'Codex denied access; not proof of logout.')
    if any(part in message for part in ('401', 'unauthorized', 'not logged', 'not signed', 'login required')):
        return UsageError('needs_login', 'Sign in to Codex with a ChatGPT subscription.')
    return UsageError('error', 'Codex quota read failed.')


async def rpc(proc, method, params, request_id=None):
    request = {'method': method}
    if params is not None:
        request['params'] = params
    if request_id is not None:
        request['id'] = request_id
    proc.stdin.write((json.dumps(request) + '\n').encode())
    await proc.stdin.drain()
    if request_id is None:
        return {}
    for _ in range(1024):
        line = await proc.stdout.readline()
        if not line:
            break
        row = obj(json.loads(line))
        if row.get('id') != request_id or 'method' in row:
            continue
        if row.get('error'):
            raise classify(row['error'])
        return obj(row.get('result'))
    raise UsageError('error', 'Codex app-server exited before returning quota.')


async def fetch_codex():
    try:
        command = shlex.split(os.getenv('CODEX_CMD') or 'codex')
        proc = await asyncio.create_subprocess_exec(
            *command, 'app-server', stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=1024 * 1024)
    except (OSError, ValueError) as exc:
        raise UsageError('not_installed', 'Install the Codex CLI or set CODEX_CMD.') from exc
    try:
        async with asyncio.timeout(45):
            await rpc(proc, 'initialize', {'clientInfo': {'name': 'ai_usage_monitor', 'version': '1.0.0'}}, 1)
            await rpc(proc, 'initialized', {})
            account = await rpc(proc, 'account/read', {'refreshToken': False}, 2)
            if obj(account.get('account')).get('type') not in ('chatgpt', 'chatgptAuthTokens'):
                raise UsageError('needs_login', 'Sign in with codex login --device-auth.')
            values = parse_codex(await rpc(proc, 'account/rateLimits/read', None, 3))
            return {**values, 'last_provider_update': utc_now()}
    except (OSError, ValueError, TimeoutError) as exc:
        raise UsageError('error', 'Codex quota response timed out or could not be read.') from exc
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.communicate(), 2)
            except TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.communicate()


if __name__ == '__main__':
    if sys.argv[1:] != ['--claude-statusline']:
        raise SystemExit('Usage: python3 usage_monitor.py --claude-statusline')
    claude_statusline()
