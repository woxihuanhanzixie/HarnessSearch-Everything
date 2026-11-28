"""v2.2 验收。客户端替身只记录调用、更新临时目录内的模拟注册状态。"""
import io
import json
import os
import shutil
import sqlite3
import tempfile
import tomllib
import unittest
import warnings
from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_sessions import PROJECT, sample_settings
from harnesssearch import administration as admin, config, logs, storage
from harnesssearch.cli import main
from harnesssearch.memory import recall
from harnesssearch.search import search
from harnesssearch.sessions import build_sessions, load_snapshot


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.settings = sample_settings(self.base)
        self.root = self.settings.roots[0]

    def test_missing_retention_and_watermark_after_reparse(self):
        rules = replace(self.settings.sessions, retention_days=90, refresh_interval_sec=0)
        settings = replace(self.settings, sessions=rules)
        self.enterContext(patch.dict(os.environ, HARNESSSEARCH_AUTO_REFRESH='1'))
        log = rules.claude_projects/'demo/demo.jsonl'
        target = self.root/'报表.md'
        target.touch()
        now = datetime.now(timezone.utc)
        def user(days, text):
            return dict(type='user', cwd=str(self.root), timestamp=(now-timedelta(days=days)).isoformat(),
                        message=dict(content=text))
        def read():
            return dict(type='assistant', message=dict(content=[dict(type='tool_use', name='Read',
                                                                     input=dict(file_path=str(target)))]))
        events = [user(93, '春季草案'), read(), user(3, '冬季定稿'), read()]
        content = ''.join(json.dumps(e)+'\n' for e in events)
        log.write_text(content, 'utf8')
        self.assertEqual(recall(settings, '冬季定稿')['results'][0]['line'], 3)
        saved = load_snapshot(settings.data)['logs'][str(log)]
        self.assertEqual(len(saved['turns']), 1)
        self.assertEqual(saved['pruned_through'], events[0]['timestamp'])
        away = log.with_suffix('.away')
        log.rename(away)
        row, = recall(settings, '冬季定稿')['results']
        self.assertTrue(row['source_missing'] and row['file_turn_source_missing'])
        self.assertIn('源日志已删除', row['source_note'])
        self.assertIn('不可回查', row['source_note'])
        self.assertEqual((row['log'], row['line'], row['file_turn_line']), (str(log), 3, 3))
        again = recall(settings, '冬季定稿')['results'][0]
        self.assertEqual(row['source_missing_since'], again['source_missing_since'])
        # 同路径换文件并延长保留期，强制全读，旧轮次仍受该日志的水位限制。
        log.write_text(content, 'utf8')
        longer = replace(settings, sessions=replace(rules, retention_days=150))
        self.assertGreater(build_sessions(longer)['reparsed'], 0)
        self.assertFalse(recall(longer, '春季草案')['results'])
        self.assertNotIn('source_missing', recall(longer, '冬季定稿')['results'][0])
        self.assertEqual(build_sessions(longer)['bytes_read'], 0)
        # 不再写入日志，单纯缩短期限也必须修剪已经缺失的来源。
        log.rename(log.with_suffix('.gone'))
        short = replace(settings, sessions=replace(rules, retention_days=1))
        self.assertEqual(build_sessions(short)['pruned_turns'], 1)
        self.assertFalse(recall(short, '冬季定稿')['results'])

    def test_clock_rollback_and_new_exclusion(self):
        rules = replace(self.settings.sessions, retention_days=90)
        settings = replace(self.settings, sessions=rules)
        log = rules.claude_projects/'demo/demo.jsonl'
        now = datetime.now(timezone.utc)
        def user(days, content):
            return dict(type='user', cwd=str(self.root), timestamp=(now-timedelta(days=days)).isoformat(),
                        message=dict(content=content))
        log.write_text('\n'.join(json.dumps(e) for e in [user(1, '保留轮'), user(95, '过期轮')])+'\n', 'utf8')
        build_sessions(settings)
        # 物理日志的最后一轮已超期，晚到的文件操作不能挂到幸存的轮次上。
        action = dict(type='assistant', message=dict(content=[dict(type='tool_use', name='Read',
                                                                   input=dict(file_path=str(self.root/'late.md')))]))
        with log.open('a', encoding='utf8') as stream:
            print(json.dumps(action), file=stream)
        build_sessions(settings)
        turn, = load_snapshot(settings.data)['logs'][str(log)]['turns']
        self.assertEqual((turn['user'], turn['files']), ('保留轮', {}))
        log.rename(log.with_suffix('.gone'))
        build_sessions(settings)
        excluded = replace(settings, sessions=replace(rules, exclude_cwds=(*rules.exclude_cwds, str(self.root))))
        build_sessions(excluded)
        self.assertNotIn(str(log), load_snapshot(settings.data)['logs'])

    def test_incremental_equivalence_and_rollback(self):
        settings = self.settings
        originals = ['b', 'c', 'd', 'e', 'f']
        for name in originals:
            (self.root/(name+'.md')).write_text('needle 旧正文', 'utf8')
        storage.build(settings, progress=False)
        (self.root/'a.md').write_text('needle 名单', 'utf8')
        (self.root/'c.md').write_text('needle 新正文改动', 'utf8')
        (self.root/'d.md').rename(self.base/'outside')
        (self.root/'e.md').rename(self.root/'z.md')
        # 同路径、大小和 mtime 相同，但身份已变。
        path = self.root/'f.md'
        stat = path.stat()
        path.rename(self.base/'former')
        path.write_text('needle 替换词', 'utf8')
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with patch.object(storage, 'extract', wraps=storage.extract) as extractor:
            delta = storage.build(settings, progress=False, incremental=True)
        self.assertEqual({call.args[0].stem for call in extractor.call_args_list}, {'a','c','z','f'})
        self.assertEqual((delta['extracted'], delta['removed'], delta['files']), (4, 2, 5))
        full = replace(settings, data=self.base/'full')
        storage.build(full, progress=False)
        for term in ('needle', '旧正文', '新正文', '替换词', '名单', 'd.md', 'z.md'):
            self.assertEqual(search(settings.data, term)['results'], search(full.data, term)['results'])
        with patch.object(storage, 'extract', side_effect=AssertionError('未变化文件不应重新提取')):
            unchanged = storage.build(settings, incremental=True)
            self.assertEqual((unchanged['extracted'], unchanged['version']), (0, delta['version']))
        previous = search(settings.data, 'needle')
        (self.root/'c.md').write_text('another change', 'utf8')
        with patch.object(storage, 'add_file', side_effect=sqlite3.OperationalError('注入中断')):
            with self.assertRaises(sqlite3.OperationalError):
                storage.build(settings, incremental=True)
        self.assertEqual(search(settings.data, 'needle'), previous)

    def test_incremental_skips_denied_directory(self):
        denied = self.root / 'blocked'
        denied.mkdir()
        retained = denied / 'old.md'
        retained.write_text('hiddenneedle', 'utf8')
        gone = self.root / 'blocked-other.md'
        gone.touch()
        storage.build(self.settings)
        gone.rename(self.base / 'outside.md')
        (self.root / 'new.md').write_text('newneedle', 'utf8')
        scandir = os.scandir

        def selective_scandir(path):
            if Path(path) == denied:
                raise PermissionError(13, 'Access denied', str(path))
            return scandir(path)

        with (
            patch.object(config, 'load_settings', return_value=self.settings),
            patch.object(admin, 'clients', return_value=[]),
            patch.object(admin, 'task_status', return_value=False),
        ):
            output = io.StringIO()
            with patch.object(os, 'scandir', side_effect=selective_scandir), redirect_stdout(output):
                self.assertIsNone(main(['maintain']))
            line = output.getvalue().strip()
            self.assertIn('文件 2 个，重新提取 1 个，移除 1 个，扫描错误 1 处，未能复核 1 个', line)
            with closing(storage.open_index(self.settings.data)) as db:
                snap = json.loads(db.execute("SELECT value FROM info WHERE key='snapshot'").fetchone()[0])
            self.assertEqual(snap['unverified_paths'], [str(retained)])
            self.assertEqual(snap['counts']['scan_errors'], 1)
            output = io.StringIO()
            with redirect_stdout(output):
                main(['doctor'])
            report = json.loads(output.getvalue())
            self.assertEqual(report['last_maintain'], line)
            self.assertEqual(report['index.sqlite3']['scan_errors'], 1)
            self.assertEqual(report['index.sqlite3']['unverified_files'], 1)
            self.assertIn(str(denied), report['index.sqlite3']['scan_error_examples'][0])
        retained_hit, = search(self.settings.data, 'hiddenneedle')['results']
        self.assertTrue(retained_hit['scan_unverified'])
        fresh_hit, = search(self.settings.data, 'newneedle')['results']
        self.assertNotIn('scan_unverified', fresh_hit)
        with patch.object(os, 'scandir', side_effect=selective_scandir):
            full = storage.build(self.settings)
        self.assertEqual(full['unverified_paths'], [str(retained)])
        self.assertEqual(full['counts']['scan_errors'], 1)
        recovered = storage.build(self.settings, incremental=True)
        self.assertEqual((recovered['unverified_paths'], recovered['extracted']), ([], 1))
        self.assertNotIn('scan_unverified', search(self.settings.data, 'hiddenneedle')['results'][0])

    def test_disappearing_file_keeps_last_body_until_rescan(self):
        path = self.root / 'changed.md'
        path.write_text('originalneedle', 'utf8')
        storage.build(self.settings)
        path.write_text('replacementneedle', 'utf8')
        with patch.object(storage, 'extract', side_effect=FileNotFoundError(2, 'gone', str(path))):
            delta = storage.build(self.settings, incremental=True)
        self.assertEqual((delta['unverified_paths'], delta['removed']), ([str(path)], 0))
        self.assertTrue(search(self.settings.data, 'originalneedle')['results'])
        path.rename(self.base / 'outside.md')
        delta = storage.build(self.settings, incremental=True)
        self.assertEqual((delta['unverified_paths'], delta['removed']), ([], 1))

    def test_maintain_python_input_syntax_warning(self):
        # Python 3.11 解析到第 75 行时会报告 invalid decimal literal。
        (self.root / 'sample.py').write_text('\n' * 74 + 'x = 1if True else 2', 'utf8')
        with patch.object(config, 'load_settings', return_value=self.settings), redirect_stdout(io.StringIO()):
            with warnings.catch_warnings(record=True) as captured:
                warnings.simplefilter('always', SyntaxWarning)
                self.assertIsNone(main(['maintain']))
        self.assertFalse([w for w in captured if issubclass(w.category, SyntaxWarning)])
        self.assertTrue(search(self.settings.data, 'sample.py')['results'])

    def test_log_rotation_three_backups(self):
        for name in ('recall_calls.jsonl', 'maintain.log'):
            log = self.base/name
            for i in range(5):
                log.write_bytes(bytes([65+i])*(5*1024*1024+1))
                logs.write_log(log)
            self.assertEqual([log.with_name(name+'.'+str(i)).read_bytes()[0] for i in (1,2,3)], [69,68,67])
            self.assertFalse(log.with_name(name+'.4').exists())
            self.assertEqual(log.stat().st_size, 0)
            logs.write_log(log, '继续写入')
            self.assertEqual(log.read_text('utf8').strip(), '继续写入')

    def test_wizard_doctor_maintain_uninstall(self):
        project = self.base/'portable'
        (project/'config').mkdir(parents=True)
        for name in ('settings.toml', 'ignore.txt'):
            shutil.copy(PROJECT/'config'/name, project/'config')
        profile = self.base/'user'
        data = self.base/'isolated-data'
        homes = [profile/'.codex', profile/'.codex-profiles/B/codex-home', self.base/'custom codex']
        custom_claude = self.base/'custom claude'
        for p in [*homes, profile/'.claude', custom_claude, profile/'.gemini/antigravity-cli/brain']:
            p.mkdir(parents=True)
        (homes[0]/'config.toml').write_text('[mcp_servers.HarnessSearch]\n', 'utf8')
        for source in ('sessions', 'archived_sessions'):
            folder = homes[0]/source
            folder.mkdir()
            (folder/'part.jsonl').write_text('{"type":"session_meta","payload":{"id":"same-session"}}\n', 'utf8')
        self.enterContext(patch.object(config, 'HOME', project))
        self.enterContext(patch.object(admin.shutil, 'which', return_value='agy.exe'))
        self.enterContext(patch.dict(os.environ, USERPROFILE=str(profile), CODEX_HOME=str(homes[-1]),
                                    CLAUDE_CONFIG_DIR=str(custom_claude), HARNESSSEARCH_DATA=str(data)))
        path = config.settings_path()
        original = b'# custom\nroots=[]\nretention_days=17\n[custom]\nkey="keep"\n[sessions]\nexclude_cwds=["*/author-added"]\n'
        path.write_bytes(original)
        task = False
        calls = []
        def execute(args, env):
            nonlocal task
            calls.append(args)
            if args[0] == 'schtasks':
                if args[1] == '/Query' and not task:
                    return 1, '', 'cannot find the file specified'
                if args[1] == '/Create':
                    self.assertEqual(args[args.index('/ST')+1], '04:20')
                    self.assertIn('maintain', args[-1])
                    task = True
                elif args[1] == '/Delete':
                    task = False
            else:
                add = 'add' in args
                self.assertIn('harnesssearch', [a.casefold() for a in args])
                if add:
                    self.assertEqual(args[-4:-2], ['-X','utf8'])
                    self.assertEqual(args[-1], 'serve')
                if args[0] == 'codex':
                    h = Path(env['CODEX_HOME'])
                    self.assertIn(h, homes)
                    (h/'config.toml').write_text('[mcp_servers.harnesssearch]' if add else '', 'utf8')
                elif args[0] == 'agy':
                    where = profile/'.gemini/config'
                    where.mkdir(exist_ok=True)
                    (where/'mcp_config.json').write_text(json.dumps(dict(mcpServers={'harnesssearch': {}} if add else {})), 'utf8')
                else:
                    self.assertIn('--scope', args)
                    where = Path(env.get('CLAUDE_CONFIG_DIR', profile))
                    self.assertIn(where, (custom_claude, profile))
                    (where/'.claude.json').write_text(json.dumps(dict(mcpServers={'harnesssearch':{}} if add else {})), 'utf8')
            return 0, '', ''
        self.enterContext(patch.object(admin, 'run_external', side_effect=execute))
        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(list(args))
            self.assertIn(code, (None,0))
            return output.getvalue()
        cli('init', '--yes', '--client', 'agy', '--roots', str(self.root))
        self.assertEqual([cmd[0] for cmd in calls if 'add' in cmd], ['agy'])
        cli('init', '--yes')
        self.assertFalse(task)
        self.assertEqual(sum('add' in cmd for cmd in calls), 5)
        self.assertTrue((data/'index.sqlite3').is_file())
        self.assertIn(original, [p.read_bytes() for p in path.parent.glob('*.bak')])
        self.assertEqual(tomllib.loads(path.read_text('utf8'))['custom'], {'key':'keep'})
        self.assertEqual(config.load_settings().sessions.exclude_cwds, ('*/author-added',))
        guides = [*(h/'AGENTS.md' for h in homes), profile/'.claude/CLAUDE.md', custom_claude/'CLAUDE.md',
                  profile/'.gemini/GEMINI.md']
        self.assertFalse(any(p.exists() for p in guides))
        guides[0].write_text('保留账户原有约定。', encoding='utf-8-sig')
        original_guide = guides[0].read_bytes()
        cli('init', '--yes', '--recall-rule')
        cli('init', '--yes', '--recall-rule', '--task', '--task-time', '04:20')
        self.assertTrue(guides[0].read_bytes().startswith(original_guide))
        for guide in guides:
            self.assertEqual(guide.read_text('utf-8-sig').count(admin.CONVENTION), 1)
        self.assertEqual(sum('add' in cmd for cmd in calls), 5)
        report = json.loads(cli('doctor'))
        self.assertEqual((len(report['clients']), report['retention_days'], report['scheduled_task']), (6,17,True))
        account = next(row for row in report['clients'] if row['home'] == str(homes[0]))
        self.assertEqual((account['sessions'], account['session_logs'], account['unidentified_logs']), (1,2,0))
        self.assertTrue(all(row['mcp'] and row['recall_rule'] for row in report['clients']))
        line = cli('maintain').strip()
        self.assertEqual(json.loads(cli('doctor'))['last_maintain'], line)
        cli('uninstall')
        self.assertEqual(sum('remove' in cmd for cmd in calls), 6)
        self.assertFalse(task)
        self.assertTrue((data/'index.sqlite3').is_file())
        with patch('builtins.input', side_effect=['y','cancel']):
            cli('uninstall','--purge')
        self.assertTrue(data.exists())
        with patch('builtins.input', side_effect=['y','PURGE']):
            cli('uninstall','--purge')
        self.assertFalse(data.exists())
