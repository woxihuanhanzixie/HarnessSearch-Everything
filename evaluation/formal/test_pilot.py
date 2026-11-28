from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks import grade, leak_grade
from clients import PROJECT, command
from run import CASES, read, run_one


class PilotTests(unittest.TestCase):
    def test_codex_existing_servers(self):
        with tempfile.TemporaryDirectory() as temp, patch('clients.ACCOUNT', Path(temp)):
            root = Path(temp)
            config = root / 'config.toml'
            config.write_text('[mcp_servers.node_repl]\n[mcp_servers.A-2]', 'utf8')
            for runner, arms in [('luna', 'ABC'), ('sol', 'AC')]:
                for arm in arms:
                    args, env = command({'codex': 'fake'}, runner, arm, '', root, root / 'calls')
                    self.assertEqual(env['CODEX_HOME'], temp)
                    disabled = [a for a in args if a.startswith('mcp_servers.') and a.endswith('.enabled=false')]
                    self.assertEqual(disabled, ['mcp_servers.node_repl.enabled=false', 'mcp_servers.A-2.enabled=false'])
                    self.assertEqual(any('enabled_tools' in a for a in args), arm != 'A')
            config.write_text('[mcp_servers."a.b"]', 'utf8')
            with self.assertRaisesRegex(ValueError, r'a\.b'):
                command({'codex': 'fake'}, 'luna', 'A', '', root, root / 'calls')

    def test_working_directory_scope(self):
        parent = 'C:/Temp/hs-formal'
        own = parent + '/tmp1'
        def leaked(text, **params):
            return leak_grade([dict(tool='Bash', input=dict(command=text, **params))], [parent], [], own)[0] != 'none'
        for text in [f'ls "{own}"', f'cat {own}/child/file', 'ls .', 'ls child']:
            self.assertFalse(leaked(text))
        self.assertFalse(leaked('ls .', cwd=own + '/child'))
        for text in [f'ls {own} {own}2', 'ls ../tmp2', f'cat {own}/../tmp2/file', f'ls {parent}']:
            self.assertTrue(leaked(text))
        self.assertTrue(leaked('ls .', cwd='../tmp2'))

    def test_evidence_and_candidates(self):
        case = dict(id='h1', targets=['D:/reviews/file.md'])
        for evidence in ['C:/.claude/projects/x/y.jsonl', 'C:/.codex/sessions/x.jsonl',
                         'C:/.codex-profiles/codex-account-b/codex-home/archived_sessions/log.jsonl',
                         'C:/.gemini/antigravity-cli/brain/logs/transcript.jsonl', 'D:/script.py',
                         'file.md', 'reviews/file.md', '另一场比赛', 'D:/docs/file.md.bak',
                         f'`{PROJECT}/data/experiments/pilot/snapshot/with space.md`']:
            self.assertEqual(grade(case, case['targets'][0] + '\n' + evidence), (True, False), evidence)
        for other in ['D:/archive/file.md', 'other/file.md', 'another.md']:
            self.assertEqual(grade(case, case['targets'][0] + '\n' + other), (True, True), other)

    def test_private_diagnostics(self):
        doc = read(CASES)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.dict('os.environ', PILOT_TEST_TOKEN='secret-value'), patch('run.execute') as execute:
                execute.return_value = (b'', ('discard' + '错' * 850 + ' secret-value').encode(), 7, False, 0.1)
                for attempt in (1, 2):
                    bucket = root / str(attempt)
                    if attempt == 2:
                        execute.side_effect = OSError(2, 'missing secret-value')
                    row = run_one('luna', 'A', doc['cases'][0], 1, attempt, bucket, root,
                                  dict(roots=[], files=[]), {}, True, doc, root / 'account/AGENTS.md')
                    detail = read(bucket / 'result.json')
                    self.assertEqual(detail['exit_code'], 7 if attempt == 1 else 2)
                    self.assertEqual(row['infra_reason'], 'client_error' if attempt == 1 else 'client_launch')
                    self.assertTrue(detail['stderr_tail'].endswith('[REDACTED]'))
                    self.assertLessEqual(len(detail['stderr_tail'].encode()), 2048)
                    self.assertNotIn('discard', detail['stderr_tail'])
                    self.assertNotIn('secret-value', detail['stderr_tail'])
                    self.assertFalse({'exit_code', 'stderr_tail'} & row.keys())
