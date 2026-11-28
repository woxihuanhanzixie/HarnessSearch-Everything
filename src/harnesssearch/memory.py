"""跨会话 recall：内存倒排、轮次邻接、时间范围和有界 top-k。"""

import os
import re
from bisect import bisect_left, insort
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG

from .config import settings_for
from .core import HashTable, merge_sorted
from .identity import current_key
from .search import bounded_count, clean_groups, matching_fragments, search
from .sessions import cache_for, local_path, refresh_sessions, utc
from .storage import bucket_lookup, has_table, open_index
from .text import HAN_RUN, bigrams, normalize, words


def bound(ordered, time, right=False):
    low, high = 0, len(ordered)
    while low < high:
        mid = (low + high) // 2
        value = ordered[mid][0]
        if value < time or (right and value == time):
            low = mid + 1
        else:
            high = mid
    return low


class TopK:
    """小根堆，根是已保留的最差候选；较大的键优先。"""

    def __init__(self, capacity):
        self.capacity = capacity
        self.heap = []

    def offer(self, entry):
        heap = self.heap
        if len(heap) < self.capacity:
            pos = len(heap)
            heap.append(entry)
            while pos:
                parent = (pos - 1) // 2
                if heap[parent] <= entry:
                    break
                heap[pos] = heap[parent]
                pos = parent
        else:
            if entry <= heap[0]:
                return
            pos = 0
            while 2 * pos + 1 < len(heap):
                child = 2 * pos + 1
                if child + 1 < len(heap) and heap[child + 1] < heap[child]:
                    child += 1
                if entry <= heap[child]:
                    break
                heap[pos] = heap[child]
                pos = child
        heap[pos] = entry


class MemoryIndex:
    def __init__(self, logs):
        self.postings = HashTable()
        self.turns, self.texts, self.turn_files, self.positions = [], [], [], []
        self.sessions, self.file_turns = {}, {}
        self.times = []
        self.log_turns, self.markers, self.offsets = {}, {}, {}
        self.session_logs = {}
        self.missing_sources = {}
        self.update(logs, cold=True)

    def _index_text(self, turn, text, paths, late=False):
        hay = normalize(text)
        self.texts[turn] = hay
        keys = {'w' + token for _, token in words(text)}
        keys.update('g' + gram for gram in bigrams(hay))
        keys.update('c' + char for char in set(hay) if HAN_RUN.fullmatch(char))
        for key in keys:
            posting = self.postings.get(key)
            if posting is None:
                self.postings.put(key, [turn])
            elif not late or posting[-1] < turn:
                posting.append(turn)
            else:
                pos = bisect_left(posting, turn)
                if posting[pos] != turn:
                    posting.insert(pos, turn)
        for path in paths:
            posting = self.file_turns.setdefault(os.path.normcase(path), [])
            if late and posting and posting[-1] >= turn:
                insort(posting, turn)
            else:
                posting.append(turn)

    def update(self, logs, cold=False):
        # 截断、移除、改策略或旧轮次被排除后，原 ID 的倒排引用须一起失效。
        if self.markers.keys() - logs.keys():
            return False
        for log, (generation, session, _, _) in self.markers.items():
            state = logs[log]
            if (generation != state.get('generation') or session != state['session_id']
                    or len(state['turns']) < len(self.log_turns[log])):
                return False
        offset = 0
        reorder = set()
        for log, state in sorted(logs.items()):
            if state.get('source_missing'):
                self.missing_sources[log] = state['source_missing_since']
            else:
                self.missing_sources.pop(log, None)
            self.offsets[log] = offset
            events = state['turns']
            offset += len(events)
            marker = (state.get('generation'), state['session_id'], state.get('offset'), state.get('modified'))
            if self.markers.get(log) == marker:
                continue
            ids = self.log_turns.setdefault(log, [])
            if ids:
                turn = ids[-1]
                event = events[len(ids) - 1]
                new_paths = event['files'].keys() - self.turn_files[turn].keys()
                self.turn_files[turn] = dict(event['files'])
                self.turns[turn].update(event)
                if new_paths:
                    self._index_text(turn, '\n'.join((event['user'], *event['files'])), new_paths, late=True)
            self.markers[log] = marker
            key = (state['harness'], state['session_id'])
            session = self.sessions.setdefault(key, [])
            sources = self.session_logs.setdefault(key, set())
            first_split = len(sources) == 1 and log not in sources
            sources.add(log)
            for i in range(len(ids), len(events)):
                event = events[i]
                turn = len(self.turns)
                ids.append(turn)
                self.positions.append((session, len(session)))
                session.append(turn)
                self.turns.append(dict(event, log=log, harness=key[0], session_id=key[1], local_index=i))
                self.turn_files.append(event['files'].copy())
                self.texts.append('')
                self._index_text(turn, '\n'.join((event['user'], *event['files'])), event['files'])
                entry = (event['time'], turn)
                if cold or not self.times or entry >= self.times[-1]:
                    self.times.append(entry)
                else:
                    self.times.insert(bound(self.times, entry[0], True), entry)
                if first_split or (len(sources) > 1 and len(session) > 1 and (
                        self.turns[session[-2]]['time'], self.ordinal(session[-2])) > (
                            event['time'], self.ordinal(turn))):
                    reorder.add(key)
        if cold:
            self.times.sort()
        for key in reorder:
            session = self.sessions[key]
            session.sort(key=lambda t: (self.turns[t]['time'], self.ordinal(t)))
            for pos, turn in enumerate(session):
                self.positions[turn] = (session, pos)
        return True

    def ordinal(self, turn):
        event = self.turns[turn]
        return self.offsets[event['log']] + event['local_index']

    def term(self, needle):
        if needle.isascii() and needle.replace('_', '').isalnum():
            return self.postings.get('w' + needle) or []
        keys = ['g' + gram for gram in bigrams(needle)] or ['c' + needle]
        lists = sorted((self.postings.get(key) or [] for key in keys), key=len)
        hits = lists[0]
        for posting in lists[1:]:
            hits = merge_sorted(hits, posting, intersection=True)
        return [turn for turn in hits if needle in self.texts[turn]]

    def candidates(self, groups, mode, since, until, harness):
        matches, counts = [], {}
        for number, alternatives in enumerate(groups):
            hits = []
            for needle in alternatives:
                hits = merge_sorted(hits, self.term(needle), intersection=False)
            for turn in hits:
                counts[turn] = counts.get(turn, 0) + 1
            matches = hits if not number else merge_sorted(matches, hits, intersection=mode == 'all')
        if since or until:
            start = bound(self.times, since) if since else 0
            stop = bound(self.times, until, True) if until else len(self.times)
            matches = merge_sorted(matches, sorted(turn for _, turn in self.times[start:stop]), intersection=True)
        return [(turn, counts[turn]) for turn in matches if not harness or self.turns[turn]['harness'] == harness]

    def best_files(self, hits, limit):
        best = {}
        for turn, count in hits:
            event = self.turns[turn]
            session, pos = self.positions[turn]
            for delta in (0, 1, 2, -1):
                if not 0 <= pos + delta < len(session):
                    continue
                neighbor = session[pos + delta]
                for path, (access, _) in self.turn_files[neighbor].items():
                    key = os.path.normcase(path)
                    rank = (count, access == '改', 2 if not delta else int(delta > 0), event['time'], -self.ordinal(turn), -self.ordinal(neighbor))
                    if key not in best or rank > best[key][0]:
                        best[key] = (rank, path, turn, neighbor, delta, access)
        top = TopK(limit)
        for entry in best.values():
            top.offer(entry)
        return sorted(top.heap, reverse=True)


def index_for(data):
    cache = cache_for(data)
    with cache.lock:
        logs = cache.read(data)['logs']
        if cache.memory is None or cache.memory_signature != cache.signature:
            if cache.memory is None or not cache.memory.update(logs):
                cache.memory = MemoryIndex(logs)
            cache.memory_signature = cache.signature
        return cache.memory


def verify(path, identity, index):
    def live(candidate):
        return not candidate.startswith(('\\\\', '//')) and Path(candidate).is_file()

    keyed = index is not None and has_table(index, 'file_keys')
    if keyed and not identity:
        row = index.execute('SELECT identity FROM file_keys JOIN files ON id=file_id WHERE path=?', (path,)).fetchone()
        identity = row[0] if row else None
    if live(path) and (not identity or current_key(path) == identity):
        return dict(path=path, status='exists')
    missing = dict(path=None, old_path=path, status='missing')
    if index is None:
        return missing
    if identity and keyed:
        rows = index.execute('SELECT path FROM files JOIN file_keys ON id=file_id WHERE identity=? ORDER BY path', (identity,))
        for (candidate,) in rows:
            if live(candidate) and current_key(candidate) == identity:
                return dict(path=candidate, old_path=path, status='moved', basis='同卷文件身份一致')
    term = bucket_lookup(index, 'name', normalize(Path(path).name))
    rows = index.execute('SELECT path FROM files JOIN postings ON id=file_id WHERE term_id=? AND field=\'name\'', (term,))
    names = [candidate for (candidate,) in rows if live(candidate) and (not identity or current_key(candidate) == identity)]
    if len(names) == 1:
        return dict(path=names[0], old_path=path, status='moved', basis='同卷文件身份一致' if identity else '索引内唯一仍存在的同名文件（推定）')
    return missing


def _recall(data, raw_groups, groups, index, mode, since, until, harness, k):
    k = bounded_count(k)
    if mode not in ('any', 'all') or harness not in (None, 'codex', 'claude', 'agy'):
        raise ValueError('mode: any/all；harness: codex/claude/agy')
    since = utc(since) if since else None
    until = utc(until) if until else None
    if since and until and since > until:
        raise ValueError('since 不能晚于 until')
    values = [raw_groups] if isinstance(raw_groups, str) else raw_groups
    paths = {}
    for group in values:
        for clue in ([group] if isinstance(group, str) else group):
            candidates = [clue.strip(), *(a or b for a, b in PATH_IN_CLUE.findall(clue))]
            candidates.extend(PROSE_FILE.findall(clue))
            for candidate in candidates:
                path = local_path(candidate.strip(' `"\''))
                if path and Path(path).is_file():
                    paths[os.path.normcase(path)] = path
    if paths:
        return dict(source='given_path', status='exists', advice='用户已给出路径，请直接读取该文件作答',
                    results=[dict(path=p, status='exists') for p in paths.values()])
    memory = index_for(data)
    def provenance(log, prefix=''):
        since = memory.missing_sources.get(log)
        if since:
            return {prefix+'source_missing': True, prefix+'source_missing_since': since,
                    prefix+'source_note': '源日志已删除，所列原行号不可回查'}
        return {}

    hits = memory.candidates(groups, mode, since, until, harness)
    rows = []
    for rank, path, turn, neighbor, delta, access in memory.best_files(hits, k):
        event, action = memory.turns[turn], memory.turns[neighbor]
        row = verify(path, memory.turn_files[neighbor][path][1], index)
        if path in action.get('operations', {}):
            row['operation'] = action['operations'][path]
        rows.append(dict(row, access=access, relation='同轮' if not delta else ('之后' if delta > 0 else '之前'),
                         offset=delta, turn_id=memory.ordinal(turn), matched_groups=rank[0], excerpt=event['user'][:160], time=event['time'],
                         harness=event['harness'], session_id=event['session_id'], log=event['log'], line=event['line'],
                         file_turn_log=action['log'], file_turn_line=action['line'],
                         **provenance(event['log']), **provenance(action['log'], 'file_turn_')))
    if not rows and not any(memory.turns[t]['harness'] == 'agy' or
                            memory.turns[t]['log'] in memory.missing_sources for t, _ in hits):
        alternatives = []
        if index is not None:
            for item in search(data, groups, mode, page_size=k)['results']:
                row = verify(item['path'], None, index)
                evidence = item['hits'][0]['evidence'][0]
                alternatives.append(dict(row, hits=item['hits'], excerpt=evidence['location'] or evidence['term'],
                                         time=item['modified_at']))
        if not hits or any(r['path'] for r in alternatives):
            return dict(source='file_index', reason='未找到可核验的会话文件；回退文件索引', results=alternatives)
    answer = dict(source='sessions', matched_turns=len(hits), results=rows)
    contexts = TopK(k)
    for turn, count in hits:
        event = memory.turns[turn]
        if event['harness'] == 'agy' or event['log'] in memory.missing_sources:
            contexts.offer((count, event['time'], memory.ordinal(turn), turn))
    if contexts.heap:
        evidence = {}
        for _, _, _, turn in sorted(contexts.heap, reverse=True):
            session, pos = memory.positions[turn]
            for neighbor in session[max(0, pos - 1):pos + 3]:
                event = memory.turns[neighbor]
                if neighbor not in evidence or neighbor == turn:
                    evidence[neighbor] = dict(harness=event['harness'], session_id=event['session_id'], log=event['log'],
                                              line=event['line'], time=event['time'], excerpt=event['user'],
                                              matched_line=memory.turns[turn]['line'], **provenance(event['log']))
        answer['user_turns'] = sorted(evidence.values(), key=lambda row: (row['time'], row['line']), reverse=True)
    return answer

PATH_IN_CLUE = re.compile(r"""(?:[`"']((?:[a-zA-Z]:[/\\]|/)[^`"'\r\n]+)[`"']|((?:[a-zA-Z]:[/\\]|/)[^\s`"'，。；？<>]+))""")
# 支持“读取 C:/My Notes/main.c 里的函数名”及紧跟中文助词的路径。
PROSE_FILE = re.compile(r"""((?:[a-zA-Z]:[/\\]|/)[^`"'\r\n<>，。；？]*?\.[a-zA-Z0-9]{1,12})"""
                        r"""(?=$|[\s`"'，。；？,;:!?）)]|[里中的内])""")
NO_MATCH = '未找到相关的过去工作记录；若问题不涉及过去的工作，请直接用常规工具（读文件、搜索）回答'


def filename_ambiguity(index, groups, limit):
    by_clue = {}
    for clue in dict.fromkeys(word for group in groups for word in group):
        peers = {}
        for term_id, name in sorted(matching_fragments(index, 'name', clue), key=lambda row: row[1]):
            if clue != name and clue != Path(name).stem:
                continue
            rows = index.execute(
                "SELECT path FROM postings JOIN files ON files.id=postings.file_id "
                "WHERE term_id=? AND field='name' ORDER BY path", (term_id,))
            for (path,) in rows:
                if path.startswith(('\\\\', '//')):
                    continue
                try:
                    info = Path(path).stat()
                except OSError:
                    continue
                if S_ISREG(info.st_mode):
                    peers[os.path.normcase(path)] = dict(
                        path=path, folder=str(Path(path).parent), size=info.st_size,
                        modified=datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat())
                if len(peers) >= max(2, limit):
                    break
            if len(peers) >= max(2, limit):
                break
        if len(peers) >= 2:
            by_clue[clue] = list(peers.values())[:limit]
    return [dict(name=name, reason='多个同名文件', candidates=peers)
            for name, peers in by_clue.items()]


def mark_ambiguity(answer, exact):
    groups = HashTable()
    for row in answer['results']:
        if row['status'] not in ('exists', 'moved'):
            continue
        path = Path(row['path'])
        name = normalize(path.name)
        if groups.get(name) is None:
            groups.put(name, {})
        count = row.get('matched_groups', len(row.get('hits', [])))
        peers = groups.get(name).setdefault(count, {})
        peers[os.path.normcase(path)] = dict(path=str(path), folder=str(path.parent), time=row.get('time'),
                                excerpt=row.get('excerpt', ''))
    ambiguity = [dict(name=name, candidates=list(peers.values())) for name, counts in groups.items()
                 for peers in counts.values() if len(peers) > 1]
    ambiguity = exact + ambiguity
    answer.update(ambiguous=bool(ambiguity), ambiguity=ambiguity)
    if exact or (ambiguity and answer['source'] != 'given_path'):
        answer['advice'] = '存在多个同名文件，请向用户说明候选并确认，不要只选一个'
    elif not answer.get('user_turns') and not any(row.get('path') or row.get('log') for row in answer['results']):
        answer['advice'] = NO_MATCH
    return answer


def recall(data, groups, mode='any', since=None, until=None, harness=None, k=5):
    settings = settings_for(data)
    with cache_for(settings.data).lock:
        summary = refresh_sessions(settings)
        cleaned = clean_groups(groups)
        with ExitStack() as stack:
            index = None
            if (settings.data / 'index.sqlite3').is_file():
                index = stack.enter_context(closing(open_index(settings.data)))
            answer = _recall(settings.data, groups, cleaned, index, mode, since, until, harness, k)
            exact = filename_ambiguity(index, cleaned, settings.filename_candidate_limit) if index else []
        answer['refresh'] = summary
        return mark_ambiguity(answer, exact)
