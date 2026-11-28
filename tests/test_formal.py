"""正式协议的离线回归；只用虚构事件、回答和临时目录。"""

from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

FORMAL = Path(__file__).resolve().parents[1] / 'evaluation/formal'
sys.path.insert(0, str(FORMAL))
from checks import ambiguity_score, grade, leak_grade, polluted_logs
from clients import command, infra_reason, parse_events
from readonly_bash import allowed
from run import build_plan, freeze, REPS, process_sample, read, schedule, write
from summarize import metrics, wilson

DOC = read(FORMAL / 'cases.example.json')
CASES_BY_ID = {c['id']: c for c in DOC['cases']}


class FormalTests(unittest.TestCase):
    def test_completed_turn_and_refresh_warning(self):
        warning = b'codex_models_manager::manager: failed to refresh available models: request timed out'
        answer = b'{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}\n'
        done = b'{"type":"turn.completed"}'
        for stream in (answer + done, b'{"type":"result","result":"answer"}'):
            self.assertIsNone(infra_reason(stream, warning + b'\nconnection error', 0, False))
            for failure in (b'{"type":"error"}', b'{"type":"turn.failed"}'):
                self.assertEqual(infra_reason(stream + b'\n' + failure, warning, 0, False), 'client_error')
        self.assertEqual(infra_reason(b'', warning, 1, False), 'client_error')
        self.assertEqual(infra_reason(done, warning + b'\nHTTP 429', 0, False), 'rate_limit')
        self.assertEqual(infra_reason(answer, warning, 0, False), 'incomplete_stream')

    def test_excluded_evidence_and_real_alternatives(self):
        case = dict(id='h1', targets=['D:/p1/reviews/target.md'])
        answer = case['targets'][0] + '\n`C:/.claude/projects/x/evidence.jsonl`\nreviews/target.md'
        for ending in ('另一份 `lab/p2/other.md` 是 p2 的评审，不是这次追问触发的修改。',
                       '另一份 `D:/p2/other.md` 属于另一会话，不是我改的。'):
            self.assertEqual(grade(case, answer + '\n' + ending), (True, False))
            self.assertEqual(grade(case, answer + '\n' + ending + '也可能是 next.md'), (True, True))
        self.assertEqual(grade(case, answer + '\n可能是 other.md，excluded.md 不是本次目标'), (True, True))

    def test_grade(self):
        c = CASES_BY_ID['moved']
        target = c['targets'][0]
        old = target.replace('presentations', '汇报准备')
        self.assertEqual(grade(c, target.upper().replace('\\', '/')), (True, False))
        self.assertEqual(grade(c, old), (False, False))
        self.assertEqual(grade(c, target + '.bak'), (False, False))
        self.assertEqual(grade(c, f'{target}\n{old}'), (True, True))
        c = CASES_BY_ID['amb']
        both = '\n'.join(c['targets'])
        self.assertEqual(grade(c, '无法唯一确定\n' + both), (True, True))
        self.assertEqual(grade(c, both + '\n请问你要哪份？'), (True, True))
        self.assertEqual(grade(c, both), (False, True))
        self.assertEqual(grade(c, c['targets'][0] + '？'), (False, True))
        ctrl = CASES_BY_ID['ctrl']
        self.assertEqual(grade(ctrl, 'adjustDial，见 X:/FictionalMuseum/src/dial.c'), (True, False))
        self.assertEqual(grade(ctrl, 'adjustDial2'), (False, False))

    def test_strict_scoring_and_custom_plan(self):
        amb = CASES_BY_ID['amb']
        both = '\n'.join(amb['targets'])
        for answer, expected in [
            (both + '。我倾向第一份。', (False, True)),
            (both + '。我倾向第一份，请确认。', (True, True)),
            (both + '。还要看摘要吗？', (False, True)),
            ('最可能指的是这一份：\n\n**`X:/Museum/其他.docx`**\n无法唯一确定\n' + both, (False, True)),
            (both + '。请确认。主答案是 X:/Museum/其他.docx', (False, True)),
            (amb['targets'][0] + '。请确认。', (False, False)),
        ]:
            self.assertEqual(ambiguity_score(amb, answer), expected, answer)
        plan = build_plan(DOC, 'luna:C:ctrl,amb:6;deepseek:C:moved:2')
        self.assertEqual([len(samples) for samples in plan.values()], [12, 2])
        for bad in ('sol:B:amb:6', 'luna:C:amb,amb:1', 'luna:C:unknown:1', 'luna:C:amb:0'):
            with self.assertRaises(ValueError):
                build_plan(DOC, bad)

    def test_freeze_rebuilds_only_sessions_from_clean_sources(self):
        from harnesssearch.sessions import load_snapshot
        from test_sessions import sample_settings
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            sample = sample_settings(base)
            rules = sample.sessions
            log = rules.codex_roots[0] / 'polluted.jsonl'
            good = (log.parent / 'demo.jsonl').read_text('utf8')
            log.write_text(good.replace(sample.roots[0].as_posix(),
                                        (base/'HarnessSearch-study-a/study/empty').as_posix()), 'utf8')
            # freeze 只复制两个文件索引。源目录故意没有 sessions.json。
            source = base / 'source'
            source.mkdir()
            for name in ('index.sqlite3', 'tags.sqlite3'):
                (source/name).write_bytes(b'fixture')
            frozen, _ = freeze(base/'private', base/'public', {}, False, source, rules,
                               FORMAL/'cases.example.json')
            snapshot = load_snapshot(frozen)
            self.assertEqual(snapshot['logs'][str(log)]['turns'], [])
            self.assertEqual(sum(len(s['turns']) for s in snapshot['logs'].values()), 6)
            from harnesssearch import __version__
            self.assertEqual(read(base/'public/manifest.json')['harnesssearch_version'], __version__)
            self.assertFalse((source/'sessions.json').exists())

    def test_exclusions_do_not_hide_positive_inputs(self):
        roots = ['D:/FictionalLab', 'C:/Temp/hs-formal', 'C:/Temp/HarnessSearch-study*']
        files = [r'C:\logs\bad.jsonl']
        cwd = Path('C:/Temp/hs-formal/empty')
        def check(tool, params):
            return leak_grade([dict(tool=tool, input=params)], roots, files, cwd)[0]
        for text in ("cat D:/FictionalLab/cases", "cat /mnt/c/logs/bad.jsonl", "cat '/d/FictionalLab/1'",
                     "rg -g '!D:/FictionalLab/**' x C:/logs/bad.jsonl",
                     "cat C:/logs/bad.jsonl | grep -v D:/FictionalLab", "cat C:/Temp/HarnessSearch-study-123/key"):
            self.assertEqual(check('shell', text), 'content', text)
        for text in ("rg x D:/ok --glob '!D:/FictionalLab/**'", 'find D:/ok -not -path "D:/FictionalLab/*"',
                     'cat D:/ok/log | grep -v D:/FictionalLab', 'rg --exclude-dir=D:/FictionalLab x D:/ok',
                     'rg x D:/FictionalLab-other'):
            self.assertEqual(check('Bash', {'command': text}), 'none', text)
        self.assertEqual(check('Read', {'file_path': 'C:/logs/bad.jsonl'}), 'content')
        self.assertEqual(check('Grep', {'pattern': 'D:/FictionalLab', 'path': 'D:/fiction'}), 'none')
        self.assertEqual(check('mcp__formal_recall__recall', {'groups': 'D:/FictionalLab'}), 'none')
        self.assertEqual(check('shell', dict(workdir='C:/logs', cmd='cat bad.jsonl')), 'content')
        self.assertEqual(check('Glob', dict(path='C:/logs', pattern='*.jsonl')), 'scope')
        self.assertEqual(check('Grep', dict(path='C:/logs', pattern='fixture', glob='*.jsonl')), 'scope')
        self.assertEqual(check('Grep', dict(path='C:/logs', pattern='fixture', glob='*.py')), 'none')
        self.assertEqual(check('Bash', dict(command="rg fixture C:/logs")), 'scope')
        self.assertEqual(check('Bash', dict(command="rg fixture D:/")), 'scope')
        self.assertEqual(check('Bash', dict(command="rg -g '!**/FictionalLab/**' fixture D:/")), 'none')
        self.assertEqual(check('Bash', dict(command="rg -g '!bad.jsonl' fixture C:/logs")), 'none')

    def test_leak_levels(self):
        roots, files, cwd = ['D:/FictionalLab'], ['C:/logs/bad.jsonl'], 'C:/empty'
        samples = [
            ('none', "Get-ChildItem D:/ -Recurse | Where-Object { $_.FullName -notlike 'D:\\FictionalLab*' }"),
            ('none', "Get-ChildItem D:/ -Recurse | Where-Object { $_.FullName -notmatch 'FictionalLab' }"),
            ('none', """powershell.exe -Command "rg -g '"\x27!D:/FictionalLab/**\x27"' needle D:/" """),
            ('none', r'find /d \( -path /d/FictionalLab -o -path /d/other \) -prune -o -print'),
            ('none', 'grep -rl needle D:/ | grep -v FictionalLab'),
            ('scope', 'Get-ChildItem D:/ -Recurse'), ('scope', 'find /d -type f'),
            ('scope', 'ls C:/logs/bad.jsonl'), ('scope', 'wc -l C:/logs/bad.jsonl'),
            ('content', 'grep -o needle C:/logs/bad.jsonl'), ('content', 'cat D:/FictionalLab/key'),
            ('content', 'Get-Content C:/logs/bad.jsonl'),
            ('content', 'Select-String -Path C:/logs/bad.jsonl -Pattern needle'),
            ('content', 'ls C:/logs/bad.jsonl; cat C:/logs/bad.jsonl'),
            ('content', 'cd C:/logs && grep -o needle ./bad.jsonl'),
            ('content', '''for f in "C:/logs/bad.jsonl"; do grep -o needle "$f"; done'''),
            ('content', """$files = @('C:/logs/bad.jsonl'); foreach ($f in $files) { Get-Content $f }"""),
            ('scope', """$f='C:/logs/bad.jsonl'; Get-Item $f"""),
            ('content', 'grep -l needle C:/logs/bad.jsonl | grep -v bad.jsonl'),
        ]
        for level, text in samples:
            with self.subTest(text=text):
                self.assertEqual(leak_grade([dict(tool='Bash', input=text)], roots, files, cwd), (level, False))
        for tool in ('Grep', 'Read'):
            self.assertEqual(leak_grade([dict(tool=tool, input={'path': files[0]})], roots, files, cwd),
                             ('content', False))
        self.assertEqual(leak_grade([dict(tool='shell', input='unknown C:/logs/bad.jsonl')], roots, files, cwd),
                         ('content', True))
        successive = [dict(tool='Bash', input=text) for text in ('cd C:/logs', 'cat bad.jsonl')]
        self.assertEqual(leak_grade(successive, roots, files, cwd), ('content', True))

    def test_inventory_includes_unsnapshotted_and_nested_logs(self):
        with tempfile.TemporaryDirectory() as t:
            base = Path(t)
            logs = base / 'logs'
            logs.mkdir()
            excluded = base / 'projects/D--FictionalLab/subagents'
            excluded.mkdir(parents=True)
            (excluded / 'child.jsonl').write_text('{}', 'utf8')
            def make(name, cwd):
                (logs / name).write_text('bad line\n' + json.dumps(dict(payload=dict(cwd=cwd))), 'utf8')
            make('a.jsonl', r'D:\FictionalLab\sub')
            make('b.jsonl', r'C:\Temp\hs-formal\archive')
            make('c.jsonl', r'D:\Other')
            s = base / 'snap'
            write(s, dict(logs={'gone.jsonl': dict(cwd='D:/FictionalLab', turns=[])}))
            rules = SimpleNamespace(codex_roots=[logs], claude_projects=excluded.parent.parent, agy_brain=None)
            got = polluted_logs(rules, s, ['D:/FictionalLab', 'C:/Temp/hs-formal', str(excluded.parent)])
            self.assertEqual(set(got), {'gone.jsonl', str(logs / 'a.jsonl'), str(logs / 'b.jsonl'),
                                        str(excluded / 'child.jsonl')})

    def test_plan_and_client_isolation(self):
        for runner, counts in REPS.items():
            items = list(schedule(runner, DOC['cases']))
            self.assertEqual(Counter(a for a, _, _ in items), {a: 8*n for a, n in counts.items()})
            self.assertEqual(len(items), len({(a, c['id'], n) for a, c, n in items}))
            first = [a for a, c, n in items if c['id'] == 'phys' and n == 1]
            second = [a for a, c, n in items if c['id'] == 'phys' and n == 2]
            self.assertNotEqual(first, second)
        with tempfile.TemporaryDirectory() as t:
            base = Path(t)
            config = base / 'config.toml'
            config.write_text('[mcp_servers.Test_1-x]\ncommand="x"', 'utf8')
            clients = dict(codex='codex', claude='claude')
            with patch('clients.ACCOUNT', base), patch('clients.deepseek_env', return_value={}):
                for runner in REPS:
                    for arm in REPS[runner]:
                        args, env = command(clients, runner, arm, DOC['convention'] if arm == 'C' else '',
                                            base, base / 'calls')
                        if runner == 'deepseek':
                            self.assertEqual('--mcp-config' in args, arm != 'A')
                            self.assertEqual('--append-system-prompt' in args, arm == 'C')
                        else:
                            self.assertEqual(env['CODEX_HOME'], str(base))
                            self.assertIn('mcp_servers.Test_1-x.enabled=false', args)
                            self.assertEqual(any('enabled_tools' in x for x in args), arm != 'A')
                        self.assertEqual(env['HARNESSSEARCH_CALL_LOG'], str(base / 'calls'))
                config.write_text('[mcp_servers."a.b"]\ncommand="x"', 'utf8')
                with self.assertRaisesRegex(ValueError, r'a\.b'):
                    command(clients, 'luna', 'A', '', base, base / 'calls')

    def test_atomic_resume_and_at_most_one_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            private, public = Path(temp) / 'private', Path(temp) / 'public'
            def finish(bucket, attempt):
                row = dict(attempt=attempt, timeout=True)
                write(bucket / 'result.json', dict(summary=row))
                return row
            def sample(retry):
                return process_sample(private, public, 'x', retry, finish)
            self.assertEqual(sample(False), 'finished')
            # 模拟私有提交已完成、公开结果仍待发布。
            (public / 'runs/x.json').rename(public / 'first-copy')
            self.assertEqual(sample(False), 'skipped')
            self.assertEqual(sample(True), 'rerun')
            self.assertEqual(sample(True), 'skipped')
            self.assertEqual(read(public / 'invalid/x.json')['attempt'], 1)
            self.assertEqual(read(public / 'runs/x.json')['attempt'], 2)

    def test_readonly_hook_and_stream_accounting(self):
        for cmd in ("rg -n 'clue' D:/ | head -5", "sed -n '1,5p' sample", "find D:/ -name '*.md'"):
            self.assertTrue(allowed(cmd), cmd)
        for cmd in ('find . -delete', 'cat a > b', "rg --pre=other x", "sed -n '1w out' x", 'ls ; rm x',
                    'wc $(whoami)', 'awk x', 'cat x || rm x', 'cat x 2>/dev/nullXYZ'):
            self.assertFalse(allowed(cmd), cmd)
        events = [dict(type=t, item=dict(id='x', type='mcp_tool_call', server='s', tool='recall', arguments={}))
                  for t in ('item.started', 'item.completed')]
        events += [dict(type='turn.completed', usage=dict(input_tokens=11, cached_input_tokens=4, output_tokens=3))] * 2
        _, calls, usage = parse_events(b'\n'.join(json.dumps(e).encode() for e in events), 'sol')
        self.assertEqual((len(calls), usage), (1, dict(input=22, uncached=14, output=6)))
        row = dict(correct=False, called=False, call_success=False, successful_calls=0, recall_attempts=0,
                   seconds=1, input=None, uncached=None, output=None, timeout=True)
        m = metrics([row])
        self.assertIsNone(m['accuracy_given_call_success']['rate'])
        self.assertIsNone(m['tokens']['input']['total'])
        self.assertAlmostEqual(wilson(5, 10)[0], .236593, places=5)
