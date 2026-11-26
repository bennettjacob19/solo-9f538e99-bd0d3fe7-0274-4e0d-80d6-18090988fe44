"""SQLite 持久层。

设计要点：
- candidates 与 roas 均为 WITHOUT ROWID 表，所有查询路径只走索引，无全表扫描；
- 增、撤均为按键点查/点写，复杂度只与本批条数有关，与表内既有数据量无关；
- 每次连接开启 WAL；读路径用 deferred BEGIN 拿快照，写路径用 BEGIN IMMEDIATE 串行化；
- 索引键探测计数集中在本模块，见 counter.py 的口径说明。
"""
from __future__ import annotations

import contextlib
import ipaddress
import sqlite3
from collections.abc import Iterator, Sequence
from typing import Any

from .config import db_path
from .counter import Counter

# ---------------------------------------------------------------------------
# 表结构
# ---------------------------------------------------------------------------
# candidates：聚簇主键 (prefix, prefix_len, seq)；
# 二级索引 (prefix, prefix_len, preference, seq) 与选路 ORDER BY 对齐，
# 消除排序临时 B 树。单条 INSERT/DELETE 共维护 2 个索引。
SCHEMA_CANDIDATES = """
CREATE TABLE IF NOT EXISTS candidates (
    prefix     TEXT    NOT NULL,
    prefix_len INTEGER NOT NULL CHECK (prefix_len BETWEEN 0 AND 32),
    seq        INTEGER NOT NULL CHECK (seq BETWEEN 0 AND 4294967295),
    asn        INTEGER NOT NULL CHECK (asn BETWEEN 0 AND 4294967295),
    next_hop   TEXT    NOT NULL,
    preference INTEGER NOT NULL CHECK (preference BETWEEN 0 AND 4294967295),
    PRIMARY KEY (prefix, prefix_len, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_candidates_route
    ON candidates (prefix, prefix_len, preference, seq);
"""

# roas：聚簇主键 (prefix, prefix_len, id) 让「某前缀的全部覆盖授权」成为一次
# 覆盖索引区间扫描（asn/max_len 就在叶子页，无需回表）；UNIQUE(id) 保证编号唯一，
# 单条 INSERT/DELETE 共维护 2 个索引。
SCHEMA_ROAS = """
CREATE TABLE IF NOT EXISTS roas (
    id         INTEGER NOT NULL,
    prefix     TEXT    NOT NULL,
    prefix_len INTEGER NOT NULL CHECK (prefix_len BETWEEN 0 AND 32),
    asn        INTEGER NOT NULL CHECK (asn BETWEEN 0 AND 4294967295),
    max_len    INTEGER NOT NULL CHECK (max_len BETWEEN prefix_len AND 32),
    UNIQUE (id),
    PRIMARY KEY (prefix, prefix_len, id)
) WITHOUT ROWID;
"""

# ---------------------------------------------------------------------------
# BGP 邻居同步相关表结构
# ---------------------------------------------------------------------------
# prefix_dir：「当前至少存在一条候选」的去重前缀目录。
# 键 (prefix_len, prefix_int) 让「某长度下、地址落在 [lo, hi] 的目录项」
# 成为一次复合索引区间扫描——增撤 ROA 时只展开目录，不读 candidates 明细。
SCHEMA_PREFIX_DIR = """
CREATE TABLE IF NOT EXISTS prefix_dir (
    prefix_len INTEGER NOT NULL CHECK (prefix_len BETWEEN 0 AND 32),
    prefix_int INTEGER NOT NULL CHECK (prefix_int BETWEEN 0 AND 4294967295),
    prefix     TEXT    NOT NULL,
    PRIMARY KEY (prefix_len, prefix_int)
) WITHOUT ROWID;
"""

# sync_dirty：待核对前缀标记。候选增删直接写这里；roa_events 在取批时
# 按目录展开后也并入这里。键顺序即取批顺序，取批走前缀区间扫描。
SCHEMA_SYNC_DIRTY = """
CREATE TABLE IF NOT EXISTS sync_dirty (
    prefix_len INTEGER NOT NULL,
    prefix_int INTEGER NOT NULL,
    prefix     TEXT    NOT NULL,
    reason     TEXT    NOT NULL,
    PRIMARY KEY (prefix_len, prefix_int)
) WITHOUT ROWID;
"""

# roa_events：增撤 ROA 的事件流，取批前原样留存（重启不丢）。
# reason=add / revoke；撤销事件在同一写事务内由 ROA 主键点查带出明细。
SCHEMA_ROA_EVENTS = """
CREATE TABLE IF NOT EXISTS roa_events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    reason     TEXT    NOT NULL,
    roa_id     INTEGER NOT NULL,
    prefix     TEXT    NOT NULL,
    prefix_len INTEGER NOT NULL,
    asn        INTEGER NOT NULL,
    max_len    INTEGER NOT NULL
);
"""

# sync_batches：未确认批次的完整负载（JSON 文本），重取/重启原样返回；
# 同时只允许存在一个 pending 批次。confirmed 后行保留，确认只生效一次。
SCHEMA_SYNC_BATCHES = """
CREATE TABLE IF NOT EXISTS sync_batches (
    batch_id    INTEGER PRIMARY KEY,
    status      TEXT    NOT NULL CHECK (status IN ('pending', 'confirmed')),
    payload     TEXT    NOT NULL,
    created_at  TEXT    NOT NULL
);
"""

# sync_routes：邻居已确认的路由视图；upsert/delete 在确认事务内生效。
SCHEMA_SYNC_ROUTES = """
CREATE TABLE IF NOT EXISTS sync_routes (
    prefix_len INTEGER NOT NULL,
    prefix_int INTEGER NOT NULL,
    prefix     TEXT    NOT NULL,
    asn        INTEGER NOT NULL,
    next_hop   TEXT    NOT NULL,
    PRIMARY KEY (prefix_len, prefix_int)
) WITHOUT ROWID;
"""

# sync_meta：单行键值，保存首次同步标记与批次序号。
SCHEMA_SYNC_META = """
CREATE TABLE IF NOT EXISTS sync_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""

# ---------------------------------------------------------------------------
# SQL（模块级常量，便于用 EXPLAIN QUERY PLAN 核对索引使用情况）
# ---------------------------------------------------------------------------
SQL_CAND_EXISTS = (
    "SELECT 1 FROM candidates WHERE prefix = ? AND prefix_len = ? AND seq = ? LIMIT 1"
)
SQL_CAND_COUNT_PREFIX = (
    "SELECT count(*) FROM candidates WHERE prefix = ? AND prefix_len = ?"
)
SQL_CAND_INSERT = (
    "INSERT INTO candidates (prefix, prefix_len, seq, asn, next_hop, preference) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)
SQL_CAND_DELETE = "DELETE FROM candidates WHERE prefix = ? AND prefix_len = ? AND seq = ?"
SQL_CAND_LPM = (
    "SELECT seq, asn, next_hop, preference "
    "FROM candidates WHERE prefix = ? AND prefix_len = ? "
    "ORDER BY preference ASC, seq ASC"
)
SQL_CAND_LIST_FILTERED = (
    "SELECT prefix, prefix_len, seq, asn, next_hop, preference "
    "FROM candidates WHERE prefix = ? AND prefix_len = ?"
)
SQL_CAND_LIST_ALL = (
    "SELECT prefix, prefix_len, seq, asn, next_hop, preference FROM candidates"
)

SQL_ROA_ID_EXISTS = "SELECT 1 FROM roas WHERE id = ? LIMIT 1"
SQL_ROA_INSERT = (
    "INSERT INTO roas (id, prefix, prefix_len, asn, max_len) VALUES (?, ?, ?, ?, ?)"
)
# RETURNING 复用删除时的主键点查，撤销路径无需再多一次读即可拿到授权明细
SQL_ROA_DELETE = (
    "DELETE FROM roas WHERE id = ? "
    "RETURNING id, prefix, prefix_len, asn, max_len"
)
# 覆盖授权扫描：沿候选前缀的祖先链逐键点查（见 covering_roas），
# 聚簇主键 (prefix, prefix_len, id) 上每个键都是一次覆盖索引探测。
SQL_ROA_COVER = (
    "SELECT id, prefix, prefix_len, asn, max_len FROM roas "
    "WHERE prefix = ? AND prefix_len = ?"
)
SQL_ROA_LIST_FILTERED = (
    "SELECT id, prefix, prefix_len, asn, max_len FROM roas "
    "WHERE prefix = ? AND prefix_len = ?"
)
SQL_ROA_LIST_ALL = "SELECT id, prefix, prefix_len, asn, max_len FROM roas"

# ---------------------------------------------------------------------------
# 同步 SQL（同样全部走索引，无全表 SCAN；首次同步的目录全量装载除外，
# 那是一次性的 WITH-OUT-ROWID 聚簇键顺序遍历，不在热点 SQL 清单内）
# ---------------------------------------------------------------------------
SQL_DIR_UPSERT = (
    "INSERT INTO prefix_dir (prefix_len, prefix_int, prefix) VALUES (?, ?, ?) "
    "ON CONFLICT DO NOTHING"
)
SQL_DIR_DELETE = "DELETE FROM prefix_dir WHERE prefix_len = ? AND prefix_int = ?"
SQL_DIR_HAS_CANDIDATE = (
    "SELECT 1 FROM candidates WHERE prefix = ? AND prefix_len = ? LIMIT 1"
)
SQL_DIR_RANGE = (
    "SELECT prefix_len, prefix_int, prefix FROM prefix_dir "
    "WHERE prefix_len = ? AND prefix_int BETWEEN ? AND ?"
)
SQL_DIR_ALL = "SELECT prefix_len, prefix_int, prefix FROM prefix_dir"
# 旧卷升级回填：candidates 聚簇键 (prefix, prefix_len, seq) 上的去重前缀，
# 同一 (prefix, prefix_len) 的多条候选只取一行，按聚簇键有序、无临时排序
SQL_CAND_DISTINCT_PREFIX = "SELECT DISTINCT prefix, prefix_len FROM candidates"

SQL_DIRTY_UPSERT = (
    "INSERT INTO sync_dirty (prefix_len, prefix_int, prefix, reason) "
    "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING"
)
SQL_DIRTY_FETCH = (
    "SELECT prefix_len, prefix_int, prefix, reason FROM sync_dirty "
    "ORDER BY prefix_len, prefix_int LIMIT ?"
)
SQL_DIRTY_DELETE = "DELETE FROM sync_dirty WHERE prefix_len = ? AND prefix_int = ?"
SQL_DIRTY_REMAINING = "SELECT 1 FROM sync_dirty LIMIT 1"

SQL_ROA_EVENT_INSERT = (
    "INSERT INTO roa_events "
    "(reason, roa_id, prefix, prefix_len, asn, max_len) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)
SQL_ROA_EVENT_FETCH = (
    "SELECT event_id, reason, roa_id, prefix, prefix_len, asn, max_len "
    "FROM roa_events ORDER BY event_id LIMIT ?"
)
SQL_ROA_EVENT_DELETE = "DELETE FROM roa_events WHERE event_id = ?"
SQL_ROA_EVENT_REMAINING = "SELECT 1 FROM roa_events LIMIT 1"

SQL_BATCH_INSERT = (
    "INSERT INTO sync_batches (batch_id, status, payload, created_at) "
    "VALUES (?, 'pending', ?, ?)"
)
SQL_BATCH_GET_PENDING = (
    "SELECT batch_id, status, payload FROM sync_batches WHERE status = 'pending' "
    "ORDER BY batch_id DESC LIMIT 1"
)
SQL_BATCH_GET = "SELECT batch_id, status, payload FROM sync_batches WHERE batch_id = ?"
SQL_BATCH_MARK_CONFIRMED = (
    "UPDATE sync_batches SET status = 'confirmed' WHERE batch_id = ?"
)

SQL_ROUTE_UPSERT = (
    "INSERT INTO sync_routes (prefix_len, prefix_int, prefix, asn, next_hop) "
    "VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT (prefix_len, prefix_int) DO UPDATE SET "
    "prefix = excluded.prefix, asn = excluded.asn, next_hop = excluded.next_hop"
)
SQL_ROUTE_DELETE = (
    "DELETE FROM sync_routes WHERE prefix_len = ? AND prefix_int = ?"
)
SQL_ROUTE_GET = (
    "SELECT prefix_len, prefix_int, prefix, asn, next_hop FROM sync_routes "
    "WHERE prefix_len = ? AND prefix_int = ?"
)
SQL_ROUTE_LIST = (
    "SELECT prefix_len, prefix_int, prefix, asn, next_hop FROM sync_routes "
    "ORDER BY prefix_len, prefix_int"
)

SQL_META_GET = "SELECT value FROM sync_meta WHERE key = ?"
SQL_META_UPSERT = (
    "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
    "ON CONFLICT (key) DO UPDATE SET value = excluded.value"
)


def init_db() -> None:
    """建库建表（幂等）。旧卷上的既有 candidates/roas 原样保留。

    旧卷没有同步表：建表后把存量候选的去重前缀回填进 prefix_dir，
    保证首次同步能纳入全部存量候选；回填走 candidates 聚簇键的去重区间，
    且仅在目录为空时执行一次。
    """
    from .rpki import prefix_to_int

    with connect() as conn:
        conn.executescript(SCHEMA_CANDIDATES)
        conn.executescript(SCHEMA_ROAS)
        conn.executescript(SCHEMA_PREFIX_DIR)
        conn.executescript(SCHEMA_SYNC_DIRTY)
        conn.executescript(SCHEMA_ROA_EVENTS)
        conn.executescript(SCHEMA_SYNC_BATCHES)
        conn.executescript(SCHEMA_SYNC_ROUTES)
        conn.executescript(SCHEMA_SYNC_META)
        # 旧卷一次性回填（新库目录为空、候选也为空，INSERT OR IGNORE 无效果）
        existing = conn.execute("SELECT 1 FROM prefix_dir LIMIT 1").fetchone()
        if existing is None:
            for prefix, prefix_len in conn.execute(SQL_CAND_DISTINCT_PREFIX):
                conn.execute(
                    SQL_DIR_UPSERT,
                    (prefix_len, prefix_to_int(prefix, prefix_len), prefix),
                )
        conn.commit()


def reset_db() -> None:
    """演练重置：清空全部表并重建。属于 DDL，不计入索引键读写。"""
    with connect() as conn:
        conn.execute("DROP TABLE IF EXISTS candidates")
        conn.execute("DROP TABLE IF EXISTS roas")
        conn.execute("DROP TABLE IF EXISTS prefix_dir")
        conn.execute("DROP TABLE IF EXISTS sync_dirty")
        conn.execute("DROP TABLE IF EXISTS roa_events")
        conn.execute("DROP TABLE IF EXISTS sync_batches")
        conn.execute("DROP TABLE IF EXISTS sync_routes")
        conn.execute("DROP TABLE IF EXISTS sync_meta")
        conn.executescript(SCHEMA_CANDIDATES)
        conn.executescript(SCHEMA_ROAS)
        conn.executescript(SCHEMA_PREFIX_DIR)
        conn.executescript(SCHEMA_SYNC_DIRTY)
        conn.executescript(SCHEMA_ROA_EVENTS)
        conn.executescript(SCHEMA_SYNC_BATCHES)
        conn.executescript(SCHEMA_SYNC_ROUTES)
        conn.executescript(SCHEMA_SYNC_META)
        conn.commit()


@contextlib.contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path())
    try:
        conn.row_factory = sqlite3.Row
        # WAL 允许写事务进行时其它连接继续读快照。
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def snapshot() -> Iterator[sqlite3.Connection]:
    """读快照：deferred BEGIN 后的第一条 SELECT 固化同一已提交状态。"""
    with connect() as conn:
        conn.isolation_level = None
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.rollback()


@contextlib.contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE 立即拿写锁，整批成功才 COMMIT，失败全部回滚。"""
    with connect() as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# ---------------------------------------------------------------------------
# candidates 操作
# ---------------------------------------------------------------------------
def candidate_exists(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix: str,
    prefix_len: int,
    seq: int,
) -> bool:
    counter.read()  # 1 次主键点查，未命中也计
    row = conn.execute(SQL_CAND_EXISTS, (prefix, prefix_len, seq)).fetchone()
    return row is not None


def count_candidates_for_prefix(
    conn: sqlite3.Connection, counter: Counter, prefix: str, prefix_len: int
) -> int:
    counter.read()  # 1 次主键前缀区间统计
    return int(
        conn.execute(SQL_CAND_COUNT_PREFIX, (prefix, prefix_len)).fetchone()[0]
    )


def insert_candidate(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix: str,
    prefix_len: int,
    seq: int,
    asn: int,
    next_hop: str,
    preference: int,
) -> None:
    # 唯一性由主键兜底；这里显式点查 1 次以便给出 409 语义（未命中也计入读）。
    if candidate_exists(conn, counter, prefix, prefix_len, seq):
        return
    conn.execute(
        SQL_CAND_INSERT, (prefix, prefix_len, seq, asn, next_hop, preference)
    )
    counter.write(2)  # 聚簇主键 + idx_candidates_route：2 次键写


def delete_candidate(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix: str,
    prefix_len: int,
    seq: int,
) -> bool:
    counter.read()  # 1 次主键点查
    cur = conn.execute(SQL_CAND_DELETE, (prefix, prefix_len, seq))
    existed = cur.rowcount > 0
    if existed:
        counter.write(2)  # 同步维护 2 个索引
    return existed


def candidates_for_prefix(
    conn: sqlite3.Connection, counter: Counter, prefix: str, prefix_len: int
) -> list[sqlite3.Row]:
    """LPM 中对某个长度的候选前缀做 1 次主键探测（可能未命中，未命中也计）。"""
    counter.read()
    return list(conn.execute(SQL_CAND_LPM, (prefix, prefix_len)).fetchall())


def list_candidates(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix: str | None,
    prefix_len: int | None = None,
) -> list[sqlite3.Row]:
    if prefix is None:
        rows = list(conn.execute(SQL_CAND_LIST_ALL).fetchall())
        # 全量列表：实际触达的索引键即返回行数
        counter.read(len(rows))
        return rows
    counter.read()  # 1 次主键前缀区间
    return list(
        conn.execute(SQL_CAND_LIST_FILTERED, (prefix, prefix_len)).fetchall()
    )


# ---------------------------------------------------------------------------
# roas 操作
# ---------------------------------------------------------------------------
def roa_id_exists(conn: sqlite3.Connection, counter: Counter, roa_id: int) -> bool:
    counter.read()  # 1 次 UNIQUE(id) 点查，未命中也计
    row = conn.execute(SQL_ROA_ID_EXISTS, (roa_id,)).fetchone()
    return row is not None


def insert_roa(
    conn: sqlite3.Connection,
    counter: Counter,
    roa_id: int,
    prefix: str,
    prefix_len: int,
    asn: int,
    max_len: int,
) -> None:
    """单条授权插入：1 次 id 点查 + 2 个索引键写；编号已存在则抛错由调用方回滚。"""
    if roa_id_exists(conn, counter, roa_id):
        from .errors import ConflictError

        raise ConflictError(f"授权编号 {roa_id} 已存在")
    conn.execute(SQL_ROA_INSERT, (roa_id, prefix, prefix_len, asn, max_len))
    counter.write(2)  # 聚簇主键 + UNIQUE(id)：2 次键写


def delete_roa(
    conn: sqlite3.Connection, counter: Counter, roa_id: int
) -> sqlite3.Row | None:
    """按编号删除并带授权明细返回（主键点查，未命中也计 1 次读）。"""
    counter.read()  # 1 次 UNIQUE(id) 点查
    row = conn.execute(SQL_ROA_DELETE, (roa_id,)).fetchone()
    if row is not None:
        counter.write(2)  # 同步维护 2 个索引
    return row


def covering_roas(
    conn: sqlite3.Connection,
    counter: Counter,
    candidate_network: str,
    candidate_len: int,
) -> list[sqlite3.Row]:
    """返回覆盖候选前缀的全部授权，按 prefix_len 降序。

    覆盖授权的前缀必然是候选前缀的祖先（含自身），共 L+1 个可能的
    (网络地址, 长度) 键。沿祖先链逐键做聚簇索引探测：
    - 每个键 1 次索引读，库里不存在该键（未命中）也计入，共 L+1 次；
    - 同一键上可挂多条授权（重叠授权），一次探测全部取回；
    - 因为按长度从大到小探测，结果天然按 prefix_len 降序。
    """
    addr = ipaddress.IPv4Address(candidate_network)
    rows: list[sqlite3.Row] = []
    for length in range(candidate_len, -1, -1):
        ancestor_net = ipaddress.IPv4Network((addr, length), strict=False)
        ancestor = str(ancestor_net.network_address)
        counter.read()  # 1 次主键点查，未命中也计
        rows.extend(
            conn.execute(SQL_ROA_COVER, (ancestor, length)).fetchall()
        )
    return rows


def list_roas(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix: str | None,
    prefix_len: int | None = None,
) -> list[sqlite3.Row]:
    if prefix is None:
        rows = list(conn.execute(SQL_ROA_LIST_ALL).fetchall())
        counter.read(len(rows))
        return rows
    counter.read()  # 1 次聚簇索引前缀区间
    return list(
        conn.execute(SQL_ROA_LIST_FILTERED, (prefix, prefix_len)).fetchall()
    )


def explain(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[str]:
    """供测试核对执行计划（期望全部出现 USING 索引、无 SCAN）。"""
    return [
        str(row[3]) if len(row) >= 4 else str(tuple(row))
        for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    ]


# ---------------------------------------------------------------------------
# 邻居同步持久化操作
# 计数口径（与既有表一致）：
# - 每条带参数的索引点查/区间查计 1 次读（未命中也计）；
# - WITHOUT ROWID 表 INSERT/DELETE 各维护 1 个聚簇键，计 1 次键写；
# - sync_batches 为普通 rowid 表，1 次插入/更新计 1 次写；
# - roa_events 为普通 rowid 表，插入计 1 次写。
# ---------------------------------------------------------------------------
def dir_upsert(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix_len: int,
    prefix_int: int,
    prefix: str,
) -> bool:
    """目录登记前缀；返回是否为新登记（新登记才产生 1 次键写）。"""
    cur = conn.execute(SQL_DIR_UPSERT, (prefix_len, prefix_int, prefix))
    if cur.rowcount > 0:
        counter.write(1)
        return True
    return False


def dir_has_candidate(
    conn: sqlite3.Connection, counter: Counter, prefix: str, prefix_len: int
) -> bool:
    counter.read()  # 1 次 candidates 主键前缀区间点查
    return (
        conn.execute(SQL_DIR_HAS_CANDIDATE, (prefix, prefix_len)).fetchone()
        is not None
    )


def dir_delete(
    conn: sqlite3.Connection, counter: Counter, prefix_len: int, prefix_int: int
) -> bool:
    cur = conn.execute(SQL_DIR_DELETE, (prefix_len, prefix_int))
    if cur.rowcount > 0:
        counter.write(1)
        return True
    return False


def dir_range(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix_len: int,
    lo: int,
    hi: int,
) -> list[sqlite3.Row]:
    counter.read()  # 1 次 (prefix_len, prefix_int) 复合索引区间扫描
    return list(conn.execute(SQL_DIR_RANGE, (prefix_len, lo, hi)).fetchall())


def dir_all(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    # 首次同步的一次性全量装载，按聚簇键顺序遍历，不计入常规探测口径
    return list(conn.execute(SQL_DIR_ALL).fetchall())


def dirty_upsert(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix_len: int,
    prefix_int: int,
    prefix: str,
    reason: str,
) -> bool:
    cur = conn.execute(
        SQL_DIRTY_UPSERT, (prefix_len, prefix_int, prefix, reason)
    )
    if cur.rowcount > 0:
        counter.write(1)
        return True
    return False


def dirty_fetch(
    conn: sqlite3.Connection, counter: Counter, limit: int
) -> list[sqlite3.Row]:
    counter.read()  # 1 次聚簇键前缀区间扫描
    return list(conn.execute(SQL_DIRTY_FETCH, (limit,)).fetchall())


def dirty_delete(
    conn: sqlite3.Connection, counter: Counter, prefix_len: int, prefix_int: int
) -> None:
    conn.execute(SQL_DIRTY_DELETE, (prefix_len, prefix_int))
    counter.write(1)


def dirty_remaining(conn: sqlite3.Connection, counter: Counter) -> bool:
    counter.read()  # 1 次存在性探测，未命中也计
    return conn.execute(SQL_DIRTY_REMAINING).fetchone() is not None


def roa_event_insert(
    conn: sqlite3.Connection,
    counter: Counter,
    reason: str,
    roa_id: int,
    prefix: str,
    prefix_len: int,
    asn: int,
    max_len: int,
) -> None:
    conn.execute(
        SQL_ROA_EVENT_INSERT,
        (reason, roa_id, prefix, prefix_len, asn, max_len),
    )
    counter.write(1)  # rowid 表 1 次写


def roa_event_fetch(
    conn: sqlite3.Connection, counter: Counter, limit: int
) -> list[sqlite3.Row]:
    counter.read()  # 1 次主键区间扫描
    return list(conn.execute(SQL_ROA_EVENT_FETCH, (limit,)).fetchall())


def roa_event_delete(conn: sqlite3.Connection, counter: Counter, event_id: int) -> None:
    conn.execute(SQL_ROA_EVENT_DELETE, (event_id,))
    counter.write(1)


def roa_event_remaining(conn: sqlite3.Connection, counter: Counter) -> bool:
    counter.read()  # 1 次存在性探测
    return conn.execute(SQL_ROA_EVENT_REMAINING).fetchone() is not None


def batch_insert(
    conn: sqlite3.Connection,
    counter: Counter,
    batch_id: int,
    payload: str,
    created_at: str,
) -> None:
    conn.execute(SQL_BATCH_INSERT, (batch_id, payload, created_at))
    counter.write(1)


def batch_get_pending(
    conn: sqlite3.Connection, counter: Counter
) -> sqlite3.Row | None:
    counter.read()  # 1 次主键探测
    return conn.execute(SQL_BATCH_GET_PENDING).fetchone()


def batch_get(
    conn: sqlite3.Connection, counter: Counter, batch_id: int
) -> sqlite3.Row | None:
    counter.read()
    return conn.execute(SQL_BATCH_GET, (batch_id,)).fetchone()


def batch_mark_confirmed(
    conn: sqlite3.Connection, counter: Counter, batch_id: int
) -> None:
    conn.execute(SQL_BATCH_MARK_CONFIRMED, (batch_id,))
    counter.write(1)


def route_upsert(
    conn: sqlite3.Connection,
    counter: Counter,
    prefix_len: int,
    prefix_int: int,
    prefix: str,
    asn: int,
    next_hop: str,
) -> None:
    conn.execute(
        SQL_ROUTE_UPSERT, (prefix_len, prefix_int, prefix, asn, next_hop)
    )
    counter.write(1)  # 聚簇键 1 次写（插入或更新同口径）


def route_delete(
    conn: sqlite3.Connection, counter: Counter, prefix_len: int, prefix_int: int
) -> None:
    cur = conn.execute(SQL_ROUTE_DELETE, (prefix_len, prefix_int))
    if cur.rowcount > 0:
        counter.write(1)


def route_get(
    conn: sqlite3.Connection, counter: Counter, prefix_len: int, prefix_int: int
) -> sqlite3.Row | None:
    counter.read()
    return conn.execute(SQL_ROUTE_GET, (prefix_len, prefix_int)).fetchone()


def route_list(conn: sqlite3.Connection, counter: Counter) -> list[sqlite3.Row]:
    rows = list(conn.execute(SQL_ROUTE_LIST).fetchall())
    counter.read(len(rows))  # 实际触达的聚簇键数
    return rows


def meta_get(conn: sqlite3.Connection, counter: Counter, key: str) -> str | None:
    counter.read()
    row = conn.execute(SQL_META_GET, (key,)).fetchone()
    return None if row is None else str(row[0])


def meta_upsert(
    conn: sqlite3.Connection, counter: Counter, key: str, value: str
) -> None:
    conn.execute(SQL_META_UPSERT, (key, value))
    counter.write(1)
