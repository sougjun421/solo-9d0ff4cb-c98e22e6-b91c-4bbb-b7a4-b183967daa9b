"""上联口测速演练页（Flask）。

自动轮询本地样例交换机的 32 位字节计数器，按端口线速解算速率；
滚动 60 秒查询限额（漏答照样占额度）；网页可设置线速/限额/间隔/
模拟流量，并可注入"设备重启""不应答"两类故障。
"""
import os
import threading
import time
from collections import deque

import requests
from flask import Flask, flash, jsonify, redirect, render_template, request, url_for

from ratecalc import COUNTER_MODULUS, OK, solve_rate

SWITCH_URL = os.environ.get("SWITCH_URL", "http://localhost:8001").rstrip("/")
POLL_TIMEOUT_S = float(os.environ.get("POLL_TIMEOUT_S", "2.0"))
QUOTA_WINDOW_S = 60.0          # 滚动限额窗口
HISTORY_LEN = 200              # 页面保留的轮询记录条数

app = Flask(__name__)
app.secret_key = os.urandom(16)

lock = threading.Lock()

config = {
    "line_rate_bps": 1_000_000_000,  # 端口线速（bit/s）
    "quota_per_min": 30,             # 滚动 60 秒查询限额
    "poll_interval_s": 2.0,          # 轮询间隔（秒）
    "tolerance": 0.001,              # 线速上限容忍，吸收计时抖动
}

state = {
    "last_reading": None,      # {"counter": int, "boot_id": str, "t": float}
    "last_rate_bps": None,     # 最近一次测得的速率
    "last_rate_ts": None,      # 测得时刻（wall clock）
    "last_status": "init",
    "last_reason": "尚未开始轮询",
    "attempts": deque(),       # 滚动窗口内已占额度的查询时刻（含未应答）
    "attempts_total": 0,       # 累计已占额度的查询次数（含未应答）
    "history": deque(maxlen=HISTORY_LEN),
}

STATUS_LABELS = {
    "init": "初始化",
    "baseline": "建立基线",
    "ok": "测速成功",
    "ambiguous": "回绕歧义",
    "impossible": "增量异常",
    "timeout": "设备未应答",
    "reboot": "设备重启",
    "quota": "额度不足跳过",
}


# ---------------------------------------------------------------- 轮询

def _record(status, reason, *, rate_bps=None, counter=None, elapsed_s=None):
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
        "elapsed_s": round(elapsed_s, 3) if elapsed_s else None,
    })


def _prune_attempts(now):
    attempts = state["attempts"]
    while attempts and now - attempts[0] > QUOTA_WINDOW_S:
        attempts.popleft()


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
        counter = int(data["counter"])
        boot_id = str(data["boot_id"])
    except requests.RequestException as exc:
        with lock:
            _record("timeout", "设备未应答（%s），本次查询已占额度"
                    % exc.__class__.__name__)
        return
    except (KeyError, ValueError, TypeError) as exc:
        with lock:
            _record("timeout", "应答报文无法解析（%r），本次查询已占额度" % (exc,))
        return

    t_recv = time.monotonic()
    with lock:
        cur = {"counter": counter, "boot_id": boot_id, "t": t_recv}
        if prev is None:
            state["last_reading"] = cur
            _record("baseline", "首个读数，建立基线", counter=counter)
            return
        if cur["boot_id"] != prev["boot_id"]:
            # 启动标识变化：计数器已清零，两次读数不属于同一次启动
            state["last_reading"] = cur
            _record("reboot", "设备重启（启动标识变化），计数器已清零，重新建立基线",
                    counter=counter)
            return
        elapsed = cur["t"] - prev["t"]
        res = solve_rate(prev["counter"], cur["counter"], elapsed,
                         cfg["line_rate_bps"], tolerance=cfg["tolerance"])
        state["last_reading"] = cur
        if res["status"] == OK:
            _record(OK, "本次测速成功", rate_bps=res["rate_bps"],
                    counter=counter, elapsed_s=elapsed)
        else:
            _record(res["status"], res["reason"], counter=counter,
                    elapsed_s=elapsed)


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
        line_rate_mbps="%g" % (cfg["line_rate_bps"] / 1e6),
        poll_interval_s="%g" % cfg["poll_interval_s"],
        max_bytes_per_poll=max_bytes,
        wrap_risk=max_bytes >= COUNTER_MODULUS,
        traffic_mbps=("%g" % (switch["traffic_bps"] / 1e6)) if switch else "",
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
        flash("参数无效，未应用")
        return redirect(url_for("index"))
    with lock:
        config["line_rate_bps"] = line_mbps * 1e6
        config["quota_per_min"] = quota
        config["poll_interval_s"] = interval
    flash("已应用：线速 %g Mbps，限额 %d 次/分钟，间隔 %g 秒"
          % (line_mbps, quota, interval))

    traffic = form.get("traffic_mbps", "").strip()
    if traffic:
        try:
            tbps = float(traffic) * 1e6
            if not (0 <= tbps <= 1e13):
                raise ValueError("流量超出范围")
            requests.post(SWITCH_URL + "/control/traffic",
                          json={"traffic_bps": tbps}, timeout=2)
            flash("样例交换机模拟流量已设为 %g Mbps" % float(traffic))
        except (ValueError, requests.RequestException) as exc:
            flash("设置模拟流量失败：%s" % exc)
    return redirect(url_for("index"))


@app.route("/inject/reboot", methods=["POST"])
def inject_reboot():
    try:
        requests.post(SWITCH_URL + "/control/reboot", timeout=3)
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
                      json={"seconds": seconds}, timeout=3)
        flash("样例交换机将在 %g 秒内不应答（漏答的查询照样占额度）" % seconds)
    except requests.RequestException as exc:
        flash("不应答指令发送失败：%s" % exc)
    return redirect(url_for("index"))


@app.route("/inject/resume", methods=["POST"])
def inject_resume():
    try:
        requests.post(SWITCH_URL + "/control/resume", timeout=3)
        flash("已恢复样例交换机应答")
    except requests.RequestException as exc:
        flash("恢复指令发送失败：%s" % exc)
    return redirect(url_for("index"))


if __name__ == "__main__":
    threading.Thread(target=poller_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("APP_PORT", "8080")),
            threaded=True)
