"""32 位字节计数器的速率解算（纯逻辑，便于单测）。

旧交换机只暴露 32 位字节计数器（mod 2^32 回绕）。设同一台设备、
同一次启动内两笔计数读数对应的**设备采样时刻**之差为 elapsed，
两笔计数之差（已按 2^32 取模）为 delta，则真实字节增量只能形如

    delta + k * 2^32      (k = 0, 1, 2, ...)

已知端口线速后，真实增量不可能超过 线速 × 采样间隔，即满足

    delta + k * 2^32 <= line_rate_bps / 8 * elapsed_s

的 k 才是候选：

- 候选恰好一个：唯一确定增量，可以报速率；
- 候选多个：计数器可能回绕了不同次数，无法区分，不报速率；
- 候选为零：取模后的读数差本身已超过线速允许的上限
  （计数异常、设备偷偷重启过、或线速设置低于实际流量）。

注意 elapsed 必须取设备采样时刻之差，而不是演练页收到应答的本机时刻
之差：样例设备回包忽快忽慢时，收包时刻会被网络/应答延迟拉长或压缩，
用它解算会把稳定流量测成跳变，甚至在正常线速下误报回绕歧义。
"""

COUNTER_MODULUS = 1 << 32  # 32 位计数器回绕模数

OK = "ok"                  # 唯一解
AMBIGUOUS = "ambiguous"    # 多种回绕次数都满足线速约束
IMPOSSIBLE = "impossible"  # 没有任何回绕次数满足约束

BASELINE = "baseline"      # 首次读数 / 重启后首笔读数，只建基线
REBOOT = "reboot"          # 启动标识变化（两次读数不属于同一次启动）
NO_ADVANCE = "no_advance"  # 同一次启动内，设备采样时刻没有前进


def wrap_candidates(delta, max_bytes):
    """返回所有满足 0 <= delta + k*2^32 <= max_bytes 的回绕次数 k。"""
    if max_bytes < 0:
        return []
    ks = []
    k = 0
    while delta + k * COUNTER_MODULUS <= max_bytes:
        ks.append(k)
        k += 1
    return ks


def evaluate_readings(prev, cur, line_rate_bps, tolerance=0.0):
    """按设备采样时刻比较两笔计数读数。

    参数:
        prev/cur: dict，至少包含
            counter     32 位计数器读数（int）
            boot_id     启动标识（str）
            sampled_at  该读数对应的设备采样时刻（设备单调时钟，秒）
        line_rate_bps: 端口线速（bit/s）
        tolerance: 线速上限的相对容忍，用于吸收采样/计数抖动（如 0.001）

    返回 dict，status 为：
        baseline     还没有上一笔读数（或调用方传入 prev=None）
        reboot       启动标识变化：计数器已清零，只重建基线，不报速率
        no_advance   同一次启动内采样时刻未前进（<=0）：只报缺值，调用方
                     应保留原测速基线，不能用这一笔替换上一条
        ok / ambiguous / impossible
                    见 solve_rate；只有 ok 才带 rate_bps

    速率只用 **采样时刻之差** 与计数器之差解算，与演练页收包时刻无关。
    """
    if prev is None:
        return {"status": BASELINE, "rate_bps": None, "wraps": None,
                "delta": None, "max_bytes": None, "elapsed_s": None,
                "reason": "首个读数，建立测速基线"}

    if cur["boot_id"] != prev["boot_id"]:
        return {"status": REBOOT, "rate_bps": None, "wraps": None,
                "delta": None, "max_bytes": None, "elapsed_s": None,
                "reason": "设备重启（启动标识变化），计数器已清零，重新建立基线"}

    elapsed = float(cur["sampled_at"]) - float(prev["sampled_at"])
    if elapsed <= 0:
        return {"status": NO_ADVANCE, "rate_bps": None, "wraps": None,
                "delta": None, "max_bytes": None, "elapsed_s": elapsed,
                "reason": "设备采样时刻未前进（%.6f → %.6f 秒），"
                          "本次只报缺值，保留原测速基线"
                          % (float(prev["sampled_at"]),
                             float(cur["sampled_at"]))}

    res = solve_rate(prev["counter"], cur["counter"], elapsed,
                     line_rate_bps, tolerance=tolerance)
    res["elapsed_s"] = elapsed
    return res


def solve_rate(prev_counter, cur_counter, elapsed_s, line_rate_bps, tolerance=0.0):
    """根据同一次启动内的两次读数解算速率。

    参数:
        prev_counter/cur_counter: 前后两次 32 位计数器读数
        elapsed_s: 两次读数对应的设备采样时刻之差（秒）
        line_rate_bps: 端口线速（bit/s）
        tolerance: 线速上限的相对容忍，用于吸收计时抖动（如 0.001）

    返回 dict:
        status:   ok / ambiguous / impossible
        rate_bps: 仅 ok 时有值
        wraps:    ok 时真实增量包含的回绕次数 k
        delta:    取模后的读数差
        max_bytes: 线速允许的最大字节增量（含容忍）
        reason:   非 ok 时的缺值原因
    """
    if elapsed_s <= 0:
        return {"status": IMPOSSIBLE, "rate_bps": None, "wraps": None,
                "delta": None, "max_bytes": 0.0,
                "reason": "两次读数间隔非正，无法解算"}

    delta = (cur_counter - prev_counter) % COUNTER_MODULUS
    max_bytes = line_rate_bps / 8.0 * elapsed_s * (1.0 + tolerance)
    ks = wrap_candidates(delta, max_bytes)
    base = {"delta": delta, "max_bytes": max_bytes}

    if len(ks) == 1:
        total = delta + ks[0] * COUNTER_MODULUS
        return {"status": OK, "rate_bps": total * 8.0 / elapsed_s,
                "wraps": ks[0], "reason": None, **base}
    if not ks:
        return {"status": IMPOSSIBLE, "rate_bps": None, "wraps": None,
                "reason": "读数增量 %.0f 字节超过线速允许上限 %.0f 字节"
                          "（计数异常或线速设置过低）" % (delta, max_bytes),
                **base}
    return {"status": AMBIGUOUS, "rate_bps": None, "wraps": None,
            "reason": "32 位计数可能回绕 0~%d 次，线速允许的增量有 %d 种，"
                      "无法唯一确定（应缩短轮询间隔）" % (ks[-1], len(ks)),
            **base}
