"""旧 SQLite 卷升级测试：第一阶段结构的库由新代码启动后自动补齐同步表，
旧候选/授权原样保留，存量候选经目录回填纳入首次同步。"""
from __future__ import annotations

import os
import sqlite3
import tempfile

import pytest

_LEGACY_CANDIDATES = """
CREATE TABLE candidates (
    prefix TEXT NOT NULL, prefix_len INTEGER NOT NULL CHECK (prefix_len BETWEEN 0 AND 32),
    seq INTEGER NOT NULL CHECK (seq BETWEEN 0 AND 4294967295),
    asn INTEGER NOT NULL CHECK (asn BETWEEN 0 AND 4294967295),
    next_hop TEXT NOT NULL, preference INTEGER NOT NULL,
    PRIMARY KEY (prefix, prefix_len, seq)) WITHOUT ROWID;
CREATE INDEX idx_candidates_route ON candidates (prefix, prefix_len, preference, seq);
"""
_LEGACY_ROAS = """
CREATE TABLE roas (
    id INTEGER NOT NULL, prefix TEXT NOT NULL, prefix_len INTEGER NOT NULL,
    asn INTEGER NOT NULL, max_len INTEGER NOT NULL CHECK (max_len BETWEEN prefix_len AND 32),
    UNIQUE (id), PRIMARY KEY (prefix, prefix_len, id)) WITHOUT ROWID;
"""


@pytest.fixture()
def legacy_db(monkeypatch):
    tmp = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmp.name, "legacy.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_LEGACY_CANDIDATES)
    conn.executescript(_LEGACY_ROAS)
    conn.executemany(
        "INSERT INTO candidates VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("10.1.0.0", 16, 1, 64500, "192.0.2.1", 10),
            ("10.1.0.0", 16, 2, 64501, "192.0.2.2", 5),
            ("10.2.0.0", 16, 1, 64502, "192.0.2.3", 10),
        ],
    )
    conn.execute("INSERT INTO roas VALUES (7, '10.0.0.0', 8, 64500, 16)")
    conn.commit()
    conn.close()
    monkeypatch.setenv("RPKI_DRILL_DB", db_path)
    yield db_path
    tmp.cleanup()


def test_legacy_volume_upgrade_and_first_sync(legacy_db):
    from app import store
    from fastapi.testclient import TestClient

    from app.main import app

    assert sorted(
        r[0]
        for r in sqlite3.connect(legacy_db).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    ) == ["candidates", "roas"]

    store.init_db()
    store.init_db()  # 再次执行必须幂等、不重复回填

    tables = {
        r[0]
        for r in sqlite3.connect(legacy_db).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {
        "prefix_dir",
        "sync_dirty",
        "roa_events",
        "sync_batches",
        "sync_routes",
        "sync_meta",
    } <= tables
    # 3 条候选只对应 2 个去重前缀
    assert sqlite3.connect(legacy_db).execute(
        "SELECT count(*) FROM prefix_dir"
    ).fetchone()[0] == 2

    with TestClient(app) as c:
        assert c.get("/candidates").json()["count"] == 3
        assert c.get("/roas").json()["count"] == 1
        batch = c.post("/sync/batches").json()
        entries = {e["prefix"]: e for e in batch["entries"]}
        assert set(entries) == {"10.1.0.0/16", "10.2.0.0/16"}
        # /8 ROA 只授权 ASN 64500：pref 更小的 seq2 被 invalid，合格 winner 为 seq1
        winner = entries["10.1.0.0/16"]
        assert winner["action"] == "announce"
        assert winner["winning_seq"] == 1
        assert winner["roa_status"] == "valid"
        # 10.2 候选 ASN 不匹配 → 无合格候选且邻居未持有 → idle
        assert entries["10.2.0.0/16"]["action"] == "idle"
