import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.benchmark_event_index import MemoryIndex, cases, clean_groups, make_logs, scan, scan_build


class EventBenchmarkTest(unittest.TestCase):
    def test_ordered_candidates(self):
        logs = make_logs(13)
        rows, index = scan_build(logs), MemoryIndex(logs)
        for raw, mode, oracle in cases(13):
            with self.subTest(groups=raw, mode=mode):
                groups = clean_groups(raw)
                wanted = [(turn, count) for turn in range(13) if (count := oracle(turn))]
                self.assertEqual(scan(rows, groups, mode), wanted)
                self.assertEqual(index.candidates(groups, mode, None, None, None), wanted)
