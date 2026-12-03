"""本地样例交换机：32 位字节计数器模拟器。

- 计数器按设定流量精确积分，**按流量改动的生效时刻分段累计**：
  改流量前按旧速率、改动后按新速率，不会把整段间隔都算成新速率；
- /counter 每次应答都带设备采样时刻 `sampled_at`（设备单调时钟秒），
  且计数取自该时刻（懒推进，不依赖固定 tick 的量化误差）；
- 查询面可设置"快慢交替/固定慢答"应答：慢答只把**已经取好的样本**
  推迟发回，采样时刻和计数在收到查询时就已定格；
- /control/* 为带外控制面，可模拟：设备重启、不应答、调整流量、
  回包时延，以及演练辅助（置计数器、重复返回旧样本）。
"""
import threading
import time
import uuid

from flask import Flask, jsonify, request

MODULUS = 1 << 32
MAX_RESPONSE_DELAY_MS = 30_000.0

app = Flask(__name__)
lock = threading.Lock()

sim = {
    "counter_raw": 0.0,              # 浮点累计字节数，返回时对 2^32 取模
    "traffic_bps": 200_000_000.0,    # 当前模拟端口流量
    "boot_id": uuid.uuid4().hex[:8],
    "boot_mono": time.monotonic(),   # 本次启动的单调时钟起点
    "last_account_mono": time.monotonic(),  # 上次把流量积分进计数的时刻
    "silent_until": 0.0,             # 此单调时刻之前 /counter 不应答
    "latency": {                     # 查询面应答时延
        "mode": "normal",            # normal / alternate / slow
        "fast_ms": 0.0,
        "slow_ms": 800.0,
        "next_slow": False,
    },
    "stale": {                       # 演练辅助：重复返回同一旧样本
        "count": 0,
        "sample": None,
    },
    "last_sample": None,             # 最近一次真正采样并返回的样本
}


def _advance_locked(now):
    """把 [last_account, now] 的字节按当时的流量积分进计数器。

    改流量前调用本函数，旧速率产生的字节就先入账；之后按新速率累计。
    """
    dt = now - sim["last_account_mono"]
    if dt > 0:
        sim["counter_raw"] = ((sim["counter_raw"]
                               + sim["traffic_bps"] / 8.0 * dt) % MODULUS)
        sim["last_account_mono"] = now


def _take_sample_locked(now):
    """推进到 now 并返回该时刻的计数与采样元数据（调用方须持 lock）。"""
    _advance_locked(now)
    return {
        "counter": int(sim["counter_raw"]),
        "boot_id": sim["boot_id"],
        "sampled_at": now,
        "uptime_s": round(now - sim["boot_mono"], 3),
    }


def _next_delay_locked():
    lat = sim["latency"]
    if lat["mode"] == "slow":
        return lat["slow_ms"] / 1000.0
    if lat["mode"] == "alternate":
        delay = lat["slow_ms"] if lat["next_slow"] else lat["fast_ms"]
        lat["next_slow"] = not lat["next_slow"]
        return delay / 1000.0
    return 0.0


def silent_remaining():
    return max(0.0, sim["silent_until"] - time.monotonic())


# ---------------------------------------------------------------- 查询面

@app.get("/counter")
def counter():
    with lock:
        remaining = max(0.0, sim["silent_until"] - time.monotonic())
    if remaining > 0:
        # 模拟设备不应答：挂起连接，让网管侧超时
        time.sleep(min(remaining + 5, 60))
        return jsonify({"error": "unresponsive"}), 503

    with lock:
        now = time.monotonic()
        stale = sim["stale"]
        if stale["count"] > 0:
            # 演练辅助：不重新采样，原样返回上一笔已发出的样本
            # （采样时刻不前进；若此前没发过样本才临时取一笔）
            if stale["sample"] is None:
                base = sim["last_sample"]
                if base is not None:
                    stale["sample"] = dict(base)
                else:
                    # 此前没发过样本才临时取一笔，之后就固定重复它
                    stale["sample"] = _take_sample_locked(now)
                    sim["last_sample"] = dict(stale["sample"])
            sample = dict(stale["sample"])
            stale["count"] -= 1
            if stale["count"] <= 0:
                stale["sample"] = None
        else:
            sample = _take_sample_locked(now)
            sim["last_sample"] = dict(sample)
        delay_s = _next_delay_locked()
        sample.update({
            "traffic_bps": sim["traffic_bps"],
            "response_delay_s": round(delay_s, 3),
        })

    # 慢答只推迟发回已取的样本：sample 已定格，等待期间改流量不会影响它
    if delay_s > 0:
        time.sleep(delay_s)
    return jsonify(sample)


# ---------------------------------------------------------------- 控制面

@app.post("/control/traffic")
def set_traffic():
    data = request.get_json(silent=True) or request.form
    try:
        tbps = float(data.get("traffic_bps"))
    except (TypeError, ValueError):
        return jsonify({"error": "traffic_bps 无效"}), 400
    if not 0 <= tbps <= 1e13:
        return jsonify({"error": "traffic_bps 超出范围"}), 400
    with lock:
        now = time.monotonic()
        # 先把改动前按旧速率产生的字节入账，再切到新速率
        _advance_locked(now)
        sim["traffic_bps"] = tbps
        return jsonify({
            "traffic_bps": tbps,
            "effective_at": now,                # 改动生效的设备单调时刻
            "counter": int(sim["counter_raw"]),  # 生效时刻的计数
        })


@app.post("/control/latency")
def set_latency():
    data = request.get_json(silent=True) or request.form
    mode = str(data.get("mode", "")).lower()
    if not mode and "alternating" in data:
        alternating = str(data.get("alternating")).lower()
        mode = "alternate" if alternating in ("1", "true", "yes", "on") else "normal"
    try:
        fast_ms = float(data.get("fast_ms", 0))
        slow_ms = float(data.get("slow_ms", 800))
    except (TypeError, ValueError):
        return jsonify({"error": "时延参数无效"}), 400
    if mode not in ("normal", "alternate", "slow"):
        return jsonify({"error": "mode 须为 normal/alternate/slow"}), 400
    if not (0 <= fast_ms <= MAX_RESPONSE_DELAY_MS
            and 0 <= slow_ms <= MAX_RESPONSE_DELAY_MS):
        return jsonify({"error": "时延超出范围"}), 400
    with lock:
        sim["latency"].update({"mode": mode, "fast_ms": fast_ms,
                               "slow_ms": slow_ms, "next_slow": False})
        return jsonify({"latency": dict(sim["latency"])})


@app.post("/control/reboot")
def reboot():
    with lock:
        now = time.monotonic()
        sim["counter_raw"] = 0.0
        sim["boot_id"] = uuid.uuid4().hex[:8]
        sim["boot_mono"] = now
        sim["last_account_mono"] = now
        sim["silent_until"] = 0.0  # 重启后恢复应答
        sim["stale"].update({"count": 0, "sample": None})
        sim["last_sample"] = None
        sim["latency"]["next_slow"] = False
        return jsonify({"boot_id": sim["boot_id"]})


@app.post("/control/silent")
def silent():
    data = request.get_json(silent=True) or request.form
    try:
        seconds = float(data.get("seconds", 30))
    except (TypeError, ValueError):
        return jsonify({"error": "seconds 无效"}), 400
    seconds = min(max(seconds, 1), 600)
    with lock:
        sim["silent_until"] = time.monotonic() + seconds
    return jsonify({"silent_seconds": seconds})


@app.post("/control/resume")
def resume():
    with lock:
        sim["silent_until"] = 0.0
    return jsonify({"ok": True})


@app.post("/control/set_counter")
def set_counter():
    """演练辅助：直接把计数器置为指定值（用于构造接近回绕的场景）。"""
    data = request.get_json(silent=True) or request.form
    try:
        value = int(data.get("value"))
    except (TypeError, ValueError):
        return jsonify({"error": "value 无效"}), 400
    with lock:
        now = time.monotonic()
        _advance_locked(now)  # 先把此刻之前的字节入账，再置数
        sim["counter_raw"] = float(value % MODULUS)
        return jsonify({"counter": int(sim["counter_raw"]),
                        "effective_at": now})


@app.post("/control/stale_sample")
def stale_sample():
    """演练辅助：接下来 count 次查询原样返回同一笔旧样本（采样时刻不前进）。"""
    data = request.get_json(silent=True) or request.form
    try:
        count = int(data.get("count"))
    except (TypeError, ValueError):
        return jsonify({"error": "count 无效"}), 400
    count = min(max(count, 0), 100)
    with lock:
        sim["stale"].update({"count": count, "sample": None})
    return jsonify({"count": count})


@app.get("/state")
def state():
    with lock:
        now = time.monotonic()
        _advance_locked(now)
        return jsonify({
            "counter": int(sim["counter_raw"]),
            "traffic_bps": sim["traffic_bps"],
            "boot_id": sim["boot_id"],
            "uptime_s": round(now - sim["boot_mono"], 3),
            "now_at": now,                # 该快照的设备单调时刻
            "silent_remaining_s": round(max(0.0, sim["silent_until"] - now), 1),
            "latency": {
                "mode": sim["latency"]["mode"],
                "fast_ms": sim["latency"]["fast_ms"],
                "slow_ms": sim["latency"]["slow_ms"],
            },
            "stale_pending": sim["stale"]["count"],
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8001, threaded=True)
