"""课程核心。这里的结构不依赖磁盘、文档解析库或 MCP。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, Iterator, TypeVar
from zlib import crc32


T = TypeVar("T")


def fingerprint(key: str) -> int:
    """稳定的散列值。跨进程打开磁盘索引时，同一个键仍会定位到相同散列值。"""
    return crc32(key.encode("utf-8"))


class HashTable(Generic[T]):
    """用拉链法处理冲突的词典。桶里的每一项都保留完整的键。"""

    def __init__(self, capacity: int = 64):
        if capacity < 1:
            raise ValueError("容量必须大于零")
        self._buckets: list[list[tuple[str, T]]] = [[] for _ in range(capacity)]
        self._size = 0

    def __len__(self) -> int:
        return self._size

    def get(self, key: str) -> T | None:
        # 散列只告诉我们去哪一个桶在同一桶里，仍须比较完整的键。
        bucket = self._buckets[fingerprint(key) % len(self._buckets)]
        for stored_key, value in bucket:
            if stored_key == key:
                return value
        return None

    def put(self, key: str, value: T) -> None:
        bucket = self._buckets[fingerprint(key) % len(self._buckets)]
        for position, (stored_key, _) in enumerate(bucket):
            if stored_key == key:
                bucket[position] = (key, value)
                return

        bucket.append((key, value))
        self._size += 1
        if self._size * 4 > len(self._buckets) * 3:
            self._grow()

    def _grow(self) -> None:
        # 桶数翻倍后，取模的结果会变化。已有键也要重新分桶。
        new_capacity = len(self._buckets) * 2
        new_buckets = [[] for _ in range(new_capacity)]
        for key, value in self.items():
            index = fingerprint(key) % new_capacity
            new_buckets[index].append((key, value))
        self._buckets = new_buckets

    def items(self) -> Iterator[tuple[str, T]]:
        for bucket in self._buckets:
            yield from bucket


def merge_sorted(left: list[int], right: list[int], *, intersection: bool) -> list[int]:
    """合并两个升序且不含重复 ID 的倒排表。每个指针只向前走。"""
    result = []
    i = j = 0
    while i < len(left) and j < len(right):
        a, b = left[i], right[j]
        if a == b:
            result.append(a)
            i += 1
            j += 1
        elif a < b:
            # right 后面的值只会更大，所以 a 不可能再出现在交集中。
            if not intersection:
                result.append(a)
            i += 1
        else:
            if not intersection:
                result.append(b)
            j += 1

    if not intersection:
        result.extend(left[i:])
        result.extend(right[j:])
    return result


@dataclass(frozen=True, slots=True)
class Evidence:
    field: str
    location: str
    term: str
    score: int


def ranking_key(file_id: int, groups: list[list[Evidence]]) -> tuple[int, int, int]:
    """每组是同一概念的不同证据。重复出现只能贡献该组的最高分。"""
    matched = [evidence for evidence in groups if evidence]
    total = sum(max(item.score for item in evidence) for evidence in matched)
    return -len(matched), -total, file_id
