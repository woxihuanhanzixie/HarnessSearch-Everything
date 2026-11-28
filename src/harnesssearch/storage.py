"""SQLite 保存快照和倒排表。一次重建使用一个事务，读者可继续使用上一次的完整版本。"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import time
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path

from .config import Settings
from .core import HashTable, fingerprint
from .extract import Extraction, extract, file_type
from .identity import file_key
from .text import bigrams, normalize, words


SCHEMA = """
CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
    size INTEGER NOT NULL, modified_ns INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_keys (file_id INTEGER PRIMARY KEY, identity TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS paths_by_identity ON file_keys(identity);
CREATE TABLE IF NOT EXISTS terms (
    id INTEGER PRIMARY KEY, signature INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS term_bucket ON terms(signature);
CREATE TABLE IF NOT EXISTS grams (
    kind TEXT NOT NULL, gram TEXT NOT NULL, term_id INTEGER NOT NULL,
    PRIMARY KEY (kind, gram, term_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS postings (
    term_id INTEGER NOT NULL, file_id INTEGER NOT NULL, field TEXT NOT NULL, location TEXT NOT NULL,
    PRIMARY KEY(term_id, file_id, field)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS postings_by_file ON postings(file_id);
CREATE INDEX IF NOT EXISTS grams_by_term ON grams(term_id);
CREATE TABLE IF NOT EXISTS file_order (id INTEGER PRIMARY KEY, ordinal INTEGER NOT NULL);
"""
TAG_SCHEMA = """
CREATE TABLE IF NOT EXISTS tags (
    path TEXT NOT NULL, label TEXT NOT NULL, PRIMARY KEY(path, label)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS file_tags (
    identity TEXT NOT NULL, label TEXT NOT NULL, last_path TEXT NOT NULL,
    PRIMARY KEY(identity,label)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS revision (n INTEGER NOT NULL);
INSERT INTO revision SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM revision);
"""


def open_tags(data: Path) -> sqlite3.Connection:
    data.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data / "tags.sqlite3", timeout=10)
    if not has_table(db, "file_tags"):
        db.executescript("BEGIN IMMEDIATE;" + TAG_SCHEMA + "COMMIT;")
    return db


def has_table(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def read_tags(data: Path) -> sqlite3.Connection:
    """查询只读标签。即使只复制了索引文件，也能在没有标签的情况下搜索。"""
    path = data / "tags.sqlite3"
    if path.is_file():
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    empty = sqlite3.connect(":memory:")
    empty.executescript(TAG_SCHEMA)
    return empty


def open_index(data: Path) -> sqlite3.Connection:
    location = data / "index.sqlite3"
    if not location.is_file():
        raise ValueError(f"尚无索引，请先运行 build。数据目录为 {data}")
    # URI 读取保证错误路径不会意外创建空数据库。
    db = sqlite3.connect(location.as_uri() + "?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    if (
        not db.execute("SELECT 1 FROM sqlite_master WHERE name='info'").fetchone()
        or not db.execute("SELECT 1 FROM info WHERE key='snapshot'").fetchone()
    ):
        db.close()
        raise ValueError("首轮构建尚未完成")
    return db


def bucket_lookup(db: sqlite3.Connection, kind: str, text: str) -> int | None:
    # SQLite 的辅助 B 树帮助找到散列值相同的行。真正的词项相等仍由完整键决定。
    signature = fingerprint(kind + ":" + text)
    for term_id, saved_kind, saved_text in db.execute(
        "SELECT id, kind, text FROM terms WHERE signature=?", (signature,)
    ):
        if saved_kind == kind and saved_text == text:
            return term_id
    return None


class TermDictionary:
    """为每个词项分配整数，倒排表只需保存该整数。热词留在自实现哈希表中。"""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.cache: HashTable[int] = HashTable()

    def intern(self, kind: str, text: str) -> int:
        key = kind + ":" + text
        term_id = self.cache.get(key)
        if term_id is not None:
            return term_id
        term_id = bucket_lookup(self.db, kind, text)
        if term_id is None:
            cursor = self.db.execute(
                "INSERT INTO terms(signature, kind, text) VALUES(?,?,?)",
                (fingerprint(key), kind, text),
            )
            term_id = cursor.lastrowid
            if kind in {"name", "dir", "han"}:
                self.db.executemany(
                    "INSERT INTO grams VALUES(?,?,?)",
                    ((kind, gram, term_id) for gram in bigrams(text)),
                )
        # 冷词始终保存在磁盘中，限制进程在大盘构建时占用的内存。
        if len(self.cache) >= 100_000:
            self.cache = HashTable()
        self.cache.put(key, term_id)
        return term_id


def scan(roots: tuple[Path, ...], settings: Settings, errors):
    def scan_error(error):
        errors(Path(error.filename), error)

    for root in roots:
        for parent, directories, filenames in os.walk(root, onerror=scan_error):
            directory = Path(parent)
            visible = []
            for name in sorted(directories, key=str.casefold):
                child = directory / name
                relative = child.relative_to(root).as_posix() + "/"
                if child == settings.data or settings.ignore.match_file(relative):
                    continue
                # 也识别名字自定义的 Python/Conda 环境，避免索引环境里的第三方库。
                try:
                    if (child / "pyvenv.cfg").is_file() or (child / "conda-meta").is_dir():
                        continue
                    attrs = child.lstat()
                    if (
                        stat.S_ISLNK(attrs.st_mode)
                        or getattr(attrs, "st_file_attributes", 0)
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        continue
                except OSError as error:
                    errors(child, error)
                    continue
                visible.append(name)
            directories[:] = visible

            for name in sorted(filenames, key=str.casefold):
                path = directory / name
                if not settings.ignore.match_file(path.relative_to(root).as_posix()):
                    yield path


def read_file(path: Path, max_bytes: int, metadata):
    kind = file_type(path)
    try:
        if (
            not stat.S_ISREG(metadata.st_mode)
            or (getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        ):
            body = Extraction(status="metadata", detail="链接、重解析点或特殊文件")
        elif max_bytes and metadata.st_size > max_bytes and kind != "other":
            body = Extraction(status="size_limit", detail="超过配置的正文大小限制")
        else:
            body = extract(path, kind)
    except (PermissionError, FileNotFoundError, NotADirectoryError):
        raise
    except Exception as error:
        # 单个损坏、加密或被占用的文件仍可按路径定位。数据库写入错误则由外层回滚。
        body = Extraction(status="error", detail=f"{type(error).__name__}: {error}"[:350])
    return body


def add_file(db, dictionary, file_id: int, path: Path, metadata, body) -> str:
    identity = file_key(metadata) if metadata else None
    db.execute(
        "INSERT INTO files VALUES(?,?,?,?,?,?,?)",
        (file_id, str(path), file_type(path), metadata.st_size if metadata else 0,
         metadata.st_mtime_ns if metadata else 0, body.status, body.detail),
    )
    if identity is not None:
        db.execute("INSERT INTO file_keys VALUES(?,?)", (file_id, identity))
    # 同一词在同一文件同一字段出现多次，保留一个代表位置，减少重复倒排记录。
    entries = {
        ("name", normalize(path.name), "name"): "",
        ("dir", normalize(path.parent.as_posix()), "dir"): "",
    }
    for unit in body.units:
        for token_kind, token in words(unit.text):
            entries.setdefault((token_kind, token, unit.field), unit.location)
    rows = (
        (dictionary.intern(key, term), file_id, field, where)
        for (key, term, field), where in entries.items()
    )
    db.executemany("INSERT INTO postings VALUES(?,?,?,?)", rows)
    return body.status


def build(settings: Settings, roots: tuple[Path, ...] | None = None, *, progress=True, incremental=False) -> dict:
    requested = tuple(dict.fromkeys(p.resolve() for p in (roots or settings.roots)))
    if not requested and not incremental:
        raise ValueError(f"收录根目录不存在或为空：{requested}")
    # 重叠根只扫描一次，避免同一路径得到两个文件 ID。
    roots = tuple(root for root in requested if not any(p in requested for p in root.parents))
    if any(root.is_relative_to(settings.data) for root in roots):
        raise ValueError("收录根不能位于索引数据目录内")
    settings.data.mkdir(parents=True, exist_ok=True)
    with closing(open_tags(settings.data)):
        pass
    started = time.perf_counter()
    counts = Counter()
    errors = []

    skipped = set()

    def record_error(path, error):
        skipped.add(path)
        counts["scan_errors"] += 1
        if len(errors) < 20:
            errors.append(f"{path}: {type(error).__name__}: {error.strerror or error}")

    with closing(sqlite3.connect(settings.data / "index.sqlite3", timeout=5)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA cache_size=-98304")
        with db:
            db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
            old = {}
            previous = db.execute("SELECT value FROM info WHERE key='snapshot'").fetchone()
            snapshot = json.loads(previous[0]) if previous else {}
            previously_unverified = set(snapshot.get('unverified_paths', []))
            if previous:
                for row in db.execute('SELECT path,id,size,modified_ns,identity,status FROM files '
                                      'LEFT JOIN file_keys ON file_id=id'):
                    old[row[0]] = row[1:]
            else:
                for table in ("postings", "grams", "terms", "file_keys", "files", "info", "file_order"):
                    db.execute(f"DELETE FROM {table}")
            db.execute('CREATE TEMP TABLE touched(id INTEGER PRIMARY KEY)')
            def discard(file_id):
                db.execute('INSERT OR IGNORE INTO touched SELECT term_id FROM postings WHERE file_id=?', (file_id,))
                for table, column in [('postings', 'file_id'), ('file_keys', 'file_id'), ('files', 'id')]:
                    db.execute(f'DELETE FROM {table} WHERE {column}=?', (file_id,))

            dictionary = TermDictionary(db)
            next_id = max((v[0] for v in old.values()), default=0)
            total = extracted = 0
            order_changed = False
            previous_order = dict(db.execute('SELECT id,ordinal FROM file_order'))
            for path in scan(roots, settings, record_error):
                saved = old.get(str(path))
                try:
                    meta = path.lstat()
                except OSError as error:
                    record_error(path, error)
                    continue
                same = False
                if incremental and saved and str(path) not in previously_unverified:
                    same = (meta.st_size, meta.st_mtime_ns, file_key(meta)) == saved[1:4]
                    if same and snapshot.get('max_bytes') != settings.max_bytes:
                        limited = bool(settings.max_bytes and meta.st_size > settings.max_bytes
                                       and file_type(path) != 'other' and stat.S_ISREG(meta.st_mode)
                                       and not getattr(meta, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                        same = limited == (saved[4] == 'size_limit')
                if not same:
                    try:
                        body = read_file(path, settings.max_bytes, meta)
                    except (PermissionError, FileNotFoundError, NotADirectoryError) as error:
                        record_error(path, error)
                        continue
                total += 1
                if saved:
                    file_id = saved[0]
                    del old[str(path)]
                else:
                    next_id += 1
                    file_id = next_id
                if total != previous_order.get(file_id, file_id):
                    db.execute('INSERT OR REPLACE INTO file_order VALUES(?,?)', (file_id, total))
                    order_changed = True
                if same:
                    counts[saved[4]] += 1
                    continue
                if saved:
                    discard(file_id)
                counts[add_file(db, dictionary, file_id, path, meta, body)] += 1
                extracted += 1
                if progress and total % 1000 == 0:
                    print(f"已收录 {total} 个文件", file=sys.stderr, flush=True)
            unverified = []
            removed = 0
            for name, (file_id, _, _, _, status) in old.items():
                path = Path(name)
                if skipped and (path in skipped or any(p in skipped for p in path.parents)):
                    counts[status] += 1
                    unverified.append(name)
                    continue
                discard(file_id)
                removed += 1
                db.execute('DELETE FROM file_order WHERE id=?', (file_id,))
            db.execute('DELETE FROM touched WHERE EXISTS(SELECT 1 FROM postings WHERE term_id=touched.id)')
            db.execute('DELETE FROM grams WHERE term_id IN (SELECT id FROM touched)')
            db.execute('DELETE FROM terms WHERE id IN (SELECT id FROM touched)')
            result = {
                "version": uuid.uuid4().hex,
                "roots": [str(root) for root in roots],
                "files": total + len(unverified), "extracted": extracted, "removed": removed,
                "unverified_paths": sorted(unverified),
                "max_bytes": settings.max_bytes,
                "counts": dict(counts),
                "scan_error_examples": errors,
                "seconds": round(time.perf_counter() - started, 3),
            }
            if (incremental and not (extracted or removed or order_changed) and
                    all(snapshot.get(k) == result[k] for k in
                        ('roots', 'max_bytes', 'counts', 'files', 'scan_error_examples', 'unverified_paths'))):
                result['version'] = snapshot['version']
                return result
            db.execute(
                "INSERT OR REPLACE INTO info VALUES('snapshot',?)", (json.dumps(result, ensure_ascii=False),)
            )
    return result


def retry_errors(settings: Settings) -> dict:
    """在已有快照中重试正文提取失败的文件。整批成功提交后，分页版本才会更新。"""
    uri = (settings.data / "index.sqlite3").as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        # 旧版索引也允许重试；表的存在不能代表每个旧记录都已经有身份。
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        saved = db.execute("SELECT value FROM info WHERE key='snapshot'").fetchone()
        if saved is None:
            raise ValueError("首轮构建尚未完成")
        snapshot = json.loads(saved[0])
        failed = db.execute("SELECT id,path FROM files WHERE status='error' ORDER BY id").fetchall()
        counts = Counter(snapshot["counts"])
        dictionary = TermDictionary(db)
        recovered = 0
        if failed:
            # 一次清除待重试文件的旧倒排记录。事务提交前，读者仍能看到旧快照。
            db.execute(
                "DELETE FROM postings WHERE file_id IN (SELECT id FROM files WHERE status='error')"
            )
        for file_id, path in failed:
            # 保留旧文件 ID，其他候选的同分顺序不会因局部重试改变。
            db.execute("DELETE FROM files WHERE id=?", (file_id,))
            db.execute("DELETE FROM file_keys WHERE file_id=?", (file_id,))
            metadata = None
            try:
                metadata = Path(path).lstat()
                body = read_file(Path(path), settings.max_bytes, metadata)
            except OSError as error:
                body = Extraction(status="error", detail=f"{type(error).__name__}: {error}"[:350])
            new_status = add_file(db, dictionary, file_id, Path(path), metadata, body)
            counts["error"] -= 1
            counts[new_status] += 1
            recovered += int(new_status in {"indexed", "partial", "no_text"})
        summary = {"attempted": len(failed), "recovered": recovered}
        if failed:
            snapshot.update(version=uuid.uuid4().hex, counts=dict(+counts), last_retry=summary)
            db.execute(
                "UPDATE info SET value=? WHERE key='snapshot'",
                (json.dumps(snapshot, ensure_ascii=False),),
            )
        return summary
