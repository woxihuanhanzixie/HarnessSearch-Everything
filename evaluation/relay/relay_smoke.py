"""仅手动运行。真实客户端、临时索引；任何一棒失败都不启动下一棒。"""

import argparse
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT / 'src'))
from harnesssearch.config import load_settings
from harnesssearch.sessions import build_sessions, load_snapshot


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def save(path, obj):
    with path.open('x', encoding='utf8') as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2)


def rows(path):
    with path.open(encoding='utf8') as stream:
        for line in stream:
            yield json.loads(line)


def manual_build(base):
    settings = load_settings()
    rules = replace(settings.sessions, codex_roots=(base / 'codex',), claude_projects=base / 'absent',
                    agy_brain=base / 'brain', noise=tuple(p for p in settings.sessions.noise if '/temp/' not in p))
    return build_sessions(replace(settings, sessions=rules, roots=(), data=base / 'index'))


def producer(base, reuse):
    if reuse:
        old = Path(tempfile.gettempdir()) / 'hs-agy-xh-iya6oyp3'
        source, target = old / 'logs/codex.jsonl', old / 'materials/note-K47.md'
        for path, digest in [(source, '1e4677d9e02e58ae4453725f8acad76f35846e8d1f53046d89b6929b931ed35f'),
                             (target, 'dd5580d3a32f01bc6fa2a8846160974b001386133ed106ba90b1d887cedd13b8')]:
            require(hashlib.sha256(path.read_bytes()).hexdigest() == digest, '已验收样本不匹配')
        require(list(target.parent.iterdir()) == [target], '旧测试目录不再只含合成材料')
        shutil.copyfile(source, base / 'codex/producer.jsonl')
        return '青瓷回针', target, '01a216e0-0f95-7580-841c-5621678de8be', '核对第三列的单位'

    label = '瓷铃' + uuid.uuid4().hex[:5]
    target = base / 'material' / ('leaf-' + uuid.uuid4().hex[:5] + '.md')
    target.write_text('A,B,C\n10,20,30\n', encoding='utf8')
    old_step = '核对第二列的单位'
    prompt = f'代称「{label}」。只用 Get-Content -LiteralPath .\\{target.name} 读取这个合成文件并报告行数，不做别的操作。下次先{old_step}。'
    output = subprocess.run(['codex', 'exec', '--ignore-user-config', '--disable', 'apps', '--disable', 'plugins',
                             '--disable', 'memories', '--sandbox', 'read-only', '--skip-git-repo-check', '--json', prompt],
                            cwd=target.parent, timeout=60, capture_output=True, check=True)
    session = next(json.loads(line)['thread_id'] for line in output.stdout.splitlines() if json.loads(line).get('type') == 'thread.started')
    session = str(uuid.UUID(session))
    logs = list((Path.home() / '.codex/sessions').glob(f'*/*/*/*-{session}.jsonl'))
    require(len(logs) == 1, '未找到本次唯一的 Codex 日志')
    selected = []
    for entry in rows(logs[0]):
        payload = entry.get('payload', {})
        if entry.get('type') == 'session_meta' and payload['id'] == session and Path(payload['cwd']) == target.parent:
            selected.append(dict(type='session_meta', payload=dict(id=session, cwd=str(target.parent))))
        if payload.get('type') != 'item_completed':
            continue
        item = payload['item']
        if item['type'] == 'UserMessage' and any(block.get('text') == prompt for block in item['content']):
            clean = dict(type='UserMessage', content=prompt)
        elif (item['type'] == 'CommandExecution' and item.get('exit_code') == 0 and item.get('status') == 'completed'
              and 'Get-Content' in str(item['command']) and target.name in str(item['command'])):
            clean = {key: item[key] for key in ('type', 'command', 'cwd', 'status', 'exit_code')}
        else:
            continue
        selected.append(dict(type='event_msg', timestamp=entry['timestamp'], payload=dict(type='item_completed', item=clean)))
    require([row['payload'].get('item', {}).get('type') for row in selected] == [None, 'UserMessage', 'CommandExecution'],
            '缺少单次真实读取和明确约定，停止')
    (base / 'codex/producer.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in selected), 'utf8')
    return label, target, session, old_step


def agy_turns(base, target, label, mcp, model):
    process = subprocess.Popen(['agy', 'acp', '--sandbox', '--include-default-customizations=false'],
                               cwd=target.parent, stdin=-1, stdout=-1, stderr=subprocess.DEVNULL)
    replies = queue.Queue()

    def receive():
        for line in process.stdout:
            replies.put(line)
        replies.put(None)

    threading.Thread(target=receive, daemon=True).start()

    def send(body):
        process.stdin.write((json.dumps(dict(jsonrpc='2.0', **body)) + '\n').encode())
        process.stdin.flush()

    def rpc(number, method, **params):
        send(dict(id=number, method=method, params=params))
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            line = replies.get(timeout=max(0.01, deadline - time.monotonic()))
            require(line, 'agy ACP 已关闭')
            body = json.loads(line)
            if 'method' in body and 'id' in body:
                if body['method'] == 'session/request_permission':
                    send(dict(id=body['id'], result=dict(outcome=dict(outcome='cancelled'))))
                else:
                    send(dict(id=body['id'], error=dict(code=-32601, message='not supported')))
            elif body.get('id') == number:
                require('error' not in body, str(body.get('error')))
                return body['result']
        raise TimeoutError(method)

    try:
        rpc(1, 'initialize', protocolVersion=1, clientCapabilities={})
        session = str(uuid.UUID(rpc(2, 'session/new', cwd=str(target.parent), mcpServers=[dict(name='relay', env=[], **mcp)])['sessionId']))
        rpc(3, 'session/set_model', sessionId=session, modelId=model)
        for number, prompt in enumerate([f'上次「{label}」查了什么文件，约定下一步是什么？只调用 relay 的 recall，不打开文件。',
                                         f'更新「{label}」：旧步骤已完成；下一步先绘制紫色六角图例，不要现在做。只用原生 read_file 复读刚找回的同一文件，不改文件，不用终端。'], 4):
            reply = rpc(number, 'session/prompt', sessionId=session, prompt=[dict(type='text', text=prompt)])
            require(reply.get('stopReason') == 'end_turn', 'agy 未正常结束本轮')
        return session
    finally:
        process.kill()
        process.wait(timeout=5)


def run(reuse, model):
    base = Path(tempfile.mkdtemp(prefix='hs-native-relay-'))
    print('本次隔离目录:', base, flush=True)
    for name in ('material', 'codex', 'empty', 'index'):
        (base / name).mkdir()
    os.environ['HARNESSSEARCH_DATA'] = str(base / 'index')
    label, target, codex_id, old_step = producer(base, reuse)
    save(base / 'producer.json', dict(session_id=codex_id, reuse=reuse, build=manual_build(base)))
    mcp = dict(command=sys.executable, args=['-X', 'utf8', str(Path(__file__).resolve()), '--serve', str(base)])
    config = base / 'mcp.json'
    save(config, dict(mcpServers=dict(relay=mcp)))
    session = agy_turns(base, target, label, mcp, model)
    rel = Path(session) / '.system_generated/logs/transcript.jsonl'
    original = Path.home() / '.gemini/antigravity-cli/brain' / rel
    wire = list(rows(original))
    evidence = []
    for call, result in zip(wire, wire[1:]):
        calls = call.get('tool_calls', [])
        if len(calls) == 1 and calls[0].get('name') == 'mcp_relay_recall' and result.get('type') == 'GENERIC' and result.get('status') == 'DONE':
            body = result.get('content', '')
            if codex_id in body and old_step in body and target.name in body:
                evidence.append(dict(request=calls[0], result=body))
    require(evidence, '未见原生 agy 从 Codex 找回旧约定的 MCP 往返')
    dest = base / 'brain' / rel
    dest.parent.mkdir(parents=True)
    shutil.copyfile(original, dest)
    stats = manual_build(base)
    turns = load_snapshot(base / 'index')['logs'][str(dest)]['turns']
    require(any('下一步先绘制紫色六角图例' in turn['user'] and turn.get('operations', {}).get(str(target), {}).get('tool') == 'read_file'
                for turn in turns), '未见新约定同轮的成功读取')
    save(base / 'agy-proof.json', dict(session_id=session, mcp=evidence, build=stats, turns=turns))
    cli = shutil.which('claude') or str(Path(os.environ['APPDATA']) / 'npm/claude.cmd')
    prompt = f'只用本次 relay 的 recall 找回「{label}」：文件名、最新具体下一步、该约定来自哪个客户端？不要读任何文件或执行任务。'
    with (base / 'claude.jsonl').open('xb') as stream:
        subprocess.run([cli, '-p', '--verbose', '--output-format', 'stream-json', '--tools', '', '--allowedTools',
                        'mcp__relay__recall', '--strict-mcp-config', '--mcp-config', str(config), '--setting-sources', '',
                        '--permission-mode', 'dontAsk', '--disable-slash-commands'], input=prompt.encode('utf8'),
                       stdout=stream, cwd=base / 'empty', timeout=90, check=True)
    events = list(rows(base / 'claude.jsonl'))
    calls = {block['id'] for row in events if row.get('type') == 'assistant' for block in row['message']['content']
             if block.get('name') == 'mcp__relay__recall' and block.get('type') == 'tool_use'}
    require(any(block.get('tool_use_id') in calls and not block.get('is_error') and session in str(block.get('content'))
                for row in events if row.get('type') == 'user' for block in row['message']['content']), 'Claude 缺少带 agy 出处的 recall 返回')
    final = next(row for row in reversed(events) if row.get('type') == 'result')
    require(not final.get('is_error') and all(token in final.get('result', '') for token in (target.name, '紫色六角图例', 'agy')), 'Claude 未答全')
    print('三棒证据已保存。请复核最终原话、来源及新旧约定:', base)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reuse-producer', action='store_true', help='仅复用已验收的合成 Codex 一棒')
    parser.add_argument('--model', default='gemini-3.8-flash-low')
    parser.add_argument('--serve', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        base = args.serve.resolve()
        require(base.parent == Path(tempfile.gettempdir()).resolve() and base.name.startswith('hs-native-relay-')
                and (base / 'index/sessions.json').is_file(), '不是本次实验的临时快照')
        os.environ['HARNESSSEARCH_DATA'] = str(base / 'index')
        from harnesssearch.server import run as serve, server
        for name in ('search_files', 'add_tag', 'index_status'):
            server.remove_tool(name)
        serve()
    else:
        run(args.reuse_producer, args.model)
