#!/usr/bin/env python3
"""真实 uvicorn 进程的 BGP 增量同步端到端演练脚本。

用法：
  python3 scripts/smoke_sync.py            # 启动服务、跑完整演练、关停
  python3 scripts/smoke_sync.py --restart-only
      # 假设服务已在跑且存在未确认批次：仅验证重启后批次原样返回

演练覆盖：
  1. 存量候选首次同步 → 确认 → 查看邻居已确认路由；
  2. 取批后改路（换更优候选）再取批：未确认批次原样返回，确认后下批含新通告；
  3. ROA 增撤驱动的撤回 / 重新通告；
  4. 杀掉 uvicorn 再启动（同一 SQLite 文件，等价容器重建挂旧卷）：
     未确认批次与待处理标记原样保留；
  5. 64 上限与 has_more；
  6. /admin/reset 清空同步状态。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PORT = int(os.environ.get("SMOKE_PORT", "8011"))
BASE = f"http://127.0.0.1:{PORT}"
WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_healthy(proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("uvicorn 提前退出")
        try:
            status, _ = call("GET", "/health")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError("服务未在超时内就绪")


def start_server(db_path: str) -> subprocess.Popen:
    env = {**os.environ, "RPKI_DRILL_DB": db_path}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
        ],
        cwd=WORKDIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    wait_healthy(proc)
    return proc


def stop_server(proc: subprocess.Popen) -> str:
    proc.send_signal(signal.SIGINT)
    out, _ = proc.communicate(timeout=15)
    return out


def add_candidate(prefix, seq, asn, hop, pref=10):
    status, body = call(
        "POST",
        "/candidates",
        {"prefix": prefix, "seq": seq, "asn": asn, "next_hop": hop, "preference": pref},
    )
    assert status == 201, body
    return body


def check(label: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {label}" + (f" — {detail}" if detail else ""))
    if not cond:
        raise SystemExit(1)


def main() -> None:
    tmp = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmp.name, "smoke.db")
    proc = start_server(db_path)
    try:
        # 重置，保证空库起步
        call("POST", "/admin/reset")

        # --- 1) 首次同步纳入存量候选 -------------------------------------
        add_candidate("10.1.0.0/16", 1, 64500, "192.0.2.1")
        add_candidate("10.2.0.0/16", 2, 64501, "192.0.2.2", pref=5)
        status, batch1 = call("POST", "/sync/batches")
        check("首次同步返回新批次", batch1["returned_from"] == "new_batch")
        check(
            "首次同步纳入全部 2 个存量前缀",
            batch1["prefixes_recomputed"] == 2
            and {a["prefix"] for a in batch1["announcements"]}
            == {"10.1.0.0/16", "10.2.0.0/16"},
            f"recomputed={batch1['prefixes_recomputed']}",
        )
        check("无剩余待核对", batch1["has_more"] is False)

        # 重取：未确认批次原样
        status, again = call("POST", "/sync/batches")
        check(
            "未确认批次重取原样返回",
            again["returned_from"] == "pending_batch"
            and again["batch_id"] == batch1["batch_id"]
            and again["announcements"] == batch1["announcements"],
        )

        status, confirmed = call("POST", f"/sync/batches/{batch1['batch_id']}/confirm")
        check("确认成功", status == 200 and confirmed["applied_announcements"] == 2)
        status, dup = call("POST", f"/sync/batches/{batch1['batch_id']}/confirm")
        check("重复确认被拒（只应用一次）", status == 409, dup.get("detail", ""))
        status, routes = call("GET", "/sync/neighbor-routes")
        check(
            "邻居已确认路由 2 条",
            routes["count"] == 2
            and {i["next_hop"] for i in routes["items"]} == {"192.0.2.1", "192.0.2.2"},
        )

        # --- 2) 取批后改路：批次生成后的变更仍须核对 ---------------------
        status, batch2 = call("POST", "/sync/batches")  # 当前无变更 → 空批次
        check("空通告批次仍可确认", batch2["entries"] == [] and batch2["has_more"] is False)
        # 批次生成后发生改路：/16 上插入更优候选
        add_candidate("10.2.0.0/16", 3, 64599, "192.0.2.254", pref=1)
        status, again2 = call("POST", "/sync/batches")
        check(
            "存在 pending 批次时新变更不并入、原样返回",
            again2["batch_id"] == batch2["batch_id"] and again2["entries"] == [],
        )
        call("POST", f"/sync/batches/{batch2['batch_id']}/confirm")
        status, batch3 = call("POST", "/sync/batches")
        entry = batch3["entries"][0]
        check(
            "下一批核对到 ASN/下一跳变化并重新通告",
            entry["action"] == "announce"
            and entry["asn"] == 64599
            and entry["next_hop"] == "192.0.2.254",
        )
        call("POST", f"/sync/batches/{batch3['batch_id']}/confirm")

        # --- 3) ROA 增撤：撤回 → 重新通告，且不碰无关前缀 ----------------
        add_candidate("198.20.4.0/24", 1, 64810, "10.4.4.1")
        status, b = call("POST", "/sync/batches")
        call("POST", f"/sync/batches/{b['batch_id']}/confirm")
        call(
            "POST",
            "/roas",
            {"roas": [{"id": 200, "prefix": "198.20.0.0/16", "asn": 64899, "max_len": 24}]},
        )
        status, b = call("POST", "/sync/batches")
        check(
            "错误 ASN 授权使已确认路由撤回",
            len(b["entries"]) == 1
            and b["entries"][0]["prefix"] == "198.20.4.0/24"
            and b["entries"][0]["action"] == "withdraw",
        )
        # 先不确认，留给重启演练验证 pending 持久化
        pending_payload = b
        print("    留一个未确认批次，准备重启进程 …")

        # --- 4) 重启：杀进程再起，同一 DB 文件 ----------------------------
        stop_server(proc)
        proc = start_server(db_path)
        status, after_restart = call("POST", "/sync/batches")
        check(
            "重启后未确认批次原样返回",
            after_restart["returned_from"] == "pending_batch"
            and after_restart["batch_id"] == pending_payload["batch_id"]
            and after_restart["entries"] == pending_payload["entries"]
            and after_restart["marks_read"] == pending_payload["marks_read"],
        )
        call("POST", f"/sync/batches/{after_restart['batch_id']}/confirm")
        status, routes = call("GET", "/sync/neighbor-routes")
        check("撤回已生效，邻居无 198.20.4.0/24", all(
            i["prefix"] != "198.20.4.0/24" for i in routes["items"]
        ))
        call("POST", "/roas/revoke", {"ids": [200]})
        status, b = call("POST", "/sync/batches")
        check(
            "撤销授权后恢复 no_roa 并重新通告",
            b["entries"][0]["action"] == "announce"
            and b["entries"][0]["roa_status"] == "no_roa",
        )
        call("POST", f"/sync/batches/{b['batch_id']}/confirm")

        # --- 5) 64 上限与 has_more ---------------------------------------
        call("POST", "/admin/reset")
        for i in range(70):
            add_candidate(f"172.{i // 256}.{i % 256}.0/24", 1, 65000 + i, "10.0.0.1")
        status, first = call("POST", "/sync/batches")
        check(
            "首批封顶 64 且 has_more=True",
            first["marks_read"] == 64
            and first["prefixes_recomputed"] == 64
            and first["has_more"] is True,
        )
        call("POST", f"/sync/batches/{first['batch_id']}/confirm")
        status, second = call("POST", "/sync/batches")
        check(
            "次批补齐剩余 6 条且 has_more=False",
            second["marks_read"] == 6 and second["has_more"] is False,
        )
        call("POST", f"/sync/batches/{second['batch_id']}/confirm")
        status, routes = call("GET", "/sync/neighbor-routes")
        check("70 条路由全部确认", routes["count"] == 70)

        # --- 6) 重置清空同步状态 -----------------------------------------
        call("POST", "/admin/reset")
        status, routes = call("GET", "/sync/neighbor-routes")
        status, fresh = call("POST", "/sync/batches")
        check(
            "重置后同步状态清空、批次号从 1 重新开始",
            routes["count"] == 0 and fresh["batch_id"] == 1 and fresh["entries"] == [],
        )

        # 原查路不受影响
        add_candidate("10.9.0.0/16", 1, 64500, "192.0.2.9")
        status, lookup = call("GET", "/lookup/10.9.0.9")
        check("原查路接口照常", lookup["routed"] and lookup["next_hop"] == "192.0.2.9")

        print("\n全部冒烟检查通过。")
    finally:
        logs = stop_server(proc)
        tmp.cleanup()
        if "Traceback" in logs:
            print(logs)
            raise SystemExit(1)


if __name__ == "__main__":
    main()
