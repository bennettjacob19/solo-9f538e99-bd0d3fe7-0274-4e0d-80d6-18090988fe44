"""BGP 邻居增量同步的端到端行为测试。

覆盖需求要点：
- 首次同步纳入存量候选；此后只核对候选增删前缀与增撤 ROA 覆盖的候选前缀；
- 单批同一已提交状态、最多 64 标记/64 前缀，报实际数量与 has_more；
- 通告（无此前缀或 ASN/下一跳变化）、撤回（已确认前缀无合格候选）、空通告可确认；
- 未确认批次重取/重启原样返回；按批号确认只应用一次；
- 批次生成后的变更仍须核对；确认失败回滚、原路由与进度保留；
- 演练重置清空同步状态；增撤 ROA 不读 candidates 明细。
"""
from __future__ import annotations

import pytest

from app import sync


def add_candidate(client, prefix, seq, asn, hop, pref=10):
    r = client.post(
        "/candidates",
        json={
            "prefix": prefix,
            "seq": seq,
            "asn": asn,
            "next_hop": hop,
            "preference": pref,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def add_roas(client, roas):
    r = client.post("/roas", json={"roas": roas})
    assert r.status_code == 200, r.text
    return r.json()


def fetch_batch(client):
    r = client.post("/sync/batches")
    assert r.status_code == 200, r.text
    return r.json()


def confirm(client, batch_id):
    r = client.post(f"/sync/batches/{batch_id}/confirm")
    assert r.status_code == 200, r.text
    return r.json()


def neighbor_routes(client):
    return client.get("/sync/neighbor-routes").json()["items"]


# ---------------------------------------------------------------------------
# 首次同步：存量候选全部纳入
# ---------------------------------------------------------------------------
def test_first_sync_includes_existing_candidates_and_applies(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    add_candidate(client, "10.2.0.0/16", 2, 64501, "192.0.2.2", pref=5)

    batch = fetch_batch(client)
    assert batch["returned_from"] == "new_batch"
    assert batch["marks_read"] == 2
    assert batch["prefixes_recomputed"] == 2
    assert batch["has_more"] is False
    assert {a["prefix"] for a in batch["announcements"]} == {
        "10.1.0.0/16",
        "10.2.0.0/16",
    }
    # 重算沿用同前缀选优：/16 上两条候选取 preference 小者
    add_candidate(client, "10.2.0.0/16", 3, 64502, "192.0.2.9", pref=1)
    # 该变更发生在首个批次生成之后，必须仍待核对
    again = fetch_batch(client)
    assert again["returned_from"] == "pending_batch"
    assert again["batch_id"] == batch["batch_id"]

    out = confirm(client, batch["batch_id"])
    assert out["applied_announcements"] == 2
    assert out["applied_withdrawals"] == 0
    routes = neighbor_routes(client)
    assert {(r["prefix"], r["asn"], r["next_hop"]) for r in routes} == {
        ("10.1.0.0/16", 64500, "192.0.2.1"),
        ("10.2.0.0/16", 64501, "192.0.2.2"),
    }


def test_confirm_is_once_only_and_unknown_batch_404(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    batch = fetch_batch(client)
    confirm(client, batch["batch_id"])
    r = client.post(f"/sync/batches/{batch['batch_id']}/confirm")
    assert r.status_code == 409
    assert "只应用一次" in r.json()["detail"]
    assert client.post("/sync/batches/999/confirm").status_code == 404


# ---------------------------------------------------------------------------
# 增量：候选增删触发的通告 / 不变 / 撤回 / 空闲
# ---------------------------------------------------------------------------
def test_announce_unchanged_reannounce_on_asn_or_hop_change(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    confirm(client, fetch_batch(client)["batch_id"])
    assert neighbor_routes(client) == [
        {"prefix": "10.1.0.0/16", "asn": 64500, "next_hop": "192.0.2.1"}
    ]

    # 同前缀加一条更优候选（preference 更小）→ ASN/下一跳变化 → 重新通告
    add_candidate(client, "10.1.0.0/16", 2, 64501, "192.0.2.7", pref=1)
    batch = fetch_batch(client)
    (entry,) = batch["entries"]
    assert entry["action"] == "announce"
    assert entry["asn"] == 64501 and entry["next_hop"] == "192.0.2.7"
    confirm(client, batch["batch_id"])
    assert neighbor_routes(client) == [
        {"prefix": "10.1.0.0/16", "asn": 64501, "next_hop": "192.0.2.7"}
    ]

    # 无变化的再核对 → unchanged，不产生通告
    add_candidate(client, "10.3.0.0/16", 9, 64502, "192.0.2.8")
    client.delete("/candidates", params={"prefix": "10.3.0.0/16", "seq": 9})
    batch = fetch_batch(client)
    # 10.3 已无候选且邻居从未持有 → idle；10.1 未在本批标记内
    assert {(e["prefix"], e["action"]) for e in batch["entries"]} == {
        ("10.3.0.0/16", "idle")
    }
    confirm(client, batch["batch_id"])
    # 邻居视图保持不变
    assert neighbor_routes(client) == [
        {"prefix": "10.1.0.0/16", "asn": 64501, "next_hop": "192.0.2.7"}
    ]


def test_withdraw_when_no_eligible_candidate_left(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    confirm(client, fetch_batch(client)["batch_id"])
    assert len(neighbor_routes(client)) == 1

    client.delete("/candidates", params={"prefix": "10.1.0.0/16", "seq": 1})
    batch = fetch_batch(client)
    assert batch["withdrawals"] == [
        {**batch["withdrawals"][0], "prefix": "10.1.0.0/16"}
    ]
    assert batch["announcements"] == []
    confirm(client, batch["batch_id"])
    assert neighbor_routes(client) == []


def test_empty_announcement_batch_is_still_confirmable(client):
    # 首次同步时库为空：通告为空，但批次可确认、has_more=False
    batch = fetch_batch(client)
    assert batch["marks_read"] == 0
    assert batch["prefixes_recomputed"] == 0
    assert batch["announcements"] == [] and batch["withdrawals"] == []
    assert batch["has_more"] is False
    assert confirm(client, batch["batch_id"])["status"] == "confirmed"


# ---------------------------------------------------------------------------
# ROA 增撤：只登记事件，取批时按目录展开，重算沿用 RPKI 规则
# ---------------------------------------------------------------------------
def test_roa_add_revoke_expands_over_covered_candidate_prefixes(client):
    add_candidate(client, "198.20.4.0/24", 1, 64810, "10.4.4.1")
    confirm(client, fetch_batch(client)["batch_id"])
    assert neighbor_routes(client)[0]["next_hop"] == "10.4.4.1"

    # 错误 ASN 的 /16 授权：覆盖 /24 候选 → invalid → 撤回
    add_roas(
        client,
        [{"id": 200, "prefix": "198.20.0.0/16", "asn": 64899, "max_len": 24}],
    )
    batch = fetch_batch(client)
    # 1 条 ROA 事件标记 + 展开并入的 1 个候选前缀标记；重算 1 个前缀
    assert batch["marks_read"] == 2
    assert batch["prefixes_recomputed"] == 1
    (entry,) = batch["entries"]
    assert entry["action"] == "withdraw"
    confirm(client, batch["batch_id"])
    assert neighbor_routes(client) == []

    # 撤销该授权 → 无覆盖授权回到 no_roa → 重新通告
    client.post("/roas/revoke", json={"ids": [200]})
    batch = fetch_batch(client)
    (entry,) = batch["entries"]
    assert entry["action"] == "announce"
    assert entry["roa_status"] == "no_roa"
    confirm(client, batch["batch_id"])
    assert neighbor_routes(client) == [
        {"prefix": "198.20.4.0/24", "asn": 64810, "next_hop": "10.4.4.1"}
    ]


def test_roa_change_does_not_touch_unrelated_prefixes(client):
    add_candidate(client, "198.20.4.0/24", 1, 64810, "10.4.4.1")
    add_candidate(client, "203.0.113.0/24", 2, 64820, "10.5.5.1")
    confirm(client, fetch_batch(client)["batch_id"])

    # 授权只覆盖 198.20.0.0/16 区间；203.0.113.0/24 不在覆盖范围内
    add_roas(
        client,
        [{"id": 300, "prefix": "198.20.0.0/16", "asn": 64810, "max_len": 24}],
    )
    batch = fetch_batch(client)
    assert {e["prefix"] for e in batch["entries"]} == {"198.20.4.0/24"}
    # 覆盖但 ASN 匹配 → valid 且路由不变 → unchanged
    assert batch["entries"][0]["action"] == "unchanged"
    assert batch["entries"][0]["roa_status"] == "valid"


def test_roa_event_expands_to_all_covered_directory_prefixes(client):
    # 同一 /16 ROA 覆盖两个 /24 候选前缀；另有一个区间外前缀不得入批
    add_candidate(client, "198.20.5.0/24", 1, 64810, "10.5.0.1")
    add_candidate(client, "198.20.6.0/24", 1, 64810, "10.6.0.1")
    add_candidate(client, "203.0.113.0/24", 1, 64820, "10.7.0.1")
    confirm(client, fetch_batch(client)["batch_id"])

    add_roas(
        client,
        [{"id": 301, "prefix": "198.20.0.0/16", "asn": 64810, "max_len": 24}],
    )
    batch = fetch_batch(client)
    # 1 条事件 + 展开并入 2 个覆盖前缀（区间外的 203.0.113 不计入）
    assert batch["marks_read"] == 3
    assert batch["prefixes_recomputed"] == 2
    assert {e["prefix"] for e in batch["entries"]} == {
        "198.20.5.0/24",
        "198.20.6.0/24",
    }
    assert all(e["action"] == "unchanged" for e in batch["entries"])


def test_roa_write_path_never_reads_candidates(client, monkeypatch):
    """增撤 ROA 不读候选明细：拦截 candidates 上的持久层函数，断言不会被调用。"""
    from app import store

    def boom(name):
        def _guard(*_args, **_kwargs):
            raise AssertionError(f"ROA 写入路径读取了 candidates: {name}")

        return _guard

    for name in (
        "candidate_exists",
        "count_candidates_for_prefix",
        "candidates_for_prefix",
        "list_candidates",
    ):
        monkeypatch.setattr(store, name, boom(name))

    r = client.post(
        "/roas",
        json={
            "roas": [
                {"id": 1, "prefix": "198.20.0.0/16", "asn": 64810, "max_len": 24}
            ]
        },
    )
    assert r.status_code == 200
    r = client.post("/roas/revoke", json={"ids": [1]})
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# 64 上限与 has_more
# ---------------------------------------------------------------------------
def test_batch_caps_at_64_marks_and_prefixes(client):
    # 70 个互不相同的 /24 候选前缀
    for i in range(70):
        add_candidate(client, f"10.{i // 256}.{(i % 256)}.0/24", 1, 65000 + i, "10.0.0.1")

    first = fetch_batch(client)
    assert first["marks_read"] == 64
    assert first["prefixes_recomputed"] == 64
    assert first["has_more"] is True
    assert len(first["entries"]) == 64
    confirm(client, first["batch_id"])

    second = fetch_batch(client)
    assert second["marks_read"] == 6
    assert second["prefixes_recomputed"] == 6
    assert second["has_more"] is False
    confirm(client, second["batch_id"])
    assert len(neighbor_routes(client)) == 70


def test_change_after_batch_generated_is_checked_in_next_batch(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    batch = fetch_batch(client)
    assert batch["has_more"] is False

    # 批次生成后、确认前发生的新变更，不能被丢掉
    add_candidate(client, "10.2.0.0/16", 2, 64501, "192.0.2.2")
    # 未确认批次仍原样返回，新变更不在其中
    again = fetch_batch(client)
    assert again["batch_id"] == batch["batch_id"]
    assert len(again["entries"]) == 1
    confirm(client, batch["batch_id"])

    nxt = fetch_batch(client)
    assert {e["prefix"] for e in nxt["entries"]} == {"10.2.0.0/16"}
    confirm(client, nxt["batch_id"])
    assert len(neighbor_routes(client)) == 2


# ---------------------------------------------------------------------------
# 确认失败回滚：原路由与进度保留
# ---------------------------------------------------------------------------
def test_confirm_failure_rolls_back_routes_and_progress(client, monkeypatch):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    batch = fetch_batch(client)

    # 让确认事务在写邻居路由时失败
    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated confirm failure")

    monkeypatch.setattr(sync.store, "route_upsert", boom)
    with pytest.raises(RuntimeError):
        sync.confirm_batch(batch["batch_id"])
    monkeypatch.undo()  # 恢复真实写入后再重新确认

    # 邻居路由为空（未生效），批次仍 pending（进度保留），可重新确认
    assert neighbor_routes(client) == []
    again = fetch_batch(client)
    assert again["returned_from"] == "pending_batch"
    assert again["batch_id"] == batch["batch_id"]
    out = confirm(client, batch["batch_id"])
    assert out["status"] == "confirmed"
    assert len(neighbor_routes(client)) == 1


# ---------------------------------------------------------------------------
# 演练重置清空同步状态
# ---------------------------------------------------------------------------
def test_reset_clears_sync_state(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    confirm(client, fetch_batch(client)["batch_id"])
    assert len(neighbor_routes(client)) == 1

    assert client.post("/admin/reset").status_code == 200
    assert neighbor_routes(client) == []

    # 重置后首次同步重新按空库起步：返回空批次而不是历史批次
    batch = fetch_batch(client)
    assert batch["returned_from"] == "new_batch"
    assert batch["batch_id"] == 1
    assert batch["entries"] == []


# ---------------------------------------------------------------------------
# 重启持久化：未确认批次与待处理标记落在 SQLite，重启后原样返回
# ---------------------------------------------------------------------------
def test_pending_batch_and_marks_survive_restart(client):
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    add_candidate(client, "10.2.0.0/16", 2, 64501, "192.0.2.2")
    add_candidate(client, "10.3.0.0/16", 3, 64502, "192.0.2.3")
    batch = fetch_batch(client)
    assert batch["marks_read"] == 3

    # 模拟进程重启：丢弃 TestClient、重新初始化（同一 SQLite 文件/卷）
    from app import store as store_mod

    store_mod.init_db()
    again = fetch_batch(client)
    assert again["returned_from"] == "pending_batch"
    assert again["batch_id"] == batch["batch_id"]
    # 负载原样：通告集合与计数完全一致
    assert again["announcements"] == batch["announcements"]
    assert again["marks_read"] == batch["marks_read"]
    assert again["prefixes_recomputed"] == batch["prefixes_recomputed"]
    confirm(client, again["batch_id"])
    assert len(neighbor_routes(client)) == 3


def test_lookup_still_works_alongside_sync(client):
    """原查路接口行为与计数不受同步表影响。"""
    add_candidate(client, "10.1.0.0/16", 1, 64500, "192.0.2.1")
    body = client.get("/lookup/10.1.0.9").json()
    assert body["routed"] is True
    assert body["next_hop"] == "192.0.2.1"
    assert body["index_reads"] == 34  # /32→/16 共 17 次候选探测 + 17 次授权祖先键
    assert client.get("/lookup/198.51.100.7").json()["index_reads"] == 33
