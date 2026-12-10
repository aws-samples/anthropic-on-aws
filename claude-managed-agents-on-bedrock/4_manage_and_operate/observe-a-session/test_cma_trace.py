"""Offline tests for cma_trace.parse_time. No AWS calls.

    python3 -m unittest test_cma_trace -v
"""
import unittest
from datetime import datetime, timedelta, timezone

from cma_trace import parse_time

UTC = timezone.utc
PLUS2 = timezone(timedelta(hours=2))


class ParseTime(unittest.TestCase):
    def check(self, text, expected):
        got = parse_time(text)
        self.assertIsNotNone(got.tzinfo, f"{text}: naive datetime")
        self.assertEqual(got, expected, text)
        self.assertEqual(got.utcoffset(), expected.utcoffset(), text)

    def test_no_fraction(self):
        self.check("2026-12-06T05:04:15Z", datetime(2026, 12, 6, 5, 4, 15, tzinfo=UTC))
        self.check("2026-12-06T05:04:15+02:00", datetime(2026, 12, 6, 5, 4, 15, tzinfo=PLUS2))

    def test_short_fraction(self):
        self.check("2026-12-06T05:04:15.06Z", datetime(2026, 12, 6, 5, 4, 15, 60000, tzinfo=UTC))
        self.check("2026-12-06T05:04:15.5+02:00", datetime(2026, 12, 6, 5, 4, 15, 500000, tzinfo=PLUS2))

    def test_six_digits(self):
        self.check("2026-12-06T05:04:15.123456Z", datetime(2026, 12, 6, 5, 4, 15, 123456, tzinfo=UTC))
        self.check("2026-12-06T05:04:15.123456+02:00", datetime(2026, 12, 6, 5, 4, 15, 123456, tzinfo=PLUS2))

    def test_nine_digits(self):
        # Truncated to microseconds, offset kept.
        self.check("2026-12-06T05:04:15.123456789Z", datetime(2026, 12, 6, 5, 4, 15, 123456, tzinfo=UTC))
        self.check("2026-12-06T05:04:15.123456789+02:00", datetime(2026, 12, 6, 5, 4, 15, 123456, tzinfo=PLUS2))

    def test_offset_is_applied(self):
        self.assertEqual(parse_time("2026-12-06T07:04:15.1+02:00"), parse_time("2026-12-06T05:04:15.1Z"))

    def test_mixed_values_sort(self):
        # Before the fix, a fraction dropped the offset, and sorting naive with aware raised TypeError.
        values = ["2026-12-06T05:04:15.06Z", "2026-12-06T05:04:14Z", "2026-12-06T06:04:14.123456789+02:00"]
        self.assertEqual(sorted(values, key=parse_time), [values[2], values[1], values[0]])

    def test_no_offset_means_utc(self):
        self.check("2026-12-06T05:04:15.25", datetime(2026, 12, 6, 5, 4, 15, 250000, tzinfo=UTC))

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            parse_time("yesterday")


if __name__ == "__main__":
    unittest.main()
