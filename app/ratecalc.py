"""32 位字节计数器的速率解算（纯逻辑，便于单测）。

旧交换机只暴露 32 位字节计数器（mod 2^32 回绕）。设同一台设备、
同一次启动内两次读数之差（已按 2^32 取模）为 delta，则真实字节
增量只能形如

    delta + k * 2^32      (k = 0, 1, 2, ...)

已知端口线速后，真实增量不可能超过 线速 × 间隔，即满足

    delta + k * 2^32 <= line_rate_bps / 8 * elapsed_s

的 k 才是候选：

- 候选恰好一个：唯一确定增量，可以报速率；
- 候选多个：计数器可能回绕了不同次数，无法区分，不报速率；
- 候选为零：取模后的读数差本身已超过线速允许的上限
  （计数异常、设备偷偷重启过、或线速设置低于实际流量）。
"""

COUNTER_MODULUS = 1 << 32  # 32 位计数器回绕模数

OK = "ok"                  # 唯一解
AMBIGUOUS = "ambiguous"    # 多种回绕次数都满足线速约束
IMPOSSIBLE = "impossible"  # 没有任何回绕次数满足约束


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


def solve_rate(prev_counter, cur_counter, elapsed_s, line_rate_bps, tolerance=0.0):
    """根据同一次启动内的两次读数解算速率。

    参数:
        prev_counter/cur_counter: 前后两次 32 位计数器读数
        elapsed_s: 两次读数的间隔（秒，本机时钟）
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
