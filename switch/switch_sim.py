"""本地样例交换机：32 位字节计数器模拟器。

- 后台线程按设定流量速率递增 32 位字节计数器（mod 2^32 回绕）；
- /counter 返回当前计数、启动标识、运行时长（模拟网管查询面）；
- /control/* 为带外控制面，可模拟：设备重启、不应答、调整流量，
  以及演练辅助（直接置计数器，用于构造回绕场景）。
"""
import threading
import time
import uuid

from flask import Flask, jsonify, request

MODULUS = 1 << 32
TICK_S = 0.05

app = Flask(__name__)
lock = threading.Lock()

sim = {
    "counter": 0.0,                  # 浮点累计值，返回时取整
    "traffic_bps": 200_000_000.0,    # 模拟端口流量
    "boot_id": uuid.uuid4().hex[:8],
    "boot_mono": time.monotonic(),
    "silent_until": 0.0,             # 此 monotonic 时刻之前 /counter 不应答
    "last_tick": time.monotonic(),
}


def ticker():
    while True:
        time.sleep(TICK_S)
        with lock:
            now = time.monotonic()
            dt = now - sim["last_tick"]
            sim["last_tick"] = now
            sim["counter"] = (sim["counter"] + sim["traffic_bps"] / 8.0 * dt) % MODULUS


def silent_remaining():
    return max(0.0, sim["silent_until"] - time.monotonic())


# ---------------------------------------------------------------- 查询面

@app.get("/counter")
def counter():
    remaining = silent_remaining()
    if remaining > 0:
        # 模拟设备不应答：挂起连接，让网管侧超时
        time.sleep(min(remaining + 5, 60))
        return jsonify({"error": "unresponsive"}), 503
    with lock:
        return jsonify({
            "counter": int(sim["counter"]),
            "boot_id": sim["boot_id"],
            "uptime_s": round(time.monotonic() - sim["boot_mono"], 2),
            "traffic_bps": sim["traffic_bps"],
        })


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
        sim["traffic_bps"] = tbps
    return jsonify({"traffic_bps": tbps})


@app.post("/control/reboot")
def reboot():
    with lock:
        sim["counter"] = 0.0
        sim["boot_id"] = uuid.uuid4().hex[:8]
        sim["boot_mono"] = time.monotonic()
        sim["last_tick"] = time.monotonic()
        sim["silent_until"] = 0.0  # 重启后恢复应答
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
        sim["counter"] = float(value % MODULUS)
    return jsonify({"counter": value % MODULUS})


@app.get("/state")
def state():
    with lock:
        return jsonify({
            "counter": int(sim["counter"]),
            "traffic_bps": sim["traffic_bps"],
            "boot_id": sim["boot_id"],
            "uptime_s": round(time.monotonic() - sim["boot_mono"], 2),
            "silent_remaining_s": round(silent_remaining(), 1),
        })


if __name__ == "__main__":
    threading.Thread(target=ticker, daemon=True).start()
    app.run(host="0.0.0.0", port=8001, threaded=True)
