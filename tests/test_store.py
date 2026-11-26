"""持久层测试：执行计划全索引化、计数口径、WAL 快照隔离与事务原子性。"""
from __future__ import annotations

import pytest

from app import rpki, store
from app.counter import Counter
from app.store import (
    SQL_CAND_COUNT_PREFIX,
    SQL_CAND_DELETE,
    SQL_CAND_EXISTS,
    SQL_CAND_LPM,
    SQL_DIRTY_FETCH,
    SQL_DIRTY_DELETE,
    SQL_DIR_RANGE,
    SQL_ROA_COVER,
    SQL_ROA_DELETE,
    SQL_ROA_EVENT_FETCH,
    SQL_ROA_ID_EXISTS,
    SQL_ROUTE_GET,
    SQL_ROUTE_LIST,
)


@pytest.fixture()
def conn():
    store.reset_db()
    with store.connect() as c:
        yield c


def test_all_hot_sql_uses_indexes_no_scan(conn):
    # 空表上 ORDER BY ... LIMIT 会被规划器选成 SCAN；先灌入少量数据，
    # 验证真实数据量下全部热点 SQL 走索引
    c = Counter()
    store.insert_candidate(conn, c, "10.0.0.0", 8, 1, 64500, "1.1.1.1", 10)
    store.insert_roa(conn, c, 1, "10.0.0.0", 8, 64500, 16)
    store.dir_upsert(conn, c, 24, 0x0A010000, "10.1.0.0")
    store.dirty_upsert(conn, c, 24, 0x0A010000, "10.1.0.0", "t")
    store.roa_event_insert(conn, c, "add", 1, "10.0.0.0", 8, 64500, 16)
    store.route_upsert(conn, c, 8, 0x0A000000, "10.0.0.0", 64500, "1.1.1.1")
    conn.commit()
    plans = {
        "cand_exists": store.explain(conn, SQL_CAND_EXISTS, ("10.0.0.0", 8, 1)),
        "cand_count": store.explain(conn, SQL_CAND_COUNT_PREFIX, ("10.0.0.0", 8)),
        "cand_lpm": store.explain(conn, SQL_CAND_LPM, ("10.0.0.0", 8)),
        "roa_id": store.explain(conn, SQL_ROA_ID_EXISTS, (1,)),
        "roa_cover": store.explain(conn, SQL_ROA_COVER, ("10.0.0.0", 8)),
        "cand_del": store.explain(conn, SQL_CAND_DELETE, ("10.0.0.0", 8, 1)),
        "roa_del": store.explain(conn, SQL_ROA_DELETE, (1,)),
        # 同步热点 SQL：目录区间展开、dirty 取批、事件取批、邻居路由
        "dir_range": store.explain(conn, SQL_DIR_RANGE, (24, 0, 255)),
        "dirty_fetch": store.explain(conn, SQL_DIRTY_FETCH, (64,)),
        "dirty_del": store.explain(conn, SQL_DIRTY_DELETE, (24, 1)),
        "event_fetch": store.explain(conn, SQL_ROA_EVENT_FETCH, (64,)),
        "route_get": store.explain(conn, SQL_ROUTE_GET, (24, 1)),
        "route_list": store.explain(conn, SQL_ROUTE_LIST),
    }
    for name, lines in plans.items():
        joined = " | ".join(lines)
        # 点查/区间查必须走索引 SEARCH；全序列表（ORDER BY 聚簇键）在 SQLite 3.40
        # 下标注为 SCAN，但 WITHOUT ROWID 的表体即聚簇索引，属索引有序遍历，
        # 无回表、无临时 B 树排序
        if name in {"dirty_fetch", "route_list", "event_fetch"}:
            assert "TEMP B-TREE" not in joined, f"{name} 出现临时排序: {joined}"
            assert "USING" in joined or "SCAN" in joined
        else:
            assert "SCAN" not in joined, f"{name} 出现全表扫描: {joined}"
            assert "SEARCH" in joined or "USING" in joined, f"{name} 未使用索引: {joined}"


def test_miss_still_counts(conn):
    counter = Counter()
    assert store.candidate_exists(conn, counter, "9.9.9.0", 24, 1) is False
    assert counter.index_reads == 1
    assert counter.index_writes == 0

    assert store.delete_candidate(conn, counter, "9.9.9.0", 24, 1) is False
    assert counter.index_reads == 2  # 又一次未命中点查
    assert counter.index_writes == 0

    assert store.roa_id_exists(conn, counter, 42) is False
    assert store.delete_roa(conn, counter, 42) is None
    assert counter.index_reads == 4
    assert counter.index_writes == 0


def test_insert_and_delete_counts(conn):
    counter = Counter()
    store.insert_candidate(conn, counter, "10.0.0.0", 8, 1, 64500, "1.1.1.1", 10)
    # 候选：1 次存在性读 + 主键与选路索引各 1 次写
    assert (counter.index_reads, counter.index_writes) == (1, 2)
    assert store.delete_candidate(conn, counter, "10.0.0.0", 8, 1) is True
    assert (counter.index_reads, counter.index_writes) == (2, 4)

    counter = Counter()
    store.insert_roa(conn, counter, 7, "10.0.0.0", 8, 64500, 16)
    assert (counter.index_reads, counter.index_writes) == (1, 2)
    deleted = store.delete_roa(conn, counter, 7)
    assert deleted is not None and deleted["id"] == 7
    assert (counter.index_reads, counter.index_writes) == (2, 4)


def test_roa_covering_scan_returns_only_covering(conn):
    counter = Counter()
    store.insert_roa(conn, counter, 1, "10.0.0.0", 8, 64500, 16)
    store.insert_roa(conn, counter, 2, "10.0.0.0", 16, 64501, 24)
    store.insert_roa(conn, counter, 3, "10.128.0.0", 9, 64502, 24)  # 不覆盖 10.0 系
    conn.commit()
    counter = Counter()
    rows = store.covering_roas(conn, counter, "10.0.0.0", 16)
    assert [r["id"] for r in rows] == [2, 1]  # 沿祖先链：长度降序
    assert counter.index_reads == 17  # L+1 = 17 个祖先键，未命中也计
    # 更短候选只看到 /8 祖先
    counter = Counter()
    rows = store.covering_roas(conn, counter, "10.0.0.0", 12)
    assert [r["id"] for r in rows] == [1]
    assert counter.index_reads == 13


def test_roa_covering_finds_coarser_ancestor_with_different_network(conn):
    """候选网络地址与授权网络地址不同（如 198.20.4.0/24 vs 198.20.0.0/16）也必须命中。"""
    counter = Counter()
    store.insert_roa(conn, counter, 200, "198.20.0.0", 16, 64899, 24)
    conn.commit()
    counter = Counter()
    rows = store.covering_roas(conn, counter, "198.20.4.0", 24)
    assert [r["id"] for r in rows] == [200]
    assert counter.index_reads == 25  # 24..0 共 25 个祖先键


def test_write_cost_independent_of_table_size(conn):
    """授权增撤只与本批条数相关，不随存量增长。"""
    for i in range(1, 51):
        c = Counter()
        store.insert_roa(conn, c, i, "172.16.0.0", 12, 64600 + i, 24)
        assert (c.index_reads, c.index_writes) == (1, 2)
        conn.commit()
    c = Counter()
    store.insert_roa(conn, c, 999, "172.17.0.0", 16, 64999, 20)
    assert (c.index_reads, c.index_writes) == (1, 2)
    c = Counter()
    store.delete_roa(conn, c, 999)
    assert (c.index_reads, c.index_writes) == (1, 2)


def test_transaction_rollback_on_error():
    store.reset_db()
    counter = Counter()
    with pytest.raises(RuntimeError):
        with store.transaction() as conn:
            store.insert_roa(conn, counter, 1, "10.0.0.0", 8, 1, 16)
            store.insert_roa(conn, counter, 2, "10.0.0.0", 8, 2, 16)
            raise RuntimeError("boom")
    with store.snapshot() as conn:
        assert conn.execute("SELECT count(*) FROM roas").fetchone()[0] == 0


def test_snapshot_isolation_during_concurrent_write():
    """读连接拿到快照后，写连接提交新授权，读连接仍看到旧状态。"""
    store.reset_db()
    with store.transaction() as conn:
        c = Counter()
        store.insert_candidate(conn, c, "192.0.2.0", 24, 1, 64700, "10.0.0.1", 10)
        store.insert_roa(conn, c, 1, "192.0.2.0", 24, 64777, 24)

    reader_cm = store.connect()
    reader = reader_cm.__enter__()
    reader.isolation_level = None
    reader.execute("BEGIN")  # deferred 事务：快照由第一条读语句固化
    # 必须在写者提交前执行一次读，把快照固定在旧状态
    assert reader.execute("SELECT count(*) FROM roas").fetchone()[0] == 1
    try:
        with store.transaction() as writer:
            store.delete_roa(writer, Counter(), 1)

        # 旧快照仍能读到授权
        row = reader.execute("SELECT count(*) FROM roas").fetchone()
        assert row[0] == 1
        counter = Counter()
        rows = store.covering_roas(reader, counter, "192.0.2.0", 24)
        assert len(rows) == 1
    finally:
        reader.rollback()
        reader.close()

    # 新快照看到已撤回的状态
    with store.snapshot() as conn:
        assert conn.execute("SELECT count(*) FROM roas").fetchone()[0] == 0


def test_lpm_helpers():
    pfx = list(rpki.lpm_prefixes("192.168.1.9"))
    assert len(pfx) == 33
    assert pfx[0] == ("192.168.1.9", 32)
    assert pfx[-1] == ("0.0.0.0", 0)
    assert ("192.168.1.0", 24) in pfx
    with pytest.raises(rpki.ValidationError):
        rpki.parse_v4_network("bad")
    with pytest.raises(rpki.ValidationError):
        rpki.parse_v4_address("10.0.0.256")


def test_roa_cover_bounds_boundary():
    """ROA 198.20.0.0/16（max_len=24）在 /24 上恰好覆盖 256 个子网区间。"""
    from app import rpki as rpki_mod

    bounds = dict(
        (length, (lo, hi))
        for length, lo, hi in rpki_mod.roa_cover_bounds("198.20.0.0", 16, 24)
    )
    base = rpki_mod.prefix_to_int("198.20.0.0", 16)
    lo, hi = bounds[24]
    assert lo == base
    assert hi == base + 255 * 256  # 最后一个 /24：198.20.255.0
    assert rpki_mod.prefix_to_int("203.0.113.0", 24) > hi
    # /16 自身长度只有一个键
    lo16, hi16 = bounds[16]
    assert (lo16, hi16) == (base, base)


def test_dir_and_dirty_lifecycle_counts(conn):
    counter = Counter()
    assert store.dir_upsert(conn, counter, 24, 0x0A010000, "10.1.0.0") is True
    assert store.dir_upsert(conn, counter, 24, 0x0A010000, "10.1.0.0") is False
    assert (counter.index_reads, counter.index_writes) == (0, 1)

    assert store.dirty_upsert(conn, counter, 24, 0x0A010000, "10.1.0.0", "candidate_add")
    assert not store.dirty_upsert(conn, counter, 24, 0x0A010000, "10.1.0.0", "x")
    rows = store.dirty_fetch(conn, counter, 64)
    assert len(rows) == 1 and rows[0]["reason"] == "candidate_add"

    rows = store.dir_range(conn, counter, 24, 0, 0xFFFFFFFF)
    assert [r["prefix"] for r in rows] == ["10.1.0.0"]
    # dirty_fetch 与 dir_range 各 1 次索引读
    assert counter.index_reads == 2

    store.dirty_delete(conn, counter, 24, 0x0A010000)
    assert store.dirty_remaining(conn, counter) is False
    assert store.dir_delete(conn, counter, 24, 0x0A010000) is True
    assert store.dir_delete(conn, counter, 24, 0x0A010000) is False  # 删不到不计数


def test_roa_events_and_routes(conn):
    counter = Counter()
    store.roa_event_insert(conn, counter, "add", 7, "10.0.0.0", 8, 64500, 16)
    store.roa_event_insert(conn, counter, "revoke", 7, "10.0.0.0", 8, 64500, 16)
    assert counter.index_writes == 2
    events = store.roa_event_fetch(conn, counter, 64)
    assert [e["event_id"] for e in events] == [1, 2]
    assert store.roa_event_remaining(conn, counter) is True
    store.roa_event_delete(conn, counter, 1)
    store.roa_event_delete(conn, counter, 2)
    assert store.roa_event_remaining(conn, counter) is False

    store.route_upsert(conn, counter, 8, 0x0A000000, "10.0.0.0", 64500, "1.1.1.1")
    # 同键再 upsert（模拟换路）仍为 1 次键写
    store.route_upsert(conn, counter, 8, 0x0A000000, "10.0.0.0", 64501, "1.1.1.2")
    row = store.route_get(conn, counter, 8, 0x0A000000)
    assert row["asn"] == 64501 and row["next_hop"] == "1.1.1.2"
    assert [r["prefix"] for r in store.route_list(conn, counter)] == ["10.0.0.0"]
    store.route_delete(conn, counter, 8, 0x0A000000)
    assert store.route_get(conn, counter, 8, 0x0A000000) is None


def test_meta_and_batch_persistence(conn):
    counter = Counter()
    assert store.meta_get(conn, counter, "k") is None
    store.meta_upsert(conn, counter, "k", "v1")
    store.meta_upsert(conn, counter, "k", "v2")
    assert store.meta_get(conn, counter, "k") == "v2"

    store.batch_insert(conn, counter, 1, '{"batch_id": 1}', "2026-11-26T00:00:00Z")
    pending = store.batch_get_pending(conn, counter)
    assert pending["batch_id"] == 1 and pending["status"] == "pending"
    store.batch_mark_confirmed(conn, counter, 1)
    assert store.batch_get_pending(conn, counter) is None
    got = store.batch_get(conn, counter, 1)
    assert got["status"] == "confirmed"
