"""ratecalc 解算逻辑单元测试（标准库 unittest，无需额外依赖）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from ratecalc import (AMBIGUOUS, BASELINE, COUNTER_MODULUS, IMPOSSIBLE, NO_ADVANCE,
                      OK, REBOOT, evaluate_readings, solve_rate, wrap_candidates)

MOD = COUNTER_MODULUS


def reading(counter, sampled_at, boot_id="boot-a"):
    return {"counter": counter, "boot_id": boot_id, "sampled_at": sampled_at}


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


class TestEvaluateReadings(unittest.TestCase):
    """按设备采样时刻比较两笔读数。"""

    def test_first_reading_is_baseline(self):
        r = evaluate_readings(None, reading(500, 10.0), 1e9)
        self.assertEqual(r["status"], BASELINE)
        self.assertIsNone(r["rate_bps"])

    def test_rate_uses_device_sampled_at_not_receive_time(self):
        # 两笔样本采样时刻相距 2.0s，计数差 250MB → 1 Gbps。
        r = evaluate_readings(reading(0, 100.0), reading(250_000_000, 102.0),
                              1e9)
        self.assertEqual(r["status"], OK)
        self.assertAlmostEqual(r["rate_bps"], 1e9, places=3)
        self.assertAlmostEqual(r["elapsed_s"], 2.0, places=9)

    def test_slow_answer_would_look_wrong_if_receive_time_used(self):
        # 慢答让本机收包时刻只差 0.5s，但设备采样时刻差 2.0s；
        # 按采样时刻解算仍是 1 Gbps，不会误报增量异常
        r = evaluate_readings(reading(0, 100.0), reading(250_000_000, 102.0),
                              1e9)
        self.assertEqual(r["status"], OK)
        self.assertAlmostEqual(r["rate_bps"], 1e9, places=3)

    def test_jittered_sampling_does_not_flip_to_ambiguous(self):
        # 线速 1G、采样间隔因快慢应答抖动在 1.6s~2.4s 之间：
        # 上限 200MB~300MB 远小于 2^32，任何抖动下都只有 k=0 一个候选
        for sampled_gap in (1.6, 2.0, 2.4):
            r = evaluate_readings(reading(0, 100.0),
                                  reading(int(1e9 / 8 * sampled_gap),
                                          100.0 + sampled_gap), 1e9,
                                  tolerance=0.001)
            self.assertEqual(r["status"], OK, "gap=%s" % sampled_gap)
            self.assertAlmostEqual(r["rate_bps"], 1e9, places=3)

    def test_advanced_sample_that_is_short_makes_delta_impossible(self):
        # 采样只前进了 0.2s，但计数差是 2s 的量（1G 下 250MB）：
        # 不是歧义，是增量异常，说明计数不连续或线速设置过低
        r = evaluate_readings(reading(0, 100.0), reading(250_000_000, 100.2),
                              1e9)
        self.assertEqual(r["status"], IMPOSSIBLE)

    def test_zero_advance_is_no_advance(self):
        r = evaluate_readings(reading(0, 100.0), reading(0, 100.0), 1e9)
        self.assertEqual(r["status"], NO_ADVANCE)
        self.assertIsNone(r["rate_bps"])
        self.assertIn("保留", r["reason"])

    def test_backward_sample_is_no_advance(self):
        r = evaluate_readings(reading(0, 100.0), reading(0, 99.5), 1e9)
        self.assertEqual(r["status"], NO_ADVANCE)
        self.assertIsNone(r["rate_bps"])

    def test_reboot_discards_old_baseline(self):
        r = evaluate_readings(reading(1234, 100.0, boot_id="old"),
                              reading(0, 100.5, boot_id="new"), 1e9)
        self.assertEqual(r["status"], REBOOT)
        self.assertIsNone(r["rate_bps"])

    def test_reboot_first_reading_after_restart_is_not_measured(self):
        # 重启后首笔读数必须先只建基线；下一笔同启动读数才可测速
        first = evaluate_readings(reading(1234, 100.0, boot_id="old"),
                                  reading(0, 100.5, boot_id="new"), 1e9)
        self.assertEqual(first["status"], REBOOT)
        second = evaluate_readings(reading(0, 100.5, boot_id="new"),
                                   reading(250_000_000, 102.5, boot_id="new"),
                                   1e9)
        self.assertEqual(second["status"], OK)
        self.assertAlmostEqual(second["rate_bps"], 1e9, places=3)

    def test_ambiguous_still_ambiguous_with_sampled_time(self):
        r = evaluate_readings(reading(0, 100.0), reading(1000, 105.0), 100e9)
        self.assertEqual(r["status"], AMBIGUOUS)


if __name__ == "__main__":
    unittest.main()
