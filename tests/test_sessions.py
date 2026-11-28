import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))

from harnesssearch.config import load_settings
from harnesssearch.core import HashTable
from harnesssearch.memory import TopK, bound, index_for, recall
from harnesssearch.sessions import build_sessions, load_snapshot
from harnesssearch.storage import build


def sample_settings(base):
    defaults = load_settings()
    codex, claude, root = base / 'logs', base / 'projects' / 'demo', base / 'material'
    for folder in (codex, claude, root):
        folder.mkdir(parents=True, exist_ok=True)
    for name, folder in [('codex', codex), ('claude', claude)]:
        text = (PROJECT / f'tests/fixtures/recall_{name}.jsonl').read_text('utf8')
        (folder / 'demo.jsonl').write_text(text.rstrip().replace('@ROOT@', root.as_posix()).replace('@URI@', root.as_uri()) + '\n', 'utf8')
    rules = replace(defaults.sessions, retention_days=36500, extra_claude_projects=(), codex_roots=(codex,), claude_projects=claude.parent, agy_brain=base / 'brain',
                    noise=tuple(pattern for pattern in defaults.sessions.noise if '/temp/' not in pattern))
    return replace(defaults, data=base / 'index', roots=(root,), sessions=rules)


class SessionsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.settings = sample_settings(Path(temporary.name))
        self.root, self.data = self.settings.roots[0], self.settings.data
        self.log = self.settings.sessions.codex_roots[0] / 'demo.jsonl'

    def test_formats_compaction_and_graph(self):
        stats = build_sessions(self.settings)
        self.assertEqual((stats['turns'], stats['bad_lines']), (6, 2))
        index = index_for(self.data)
        first = index.turns[index.term('草拟')[0]]
        self.assertEqual(first['time'], '2025-06-01T00:00:00.000000+00:00')
        self.assertEqual(index.term('atlas'), index.term('蓝莓航线'))
        self.assertEqual(index.term('忽略'), [])
        found = index.file_turns[os.path.normcase(self.root / 'notes.md')][0]
        self.assertEqual(index.turn_files[found][str(self.root / 'notes.md')][0], '改')
        self.assertIn(os.path.normcase(self.root / 'star maps/notes.md'), index.file_turns)
        self.assertNotIn(os.path.normcase(self.root / 'AGENTS.md'), index.file_turns)
        self.assertNotIn(os.path.normcase(self.root / 'runner.exe'), index.file_turns)

    def test_portable_defaults_and_local_override(self):
        project = self.root / 'portable'
        config = project / 'config'
        config.mkdir(parents=True)
        for name in ('settings.toml', 'ignore.txt'):
            (config / name).write_bytes((PROJECT / 'config' / name).read_bytes())
        with patch('harnesssearch.config.HOME', project), patch.dict(os.environ, {
            'HOME': str(project), 'USERPROFILE': str(project), 'HARNESSSEARCH_DATA': str(self.data)
        }):
            settings = load_settings()
            self.assertEqual(settings.roots, (project / 'tests/fixtures',))
            errors = StringIO()
            with redirect_stderr(errors):
                self.assertEqual(build_sessions(settings)['logs'], 0)
            for harness in ('codex', 'claude', 'agy'):
                self.assertIn(harness, errors.getvalue())
            local = (config / 'settings.toml').read_text('utf8').replace("['tests/fixtures']", "['my-material']")
            (config / 'settings.local.toml').write_text(local, 'utf8')
            self.assertEqual(load_settings().roots, (project / 'my-material',))

    def test_append_partial_replace_and_shrink(self):
        build_sessions(self.settings)
        self.assertEqual(build_sessions(self.settings)['bytes_read'], 0)
        raw = b'{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"FileChange","changes":{"tail.md":{}}}}}'
        with self.log.open('ab') as stream:
            stream.write(raw[:20])
        self.assertEqual(build_sessions(self.settings)['bytes_read'], 20)
        with self.log.open('ab') as stream:
            stream.write(raw[20:] + b'\n')
        self.assertEqual(build_sessions(self.settings)['bytes_read'], len(raw) + 1)
        self.assertIn(os.path.normcase(self.root / 'tail.md'), index_for(self.data).file_turns)
        new = self.log.with_suffix('.tmp')
        new.write_bytes(b'{}\n' * self.log.stat().st_size)
        new.replace(self.log)
        self.assertEqual(build_sessions(self.settings)['reparsed'], 1)
        self.assertEqual(index_for(self.data).term('草拟'), [])
        self.log.write_bytes(b'[]\n')
        self.assertEqual(build_sessions(self.settings)['bad_lines'], 2)

    def test_window_ranking_filters_and_provenance(self):
        build_sessions(self.settings)
        answer = recall(self.settings, [['atlas', 'unseen'], ['蓝莓']], 'all', since='2025-06-02', until='2025-06-02', harness='codex')
        rows = answer['results']
        self.assertEqual([(Path(row['old_path']).name, row['offset']) for row in rows],
                         [('after.md', 1), ('before.md', -1), ('same.md', 0), ('second pass.md', 2)])
        self.assertEqual((rows[0]['line'], rows[0]['file_turn_line'], rows[0]['matched_groups']), (6, 8, 2))
        self.assertEqual(rows[0]['excerpt'], '校验蓝莓航线 blueAtlas')
        for options in [dict(harness='claude'), dict(since='2025-06-03'), dict(until='2025-06-01')]:
            self.assertFalse(recall(self.settings, [['atlas']], **options)['results'])
        self.assertEqual(recall(self.settings, [['atlas'], ['unseen']], 'any', k=1)['results'][0]['matched_groups'], 1)
        self.assertFalse(recall(self.settings, [['atlas'], ['unseen']], 'all')['results'])

    def test_identity_move_and_fallback(self):
        old = self.root / 'after.md'
        old.write_text('独一无二的文件线索', 'utf8')
        build_sessions(self.settings)
        new = self.root / 'renamed.md'
        old.rename(new)
        old.write_text('替代品', 'utf8')
        build(self.settings, progress=False)
        moved = recall(self.settings, [['atlas']], k=1)['results'][0]
        self.assertEqual((moved['status'], moved['path'], moved['old_path']), ('moved', str(new), str(old)))
        answer = recall(self.settings, [['文件线索']])
        self.assertEqual((answer['source'], answer['results'][0]['path']), ('file_index', str(new)))

    def test_name_move_and_ambiguity(self):
        build_sessions(self.settings)
        for folder in ('another', 'duplicate'):
            target = self.root / folder / 'after.md'
            target.parent.mkdir()
            target.touch()
            build(self.settings, progress=False)
            row = recall(self.settings, [['atlas']], k=1)['results'][0]
            self.assertEqual(row['status'], 'moved' if folder == 'another' else 'missing')

    def test_exclusions_invalidate_snapshot(self):
        build_sessions(self.settings)
        rules = replace(self.settings.sessions, exclude_session_ids=('fictional-atlas',), exclude_cwds=(self.root.as_posix(),))
        self.assertEqual(build_sessions(replace(self.settings, sessions=rules))['turns'], 0)
        self.assertFalse(any(state['turns'] for state in load_snapshot(self.data)['logs'].values()))

    def test_bad_unicode_and_inverted_dates(self):
        with self.log.open('ab') as stream:
            stream.write(b'{"type":"event_msg","timestamp":"2025-01-01","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"type":"text","text":"\\ud800"}]}}}\n')
        self.assertEqual(build_sessions(self.settings)['bad_lines'], 3)
        with self.assertRaises(ValueError):
            recall(self.settings, [['atlas']], since='2025-06-05', until='2025-06-01')

    def test_fallback_rejects_replacement_at_same_path(self):
        target = self.root / 'unrelated.md'
        target.write_text('独特文件线索', 'utf8')
        build(self.settings, progress=False)
        target.rename(self.root / 'elsewhere.md')
        target.write_text('完全不同的文件', 'utf8')
        row = recall(self.settings, [['独特文件线索']])['results'][0]
        self.assertEqual((row['status'], row['path']), ('missing', None))

    def test_structures(self):
        table = HashTable(1)
        heap = TopK(3)
        for number in (8, 7, 1, 5, 10, 9, 22, 2):
            table.put(str(number), number)
            heap.offer(number)
        self.assertEqual(sorted(heap.heap), [9, 10, 22])
        self.assertEqual(table.get('22'), 22)
        times = [('a', 0), ('b', 1), ('b', 2)]
        self.assertEqual((bound(times, 'b'), bound(times, 'b', True)), (1, 3))
