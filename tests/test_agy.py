import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from test_sessions import PROJECT, sample_settings
from harnesssearch.memory import recall
from harnesssearch.sessions import build_sessions, load_snapshot


def event(step, kind, **fields):
    return dict(step_index=step, source='USER_EXPLICIT' if kind == 'USER_INPUT' else 'MODEL',
                type=kind, status='DONE', created_at=f'2026-11-26T08:03:{step:02}Z', **fields)


def user(step, text):
    return event(step, 'USER_INPUT', content=f'<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>metadataOnly</ADDITIONAL_METADATA>')


def call(step, tool, path):
    return event(step, 'PLANNER_RESPONSE', tool_calls=[dict(name=tool, args={'Path': json.dumps(str(path))})])


def result(step, status='DONE'):
    return dict(event(step, 'GENERIC', content='bogusOutput.md'), status=status)


class AgyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = sample_settings(Path(temp.name))
        self.data = self.settings.data
        self.target = self.settings.roots[0] / 'notes.md'
        self.target.touch()
        self.log = self.path('one')

    def path(self, session):
        log = self.settings.sessions.agy_brain / session / '.system_generated/logs/transcript.jsonl'
        log.parent.mkdir(parents=True)
        return log

    def append(self, *records, log=None):
        with (log or self.log).open('ab') as stream:
            for record in records:
                stream.write((json.dumps(record) + '\n').encode())

    def test_native_operations_tags_and_exact_discovery(self):
        self.append(user(0, '蓝莓更新：只读，不执行下一步。'), call(1, 'read_file', self.target), result(2),
                    call(3, 'write_file', self.target), result(4), call(5, 'edit_file', self.target), result(6),
                    call(7, 'read_file', self.target.with_name('AGENTS.md')), result(8))
        self.log.with_name('transcript_full.jsonl').write_bytes(self.log.read_bytes())
        stats = build_sessions(self.settings)
        self.assertEqual((stats['logs'], stats['turns']), (3, 7))
        args = [sys.executable, '-X', 'utf8', str(PROJECT / 'scripts/harnesssearch.py'), 'recall', '--group', '蓝莓', '--harness', 'agy']
        answer = json.loads(subprocess.check_output(args, env=dict(os.environ, HARNESSSEARCH_DATA=str(self.data), HARNESSSEARCH_AUTO_REFRESH="0")))
        row, = answer['results']
        self.assertEqual((row['path'], row['status'], row['access'], row['session_id']), (str(self.target), 'exists', '改', 'one'))
        self.assertEqual(row['operation'], dict(call_line=6, result_line=7, tool='edit_file'))
        self.assertEqual(answer['user_turns'][0]['excerpt'], '蓝莓更新：只读，不执行下一步。')
        for term in ('metadataOnly', 'bogusOutput'):
            self.assertFalse(recall(self.settings, [[term]], harness='agy')['results'])
            self.assertNotIn('user_turns', recall(self.settings, [[term]], harness='agy'))

    def test_recall_is_not_an_operation_and_unbound_followup(self):
        self.append(user(0, '接力蓝莓，查之前的约定。'), call(1, 'mcp_relay_recall', self.target), result(2),
                    event(3, 'PLANNER_RESPONSE', content=f'我改过 {self.target}'),
                    user(4, '旧步骤已完成；下次先画六角图。文件 ghost.md 不要动。'))
        self.append(user(0, '其他会话'), call(1, 'read_file', self.target), result(2), log=self.path('two'))
        build_sessions(self.settings)
        answer = recall(self.settings, [['接力蓝莓']], harness='agy')
        self.assertEqual(answer['results'], [])
        self.assertEqual([(row['session_id'], row['line'], row['matched_line']) for row in answer['user_turns']], [('one', 5, 1), ('one', 1, 1)])
        self.assertIn('下次先画六角图', answer['user_turns'][0]['excerpt'])
        self.assertTrue(all(row['harness'] == 'codex' for row in recall(self.settings, [['蓝莓']], harness='codex')['results']))

    def test_bad_and_incremental_completion(self):
        self.append(user(0, '续读样例'), call(1, 'read_file', self.target))
        with self.log.open('ab') as stream:
            stream.write(json.dumps(result(2)).encode())
        build_sessions(self.settings)
        self.assertFalse(recall(self.settings, [['续读样例']])['results'])
        with self.log.open('ab') as stream:
            stream.write(b'\n')
        stats = build_sessions(self.settings)
        self.assertEqual((stats['reparsed'], stats['bytes_read']), (0, len(json.dumps(result(2))) + 1))
        self.assertEqual(recall(self.settings, [['续读样例']])['results'][0]['access'], '读')
        self.append(call(3, 'edit_file', self.target), result(4, 'ERROR'), user(5, '新轮'), call(6, 'write_file', self.target))
        with self.log.open('ab') as stream:
            stream.write(b'{oops\n')
        self.append(result(7), user(8, '新轮二'), call(9, 'read_file', 'relative.md'), result(10),
                    dict(event(11, 'PLANNER_RESPONSE'), tool_calls=[{}, {}]), result(12),
                    event(13, 'USER_INPUT', content='missing wrapper'), call(14, 'read_file', self.target), result(15))
        self.assertEqual(build_sessions(self.settings)['bad_lines'], 4)
        self.assertEqual(build_sessions(self.settings)['bytes_read'], 0)
        turns = load_snapshot(self.data)['logs'][str(self.log)]['turns']
        self.assertEqual([list(turn['files']) for turn in turns], [[str(self.target)], [], []])
        self.assertEqual(turns[0]['files'][str(self.target)][0], '读')

    def test_replays_exclusions_and_unpaired_calls(self):
        rows = [user(0, '茶铃'), call(1, 'write_file', self.target), result(3)]
        self.append(*rows, *rows)
        build_sessions(self.settings)
        self.assertEqual(recall(self.settings, [['茶铃']])['matched_turns'], 1)
        self.assertFalse(recall(self.settings, [['茶铃']])['results'])
        rules = replace(self.settings.sessions, exclude_session_ids=('one',))
        build_sessions(replace(self.settings, sessions=rules))
        self.assertNotIn('user_turns', recall(self.settings, [['茶铃']]))
