"""Standalone dashboard and API for browser-free quota collection."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from usage_monitor import (
    CLAUDE_CACHE_SECONDS, FIELDS, POLL_SECONDS, UsageError, fetch_codex,
    read_snapshot, save_snapshot, state_dir, utc_now,
)

ROOT = Path(__file__).resolve().parent


def claude_status(value):
    if not value:
        return 'waiting'
    try:
        captured = datetime.fromisoformat(value['last_provider_update'])
        age = (datetime.now(timezone.utc) - captured).total_seconds()
        if 0 <= age <= CLAUDE_CACHE_SECONDS:
            return 'observed'
    except (ValueError, TypeError, KeyError):
        pass
    return 'cached'


class Monitor:
    def __init__(self, directory):
        self.directory = directory
        self.codex = read_snapshot(directory / 'codex.json')
        self.codex_health = {'status': 'starting', 'error': None, 'last_checked': None, 'next_check': None}
        self.claude = read_snapshot(directory / 'claude.json')
        self.changed = asyncio.Event()

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def snapshot(self):
        defaults = dict.fromkeys((*FIELDS, 'last_provider_update', 'last_detected_change'))
        status = claude_status(self.claude)
        return {'codex': {**defaults, **self.codex, **self.codex_health},
                'claude': {**defaults, **self.claude, 'status': status,
                           'error': 'Waiting for Claude Code statusline data.' if status == 'waiting' else None,
                           'last_checked': None, 'next_check': None}}

    async def poll_codex(self):
        failures = 0
        while True:
            checked = utc_now()
            try:
                values = await fetch_codex()
                status, error, delay, failures = 'ok', None, POLL_SECONDS, 0
                try:
                    save_snapshot(self.directory / 'codex.json', values, self.codex)
                except OSError:
                    error = 'Codex quota read succeeded, but its cache could not be saved.'
                self.codex = values
            except UsageError as exc:
                status, error = exc.status, str(exc)
                floor = 900 if status in ('blocked', 'rate_limited') else POLL_SECONDS
                delay = min(3600, floor * 2 ** min(failures, 4))
                failures += 1
            self.codex_health = {'status': status, 'error': error, 'last_checked': checked,
                                 'next_check': (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()}
            self.notify()
            await asyncio.sleep(delay)

    async def watch_claude(self):
        status = claude_status(self.claude)
        while True:
            await asyncio.sleep(5)
            values = read_snapshot(self.directory / 'claude.json') or self.claude
            new_status = claude_status(values)
            if values != self.claude or new_status != status:
                self.claude, status = values, new_status
                self.notify()


@asynccontextmanager
async def lifespan(application):
    monitor = Monitor(state_dir())
    application.state.monitor = monitor
    tasks = [asyncio.create_task(monitor.poll_codex()), asyncio.create_task(monitor.watch_claude())]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title='AI Usage Monitor', lifespan=lifespan)
if os.getenv('BIND_HOST', '127.0.0.1') in ('127.0.0.1', 'localhost'):
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])


@app.get('/')
async def dashboard():
    return FileResponse(ROOT / 'static/index.html')


@app.get('/api/usage')
async def usage(request: Request):
    return request.app.state.monitor.snapshot()


@app.get('/api/health')
async def health(request: Request):
    snapshot = request.app.state.monitor.snapshot()
    fields = ('status', 'error', 'last_provider_update', 'last_checked', 'next_check', 'cached_windows')
    details = {provider: {field: values.get(field) for field in fields} for provider, values in snapshot.items()}
    # Keep the original provider string fields for existing consumers.
    legacy = {'ok': 'connected', 'observed': 'connected', 'waiting': 'waiting_for_login',
              'not_installed': 'reconnecting', 'error': 'reconnecting'}
    return {'collector': 'standalone-cli', 'poll_seconds': POLL_SECONDS,
            **{p: legacy.get(v['status'], v['status']) for p, v in details.items()},
            'last_error': next((v['error'] for v in details.values() if v['error']), None),
            'providers': details}


@app.websocket('/ws')
async def updates(ws: WebSocket):
    origin = ws.headers.get('origin')
    if origin:
        try:
            trusted_origin = urlsplit(origin).netloc.lower() == ws.headers.get('host', '').lower()
        except ValueError:
            trusted_origin = False
        if not trusted_origin:
            await ws.close(code=1008)
            return
    await ws.accept()
    monitor = ws.app.state.monitor

    async def publish():
        while True:
            changed = monitor.changed
            await ws.send_json(monitor.snapshot())
            await changed.wait()

    async def receive():
        while (await ws.receive())['type'] != 'websocket.disconnect':
            pass

    tasks = [asyncio.create_task(publish()), asyncio.create_task(receive())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == '__main__':
    import uvicorn

    uvicorn.run(app, host=os.getenv('BIND_HOST', '127.0.0.1'), port=int(os.getenv('PORT', '8765')),
                ws='wsproto')
