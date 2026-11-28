"""使用真实格式的虚构日志验证 v2，在临时目录也能重放三项演示。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_sessions import PROJECT, sample_settings
from harnesssearch.memory import index_for, recall
from harnesssearch.search import status
from harnesssearch.sessions import excluded_cwd, refresh_sessions
from harnesssearch.storage import build


def append(log, *records):
    with log.open('ab') as stream:
        for record in records:
            stream.write((json.dumps(record) + '\n').encode())


def new_turn(text):
    return dict(type='user', timestamp='2025-07-01', message=dict(content=text))


def reads(*paths):
    return dict(type='assistant', message=dict(content=[
        dict(type='tool_use', name='Read', input=dict(file_path=str(path))) for path in paths]))


class RefreshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        settings = sample_settings(self.base)
        self.settings = replace(settings, sessions=replace(settings.sessions, refresh_interval_sec=0))
        self.settings.sessions.agy_brain.mkdir()
        self.log = self.settings.sessions.claude_projects / 'demo/demo.jsonl'
        self.env = patch.dict(os.environ, HARNESSSEARCH_AUTO_REFRESH='1')
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_fixture_demo_and_full_equivalence(self):
        settings = self.settings
        first = recall(settings, '虚构彗星')
        self.assertEqual(first['refresh']['added_turns'], 6)
        memory = index_for(settings.data)
        files = [self.base / folder / 'Notes.md' for folder in ('North','South')]
        for path in files:
            path.parent.mkdir()
            path.touch()
        append(self.log, reads(files[0]), new_turn('风帆交接'), reads(*files))
        query = recall(settings, '风帆交接')
        self.assertEqual((query['refresh']['changed_logs'], query['refresh']['added_turns']), (1, 1))
        self.assertIs(index_for(settings.data), memory)
        self.assertTrue(query['ambiguous'])
        self.assertEqual({c['path'] for c in query['ambiguity'][0]['candidates']}, set(map(str, files)))
        self.assertTrue(all(c['excerpt'] and c['time'] for c in query['ambiguity'][0]['candidates']))
        supplied = recall(settings, f'请读取 "{files[0]}" 作答')
        self.assertEqual((supplied['source'], supplied['status'], supplied['results'][0]['path']),
                         ('given_path', 'exists', str(files[0])))
        self.assertIn('直接读取', supplied['advice'])
        full = replace(settings, data=self.base / 'independent')
        for clue in ('虚构彗星', '风帆交接', '草拟', 'notes', '绝无此词'):
            a, b = recall(settings, clue), recall(full, clue)
            self.assertEqual({k:v for k,v in a.items() if k!='refresh'}, {k:v for k,v in b.items() if k!='refresh'})
        files[1].rename(files[1].with_suffix('.other'))
        self.assertFalse(recall(settings, '风帆交接')['ambiguous'])
        self.assertIn('常规工具', recall(settings, '绝无此词')['advice'])
        if os.environ.get('HS_SHOW_DEMO') == '1':
            print(json.dumps(dict(cold_turns=first['refresh']['added_turns'], added=query['refresh']['added_turns'],
                                  ambiguous=query['ambiguous'], candidates=[c['folder'] for c in query['ambiguity'][0]['candidates']],
                                  given_path=supplied['source'], status=supplied['status']), ensure_ascii=False))

    def test_status_throttle_and_switches(self):
        settings = replace(self.settings, sessions=replace(self.settings.sessions, refresh_interval_sec=60))
        self.assertTrue(status(settings)['refresh']['refreshed'])
        append(self.log, new_turn('黄帆'))
        self.assertEqual(recall(settings, '黄帆')['refresh']['reason'], 'throttled')
        with patch.dict(os.environ, HARNESSSEARCH_AUTO_REFRESH='0'):
            self.assertEqual(status(self.settings)['refresh']['reason'], 'disabled')
        off = replace(settings, data=self.base/'off', sessions=replace(settings.sessions, auto_refresh=False))
        self.assertEqual(recall(off, '黄帆')['refresh']['reason'], 'disabled')
        self.assertFalse(off.data.exists())
        self.assertEqual(status(self.settings)['refresh']['added_turns'], 1)

    def test_truncate_and_cross_process_lock(self):
        settings = self.settings
        recall(settings, '虚构彗星')
        index = index_for(settings.data)
        # 子进程持锁后直接退出，内核应释放锁，遗留 PID 不阻塞下次刷新。
        script = ("from harnesssearch.sessions import snapshot_lock; from pathlib import Path; import os,sys\n"
                  "with snapshot_lock(Path(sys.argv[1]), True):\n print('locked',flush=True); input(); os._exit(0)")
        with subprocess.Popen([sys.executable, '-B', '-c', script, str(settings.data)],
                              env=dict(os.environ, PYTHONPATH=str(PROJECT/'src')), text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
            self.assertEqual(worker.stdout.readline().strip(), 'locked')
            try:
                self.assertEqual(refresh_sessions(settings)['reason'], 'locked')
            finally:
                worker.communicate('\n', timeout=10)
        self.log.write_bytes(b'{}\n')
        answer = recall(settings, '虚构彗星')
        self.assertEqual(answer['results'], [])
        self.assertEqual((answer['refresh']['reparsed'], answer['refresh']['changed_logs']), (1, 1))
        self.assertIsNot(index_for(settings.data), index)

    def test_new_earlier_log_and_split_session_preserve_rank(self):
        settings = self.settings
        recall(settings, '虚构彗星')
        # 后发现的日志按路径排在原日志之前，且与它共享 session_id。
        earlier = self.log.with_name('aaa.jsonl')
        event = new_turn('虚构彗星')
        event.update(sessionId='fictional-comet', cwd=str(self.base), timestamp='2025-06-02')
        append(earlier, event, reads(self.log))
        full = replace(settings, data=self.base/'full')
        for clue in ('虚构彗星', 'notes', '草拟'):
            got = recall(settings, clue)
            rebuilt = recall(full, clue)
            self.assertEqual(got['results'], rebuilt['results'])
            self.assertEqual(got['ambiguity'], rebuilt['ambiguity'])

    def test_reader_advances_after_another_process_publishes(self):
        settings = self.settings
        recall(settings, '虚构彗星')
        memory = index_for(settings.data)
        append(self.log, new_turn('外部追加'), reads(self.log))
        # 另一个独立缓存模拟另一服务，须从同一快照的已读偏移开始。
        from harnesssearch.sessions import SessionCache, scan, snapshot_lock
        with snapshot_lock(settings.data, wait=True):
            stats = scan(settings, SessionCache())
        self.assertEqual((stats['added_turns'], stats['reparsed']), (1, 0))
        with patch.dict(os.environ, HARNESSSEARCH_AUTO_REFRESH='0'):
            answer = recall(settings, '外部追加')
        self.assertIn(str(self.log), [row['path'] for row in answer['results']])
        self.assertIs(index_for(settings.data), memory)

    def test_cwd_ancestors_and_file_fallback(self):
        self.assertTrue(excluded_cwd(r'C:\\Tmp\\HarnessSearch-study-A\\study\\empty', ['*/harnesssearch-study-*']))
        self.assertFalse(excluded_cwd('X:/archive/HarnessSearchOther/one', ['*/HarnessSearch']))
        s = self.settings
        for folder in ('north', 'south'):
            d = s.roots[0]/folder
            d.mkdir()
            (d/'册页.md').write_text('薄荷样本', 'utf8')
        build(s, progress=False)
        answer = recall(s, '薄荷样本')
        self.assertEqual((answer['source'], answer['ambiguous']), ('file_index', True))
        (d/'册页.md').rename(d/'风铃.md')
        self.assertFalse(recall(s, '薄荷样本')['ambiguous'])
        build(s, progress=False)
        self.assertFalse(recall(s, '薄荷样本')['ambiguous'])

    def indexed_names(self, *names):
        paths = []
        for i, name in enumerate(names):
            path = self.settings.roots[0] / str(i) / name
            path.parent.mkdir()
            path.write_text('abc', encoding='utf8')
            paths.append(path)
        build(self.settings, progress=False)
        return paths

    def test_exact_filename_and_stem(self):
        paths = self.indexed_names('记录.md', '记录.md', '会议记录.md')
        for clue in ('记录', '记录.ＭＤ'):
            with self.subTest(clue=clue):
                answer = recall(self.settings, [['备忘', clue]], k=1)
                self.assertTrue(answer['ambiguous'])
                group, = answer['ambiguity']
                self.assertEqual(group['reason'], '多个同名文件')
                self.assertEqual({c['path'] for c in group['candidates']}, set(map(str, paths[:2])))
                for c in group['candidates']:
                    self.assertEqual((c['folder'], c['size']), (str(Path(c['path']).parent), 3))
                    self.assertTrue(c['modified'])
                self.assertIn('确认', answer['advice'])
        limited = replace(self.settings, filename_candidate_limit=1)
        self.assertEqual(len(recall(limited, '记录', k=1)['ambiguity'][0]['candidates']), 1)

    def test_only_one_live_exact_name(self):
        paths = self.indexed_names('记录.md', '记录.md')
        paths[0].rename(paths[0].with_suffix('.old'))
        self.assertFalse(recall(self.settings, '记录')['ambiguous'])

    def test_partial_filename_is_not_exact(self):
        self.indexed_names('会议记录.md', '原始记录.md')
        self.assertFalse(recall(self.settings, '记录')['ambiguous'])

    def test_session_result_and_filename_ambiguity_coexist(self):
        a, b, used = self.indexed_names('记录.md', '记录.md', '项目.md')
        event = dict(new_turn('请记录进度'), sessionId='filename-coexist', cwd=str(used.parent))
        append(self.log.with_name('filename-coexist.jsonl'), event, reads(used))
        answer = recall(self.settings, '记录', k=1)
        self.assertEqual(answer['source'], 'sessions')
        self.assertEqual(answer['results'][0]['path'], str(used))
        self.assertTrue(answer['ambiguous'])
        self.assertEqual({c['path'] for c in answer['ambiguity'][0]['candidates']}, {str(a), str(b)})


if __name__ == '__main__':
    unittest.main()
