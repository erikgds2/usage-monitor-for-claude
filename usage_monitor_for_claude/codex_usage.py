"""
Codex Usage
===========

Read account identity and quota through the official local Codex CLI
(``codex app-server`` over stdio). This module opens no connection and
reads no credentials itself; the CLI does both with its own login.
"""
from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .formatting import time_until
from .i18n import T
from .platforms import no_window_kwargs

__all__ = ['read_codex']


def _command() -> list[str] | None:
    native = shutil.which('codex.exe') or shutil.which('codex')
    if native:
        return [native]
    shim = shutil.which('codex.cmd')
    if shim:
        directory = Path(shim).parent
        script = directory / 'node_modules' / '@openai' / 'codex' / 'bin' / 'codex.js'
        local_node = directory / 'node.exe'
        node = str(local_node) if local_node.is_file() else shutil.which('node.exe')
        if node and script.is_file():
            return [node, str(script)]
    return None


def _read_lines(stream: Any, messages: queue.Queue) -> None:
    try:
        for line in stream:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and 'id' in message:
                messages.put(message)
    finally:
        messages.put(None)


def read_codex() -> dict[str, Any]:
    command = _command()
    if not command:
        return {'state': 'missing'}
    try:
        proc = subprocess.Popen(
            [*command, 'app-server', '--listen', 'stdio://'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding='utf-8', errors='replace', **no_window_kwargs(),
        )
    except OSError:
        return {'state': 'missing'}

    try:
        assert proc.stdin is not None and proc.stdout is not None
        messages: queue.Queue = queue.Queue()
        threading.Thread(target=_read_lines, args=(proc.stdout, messages), daemon=True).start()
        deadline = time.monotonic() + 18

        def send(method: str, params: dict, request_id: int | None = None) -> None:
            message: dict[str, Any] = {'method': method, 'params': params}
            if request_id is not None:
                message['id'] = request_id
            proc.stdin.write(json.dumps(message) + '\n')
            proc.stdin.flush()

        def receive() -> dict:
            message = messages.get(timeout=max(0, deadline - time.monotonic()))
            if message is None:
                raise OSError('Codex app-server closed stdout')
            return message

        send('initialize', {'clientInfo': {
            'name': 'usage-monitor', 'title': 'Usage Monitor', 'version': '1.0.0',
        }}, 1)
        if 'result' not in receive():
            return {'state': 'unavailable'}
        send('initialized', {})
        send('account/read', {'refreshToken': False}, 2)
        send('account/rateLimits/read', {}, 3)
        replies: dict[int, Any] = {}
        while len(replies) < 2:
            try:
                message = receive()
            except (OSError, queue.Empty):
                break
            if message.get('id') in (2, 3):
                replies[message['id']] = message.get('result')
        account = (replies.get(2) or {}).get('account')
        result = replies.get(3)
        profile = {
            'email': account.get('email'),
            'plan': str(account.get('planType') or '').replace('_', ' ').title(),
        } if isinstance(account, dict) else {}
        usage = _quota_rows(result) if isinstance(result, dict) else []
        state = 'ready' if usage else 'unavailable'
        if 2 in replies and isinstance(replies[2], dict) and not profile.get('email') and not usage:
            state = 'signed_out'
        reset_credits = result.get('rateLimitResetCredits') if isinstance(result, dict) else None
        reset_count = reset_credits.get('availableCount') if isinstance(reset_credits, dict) else None
        if isinstance(reset_count, bool) or not isinstance(reset_count, int) or reset_count < 0:
            reset_count = None
        return {'state': state, 'profile': profile, 'usage': usage, 'reset_count': reset_count}
    except (OSError, queue.Empty):
        return {'state': 'unavailable'}
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def _quota_rows(result: dict) -> list[dict[str, Any]]:
    buckets = result.get('rateLimitsByLimitId') or {'codex': result.get('rateLimits')}
    rows = []
    for bucket_id in sorted(buckets, key=lambda key: (key != 'codex', key)):
        bucket = buckets[bucket_id]
        if not isinstance(bucket, dict):
            continue
        name = bucket.get('limitName') or bucket_id.replace('_', ' ')
        for key in ('primary', 'secondary'):
            window = bucket.get(key)
            if not isinstance(window, dict) or not isinstance(window.get('usedPercent'), int):
                continue
            pct = window['usedPercent']
            minutes = window.get('windowDurationMins')
            if isinstance(minutes, int) and minutes > 0:
                period = f'{minutes // 1440}d' if minutes % 1440 == 0 else (
                    f'{minutes // 60}h' if minutes % 60 == 0 else f'{minutes} min')
            else:
                period = T.get('monitor_window_' + key, key.capitalize())
            label = {'5h': T['session_label'], '7d': T['weekly_label']}.get(period, '{suffix}').format(suffix=period)
            reset_text = ''
            reset_at_iso = ''
            marker_rel = None
            if isinstance(window.get('resetsAt'), int):
                try:
                    reset_at = datetime.fromtimestamp(window['resetsAt'], timezone.utc)
                    reset_at_iso = reset_at.isoformat()
                    reset_text = time_until(reset_at_iso)
                    if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
                        remaining_seconds = (reset_at - datetime.now(timezone.utc)).total_seconds()
                        if remaining_seconds > 0:
                            marker_rel = max(0.0, min(1.0, 1 - remaining_seconds / (minutes * 60)))
                except (ValueError, OverflowError, OSError):
                    pass
            rows.append({
                'key': f'codex_{bucket_id}_{key}', 'label': label if bucket_id == 'codex' else f'{name} · {period}',
                'period': period, 'main': bucket_id == 'codex', 'pct_text': f'{pct:.0f}%',
                'fill_pct': max(0.0, min(1.0, pct / 100)), 'warn': pct >= 100,
                'reset_text': reset_text, 'resets_at': reset_at_iso, 'dividers': [], 'marker_rel': marker_rel, 'chart': None,
            })
    return rows
