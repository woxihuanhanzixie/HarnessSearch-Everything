"""使用官方 MCP 客户端，从另一个工作目录启动实际服务并走完工具调用。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from harnesssearch.config import load_settings
from harnesssearch.storage import build
from harnesssearch.sessions import build_sessions
from test_sessions import sample_settings
from test_agy import call as native_call, result as native_result, user as native_user


@asynccontextmanager
async def connected(data, entry=PROJECT/'scripts/harnesssearch.py', **env):
    params = StdioServerParameters(command=sys.executable,
                                   args=['-X', 'utf8', str(entry), 'serve'],
                                   cwd=data.parent, env={**os.environ, "HARNESSSEARCH_DATA": str(data), "HARNESSSEARCH_AUTO_REFRESH": "0", **env})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        yield client


class StdioTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_refresh_over_stdio(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = sample_settings(base)
            portable = base / 'app'
            shutil.copytree(PROJECT/'src', portable/'src', ignore=shutil.ignore_patterns('__pycache__'))
            (portable/'scripts').mkdir()
            entry = portable/'scripts/harnesssearch.py'
            shutil.copyfile(PROJECT/'scripts/harnesssearch.py', entry)
            (portable/'config').mkdir()
            shutil.copyfile(PROJECT/'config/ignore.txt', portable/'config/ignore.txt')
            rules = settings.sessions
            (portable/'config/settings.toml').write_text(
                f'roots=[]\nmax_content_mib=1\nretention_days=36500\n[sessions]\nrefresh_interval_sec=0\n'
                f'codex_roots=["{rules.codex_roots[0].as_posix()}"]\n'
                f'claude_projects="{rules.claude_projects.as_posix()}"\nagy_brain="{rules.agy_brain.as_posix()}"\n'
                'exclude_cwds=[]\nexclude_session_ids=[]\nnoise=[]\n', 'utf8')
            target = settings.roots[0]/'Mixed Case.md'
            target.touch()
            async with connected(settings.data, entry, HARNESSSEARCH_AUTO_REFRESH='1') as client:
                first = (await client.call_tool('index_status', {})).structuredContent
                self.assertEqual(first['refresh']['added_turns'], 6)
                log = rules.claude_projects/'demo/demo.jsonl'
                events = [dict(type='user', timestamp='2025-08-01', message=dict(content='铃兰核对')),
                          dict(type='assistant', message=dict(content=[dict(type='tool_use', name='Write',
                                                                       input={'file_path': str(target)})]))]
                with log.open('a', encoding='utf8') as stream:
                    for event in events:
                        print(json.dumps(event), file=stream)
                answer = (await client.call_tool('recall', {'groups':'铃兰核对'})).structuredContent
                self.assertEqual((answer['refresh']['added_turns'], answer['results'][0]['path']), (1, str(target)))
                for clue in (str(target), f'请读 {target}里的标题'):
                    given = (await client.call_tool('recall', {'groups':clue})).structuredContent
                    self.assertEqual((given['source'], given['results'][0]['path']), ('given_path', str(target)))

    async def test_recall_only_experiment_service(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / 'index'
            log = Path(temp) / 'run' / 'calls.jsonl'
            async with connected(data, HARNESSSEARCH_CALL_LOG=str(log), HARNESSSEARCH_RECALL_ONLY='1',
                                 ANTHROPIC_AUTH_TOKEN='fictional-unit-test-token') as client:
                self.assertEqual([t.name for t in (await client.list_tools()).tools], ['recall'])
                self.assertFalse((await client.call_tool('recall', {'groups': 'fictional-unit-test-token'})).isError)
            row = json.loads(log.read_text('utf8'))
            self.assertEqual((row['count'], row['arguments']['groups']), (0, '[REDACTED]'))

    async def test_session_status_and_custom_audit(self):
        from harnesssearch.session_status import build_with_status
        with tempfile.TemporaryDirectory() as temp:
            settings = sample_settings(Path(temp))
            data = settings.data
            log = Path(temp) / 'run' / 'calls.jsonl'
            async with connected(data, HARNESSSEARCH_CALL_LOG=str(log)) as client:
                cold = (await client.call_tool('index_status', {})).structuredContent['sessions']
                self.assertFalse(cold['exists'])
                build_with_status(settings)
                summary = (await client.call_tool('index_status', {})).structuredContent['sessions']
                self.assertTrue(summary['exists'])
                self.assertIsNotNone(datetime.fromisoformat(summary['built_at']).tzinfo)
                self.assertEqual((summary['logs'], summary['bad_lines']), (2, 2))
                self.assertEqual(summary['turns'], dict(codex=4, claude=2, agy=0))
                self.assertEqual(summary['skipped_sources'], [dict(harness='agy', path=str(settings.sessions.agy_brain))])
                settings.sessions.agy_brain.mkdir()
                now = (await client.call_tool('index_status', {})).structuredContent['sessions']
                self.assertEqual(now['skipped_sources'], summary['skipped_sources'])
                self.assertEqual(now['currently_missing_sources'], [])
            self.assertEqual([json.loads(s)['tool'] for s in log.read_text('utf8').splitlines()], ['index_status'] * 3)
            self.assertFalse((data / 'recall_calls.jsonl').exists())

    async def test_query_arguments_and_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = sample_settings(Path(temp))
            directory, data = settings.roots[0], settings.data
            for number in range(101):
                (directory / f'leaf{number}.md').write_text('蓝莓航线' if number == 100 else '蓝莓', 'utf8')
            build(settings, progress=False)
            expected = []
            async with connected(data) as client:
                async def check(tool, args, count=0, parameter=None):
                    reply = await client.call_tool(tool, args)
                    self.assertEqual(reply.isError, parameter is not None, (tool, args, reply.content))
                    if parameter:
                        detail = reply.structuredContent['error']
                        self.assertEqual(detail['parameter'], parameter)
                        self.assertIn(parameter, reply.content[0].text)
                        self.assertIn('示例', reply.content[0].text)
                        self.assertTrue(detail['expected'])
                        self.assertFalse((await client.call_tool(tool, detail['example'])).isError)
                    else:
                        self.assertEqual(len(reply.structuredContent['results']), count)
                    expected.append((tool, args, not parameter, count, reply.content[0].text if parameter else None))
                    if parameter:
                        size = detail['example'].get('page_size', 10) if tool == 'search_files' else 5
                        expected.append((tool, detail['example'], True, size, None))
                    return reply.structuredContent

                for tool, limit, default in [('recall', 'k', 5), ('search_files', 'page_size', 10)]:
                    await check(tool, {'groups': '蓝莓'}, default)
                    answer = await check(tool, {'groups': ['蓝莓', '航线'], limit: '2'}, 2)
                    self.assertEqual(answer['results'][0]['path'], str(directory / 'leaf100.md'))
                    self.assertEqual(len(answer['results'][0]['hits']), 2)
                    for value, size in [(0, 1), ('-4', 1), (101, 100)]:
                        await check(tool, {'groups': [['蓝莓']], limit: value}, size)
                    for groups in ('', [], [[]], [['  ']], [[['蓝莓']]], ['蓝莓', ['航线']], None):
                        await check(tool, {'groups': groups}, parameter='groups')
                    await check(tool, {}, parameter='groups')
                    for key, value in [('mode', 'ALL'), ('typo', 'x'), (limit, 'two'), (limit, 1.5), (limit, True)]:
                        await check(tool, {'groups': '蓝莓', key: value}, parameter=key)
                for key, value in [('since', '2026/11/01'), ('since', ''), ('until', 'yesterday'), ('harness', 'other')]:
                    await check('recall', {'groups': '蓝莓', key: value}, parameter=key)
                await check('recall', {'groups': '蓝莓', 'since': '2026-11-02', 'until': '2026-11-01'}, parameter='since')
                for key, value in [('folder', 'relative'), ('language', []), ('cursor', 'invalid')]:
                    await check('search_files', {'groups': '蓝莓', key: value}, parameter=key)
                build_sessions(settings)
                answer = await check('recall', {'groups': ['atlas', '蓝莓'], 'k': '1'}, 1)
                self.assertEqual((answer['source'], answer['results'][0]['matched_groups']), ('sessions', 2))
            rows = [json.loads(line) for line in (data / 'recall_calls.jsonl').read_text('utf8').splitlines()]
            self.assertEqual([(r['tool'], r['arguments'], r['success'], r['count'], r['error']) for r in rows], expected)
            for row in rows:
                self.assertIsNotNone(datetime.fromisoformat(row['time']).tzinfo)
                self.assertGreaterEqual(row['elapsed_ms'], 0)

    async def test_cold_snapshots_over_stdio(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / 'index'
            for contents in [None, '{"logs":{}}', '{}', '', '{']:
                if contents is not None:
                    (data / 'sessions.json').write_text(contents, 'utf8')
                async with connected(data) as client:
                    reply = await client.call_tool('recall', {'groups': '蓝莓'})
                    if contents == '{':
                        self.assertTrue(reply.isError)
                        self.assertIn('sessions-build', reply.structuredContent['error']['message'])
                        continue
                    self.assertFalse(reply.isError, reply.content)
                    self.assertEqual(reply.structuredContent['source'], 'file_index')
                    self.assertEqual(reply.structuredContent['results'], [])
            rows = [json.loads(line) for line in (data / 'recall_calls.jsonl').read_text('utf8').splitlines()]
            self.assertEqual([(row['success'], row['count']) for row in rows], [(True, 0)] * 4 + [(False, 0)])

    async def test_search_tag_and_status_over_stdio(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            directory = base / "material"
            directory.mkdir()
            target = directory / "notes.md"
            target.write_text("# 实验记录\n删除负数叶子", encoding="utf8")
            data = base / "index"
            build(replace(load_settings(), data=data, roots=(directory,)), progress=False)
            settings = replace(sample_settings(base), data=data)
            log = settings.sessions.agy_brain / 'relay' / '.system_generated/logs/transcript.jsonl'
            log.parent.mkdir(parents=True)
            events = [native_user(0, '蓝莓：旧步骤已做，下次先核对六角图例。'),
                      native_call(1, 'read_file', target), native_result(2)]
            log.write_text(''.join(json.dumps(event) + '\n' for event in events), 'utf8')
            build_sessions(settings)

            async with connected(data) as client:
                tools = (await client.list_tools()).tools
                self.assertEqual(
                    {t.name: t.annotations.readOnlyHint for t in tools},
                    {"search_files": True, "add_tag": False, "index_status": True, "recall": True},
                )

                async def call(tool, arguments):
                    response = await client.call_tool(tool, arguments)
                    self.assertFalse(response.isError, response.content)
                    return response.structuredContent or json.loads(response.content[0].text)

                self.assertEqual((await call("index_status", {}))["files"], 1)
                recalled = await call('recall', {'groups': [['蓝莓']], 'k': 1})
                self.assertEqual((recalled['source'], recalled['results'][0]['offset']), ('sessions', 1))
                update = await call('recall', {'groups': [['蓝莓']], 'harness': 'agy'})
                self.assertEqual(update['results'][0]['path'], str(target))
                self.assertEqual(update['results'][0]['operation']['result_line'], 3)
                self.assertIn('下次先核对六角图例', update['user_turns'][0]['excerpt'])
                # 只带索引的新环境也能搜索。第一次真正补标签时才创建磁盘标签库。
                (data / "tags.sqlite3").unlink()
                answer = await call("search_files", {"groups": [["负数叶子"]]})
                self.assertEqual(answer["results"][0]["path"], str(target))
                self.assertFalse((data / "tags.sqlite3").exists())
                await call("add_tag", {"path": str(target), "label": "曾经找过的资料"})
                answer = await call("search_files", {"groups": [["曾经找过"]]})
                self.assertEqual(answer["results"][0]["hits"][0]["evidence"][0]["field"], "tag")
                moved = directory / "renamed.md"
                target.rename(moved)
                target.write_text("现在是另一份材料", encoding="utf8")
                self.assertEqual(
                    (await call("search_files", {"groups": [["曾经找过"]]}))["total"], 0
                )
                build(replace(load_settings(), data=data, roots=(directory,)), progress=False)
                answer = await call("search_files", {"groups": [["曾经找过"]]})
                self.assertEqual([r["path"] for r in answer["results"]], [str(moved)])
