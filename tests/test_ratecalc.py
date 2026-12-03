"""ratecalc 解算逻辑单元测试（标准库 unittest，无需额外依赖）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from ratecalc import (AMBIGUOUS, COUNTER_MODULUS, IMPOSSIBLE, OK,
                      solve_rate, wrap_candidates)

MOD = COUNTER_MODULUS


class TestWrapCandidates(unittest.TestCase):
    def test_unique_no_wrap(self):
        self.assertEqual(wrap_candidates(100, 1000), [0])

    def test_boundary_inclusive(self):
        self.assertEqual(wrap_candidates(1000, 1000), [0])

    def test_none_when_delta_over_max(self):
        self.assertEqual(wrap_candidates(1001, 1000), [])

    def test_ambiguous_when_max_covers_modulus(self):
        # 上限刚好容纳 delta + 1 个完整回绕：k=0 与 k=1 都成立
        self.assertEqual(wrap_candidates(5, MOD + 5), [0, 1])

    def test_multiple_wraps(self):
        self.assertEqual(wrap_candidates(5, 2 * MOD + 10), [0, 1, 2])

    def test_zero_delta_zero_max(self):
        self.assertEqual(wrap_candidates(0, 0), [0])


class TestSolveRate(unittest.TestCase):
    def test_simple_rate(self):
        # 4 秒内 5 亿字节 = 1 Gbps，线速 1 Gbps
        r = solve_rate(0, 500_000_000, 4.0, 1e9)
        self.assertEqual(r["status"], OK)
        self.assertAlmostEqual(r["rate_bps"], 1e9, places=3)
        self.assertEqual(r["wraps"], 0)

    def test_counter_crosses_modulus_still_unique(self):
        # 计数器在两次读数间越过 2^32：取模差即真实增量，k=0 唯一
        prev = MOD - 250_000_000
        cur = 250_000_000  # 真实增量 5 亿字节，恰好跨过一次回绕边界
        r = solve_rate(prev, cur, 4.0, 1e9)
        self.assertEqual(r["status"], OK)
        self.assertAlmostEqual(r["rate_bps"], 1e9, places=3)
        self.assertEqual(r["wraps"], 0)

    def test_ambiguous_at_high_line_rate(self):
        # 线速 100G、间隔 5s：上限 62.5GB ≥ 2^32，回绕次数无法确定
        r = solve_rate(0, 1000, 5.0, 100e9)
        self.assertEqual(r["status"], AMBIGUOUS)
        self.assertIsNone(r["rate_bps"])
        self.assertIn("回绕", r["reason"])

    def test_impossible_when_delta_exceeds_line_rate(self):
        # 线速 1G、间隔 1s 上限 1.25 亿字节，读数差 2 亿字节
        r = solve_rate(0, 200_000_000, 1.0, 1e9)
        self.assertEqual(r["status"], IMPOSSIBLE)
        self.assertIsNone(r["rate_bps"])

    def test_zero_traffic(self):
        r = solve_rate(12345, 12345, 2.0, 1e9)
        self.assertEqual(r["status"], OK)
        self.assertEqual(r["rate_bps"], 0.0)

    def test_nonpositive_elapsed(self):
        r = solve_rate(0, 100, 0.0, 1e9)
        self.assertEqual(r["status"], IMPOSSIBLE)

    def test_tolerance_absorbs_jitter(self):
        # 增量恰好等于线速上限，加一点计时抖动后靠 tolerance 兜底
        max_bytes = int(1e9 / 8 * 2.0)  # 2.5 亿
        r = solve_rate(0, max_bytes + 1000, 2.0, 1e9, tolerance=0.001)
        self.assertEqual(r["status"], OK)


if __name__ == "__main__":
    unittest.main()
