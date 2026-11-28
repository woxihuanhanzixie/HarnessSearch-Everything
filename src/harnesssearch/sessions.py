"""只读追加式日志；事件与续读状态在同一份本地快照中发布。"""

import fnmatch
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from functools import lru_cache
from threading import RLock
from time import monotonic, perf_counter, sleep
from uuid import uuid4
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from bisect import bisect_left, bisect_right
from operator import itemgetter
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from .identity import current_key


SNAPSHOT = 'sessions.json'
SHELL_PATH = re.compile(r'''(?<![\w$:/\\])(?:"([^"\r\n]+?\.[a-zA-Z\d]{1,12})"|'([^'\r\n]+?\.[a-zA-Z\d]{1,12})'|((?:[a-zA-Z]:)?[\w./\\-]+\.[a-zA-Z\d]{1,12}))(?=$|[\s'";,)|&<>])''')


def utc(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).isoformat(timespec='microseconds')


def local_path(raw, cwd=''):
    if not isinstance(raw, str) or not raw:
        return None
    if raw.startswith('file:///'):
        raw = unquote(raw[7:])
        raw = re.sub(r'^/([A-Za-z]:/)', r'\1', raw)
    raw.encode('utf8')
    raw = raw.removeprefix('\\\\?\\')
    if raw.startswith(('\\\\', '//', 'UNC\\')) or '://' in raw or any(char in raw for char in '\x00\r\n<>"|*?$'):
        return None
    raw = re.sub(r'^/([a-zA-Z])/', r'\1:/', raw)
    path = Path(raw)
    if not path.is_absolute():
        if not cwd or path.drive or path.root:
            return None
        path = Path(cwd) / path
    return os.path.normpath(path) if path.is_absolute() else None


def matches(path, patterns):
    name = path.replace('\\', '/').casefold()
    return any(fnmatch.fnmatchcase(name, pattern.replace('\\', '/').casefold()) for pattern in patterns)


def excluded_cwd(path, patterns):
    cwd = PurePosixPath(path.replace(chr(92), '/').casefold())
    return any(matches(str(parent), patterns) for parent in (cwd, *cwd.parents))


def user_text(content):
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [block.get('text', '') for block in content if isinstance(block, dict) and block.get('type') == 'text']
    else:
        raise ValueError('无效的消息内容')
    return ' '.join(part.strip() for part in parts if part.strip() and not part.lstrip().startswith('<'))[:400]


def files_from_command(command):
    if isinstance(command, list):
        command = ' '.join(command)
    if not isinstance(command, str):
        raise ValueError('无效的命令')
    for match in SHELL_PATH.finditer(command):
        raw = next(part for part in match.groups() if part is not None)
        prefix = command[max(0, match.start() - 80):match.start()].rstrip()
        yield raw, '改' if prefix.endswith('>') or re.search(r'\b(?:Set-Content|Out-File|Add-Content)(?:\s+-LiteralPath|\s+-FilePath)?$', prefix, re.I) else '读'


AGY_ACCESS = {'read_file': '读', 'write_file': '改', 'edit_file': '改'}


def consume_agy(record, state, rules):
    if state['excluded']:
        return
    pending = state.pop('pending', None)
    step = record['step_index']
    if type(step) is not int or step < 0:
        raise ValueError('无效的 agy 步号')
    if step <= state.get('last_step', -1):
        return
    state['last_step'] = step
    kind, source = record['type'], record['source']
    if kind == 'USER_INPUT':
        state['active'] = False
        if source != 'USER_EXPLICIT' or record['status'] != 'DONE':
            return
        match = re.match(r'\s*<USER_REQUEST>(.*?)</USER_REQUEST>', record['content'], re.S)
        if not match or not match[1].strip():
            raise ValueError('缺少明确的用户请求')
        text = match[1].strip()[:400]
        text.encode('utf8')
        state['turns'].append(dict(line=state['line'], time=utc(record['created_at']), cwd='', user=text, files={}))
        state['active'] = True
        return
    if not state.get('active') or not state['turns'] or source != 'MODEL' or record['status'] != 'DONE' or record.get('error'):
        return
    if kind == 'PLANNER_RESPONSE':
        calls = record.get('tool_calls', [])
        if not isinstance(calls, list):
            raise ValueError('无效的 agy 调用列表')
        if len(calls) == 1 and (name := calls[0]['name']) in AGY_ACCESS:
            path = local_path(json.loads(calls[0]['args']['Path']))
            if path and not matches(path, rules.noise):
                state['pending'] = dict(step=step, line=state['line'], path=path, tool=name)
    elif kind == 'GENERIC' and pending and step == pending['step'] + 1:
        path, name = pending['path'], pending['tool']
        turn = state['turns'][-1]
        if path not in turn['files'] or AGY_ACCESS[name] == '改':
            turn['files'][path] = [AGY_ACCESS[name], current_key(path)]
            turn.setdefault('operations', {})[path] = dict(tool=name, call_line=pending['line'], result_line=state['line'])


def consume(record, state, harness, rules):
    if harness == 'agy':
        return consume_agy(record, state, rules)
    kind = record.get('type')
    cwd, session = state['cwd'], state['session_id']
    content = None
    changes = []
    if harness == 'codex':
        if kind not in ('session_meta', 'event_msg'):
            return
        payload = record['payload']
        if kind == 'session_meta':
            session = payload.get('id') or session
            session.encode('utf8')
            state['session_id'] = session
            state['cwd'] = local_path(payload.get('cwd')) or ''
            state['excluded'] = (state['session_id'] in rules.exclude_session_ids or excluded_cwd(state['cwd'], rules.exclude_cwds))
            if state['excluded'] and state['turns']:
                state['turns'].clear()
                state['generation'] = uuid4().hex
            return
        if payload.get('type') != 'item_completed':
            return
        item = payload['item']
        action = item.get('type')
        if action == 'UserMessage':
            content = item['content']
        elif action == 'FileChange':
            changes = [(path, '改') for path in item['changes'].keys()]
        elif action == 'CommandExecution':
            cwd = local_path(item.get('cwd')) or cwd
            changes = files_from_command(item['command'])
    elif kind in ('user', 'assistant'):
        cwd = local_path(record.get('cwd')) or cwd
        session = record.get('sessionId') or session
        if not isinstance(session, str):
            raise ValueError('无效的会话 ID')
        session.encode('utf8')
        state['cwd'], state['session_id'] = cwd, session
        if session in rules.exclude_session_ids or excluded_cwd(cwd, rules.exclude_cwds):
            state['excluded'] = True
        message = record['message']
        if kind == 'user' and not record.get('isMeta') and not record.get('isCompactSummary'):
            content = message['content']
        elif kind == 'assistant':
            for block in message.get('content', []):
                if not isinstance(block, dict) or block.get('type') != 'tool_use':
                    continue
                action, args = block.get('name'), block['input']
                if action in ('Read', 'Edit', 'Write', 'NotebookEdit'):
                    changes.append((args.get('file_path') or args.get('notebook_path'), '读' if action == 'Read' else '改'))
                elif action == 'Bash':
                    changes.extend(files_from_command(args['command']))
    if state['excluded']:
        if state['turns']:
            state['turns'].clear()
            state['generation'] = uuid4().hex
        return
    if content is not None:
        text = user_text(content)
        if text:
            text.encode('utf8')
            state['detached'] = False
            state['turns'].append(dict(line=state['line'], time=utc(record['timestamp']), cwd=cwd, user=text, files={}))
    elif state['turns'] and not state.get('detached'):
        files = state['turns'][-1]['files']
        for raw, access in changes:
            path = local_path(raw, cwd)
            if path and not matches(path, rules.noise):
                if path not in files:
                    files[path] = [access, current_key(path)]
                elif access == '改':
                    files[path][0] = access


def source_roots(rules):
    sources = [('codex', root, '**/*.jsonl') for root in rules.codex_roots]
    sources.extend(('claude', p, '*/*.jsonl') for p in (rules.claude_projects, *getattr(rules, 'extra_claude_projects', ())))
    sources.append(('agy', rules.agy_brain, '*/.system_generated/logs/transcript.jsonl'))
    return sources


def discover(rules):
    seen = set()
    for harness, root, pattern in source_roots(rules):
        if root is None:
            continue
        if not root.is_dir():
            print(f'跳过不存在的 {harness} 日志目录：{root}', file=sys.stderr)
            continue
        for path in sorted(root.glob(pattern)):
            if path not in seen:
                seen.add(path)
                yield harness, path


def load_snapshot(data):
    try:
        with (data / SNAPSHOT).open(encoding='utf8') as stream:
            if os.fstat(stream.fileno()).st_size == 0:
                return {'logs': {}}
            try:
                snapshot = json.load(stream)
            except (UnicodeError, json.JSONDecodeError) as error:
                raise ValueError(f'{SNAPSHOT} 无法解析；请保留原件，在新数据目录运行 sessions-build 重建') from error
            if snapshot == {}:
                return {'logs': {}}
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get('logs'), dict):
                raise ValueError(f'{SNAPSHOT} 的 logs 应为对象；请在新数据目录运行 sessions-build 重建')
            return snapshot
    except FileNotFoundError:
        return {'logs': {}}


@contextmanager
def snapshot_lock(data, wait, name='sessions.lock'):
    """内核锁随进程退出释放。保留同一个锁文件，避免接管时锁到不同 inode。"""
    data.mkdir(parents=True, exist_ok=True)
    with (data / name).open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
        else:
            import fcntl
        while True:
            stream.seek(0)
            try:
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                import errno
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not wait:
                    yield False
                    return
                sleep(.05)
        stream.seek(0)
        stream.truncate()
        stream.write(str(os.getpid()).encode('ascii'))
        stream.flush()
        yield True


def signature(data):
    try:
        info = (data / SNAPSHOT).stat()
        return info.st_ino, info.st_size, info.st_mtime_ns
    except FileNotFoundError:
        return None


class SessionCache:
    def __init__(self):
        self.signature = None
        self.snapshot = {'logs': {}}
        self.checked = float('-inf')
        self.memory = None
        self.memory_signature = None
        self.lock = RLock()

    def read(self, data):
        current = signature(data)
        if current != self.signature:
            self.snapshot = load_snapshot(data)
            self.signature = current
        return self.snapshot


@lru_cache(maxsize=4)
def cache_for(data):
    return SessionCache()


def order_turns(state, start=0):
    """前 start 轮已经有序。续读时通常只需检查新轮及交界处。"""
    turns = state['turns']
    if turns:
        state['last_turn_line'] = turns[-1]['line']
        if any(turns[i]['time'] < turns[i-1]['time'] for i in range(max(1, start), len(turns))):
            turns.sort(key=itemgetter('time', 'line'))
            state.update(reordered=True, generation=uuid4().hex)
    state['time_ordered'] = True


def scan(settings, cache):
    rules = settings.sessions
    policy_rules = asdict(rules)
    for key in ('auto_refresh', 'refresh_interval_sec', 'retention_days'):
        policy_rules.pop(key)
    if not rules.extra_claude_projects:
        policy_rules.pop('extra_claude_projects')
    policy_rules['cwd_match_version'] = 2
    policy = json.dumps(policy_rules, default=str, sort_keys=True)
    previous = cache.read(settings.data)
    known = previous['logs'] if previous.get('policy') == policy else {}
    logs, read_bytes, reparsed = {}, 0, 0
    changed = set(previous['logs']) - set(known)
    now = datetime.now(timezone.utc)
    days = min(rules.retention_days, now.toordinal()-1)
    cutoff = utc((now - timedelta(days=days)).isoformat())
    added = pruned = 0
    dirty = previous.get('policy') != policy
    for harness, path in discover(rules):
        key = str(path)
        state = known.get(key)
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if state and state.pop('source_missing', False):
            state.pop('source_missing_since', None)
            changed.add(key)
            dirty = True
        if state and (info.st_size, info.st_mtime_ns, [info.st_dev, info.st_ino]) == (
                state['size'], state['modified'], state['identity']):
            logs[key] = state
            continue
        try:
            opened = path.open('rb')
        except FileNotFoundError:
            continue
        with opened as stream:
            info = os.fstat(stream.fileno())
            identity = [info.st_dev, info.st_ino]
            size, modified = info.st_size, info.st_mtime_ns
            if not state or state['identity'] != identity or size < state['size'] or (
                size == state['size'] and modified != state['modified']
            ):
                session_id = path.parents[2].name if harness == 'agy' else path.stem
                state = dict(generation=uuid4().hex, harness=harness, session_id=session_id, cwd='', turns=[], line=0, bad=0,
                             offset=0, size=-1, identity=identity, excluded=session_id in rules.exclude_session_ids)
                old = previous['logs'].get(key, {})
                if 'pruned_through' in old:
                    state['pruned_through'] = old['pruned_through']
                reparsed += 1
            logs[key] = state
            if size == state['size'] and modified == state['modified']:
                continue
            changed.add(key)
            before = len(state['turns'])
            # 罕见的时钟回拨：解析工具动作时仍须对准物理日志的最后一轮。
            if state.get('reordered'):
                state['turns'].sort(key=itemgetter('line'))
                state['generation'] = uuid4().hex
            dirty = True
            stream.seek(state['offset'])
            remaining = size - state['offset']
            while remaining:
                raw = stream.readline(remaining)
                read_bytes += len(raw)
                if not raw.endswith(b'\n'):
                    break
                remaining -= len(raw)
                state['line'] += 1
                state['offset'] += len(raw)
                try:
                    consume(json.loads(raw), state, harness, rules)
                except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
                    state['bad'] += 1
                    if harness == 'agy':
                        state.pop('pending', None)
                        state['active'] = False
            added += max(0, len(state['turns']) - before)
            order_turns(state, before if state.get('time_ordered') and not state.get('reordered') else 0)
            state.update(size=size, modified=modified)
    old_policy = json.loads(previous.get('policy') or '{}')
    same_filters = previous.get('policy') == policy or (
        old_policy.get('cwd_match_version') == policy_rules['cwd_match_version'] and all(
            tuple(old_policy.get(k, ())) == tuple(policy_rules[k]) for k in ('noise', 'exclude_cwds', 'exclude_session_ids')))
    for key in previous['logs'].keys() - logs.keys():
        old = previous['logs'][key]
        # 用户取消的收录范围和新排除规则仍生效。
        covered = any(h == old['harness'] and root and Path(key).is_relative_to(root)
                      for h, root, _ in source_roots(rules))
        if not covered:
            continue
        if Path(key).is_file():
            raise OSError(f'未能遍历仍存在的日志，请检查目录读取权限：{key}')
        if not same_filters:
            if old['session_id'] in rules.exclude_session_ids or any(
                    excluded_cwd(cwd, rules.exclude_cwds) for cwd in
                    [old['cwd'], *(turn['cwd'] for turn in old['turns'])]):
                continue
            for turn in old['turns']:
                for path in list(turn['files']):
                    if matches(path, rules.noise):
                        del turn['files'][path]
                        turn.get('operations', {}).pop(path, None)
            old['generation'] = uuid4().hex
        logs[key] = old
        if not old.get('source_missing'):
            old.update(source_missing=True, source_missing_since=now.isoformat())
            changed.add(key)
            dirty = True

    for key, state in logs.items():
        turns = state['turns']
        if not state.get('time_ordered'):
            order_turns(state)
            dirty = True
        if not turns or (turns[0]['time'] >= cutoff and turns[0]['time'] > state.get('pruned_through', '')):
            continue
        end = bisect_left(turns, cutoff, key=itemgetter('time'))
        if 'pruned_through' in state:
            end = max(end, bisect_right(turns, state['pruned_through'], key=itemgetter('time')))
        if end:
            state['pruned_through'] = max(state.get('pruned_through', ''), turns[end-1]['time'])
            if any(t['line'] == state.get('last_turn_line') for t in turns[:end]):
                state.update(active=False, detached=True)
                state.pop('pending', None)
            del turns[:end]
            state['generation'] = uuid4().hex
            pruned += end
            changed.add(key)
            dirty = True
    if dirty or logs.keys() != known.keys():
        settings.data.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=settings.data, delete=False, mode='w', encoding='utf8') as temp:
            skipped = [dict(harness=h, path=str(p)) for h, p, _ in source_roots(rules) if p is not None and not p.is_dir()]
            snapshot = dict(policy=policy, logs=logs, skipped_sources=skipped)
            json.dump(snapshot, temp, ensure_ascii=False, separators=(',', ':'))
        for attempt in range(8):
            try:
                os.replace(temp.name, settings.data / SNAPSHOT)
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 7:
                    raise
                sleep(.01 * (attempt + 1))
        cache.snapshot = snapshot
        cache.signature = signature(settings.data)
    return dict(logs=len(logs), turns=sum(len(state['turns']) for state in logs.values()),
                bytes_read=read_bytes, reparsed=reparsed, bad_lines=sum(state['bad'] for state in logs.values()),
                changed_logs=len(changed), added_turns=added, pruned_turns=pruned,
                missing_logs=sum(bool(s.get('source_missing')) for s in logs.values()))


def refresh_sessions(settings, *, manual=False):
    cache = cache_for(settings.data)
    started = perf_counter()
    summary = dict(refreshed=False, added_turns=0, changed_logs=0)
    with cache.lock:
        if not manual and (not settings.sessions.auto_refresh or os.getenv('HARNESSSEARCH_AUTO_REFRESH') == '0'):
            summary['reason'] = 'disabled'
        elif not manual and monotonic() - cache.checked < settings.sessions.refresh_interval_sec:
            summary['reason'] = 'throttled'
        else:
            with snapshot_lock(settings.data, wait=manual) as owned:
                cache.checked = monotonic()
                if owned:
                    try:
                        stats = scan(settings, cache)
                    except BaseException:
                        # 未提交的解析状态不能作为下次续读的起点。
                        cache.signature = object()
                        cache.memory = None
                        raise
                    summary.update(refreshed=True, **stats)
                else:
                    summary['reason'] = 'locked'
        summary['elapsed_ms'] = round((perf_counter() - started) * 1000, 3)
    return summary


def build_sessions(settings):
    return refresh_sessions(settings, manual=True)
