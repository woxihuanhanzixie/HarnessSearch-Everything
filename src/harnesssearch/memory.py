"""跨会话 recall：内存倒排、轮次邻接、时间范围和有界 top-k。"""

import os
from contextlib import ExitStack, closing
from functools import lru_cache
from pathlib import Path

from .core import HashTable, merge_sorted
from .identity import current_key
from .search import bounded_count, clean_groups, search
from .sessions import SNAPSHOT, load_snapshot, utc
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
        for log, state in sorted(logs.items()):
            for event in state['turns']:
                turn = len(self.turns)
                session = self.sessions.setdefault((state['harness'], state['session_id']), [])
                session.append(turn)
                self.positions.append(None)
                self.turns.append(dict(event, log=log, harness=state['harness'], session_id=state['session_id']))
                self.turn_files.append(event['files'])
                for path in event['files']:
                    self.file_turns.setdefault(os.path.normcase(path), []).append(turn)
                text = '\n'.join((event['user'], *event['files']))
                hay = normalize(text)
                self.texts.append(hay)
                keys = {'w' + token for _, token in words(text)}
                keys.update('g' + gram for gram in bigrams(hay))
                keys.update('c' + char for char in set(hay) if HAN_RUN.fullmatch(char))
                for key in keys:
                    posting = self.postings.get(key)
                    if posting is None:
                        self.postings.put(key, [turn])
                    else:
                        posting.append(turn)
        for session in self.sessions.values():
            if len({self.turns[turn]['log'] for turn in session}) > 1:
                session.sort(key=lambda turn: (self.turns[turn]['time'], turn))
            for pos, turn in enumerate(session):
                self.positions[turn] = (session, pos)
        self.times = sorted((event['time'], turn) for turn, event in enumerate(self.turns))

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
                    rank = (count, access == '改', 2 if not delta else int(delta > 0), event['time'], -turn, -neighbor)
                    if key not in best or rank > best[key][0]:
                        best[key] = (rank, path, turn, neighbor, delta, access)
        top = TopK(limit)
        for entry in best.values():
            top.offer(entry)
        return sorted(top.heap, reverse=True)


@lru_cache(maxsize=2)
def cached_index(data, signature):
    return MemoryIndex(load_snapshot(data)['logs'])


def index_for(data):
    try:
        info = (data / SNAPSHOT).stat()
        signature = (info.st_ino, info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        signature = None
    return cached_index(data, signature)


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


def recall(data, groups, mode='any', since=None, until=None, harness=None, k=5):
    groups = clean_groups(groups)
    k = bounded_count(k)
    if mode not in ('any', 'all') or harness not in (None, 'codex', 'claude', 'agy'):
        raise ValueError('mode: any/all；harness: codex/claude/agy')
    since = utc(since) if since else None
    until = utc(until) if until else None
    if since and until and since > until:
        raise ValueError('since 不能晚于 until')
    memory = index_for(data)
    hits = memory.candidates(groups, mode, since, until, harness)
    rows = []
    with ExitStack() as stack:
        index = stack.enter_context(closing(open_index(data))) if (data / 'index.sqlite3').is_file() else None
        if not hits:
            if index is not None:
                for item in search(data, groups, mode, page_size=k)['results']:
                    row = verify(item['path'], None, index)
                    rows.append(dict(row, hits=item['hits']))
            return dict(source='file_index', reason='没有符合条件的会话轮次；文件结果不是会话证据' if index else '没有符合条件的会话轮次，且无文件索引', results=rows)
        for rank, path, turn, neighbor, delta, access in memory.best_files(hits, k):
            event, action = memory.turns[turn], memory.turns[neighbor]
            row = verify(path, memory.turn_files[neighbor][path][1], index)
            if path in action.get('operations', {}):
                row['operation'] = action['operations'][path]
            rows.append(dict(row, access=access, relation='同轮' if not delta else ('之后' if delta > 0 else '之前'),
                             offset=delta, turn_id=turn, matched_groups=rank[0], excerpt=event['user'][:160], time=event['time'],
                             harness=event['harness'], session_id=event['session_id'], log=event['log'], line=event['line'],
                             file_turn_log=action['log'], file_turn_line=action['line']))
    answer = dict(source='sessions', matched_turns=len(hits), results=rows)
    contexts = TopK(k)
    for turn, count in hits:
        event = memory.turns[turn]
        if event['harness'] == 'agy':
            contexts.offer((count, event['time'], turn))
    if contexts.heap:
        evidence = {}
        for _, _, turn in sorted(contexts.heap, reverse=True):
            session, pos = memory.positions[turn]
            for neighbor in session[max(0, pos - 1):pos + 3]:
                event = memory.turns[neighbor]
                if neighbor not in evidence or neighbor == turn:
                    evidence[neighbor] = dict(harness='agy', session_id=event['session_id'], log=event['log'],
                                              line=event['line'], time=event['time'], excerpt=event['user'],
                                              matched_line=memory.turns[turn]['line'])
        answer['user_turns'] = sorted(evidence.values(), key=lambda row: (row['time'], row['line']), reverse=True)
    return answer
