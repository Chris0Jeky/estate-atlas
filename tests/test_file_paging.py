"""Contracts for cursor paging of the file adapter's sorted, normalized rows."""
import unittest
from unittest.mock import patch

from estate_atlas import traffic


class FilePagingTests(unittest.TestCase):
    def test_matches_reference_for_sparse_ids_and_nondates(self):
        rows = [{"id": 2 * i + 1, "at": None if i % 4 == 0 else float(i % 7)}
                for i in range(35)]
        read = traffic._reader(rows)
        with patch.object(traffic, "PAGE", 3):
            for after in (101, 0, 44, 20, 1, -1, 0):
                for since in (-1., 6., 2., 8.):
                    expected = [r for r in rows if r["id"] > after
                                and isinstance(r["at"], float) and r["at"] >= since][:3]
                    self.assertEqual(read(after, since), expected)

    def test_dense_page_work_is_bounded_by_search_and_page_not_file_size(self):
        class Row(dict):
            reads = 0

            def __getitem__(self, key):
                type(self).reads += 1
                return super().__getitem__(key)

        rows = [Row(id=i, at=1.) for i in range(1, 10_001)]
        read = traffic._reader(rows)
        with patch.object(traffic, "PAGE", 3):
            for after in (1, 9650, 4, 10_000):
                Row.reads = 0
                self.assertEqual(read(after, 1.), rows[after:after + 3])
                self.assertLess(Row.reads, 60, "dense page unexpectedly scanned the full file")
