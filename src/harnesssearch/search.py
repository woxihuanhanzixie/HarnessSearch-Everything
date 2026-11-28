"""一次检索始终在同一个索引快照上完成。分页游标也记录标签版本和查询条件。"""

from __future__ import annotations

import base64
import hashlib
import json
from contextlib import closing
from itertools import chain
from datetime import datetime, timezone
from pathlib import Path

from .config import settings_for
from .sessions import cache_for, refresh_sessions
from .core import Evidence, merge_sorted, ranking_key
from .identity import current_key, file_key
from .session_status import session_status
from .storage import bucket_lookup, has_table, open_index, open_tags, read_tags
from .text import HAN_RUN, normalize


SCORES = {"symbol": 5, "heading": 4, "code": 4, "body": 4, "table": 4, "tag": 5}


def matching_fragments(db, kind: str, needle: str):
    if len(needle) == 1:
        # 单字没有二元组，只扫描去重后的同类词典，随后再取对应的文件 ID。
        rows = db.execute("SELECT id,text FROM terms WHERE kind=?", (kind,))
    else:
        rows = db.execute(
            """
            SELECT t.id,t.text FROM grams g JOIN terms t ON t.id=g.term_id
            WHERE g.kind=? AND g.gram=?
        """,
            (kind, needle[:2]),
        )
    for term_id, original in rows:
        if needle in original:
            yield term_id, original


def term_matches(db, alternative: str):
    needle = normalize(alternative)
    if HAN_RUN.fullmatch(needle):
        body_terms = matching_fragments(db, "han", needle)
    else:
        term_id = bucket_lookup(db, "word", needle)
        body_terms = [(term_id, needle)] if term_id is not None else []

    for term_id, _ in body_terms:
        for file_id, field, where in db.execute(
            "SELECT file_id,field,location FROM postings WHERE term_id=?", (term_id,)
        ):
            yield file_id, Evidence(field, where, alternative, SCORES[field])

    for kind in ("name", "dir"):
        segment = needle.replace("\\", "/") if kind == "dir" else needle
        for term_id, text in matching_fragments(db, kind, segment):
            if kind == "name":
                score = 6 if needle in (text, Path(text).stem) else 4
            else:
                score = 2 if segment in text.split("/") else 1
            for (file_id,) in db.execute(
                "SELECT file_id FROM postings WHERE term_id=?", (term_id,)
            ):
                yield file_id, Evidence(kind, "", alternative, score)


def matching_tags(index, tags, alternative):
    # 旧标签只有路径，缺少原文件身份。保留待确认，避免把旧用途分给同名新文件。
    if not has_table(tags, "file_tags"):
        return
    needle = normalize(alternative)
    keyed = has_table(index, "file_keys")
    for identity, label, last_path in tags.execute(
        "SELECT identity,label,last_path FROM file_tags ORDER BY identity,label"
    ):
        if needle not in normalize(label):
            continue
        rows = []
        if keyed:
            rows = index.execute(
                "SELECT f.id,f.path FROM file_keys k JOIN files f ON f.id=k.file_id "
                "WHERE k.identity=?",
                (identity,),
            ).fetchall()
        if not rows:
            # 兼容升级前的索引。首次重建前，按原路径定位后仍要核对实际文件身份。
            if keyed:
                rows = index.execute(
                    "SELECT f.id,f.path FROM files f LEFT JOIN file_keys k ON k.file_id=f.id "
                    "WHERE f.path=? AND k.file_id IS NULL",
                    (last_path,),
                ).fetchall()
            else:
                rows = index.execute(
                    "SELECT id,path FROM files WHERE path=?", (last_path,)
                ).fetchall()
        for file_id, path in rows:
            if current_key(path) == identity:
                yield file_id, Evidence("tag", label, alternative, SCORES["tag"])


GroupInput = str | list[str] | list[list[str]]


def bounded_count(value):
    if isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
        raise ValueError('数量应为整数')
    return min(100, max(1, int(value)))


def clean_groups(groups: GroupInput) -> list[list[str]]:
    if isinstance(groups, str):
        groups = [[groups]]
    elif isinstance(groups, list) and all(isinstance(term, str) for term in groups):
        groups = [[term] for term in groups]
    if not isinstance(groups, list) or not groups:
        raise ValueError("请提供至少一组检索线索")
    cleaned = []
    seen = set()
    for group in groups:
        if (
            not isinstance(group, list)
            or not group
            or any(not isinstance(word, str) or not word.strip() for word in group)
        ):
            raise ValueError("每组线索应为非空字符串列表")
        terms = list(dict.fromkeys(normalize(word.strip()) for word in group))
        identity = frozenset(terms)
        if identity not in seen:
            cleaned.append(terms)
            seen.add(identity)
    return cleaned


def encode_cursor(state, offset):
    raw = json.dumps([state, offset], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode()


class CursorError(ValueError):
    pass


def read_offset(cursor, state):
    if cursor is None:
        return 0
    try:
        previous, offset = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
    except (ValueError, TypeError, UnicodeError) as error:
        raise CursorError("分页游标格式错误") from error
    if previous != state or type(offset) is not int or offset < 0:
        raise CursorError("索引、标签或查询条件已变化，请从第一页重新查询")
    return offset


def file_rows(db, ids):
    # 单条查询的参数数目有限，大候选集按批取回。
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        yield from db.execute(f"SELECT * FROM files WHERE id IN ({marks})", chunk)


def collect_group(index, tags, alternatives):
    """同义写法属于一条线索。例如 neg 和 negative 的文件取并集。"""
    evidence_by_file = {}
    group_ids = []
    tagged_ids = set()
    for term in alternatives:
        matched_ids = set()
        matches = chain(term_matches(index, term), matching_tags(index, tags, term))
        for file_id, item in matches:
            matched_ids.add(file_id)
            if item.field == "tag":
                tagged_ids.add(file_id)
            fields = evidence_by_file.setdefault(file_id, {})
            previous = fields.get(item.field)
            if previous is None or item.score > previous.score or (
                item.score == previous.score and (item.term, item.location) < (previous.term, previous.location)
            ):
                fields[item.field] = item
        group_ids = merge_sorted(group_ids, sorted(matched_ids), intersection=False)
    return group_ids, evidence_by_file, sorted(tagged_ids)


def filter_candidates(index, candidates, language, extension, folder, filename):
    """只应用助手明确给出的限制。未指定过滤条件时无需读取额外文件记录。"""
    if not any((language, extension, folder, filename)):
        return candidates
    scope = Path(folder).resolve() if folder else None
    allowed = []
    for row in file_rows(index, candidates):
        path = Path(row["path"])
        kinds = {row["kind"].casefold()}
        if row["kind"] == "C/C++":
            kinds.update(("c", "c++"))
        if language and language.casefold() not in kinds:
            continue
        if extension and path.suffix.casefold() != "." + extension.lstrip(".").casefold():
            continue
        if filename and normalize(path.name) != normalize(filename):
            continue
        if scope and not path.is_relative_to(scope):
            continue
        allowed.append(row["id"])
    return allowed


def search(
    data: Path,
    groups: GroupInput,
    mode: str = "any",
    *,
    language: str | None = None,
    extension: str | None = None,
    folder: str | None = None,
    filename: str | None = None,
    page_size: int = 10,
    cursor: str | None = None,
) -> dict:
    groups = clean_groups(groups)
    page_size = bounded_count(page_size)
    if mode not in ("any", "all"):
        raise ValueError("mode 使用 any 或 all")
    if folder and not Path(folder).is_absolute():
        raise ValueError("目录过滤条件应使用绝对路径")
    with closing(open_index(data)) as index, closing(read_tags(data)) as tags:
        tags.execute("BEGIN")
        snapshot = index.execute("SELECT value FROM info WHERE key='snapshot'").fetchone()[0]
        snapshot = json.loads(snapshot)
        version = snapshot["version"]
        unverified = set(snapshot.get("unverified_paths", ()))
        revision = tags.execute("SELECT n FROM revision").fetchone()[0]
        params = [groups, mode, language, extension, folder, filename]
        query_id = hashlib.sha256(json.dumps(params, ensure_ascii=False).encode()).hexdigest()
        state = [version, revision, query_id, "file-tags-v2"]
        matches_by_group = []
        live_tag_ids = []
        candidates = []
        for number, alternatives in enumerate(groups):
            group_ids, evidence, tagged_ids = collect_group(index, tags, alternatives)
            matches_by_group.append(evidence)
            live_tag_ids.append(tagged_ids)
            if number == 0:
                candidates = group_ids
            else:
                candidates = merge_sorted(candidates, group_ids, intersection=mode == "all")

        # 两次翻页之间，文件可能被移动或替换。有效标签候选变化时，旧偏移量不能再用。
        state.append(hashlib.sha256(json.dumps(live_tag_ids).encode()).hexdigest())
        offset = read_offset(cursor, state)
        candidates = filter_candidates(index, candidates, language, extension, folder, filename)

        def evidence_for(file_id):
            return [list(by_id.get(file_id, {}).values()) for by_id in matches_by_group]

        order = {}
        if has_table(index, 'file_order') and index.execute("SELECT 1 FROM file_order LIMIT 1").fetchone():
            for start in range(0, len(candidates), 500):
                chunk = candidates[start:start+500]
                marks = ','.join('?' for _ in chunk)
                order.update(index.execute(f"SELECT id,ordinal FROM file_order WHERE id IN ({marks})", chunk))
        candidates.sort(key=lambda file_id: ranking_key(order.get(file_id, file_id), evidence_for(file_id)))
        page = candidates[offset : offset + page_size]
        rows = {row["id"]: row for row in file_rows(index, page)}
        results = []
        for file_id in page:
            row = rows[file_id]
            hits = []
            for number, evidence in enumerate(evidence_for(file_id)):
                if evidence:
                    hits.append(
                        {
                            "clue": groups[number],
                            "evidence": [
                                {"field": item.field, "term": item.term, "location": item.location}
                                for item in sorted(
                                    evidence, key=lambda item: (-item.score, item.field)
                                )
                            ],
                        }
                    )
            results.append(
                {
                    "path": row["path"],
                    "name": Path(row["path"]).name,
                    "modified_at": datetime.fromtimestamp(row["modified_ns"] / 1e9, timezone.utc).isoformat(),
                    "type": row["kind"],
                    "status": row["status"],
                    **({"scan_unverified": True} if row["path"] in unverified else {}),
                    "detail": row["detail"],
                    "hits": hits,
                }
            )
        end = offset + len(page)
        return {
            "version": version,
            "total": len(candidates),
            "results": results,
            "next_cursor": encode_cursor(state, end) if end < len(candidates) else None,
        }


def tag_file(data: Path, path: str, label: str) -> dict:
    if not label.strip() or not Path(path).is_absolute():
        raise ValueError("请提供候选结果的绝对路径和非空标签")
    requested = Path(path)
    info = requested.lstat()
    identity = file_key(info)
    if identity is None:
        raise ValueError("此文件系统未提供可靠的常规文件身份，无法安全绑定标签")
    canonical = str(requested.resolve())
    with closing(open_index(data)) as index, closing(open_tags(data)) as tags:
        row = index.execute(
            "SELECT id,path,size,modified_ns FROM files WHERE path=?", (canonical,)
        ).fetchone()
        if not row:
            raise ValueError("此路径不在当前索引中，请使用候选结果里的路径")
        known = None
        if has_table(index, "file_keys"):
            known = index.execute(
                "SELECT identity FROM file_keys WHERE file_id=?", (row["id"],)
            ).fetchone()
        if known is not None:
            stale = known[0] != identity
        else:
            stale = (info.st_size, info.st_mtime_ns) != (row["size"], row["modified_ns"])
        if stale:
            raise ValueError("当前路径已变化，请重建索引并重新确认目标")
        label = label.strip()
        with tags:
            tags.execute("BEGIN IMMEDIATE")
            added = tags.execute(
                "INSERT OR IGNORE INTO file_tags VALUES(?,?,?)", (identity, label, canonical)
            ).rowcount
            moved = tags.execute(
                "UPDATE file_tags SET last_path=? WHERE identity=? AND label=? AND last_path!=?",
                (canonical, identity, label, canonical),
            ).rowcount
            confirmed = tags.execute(
                "DELETE FROM tags WHERE path=? AND label=?", (canonical, label)
            ).rowcount
            if added or moved or confirmed:
                tags.execute("UPDATE revision SET n=n+1")
        return {"path": canonical, "label": label, "added": bool(added)}


def pending_tags(data: Path) -> list[dict]:
    """只列出旧版未绑定身份的标签，用户核实对象后可用原有 tag 命令重绑。"""
    with closing(read_tags(data)) as tags:
        return [
            {"path": path, "label": label}
            for path, label in tags.execute("SELECT path,label FROM tags ORDER BY path,label")
        ]


def status(data: Path) -> dict:
    settings = settings_for(data)
    data = settings.data
    with cache_for(data).lock:
        refresh = refresh_sessions(settings)
        result = {"data": str(data), "sessions": session_status(data), "refresh": refresh}
    if (data / "index.sqlite3").is_file():
        with closing(open_index(data)) as db:
            result.update(json.loads(db.execute("SELECT value FROM info WHERE key='snapshot'").fetchone()[0]))
    return result
