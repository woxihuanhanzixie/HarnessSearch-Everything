"""所有进程、全局指令和实验数据在独立的临时目录中演练。"""

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from clients import command, infra_reason
from recovery import BEGIN, END, GlobalGuard, process_stamp, read, sha, write
from run import CASES, DEFAULT_ID, HERE


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / '模拟 AGENTS.md'
        self.original = b'\xef\xbb\xbf# Test\r\n\r\nlast line'
        self.path.write_bytes(self.original)
        self.private = self.root / 'experiment'
        self.state = {}
        self.guard = GlobalGuard(self.path, self.private, self.state)
        self.digest = self.guard.recover()

    def restored(self):
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(sha(self.path), self.digest)
        self.assertFalse(read(self.private / 'state.json')['global_guard']['modified'])

    def test_normal(self):
        with self.guard.injected('约定'):
            self.assertEqual(self.guard.backup.read_bytes(), self.original)
            self.assertTrue(self.path.read_bytes().endswith(b'\r\n' + END + b'\r\n'))
            self.assertTrue(read(self.private / 'state.json')['global_guard']['modified'])
        self.restored()

    def test_exception_and_interrupt(self):
        for error in (ValueError, KeyboardInterrupt):
            with self.assertRaises(error), self.guard.injected('约定'):
                raise error()
            self.restored()

    def restart(self, flag, partial=False):
        with self.guard.injected('约定'):
            snapshot = read(self.private / 'state.json')
            modified = self.path.read_bytes()
        snapshot['global_guard']['modified'] = flag
        if not flag:
            del snapshot['global_guard']['suffix']
        write(self.private / 'state.json', snapshot)
        self.path.write_bytes(modified[:-30] if partial else modified)
        GlobalGuard(self.path, self.private, snapshot).recover()
        self.restored()

    def test_restart_flag_with_partial_append(self):
        self.restart(True, True)

    def test_restart_marker_only(self):
        self.restart(False)

    def test_bad_backup_stops(self):
        with self.guard.injected('约定'):
            marked = self.path.read_bytes()
        self.path.write_bytes(marked)
        self.guard.backup.write_bytes(b'wrong')
        with self.assertRaisesRegex(RuntimeError, 'SHA-256'):
            self.guard.recover()
        self.assertEqual(self.path.read_bytes(), marked)

    def test_error_sources_and_timeout(self):
        for stderr, expected in [('HTTP 503', 'server'), ('HTTP 429', 'rate_limit'), ('usage limit', 'usage_limit'),
                                 ('401 Unauthorized', 'authentication'), ('insufficient_balance', 'balance'),
                                 ('connection reset', 'connection')]:
            self.assertEqual(infra_reason(b'', stderr.encode(), 1, False), expected)
        self.assertEqual(infra_reason(b'{"type":"turn.failed"}', b'', 0, False), 'client_error')
        self.assertEqual(infra_reason(b'{"type":"error"}', b'', 0, False), 'client_error')
        self.assertEqual(infra_reason(b'{"type":"result","is_error":true}', b'', 0, False), 'client_error')
        self.assertEqual(infra_reason(b'', b'', 3, False), 'client_error')
        self.assertIsNone(infra_reason(b'', b'connection error', 1, True))
        self.assertIsNone(infra_reason(b'{"type":"result","result":"HTTP 503"}', b'', 0, False))

    def test_convention_placement(self):
        doc = read(CASES)
        (self.root / 'config.toml').write_text('', 'utf8')
        for runner in ('luna', 'sol', 'deepseek'):
            for arm in 'AC':
                with patch('clients.ACCOUNT', self.root), patch('clients.deepseek_env', return_value={}):
                    args, _ = command(dict(codex='fake', claude='fake'), runner, arm,
                                      doc['convention'] if arm == 'C' else '', self.root, self.path)
                self.assertEqual(doc['convention'] in args, (runner, arm) == ('deepseek', 'C'))
                self.assertNotIn('project_doc_max_bytes=0', args)
                self.assertFalse(any('developer_instructions=' in arg for arg in args))


@unittest.skipUnless(os.name == 'nt', 'Windows 长跑入口')
class ProcessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='hs recovery ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.private = self.root / 'private' / DEFAULT_ID
        self.public = self.root / 'public' / DEFAULT_ID
        self.path = self.root / 'mock-account/AGENTS.md'
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', HS_FAKE_INFRA='', HS_FAKE_DELAY='')
        self.entry = [sys.executable, '-B', '-X', 'utf8', str(HERE / 'run.py')]
        self.offline = ['--dry-run', '--offline-root', str(self.root)]

    def cli(self, *args, code=0, env=None):
        result = subprocess.run(self.entry + list(args) + self.offline, env=env or self.env, timeout=120,
                                capture_output=True, encoding='utf8')
        self.assertEqual(result.returncode, code, result.stderr + result.stdout[-1000:])
        return result.stdout

    def current(self):
        return read(self.private / 'state.json')

    def wait_for(self, condition):
        until = time.monotonic() + 30
        while time.monotonic() < until:
            if condition():
                return
            time.sleep(.05)
        self.fail('等待实验状态超时')

    def kill_worker(self):
        # 使用状态中实际持锁的 Python PID，venv 入口进程可能仅负责转发。
        pid = self.current()['pid']
        handle = ctypes.windll.kernel32.OpenProcess(0x100001, False, pid)
        self.assertTrue(handle)
        try:
            self.assertTrue(ctypes.windll.kernel32.TerminateProcess(handle, 9))
            self.assertEqual(ctypes.windll.kernel32.WaitForSingleObject(handle, 10000), 0)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)

    def assert_clean(self):
        state = self.current()
        self.assertEqual(sha(self.path), state['global_guard']['original_sha256'])
        self.assertFalse(state['global_guard']['modified'])
        self.assertFalse((self.private / 'run.lock').exists())
        self.assertFalse(list(self.root.rglob('*.tmp')))

    def test_detached_kill_and_resume_full_plan(self):
        result = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                                 str(HERE / 'start_detached.ps1'), '-DryRun', '-OfflineRoot', str(self.root)],
                                env=dict(self.env, HS_FAKE_DELAY='.35'), capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr)
        runs = self.public / 'runs'
        self.wait_for(lambda: len(list(runs.glob('*.json'))) >= 2)
        try:
            status = json.loads(self.cli('status'))
            self.assertTrue(status['process_running'])
            self.cli('run', '--plan', code=1)
            first = {p: p.stat().st_mtime_ns for p in runs.glob('*.json')}
        finally:
            self.kill_worker()
        self.assertTrue((self.private / 'run.lock').is_file())
        (runs / 'abandoned.tmp').touch()
        self.assertIn('global_original=true', self.cli('restore-global'))
        self.assertFalse(json.loads(self.cli('status'))['process_running'])
        out = self.cli('run', '--plan')
        self.assertGreaterEqual(json.loads(out.splitlines()[-1])['skipped'], len(first))
        self.assertTrue(all(p.stat().st_mtime_ns == stamp for p, stamp in first.items()))
        self.assertEqual(set(self.current()['stages'].values()), {'done'})
        stats = json.loads(self.cli('summarize'))
        self.assertEqual(stats['counts'], dict(infra_error=0, timeout=3, leak=8))
        self.assertEqual(sum(v['n'] for v in stats['by_runner_arm'].values()), 272)
        self.assertEqual(json.loads(self.cli('run', '--rerun-timeouts').splitlines()[-1])['rerun'], 3)
        self.assertEqual(json.loads(self.cli('run', '--rerun-timeouts').splitlines()[-1])['rerun'], 0)
        self.assertIn('luna-', (self.private / 'console.log').read_text('utf8'))
        self.assert_clean()

    def test_codex_c_hard_kill_then_auto_recovery(self):
        cmd = ['run', '--runner', 'sol', '--arms', 'C', '--rep', '1']
        proc = subprocess.Popen(self.entry + cmd + self.offline, env=dict(self.env, HS_FAKE_DELAY='1.5', HS_FAKE_REPORT_PID='1'),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.wait_for(lambda: (self.public / 'runs/sol-C-phys-1.json').exists())
            self.assertIn(BEGIN, self.path.read_bytes())
            self.cli('restore-global', code=1)
            def child_pid():
                for path in (self.private / 'runs/sol-C-rl-1').glob('*/calls.pid'):
                    value = path.read_text('ascii')
                    if value and process_stamp(int(value)) is not None:
                        return int(value)
            self.wait_for(child_pid)
            child = child_pid()
        finally:
            self.kill_worker()
            proc.wait(10)
        self.wait_for(lambda: process_stamp(child) is None)
        self.assertTrue(self.current()['global_guard']['modified'])
        (self.private / 'unfinished.tmp').touch()
        # 直接重复原命令：若没先恢复，会重复注入或覆盖原始备份。
        out = self.cli(*cmd)
        self.assertGreaterEqual(json.loads(out.splitlines()[-1])['skipped'], 1)
        self.assertEqual(sha(self.private / 'AGENTS.md.backup'), sha(self.path))
        self.assert_clean()

    def test_lock_pid_and_idle_hash_drift(self):
        self.cli('status')
        pid = os.getpid()
        lock = self.private / 'run.lock'
        write(lock, dict(pid=pid, created=process_stamp(pid)))
        self.assertTrue(json.loads(self.cli('status'))['process_running'])
        self.cli('restore-global', code=1)
        write(lock, dict(pid=pid, created=0))
        self.cli('restore-global')
        self.assertFalse(lock.exists())
        self.path.write_bytes(b'unrelated edit')
        status = json.loads(self.cli('status', code=1))
        self.assertFalse(status['global_original'])
        self.assertEqual(self.path.read_bytes(), b'unrelated edit')

    def test_pause_and_repeat_infra_retry(self):
        failed = dict(self.env, HS_FAKE_INFRA='1')
        self.cli('run', '--runner', 'luna', '--arms', 'C', code=1, env=failed)
        state = self.current()
        self.assertEqual(state['stages']['luna-C'], 'paused')
        self.assertIn('3', state['pause_reason'])
        self.assertTrue(state['paused_at'])
        self.assert_clean()
        stats = json.loads(self.cli('summarize'))
        self.assertEqual(stats['counts']['infra_error'], 3)
        records = stats['infra_records']
        self.assertEqual(records, json.loads(self.cli('status'))['infra_records'])
        self.assertEqual(set(records), set(stats['infra_error']))
        self.assertTrue(all(Path(p).is_file() for p in records.values()))
        self.assertEqual(stats['by_runner_arm']['luna/C']['accuracy']['denominator'], 0)
        self.cli('retry-infra', code=1, env=failed)
        self.cli('retry-infra')
        stats = json.loads(self.cli('summarize'))
        self.assertEqual(stats['counts']['infra_error'], 0)
        self.assertEqual(stats['by_runner_arm']['luna/C']['accuracy']['denominator'], 3)
        self.assertEqual(len(stats['archived_infra']), 6)
        self.assertEqual(set(stats['archived_infra_records']), set(stats['archived_infra']))
        self.assertTrue(all(Path(p).is_file() for p in stats['archived_infra_records'].values()))
        self.assertEqual(len(list((self.public / 'runs').glob('*.json'))), 3)
        self.assert_clean()


if __name__ == '__main__':
    unittest.main()
