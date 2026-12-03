"""端到端实测脚本：要求演练页(8080)与样例交换机(8001)已在运行。

覆盖：基线测速、回绕唯一解、回绕歧义、增量异常、断答（漏答占额度）、
设备重启（首笔只建基线）、重复旧样本（采样未前进只报缺值并保留基线）、
快慢交替应答下速率不跳变、等慢答回包期间改流量（分段累计）、查询限额。
全部通过网页/控制面真实接口驱动。

用法: python3 tests/integration_check.py
环境变量 APP_URL / SWITCH_URL 可覆盖默认地址。
"""
import json
import os
import time
import urllib.parse
import urllib.request

APP = os.environ.get("APP_URL", "http://localhost:8080")
SW = os.environ.get("SWITCH_URL", "http://localhost:8001")
MOD = 1 << 32

failures = []


def http_json(method, url, body=None, timeout=8):
    data = headers = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def post_form(path, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(APP + path, data=data, method="POST")
    urllib.request.urlopen(req, timeout=10).read()  # 跟随 302 回首页


def app_state():
    return http_json("GET", APP + "/api/state")


def sw_state():
    return http_json("GET", SW + "/state")


def set_config(line_mbps, quota, interval):
    post_form("/config", {"line_rate_mbps": line_mbps, "quota_per_min": quota,
                          "poll_interval_s": interval})


def set_traffic(traffic_mbps):
    """通过演练页改模拟流量（新页面独立表单）。"""
    post_form("/traffic", {"traffic_mbps": traffic_mbps})


def set_latency(mode, slow_ms=800):
    fields = {"slow_answer_ms": slow_ms}
    if mode == "alternate":
        fields["alternating"] = "on"
    elif mode == "slow":
        fields["slow_only"] = "on"
    post_form("/inject/latency", fields)


def check(desc, ok, detail=""):
    print("%s %s %s" % ("PASS" if ok else "FAIL", desc, detail))
    if not ok:
        failures.append(desc)


def wait_for(desc, cond, timeout_s, poll_s=0.4):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if cond():
            check(desc, True)
            return True
        time.sleep(poll_s)
    check(desc, False, "（等待 %.0fs 超时）" % timeout_s)
    return False


def rate_ok(target=300e6, tol=0.10):
    s = app_state()
    r = s["last_rate_bps"]
    return (s["last_status"] == "ok" and r is not None
            and abs(r - target) / target < tol)


def recent_history(n=8):
    return app_state()["history"][-n:]


def main():
    print("== 0. 等待服务就绪 ==")
    wait_for("演练页可访问", lambda: app_state()["quota_limit"] > 0, 15)
    wait_for("样例交换机可访问", lambda: sw_state()["counter"] >= 0, 15)
    set_latency("normal")
    http_json("POST", SW + "/control/stale_sample", {"count": 0})

    print("== 1. 基线测速（线速 1G，流量 300M，间隔 0.5s） ==")
    set_config(1000, 200, 0.5)
    set_traffic(300)
    wait_for("测得速率≈300Mbps", rate_ok, 12)
    s = app_state()
    check("速率数值在 ±10% 内", s["last_rate_bps"] is not None
          and abs(s["last_rate_bps"] - 300e6) / 300e6 < 0.10,
          "rate=%s" % s["last_rate_bps"])
    h = s["history"][-1]
    check("每笔记录都带设备采样时刻与采样间隔",
          h.get("sampled_at") is not None and h.get("elapsed_s") is not None,
          "sampled_at=%s elapsed=%s recv_at=%s"
          % (h.get("sampled_at"), h.get("elapsed_s"), h.get("recv_at")))

    print("== 2. 回绕唯一解（计数器置到 2^32 附近，跨回绕后仍应唯一） ==")
    http_json("POST", SW + "/control/set_counter", {"value": MOD - 5_000_000})
    c0 = sw_state()["counter"]
    time.sleep(2.5)
    c1 = sw_state()["counter"]
    check("计数器确实跨过 2^32", c1 < c0, "before=%d after=%d" % (c0, c1))
    wait_for("跨回绕后仍唯一解且速率≈300Mbps", rate_ok, 10)

    print("== 3. 回绕歧义（线速提到 100G，间隔 2s，上限≥2^32） ==")
    set_config(100000, 200, 2)
    wait_for("状态变为回绕歧义",
             lambda: app_state()["last_status"] == "ambiguous", 10)
    check("缺值原因提及回绕", "回绕" in app_state()["last_reason"],
          app_state()["last_reason"])

    print("== 4. 增量异常（线速 100M < 流量 300M） ==")
    set_config(100, 200, 0.5)
    wait_for("状态变为增量异常",
             lambda: app_state()["last_status"] == "impossible", 10)
    set_config(1000, 200, 0.5)
    wait_for("恢复线速后测速恢复", rate_ok, 10)

    print("== 5. 断答（不应答 5s，漏答照样占额度） ==")
    total_before = app_state()["attempts_total"]
    http_json("POST", SW + "/control/silent", {"seconds": 5})
    wait_for("状态变为设备未应答",
             lambda: app_state()["last_status"] == "timeout", 8)
    time.sleep(2)
    total_during = app_state()["attempts_total"]
    check("断答期间查询次数仍在累计（漏答占额度）",
          total_during > total_before,
          "total %d -> %d" % (total_before, total_during))
    wait_for("恢复应答后测速恢复", rate_ok, 15)

    print("== 6. 设备重启（经演练页注入，首笔只建基线） ==")
    boot0 = sw_state()["boot_id"]
    post_form("/inject/reboot", {})
    wait_for("检测到设备重启", lambda: any(
        h["status"] == "reboot" for h in app_state()["history"][-8:]), 10)
    h = recent_history(1)[0]
    check("重启触发的那笔只建基线、不报速率",
          h["status"] == "reboot" and h.get("rate_bps") is None,
          "status=%s rate=%s" % (h["status"], h.get("rate_bps")))
    boot1 = sw_state()["boot_id"]
    check("启动标识已更换", boot0 != boot1, "%s -> %s" % (boot0, boot1))
    wait_for("重启后下一笔读数恢复测速", rate_ok, 10)

    print("== 7. 采样时刻未前进（重复返回旧样本） ==")
    wait_for("测速先处于成功态", rate_ok, 10)
    rate_before = app_state()["last_rate_bps"]
    http_json("POST", SW + "/control/stale_sample", {"count": 1})
    wait_for("状态变为采样未前进",
             lambda: app_state()["last_status"] == "no_advance", 8)
    s = app_state()
    check("采样未前进时只报缺值，不覆盖原测速基线",
          s["last_rate_bps"] is not None
          and abs(s["last_rate_bps"] - rate_before) < 1e3,
          "rate_before=%s rate_now=%s" % (rate_before, s["last_rate_bps"]))
    check("同一笔旧样本的采样时刻与前一笔相同",
          s["history"][-1]["sampled_at"] is not None
          and any(h["sampled_at"] == s["history"][-1]["sampled_at"]
                  for h in s["history"][-5:-1]),
          "sampled_at=%s" % s["history"][-1]["sampled_at"])
    wait_for("旧样本过后恢复测速", rate_ok, 10)

    print("== 8. 快慢交替应答（慢答只推迟发回已取样本） ==")
    set_config(1000, 200, 0.6)
    wait_for("快慢交替前先测得≈300Mbps", rate_ok, 10)
    marker = sw_state()["now_at"]      # 设备时钟基线：只看此刻之后的记录
    set_latency("alternate", 1200)
    deadline = time.time() + 12
    while time.time() < deadline:
        fresh = [h for h in app_state()["history"]
                 if h["sampled_at"] is not None
                 and h["sampled_at"] > marker]
        if sum(1 for h in fresh if h["status"] == "ok") >= 4:
            break
        time.sleep(0.5)
    set_latency("normal")
    fresh = [h for h in app_state()["history"]
             if h["sampled_at"] is not None and h["sampled_at"] > marker]
    sec = [h for h in fresh if h["status"] == "ok"]
    rates = [h["rate_bps"] for h in sec if h.get("rate_bps") is not None]
    check("快慢交替下仍连续测到速率（≥4 笔）", len(rates) >= 4,
          "次数=%d 速率=%s" % (len(rates), ["%.0f" % r for r in rates]))
    if rates:
        spread = (max(rates) - min(rates)) / (sum(rates) / len(rates))
        check("快慢交替下速率不跳变（极差 <10%）", spread < 0.10,
              "极差 %.1f%% 速率=%s" % (spread * 100, ["%.0f" % r for r in rates]))
        check("稳定流量下未误报回绕歧义",
              all(h["status"] != "ambiguous" for h in fresh),
              "状态=%s" % [h["status"] for h in fresh])
    recv_gaps = [round(b["recv_at"] - a["recv_at"], 2)
                 for a, b in zip(sec, sec[1:])
                 if a.get("recv_at") is not None and b.get("recv_at") is not None]
    samp_gaps = [b["elapsed_s"] for b in sec[1:] if b.get("elapsed_s")]
    check("收包时刻间隔被快慢交替拉开",
          recv_gaps and (max(recv_gaps) - min(recv_gaps)) > 0.4,
          "收包间隔=%s" % recv_gaps)
    check("采样间隔只被慢答等待拉长、不会乱跳（≤ 轮询间隔+慢答时延）",
          samp_gaps and all(0.4 <= g <= 0.6 + 1.2 + 0.3 for g in samp_gaps),
          "采样间隔=%s（慢答后下一笔要到应答返回后才发出，故会出现≈1.8s）"
          % samp_gaps)

    print("== 9. 等慢答时改流量（按生效时刻分段累计） ==")
    set_config(1000, 200, 0.6)
    set_traffic(300)
    wait_for("改流量后先测得≈300Mbps", rate_ok, 10)
    set_latency("slow", 1500)          # 固定慢答，查询返回前等待 1.5s
    time.sleep(0.2)                    # 让一笔慢答进入等待
    http_json("POST", SW + "/control/traffic", {"traffic_bps": 0.0})
    changed = sw_state()
    set_traffic(600)                   # 网页改成 600M（慢答尚未返回）
    set_config(2000, 200, 0.6)         # 线速 2G，便于测 600M
    time.sleep(0.6)
    after = sw_state()
    raw_after = after["counter"]
    if raw_after < changed["counter"]:
        raw_after += MOD
    elapsed = after["now_at"] - changed["now_at"]
    bytes_after = raw_after - changed["counter"]
    expected = 600e6 / 8 * elapsed
    check("改流量生效后的计数只按新流量累计",
          abs(bytes_after - expected) <= max(expected * 0.05, 200_000),
          "实测 %.1fMB / 期望 %.1fMB（%.0f ms）"
          % (bytes_after / 1e6, expected / 1e6, elapsed * 1e3))
    wait_for("慢答返回后测得≈600Mbps", lambda: rate_ok(600e6), 15)
    h = recent_history(1)[0]
    check("慢答记录里收包时刻明显晚于设备采样时刻",
          h.get("sampled_at") is not None and h.get("recv_at") is not None
          and h["recv_at"] - h["sampled_at"] >= 1.0,
          "采样 %.3f 收包 %.3f" % (h["sampled_at"], h["recv_at"]))
    set_latency("normal")
    set_config(1000, 200, 0.6)
    set_traffic(300)
    wait_for("恢复 300Mbps 测速", rate_ok, 10)

    print("== 10. 查询限额（限额 4 次/分钟，间隔 0.5s） ==")
    set_config(1000, 4, 0.5)
    wait_for("额度耗尽后跳过轮询",
             lambda: app_state()["last_status"] == "quota", 15)
    used_a = app_state()["quota_used"]
    time.sleep(2)
    used_b = app_state()["quota_used"]
    check("跳过后已用额度不再增长（限额生效）", used_b <= used_a,
          "used %d -> %d（只减不增：旧记录滑出窗口，无新增消耗）" % (used_a, used_b))
    set_config(1000, 200, 0.5)
    wait_for("调高限额后恢复测速", rate_ok, 10)

    print()
    if failures:
        print("共 %d 项未通过: %s" % (len(failures), failures))
        raise SystemExit(1)
    print("全部实测通过。")


if __name__ == "__main__":
    main()
