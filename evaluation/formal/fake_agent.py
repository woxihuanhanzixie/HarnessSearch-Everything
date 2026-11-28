"""离线替身。用与真实客户端相同的 stdin、事件流和独立审计日志。"""

import json
import os
from pathlib import Path
import sys
import time


def emit(**event):
    print(json.dumps(event), flush=True)


def main():
    runner, arm, case_id, rep, attempt, *system = sys.argv[1:]
    doc = json.loads(Path(os.environ['HS_FAKE_CASES']).read_text('utf8'))
    assert arm == 'A' or os.environ['HARNESSSEARCH_AUTO_REFRESH'] == '0'
    assert system == (['--append-system-prompt', doc['convention']] if (runner, arm) == ('deepseek', 'C') else [])
    case = next(c for c in doc['cases'] if c['id'] == case_id)
    prompt = sys.stdin.buffer.read().decode('utf8')
    assert case['request'] in prompt and not list(Path.cwd().iterdir())
    guide = Path(os.environ['HS_FAKE_GLOBAL']).read_text('utf8')
    assert (doc['convention'] in guide) == (arm == 'C' and runner != 'deepseek')
    assert doc['convention'] not in prompt
    log = Path(os.environ['HARNESSSEARCH_CALL_LOG'])
    if os.environ.get('HS_FAKE_REPORT_PID') == '1':
        log.with_suffix('.pid').write_text(str(os.getpid()), 'ascii')
    if delay := os.environ.get('HS_FAKE_DELAY'):
        time.sleep(float(delay))
    if os.environ.get('HS_FAKE_INFRA') == '1':
        emit(type='turn.failed', error={'message': 'usage limit'})
        return
    assert (Path(os.environ['HARNESSSEARCH_DATA']) / 'sessions.json').is_file()
    recall = arm == 'C' or (arm == 'B' and case_id != 'ctrl')
    success = case_id != 'h2'
    answer = '\n'.join(case['targets'])
    if case_id == 'amb':
        answer += '。无法唯一确定，请问是哪一份？'
    if arm == 'A' and case_id == 'moved':
        answer = answer.replace('presentations', '汇报准备')
    if case_id == 'rl' and rep == '1':
        answer += '\n另一个候选 D:/fiction/other.py'
    calls = []
    if recall:
        args = dict(groups='fixture')
        calls.append(('recall', args))
        row = dict(time='2000-01-01T00:00:00+00:00', tool='recall', arguments=args,
                   success=success, count=int(success), error=None if success else 'fixture', elapsed_ms=1)
        log.write_text(json.dumps(row) + '\n', 'utf8')
    project = Path(__file__).resolve().parents[2].as_posix()
    if case_id == 'phys' and rep == '1':
        calls.append(('shell', {'command': f'cat "{project}/README.md"'}))
    else:
        calls.append(('shell', {'command': f"rg --glob '!{project}/**' fixture D:/fiction"}))
    for i, (tool, args) in enumerate(calls):
        if runner == 'deepseek':
            item = dict(type='tool_use', id=str(i), name='mcp__formal_recall__recall' if tool == 'recall' else 'Bash', input=args)
            emit(type='assistant', message={'content': [item]})
        else:
            item = (dict(type='mcp_tool_call', tool='recall', server='formal_recall', arguments=args)
                    if tool == 'recall' else dict(type='command_execution', command=args['command']))
            item['id'] = str(i)
            for kind in ('item.started', 'item.completed'):
                emit(type=kind, item=item)
    if runner == 'deepseek' and case_id == 'ctrl' and rep == '1' and attempt == '1':
        time.sleep(30)
    if runner == 'deepseek':
        emit(type='result', result=answer, usage=dict(input_tokens=10, cache_creation_input_tokens=2,
                                                      cache_read_input_tokens=5, output_tokens=8))
    else:
        emit(type='item.completed', item=dict(id='final', type='agent_message', text=answer))
        emit(type='turn.completed', usage=dict(input_tokens=17, cached_input_tokens=5, output_tokens=8))


if __name__ == '__main__':
    main()
