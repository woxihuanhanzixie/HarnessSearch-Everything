"""只读追加式日志；事件与续读状态在同一份本地快照中发布。"""

import fnmatch
import json
import os
import re
import sys
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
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
    if not state.get('active') or source != 'MODEL' or record['status'] != 'DONE' or record.get('error'):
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
            state['excluded'] = (state['session_id'] in rules.exclude_session_ids or matches(state['cwd'], rules.exclude_cwds))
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
        if session in rules.exclude_session_ids or matches(cwd, rules.exclude_cwds):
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
        state['turns'].clear()
        return
    if content is not None:
        text = user_text(content)
        if text:
            text.encode('utf8')
            state['turns'].append(dict(line=state['line'], time=utc(record['timestamp']), cwd=cwd, user=text, files={}))
    elif state['turns']:
        files = state['turns'][-1]['files']
        for raw, access in changes:
            path = local_path(raw, cwd)
            if path and not matches(path, rules.noise):
                if path not in files:
                    files[path] = [access, current_key(path)]
                elif access == '改':
                    files[path][0] = access


def discover(rules):
    sources = [('codex', root, '**/*.jsonl') for root in rules.codex_roots]
    sources.extend([('claude', rules.claude_projects, '*/*.jsonl'),
                    ('agy', rules.agy_brain, '*/.system_generated/logs/transcript.jsonl')])
    for harness, root, pattern in sources:
        if root is None:
            continue
        if not root.is_dir():
            print(f'跳过不存在的 {harness} 日志目录：{root}', file=sys.stderr)
            continue
        yield from ((harness, path) for path in sorted(root.glob(pattern)))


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


def build_sessions(settings):
    rules = settings.sessions
    policy = json.dumps(asdict(rules), default=str, sort_keys=True)
    previous = load_snapshot(settings.data)
    known = previous['logs'] if previous.get('policy') == policy else {}
    logs, read_bytes, reparsed = {}, 0, 0
    dirty = previous.get('policy') != policy
    for harness, path in discover(rules):
        key = str(path)
        state = known.get(key)
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            identity = [info.st_dev, info.st_ino]
            size, modified = info.st_size, info.st_mtime_ns
            if not state or state['identity'] != identity or size < state['size'] or (
                size == state['size'] and modified != state['modified']
            ):
                session_id = path.parents[2].name if harness == 'agy' else path.stem
                state = dict(harness=harness, session_id=session_id, cwd='', turns=[], line=0, bad=0,
                             offset=0, size=-1, identity=identity, excluded=session_id in rules.exclude_session_ids)
                reparsed += 1
            logs[key] = state
            if size == state['size'] and modified == state['modified']:
                continue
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
            state.update(size=size, modified=modified)
    if dirty or logs.keys() != known.keys():
        settings.data.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=settings.data, delete=False, mode='w', encoding='utf8') as temp:
            try:
                json.dump({'policy': policy, 'logs': logs}, temp, ensure_ascii=False, separators=(',', ':'))
                temp.close()
                os.replace(temp.name, settings.data / SNAPSHOT)
            finally:
                temp.close()
                Path(temp.name).unlink(missing_ok=True)
    return dict(logs=len(logs), turns=sum(len(state['turns']) for state in logs.values()),
                bytes_read=read_bytes, reparsed=reparsed, bad_lines=sum(state['bad'] for state in logs.values()))
