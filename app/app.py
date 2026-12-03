"""上联口测速演练页（Flask）。

自动轮询本地样例交换机的 32 位字节计数器，按**设备采样时刻**与线速
解算速率；滚动 60 秒查询限额（漏答照样占额度）；网页可设置线速/限额/
间隔/模拟流量，注入"设备重启""不应答"故障，以及打开快慢交替应答。

测速只用应答里的设备采样时刻 (`sampled_at`) 与计数器值，不用演练页
收包时刻。回包忽快忽慢时，样本本身的采样时刻仍然准确，所以稳定流量
不会再被算成跳变；只有同一次启动内采样时刻前进、且字节增量在
线速约束下唯一时，才报速率。
"""
import os
import threading
import time
from collections import deque

import requests
from flask import (Flask, flash, jsonify, redirect, render_template, request,
                   url_for)

from ratecalc import (AMBIGUOUS, BASELINE, COUNTER_MODULUS, IMPOSSIBLE, OK,
                      REBOOT, evaluate_readings)

SWITCH_URL = os.environ.get("SWITCH_URL", "http://localhost:8001").rstrip("/")
POLL_TIMEOUT_S = float(os.environ.get("POLL_TIMEOUT_S", "2.0"))
QUOTA_WINDOW_S = 60.0          # 滚动限额窗口
HISTORY_LEN = 200              # 页面保留的轮询记录条数
CONTROL_TIMEOUT_S = 3.0        # 带外控制面（改流量/应答时延等）超时
MAX_SLOW_ANSWER_MS = 1500.0    # 页面允许的慢答时延（须明显小于轮询超时）

app = Flask(__name__)
app.secret_key = os.urandom(16)

lock = threading.Lock()

config = {
    "line_rate_bps": 1_000_000_000,  # 端口线速（bit/s）
    "quota_per_min": 30,             # 滚动 60 秒查询限额
    "poll_interval_s": 2.0,          # 轮询间隔（秒）
    "tolerance": 0.001,              # 线速上限容忍，吸收计时抖动
    "slow_answer_ms": 1000.0,        # 快慢交替时慢答的时延（毫秒）
}

state = {
    "last_reading": None,      # {"counter", "boot_id", "sampled_at", "uptime_s", "recv_at"}
    "last_rate_bps": None,     # 最近一次成功测得的速率（缺值时保留）
    "last_rate_ts": None,      # 最近一次成功测得时刻（wall clock）
    "last_status": "init",
    "last_reason": "尚未开始轮询",
    "attempts": deque(),       # 滚动窗口内已占额度的查询时刻（含未应答）
    "attempts_total": 0,       # 累计已占额度的查询次数（含未应答）
    "history": deque(maxlen=HISTORY_LEN),
}

STATUS_LABELS = {
    "init": "初始化",
    BASELINE: "建立基线",
    OK: "测速成功",
    AMBIGUOUS: "回绕歧义",
    IMPOSSIBLE: "增量异常",
    "timeout": "设备未应答",
    REBOOT: "设备重启",
    "no_advance": "采样未前进",
    "quota": "额度不足跳过",
}


# ---------------------------------------------------------------- 轮询

def _record(status, reason, *, rate_bps=None, counter=None, sampled_at=None,
            recv_at=None, elapsed_s=None):
    """更新当前状态并追加一条历史记录。调用方须持有 lock。"""
    now = time.time()
    state["last_status"] = status
    state["last_reason"] = reason
    if status == OK:
        state["last_rate_bps"] = rate_bps
        state["last_rate_ts"] = now
    state["history"].append({
        "ts": time.strftime("%H:%M:%S", time.localtime(now)),
        "status": status,
        "reason": reason,
        "rate_bps": rate_bps,
        "counter": counter,
        "sampled_at": round(sampled_at, 3) if sampled_at is not None else None,
        "recv_at": round(recv_at, 3) if recv_at is not None else None,
        "elapsed_s": round(elapsed_s, 6) if elapsed_s is not None else None,
    })


def _prune_attempts(now):
    attempts = state["attempts"]
    while attempts and now - attempts[0] > QUOTA_WINDOW_S:
        attempts.popleft()


def _reading_from(data, recv_at):
    """从应答报文取出计数样本；缺少设备采样时刻视为不可解析。"""
    sampled_at = data.get("sampled_at")
    if sampled_at is None:
        raise ValueError("应答缺少设备采样时刻 sampled_at")
    return {
        "counter": int(data["counter"]),
        "boot_id": str(data["boot_id"]),
        "sampled_at": float(sampled_at),
        "uptime_s": (float(data["uptime_s"])
                     if data.get("uptime_s") is not None else None),
        "recv_at": recv_at,
    }


def poll_once():
    now = time.monotonic()
    with lock:
        cfg = dict(config)
        _prune_attempts(now)
        used = len(state["attempts"])
        if used >= cfg["quota_per_min"]:
            _record("quota", "滚动 %d 秒查询额度已用完（%d/%d），本次轮询跳过"
                    % (QUOTA_WINDOW_S, used, cfg["quota_per_min"]))
            return
        # 先入账再发查询：即使设备漏答，本次查询也占额度
        state["attempts"].append(now)
        state["attempts_total"] += 1
        prev = state["last_reading"]

    # 网络请求放在锁外，避免阻塞页面
    try:
        resp = requests.get(SWITCH_URL + "/counter", timeout=POLL_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        cur = _reading_from(data, time.monotonic())
    except requests.RequestException as exc:
        with lock:
            _record("timeout", "设备未应答（%s），本次查询已占额度"
                    % exc.__class__.__name__)
        return
    except (KeyError, ValueError, TypeError) as exc:
        with lock:
            _record("timeout", "应答报文无法解析（%r），本次查询已占额度" % (exc,))
        return

    with lock:
        res = evaluate_readings(prev, cur, cfg["line_rate_bps"],
                                tolerance=cfg["tolerance"])
        status = res["status"]
        if status in (BASELINE, REBOOT):
            # 首笔读数 / 重启后首笔读数：只建基线，不与旧读数相减
            state["last_reading"] = cur
            _record(status, res["reason"], counter=cur["counter"],
                    sampled_at=cur["sampled_at"], recv_at=cur["recv_at"])
            return
        if status == "no_advance":
            # 采样时刻没前进：只报缺值，保留原测速基线，不替换 last_reading
            _record(status, res["reason"], counter=cur["counter"],
                    sampled_at=cur["sampled_at"], recv_at=cur["recv_at"],
                    elapsed_s=res["elapsed_s"])
            return
        # ok / ambiguous / impossible 都基于一笔有效的、前进后的采样：
        # 它是下一次比较的新基线
        state["last_reading"] = cur
        _record(status, res["reason"], rate_bps=res["rate_bps"],
                counter=cur["counter"], sampled_at=cur["sampled_at"],
                recv_at=cur["recv_at"], elapsed_s=res["elapsed_s"])


def poller_loop():
    while True:
        try:
            poll_once()
        except Exception:
            app.logger.exception("轮询异常")
        with lock:
            interval = config["poll_interval_s"]
        time.sleep(max(0.2, interval))


# ---------------------------------------------------------------- 页面

def _fmt_bps(bps):
    if bps is None:
        return "—"
    for unit, div in (("Gbps", 1e9), ("Mbps", 1e6), ("kbps", 1e3)):
        if bps >= div:
            return "%.2f %s" % (bps / div, unit)
    return "%.0f bps" % bps


def _fmt_bytes(n):
    if n is None:
        return "—"
    for unit, div in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= div:
            return "%.1f %s" % (n / div, unit)
    return "%d B" % n


app.jinja_env.filters["fmt_bps"] = _fmt_bps
app.jinja_env.filters["fmt_bytes"] = _fmt_bytes


def _switch_state():
    """尽力获取样例交换机状态；不应答时返回 None。"""
    try:
        r = requests.get(SWITCH_URL + "/state", timeout=1.5)
        r.raise_for_status()
        return r.json()
    except requests.RequestException:
        return None


def _snapshot():
    with lock:
        now = time.monotonic()
        _prune_attempts(now)
        cfg = dict(config)
        rate_ts = state["last_rate_ts"]
        reading = state["last_reading"]
        return {
            "config": cfg,
            "quota_used": len(state["attempts"]),
            "quota_limit": cfg["quota_per_min"],
            "quota_window": int(QUOTA_WINDOW_S),
            "attempts_total": state["attempts_total"],
            "last_status": state["last_status"],
            "last_reason": state["last_reason"],
            "last_rate_bps": state["last_rate_bps"],
            "last_rate_ts": (time.strftime("%H:%M:%S", time.localtime(rate_ts))
                             if rate_ts else None),
            "last_sampled_at": reading["sampled_at"] if reading else None,
            "last_sampled_uptime": reading["uptime_s"] if reading else None,
            "history": list(state["history"]),
        }


@app.route("/")
def index():
    snap = _snapshot()
    cfg = snap["config"]
    max_bytes = cfg["line_rate_bps"] / 8.0 * cfg["poll_interval_s"]
    switch = _switch_state()
    return render_template(
        "index.html",
        switch_url=SWITCH_URL,
        status_labels=STATUS_LABELS,
        quota_used=snap["quota_used"],
        quota_limit=snap["quota_limit"],
        quota_window=snap["quota_window"],
        attempts_total=snap["attempts_total"],
        last_status=snap["last_status"],
        last_reason=snap["last_reason"],
        last_rate_bps=snap["last_rate_bps"],
        last_rate_ts=snap["last_rate_ts"],
        last_sampled_uptime=snap["last_sampled_uptime"],
        line_rate_mbps="%g" % (cfg["line_rate_bps"] / 1e6),
        poll_interval_s="%g" % (cfg["poll_interval_s"]),
        max_bytes_per_poll=max_bytes,
        wrap_risk=max_bytes >= COUNTER_MODULUS,
        slow_answer_ms="%g" % cfg["slow_answer_ms"],
        max_slow_answer_ms="%g" % MAX_SLOW_ANSWER_MS,
        switch=switch,
        history=snap["history"][-40:][::-1],
    )


@app.route("/api/state")
def api_state():
    snap = _snapshot()
    return jsonify({
        "config": snap["config"],
        "quota_used": snap["quota_used"],
        "quota_limit": snap["quota_limit"],
        "attempts_total": snap["attempts_total"],
        "last_status": snap["last_status"],
        "last_reason": snap["last_reason"],
        "last_rate_bps": snap["last_rate_bps"],
        "last_rate_ts": snap["last_rate_ts"],
        "last_sampled_at": snap["last_sampled_at"],
        "history": snap["history"][-50:],
    })


@app.route("/config", methods=["POST"])
def update_config():
    form = request.form
    try:
        line_mbps = float(form.get("line_rate_mbps", ""))
        quota = int(form.get("quota_per_min", ""))
        interval = float(form.get("poll_interval_s", ""))
        if not (0.1 <= line_mbps <= 10_000_000):
            raise ValueError("线速超出范围")
        if not (1 <= quota <= 1_000_000):
            raise ValueError("限额超出范围")
        if not (0.2 <= interval <= 300):
            raise ValueError("间隔超出范围")
    except ValueError:
        return _flash_and_index("参数无效，未应用")
    with lock:
        config["line_rate_bps"] = line_mbps * 1e6
        config["quota_per_min"] = quota
        config["poll_interval_s"] = interval
    return _flash_and_index("已应用：线速 %g Mbps，限额 %d 次/分钟，间隔 %g 秒"
                            % (line_mbps, quota, interval))


@app.route("/traffic", methods=["POST"])
def update_traffic():
    """改模拟流量。带外控制面不经过慢答的查询面，慢答期间也能随时生效。"""
    try:
        tbps = float(request.form.get("traffic_mbps", "")) * 1e6
        if not (0 <= tbps <= 1e13):
            raise ValueError("流量超出范围")
    except ValueError:
        return _flash_and_index("模拟流量无效，未应用")
    try:
        r = requests.post(SWITCH_URL + "/control/traffic",
                          json={"traffic_bps": tbps}, timeout=CONTROL_TIMEOUT_S)
        r.raise_for_status()
        info = r.json()
    except (requests.RequestException, ValueError) as exc:
        return _flash_and_index("设置模拟流量失败：%s" % exc)
    return _flash_and_index(
        "模拟流量已设为 %g Mbps（设备于采样时刻 %.3fs 生效，计数 %d）"
        % (tbps / 1e6, info["effective_at"], info["counter"]))


@app.route("/inject/latency", methods=["POST"])
def inject_latency():
    """应答快慢开关。慢答只推迟发回已取的样本，采样时刻不变。"""
    alternating = request.form.get("alternating") == "on"
    slow_only = request.form.get("slow_only") == "on"
    if alternating:
        mode = "alternate"
    elif slow_only:
        mode = "slow"
    else:
        mode = "normal"
    try:
        slow_ms = float(request.form.get("slow_answer_ms", ""))
        if not (0 <= slow_ms <= MAX_SLOW_ANSWER_MS):
            raise ValueError("慢答时延超出范围")
    except ValueError:
        return _flash_and_index("慢答时延无效，未应用")
    payload = {"mode": mode, "fast_ms": 0, "slow_ms": slow_ms}
    try:
        r = requests.post(SWITCH_URL + "/control/latency", json=payload,
                          timeout=CONTROL_TIMEOUT_S)
        r.raise_for_status()
    except requests.RequestException as exc:
        return _flash_and_index("设置应答时延失败：%s" % exc)
    with lock:
        config["slow_answer_ms"] = slow_ms
    if mode == "alternate":
        return _flash_and_index(
            "已开启快慢交替应答：一快一慢，慢答 %.0f ms（只推迟发回已取样本）"
            % slow_ms)
    if mode == "slow":
        return _flash_and_index("已开启固定慢答：每次慢 %.0f ms" % slow_ms)
    return _flash_and_index("已恢复即时应答")


@app.route("/inject/reboot", methods=["POST"])
def inject_reboot():
    try:
        requests.post(SWITCH_URL + "/control/reboot", timeout=CONTROL_TIMEOUT_S)
        flash("已命令样例交换机重启（计数器清零、启动标识更换）")
    except requests.RequestException as exc:
        flash("重启指令发送失败：%s" % exc)
    return redirect(url_for("index"))


@app.route("/inject/silent", methods=["POST"])
def inject_silent():
    try:
        seconds = float(request.form.get("seconds", 30))
    except ValueError:
        seconds = 30
    seconds = min(max(seconds, 1), 600)
    try:
        requests.post(SWITCH_URL + "/control/silent",
                      json={"seconds": seconds}, timeout=CONTROL_TIMEOUT_S)
        flash("样例交换机将在 %g 秒内不应答（漏答的查询照样占额度）" % seconds)
    except requests.RequestException as exc:
        flash("不应答指令发送失败：%s" % exc)
    return redirect(url_for("index"))


@app.route("/inject/resume", methods=["POST"])
def inject_resume():
    try:
        requests.post(SWITCH_URL + "/control/resume", timeout=CONTROL_TIMEOUT_S)
        flash("已恢复样例交换机应答")
    except requests.RequestException as exc:
        flash("恢复指令发送失败：%s" % exc)
    return redirect(url_for("index"))


@app.route("/inject/stale", methods=["POST"])
def inject_stale():
    """演练辅助：让设备接下来若干次查询返回同一旧样本（采样时刻不前进）。"""
    try:
        count = int(request.form.get("count", 1))
    except ValueError:
        count = 1
    count = min(max(count, 1), 100)
    try:
        requests.post(SWITCH_URL + "/control/stale_sample",
                      json={"count": count}, timeout=CONTROL_TIMEOUT_S)
        flash("样例交换机接下来 %d 次查询将返回同一笔旧样本"
               "（采样时刻不前进，应只报缺值并保留基线）" % count)
    except requests.RequestException as exc:
        flash("旧样本指令发送失败：%s" % exc)
    return redirect(url_for("index"))


def _flash_and_index(message):
    flash(message)
    return redirect(url_for("index"))


if __name__ == "__main__":
    threading.Thread(target=poller_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("APP_PORT", "8080")),
            threaded=True)
