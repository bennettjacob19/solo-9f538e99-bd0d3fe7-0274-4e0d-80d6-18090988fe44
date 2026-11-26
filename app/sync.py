"""BGP 邻居断线重连后的增量同步服务。

核心流程
--------
1. 候选增删：在同一写事务内维护去重前缀目录 prefix_dir，并把该前缀写入
   待核对标记 sync_dirty。
2. ROA 增撤：不读 candidates 明细，只向 roa_events 追加一条授权事件
   （撤销事件由 roas 主键删除的 RETURNING 带出明细）。
3. 取批 POST /sync/batches：
   - 已存在未确认批次 → 原样返回（重取/重启语义一致）；
   - 否则在单个 BEGIN IMMEDIATE 事务内、以同一已提交状态：
     首次同步先把目录中的存量候选前缀全部装入待核对标记；
     最多读取 64 条待处理变更标记（ROA 事件按目录区间展开为待核对前缀）；
     最多重算 64 个前缀，沿用查路同一套 RPKI 与同前缀选优规则；
     与邻居已确认路由比对，产出通告 / 撤回 / 不变条目；
     消费掉本批标记，批次负载落库（重启不丢）。
4. 确认 POST /sync/batches/{id}/confirm：只应用一次；upsert/delete
   邻居路由与批次状态在同一事务内提交，失败整体回滚、原路由与进度保留。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from . import rpki, store
from .counter import Counter
from .errors import ConflictError, NotFoundError

# 单批硬上限：待处理变更标记最多读取 64 条，重算前缀最多 64 个。
BATCH_LIMIT = 64

META_INITIAL_SYNC = "initial_sync_done"
META_BATCH_SEQ = "batch_seq"


# ---------------------------------------------------------------------------
# 候选 / ROA 写入路径上的同步钩子（与业务写入共用同一事务）
# ---------------------------------------------------------------------------
def mark_candidate_change(
    conn: sqlite3.Connection,
    counter: Counter,
    network: str,
    prefix_len: int,
    reason: str,
) -> None:
    """候选增删后维护目录与待核对标记。"""
    prefix_int = rpki.prefix_to_int(network, prefix_len)
    if reason == "candidate_add":
        store.dirty_upsert(conn, counter, prefix_len, prefix_int, network, reason)
        store.dir_upsert(conn, counter, prefix_len, prefix_int, network)
        return

    # candidate_delete：目录仅在该前缀已无任何候选时移除；无论如何都标脏，
    # 取批时重算：还有候选则可能换路，没有候选则撤回已确认路由。
    store.dirty_upsert(conn, counter, prefix_len, prefix_int, network, reason)
    if not store.dir_has_candidate(conn, counter, network, prefix_len):
        store.dir_delete(conn, counter, prefix_len, prefix_int)


def record_roa_event(
    conn: sqlite3.Connection,
    counter: Counter,
    reason: str,
    roa_id: int,
    network: str,
    prefix_len: int,
    asn: int,
    max_len: int,
) -> None:
    """ROA 增撤只追加事件；不读取 candidates 明细。"""
    store.roa_event_insert(
        conn, counter, reason, roa_id, network, prefix_len, asn, max_len
    )


# ---------------------------------------------------------------------------
# 前缀重算：与 /lookup 完全相同的 RPKI + 同前缀选优规则
# ---------------------------------------------------------------------------
def best_route_for_prefix(
    conn: sqlite3.Connection, counter: Counter, network: str, prefix_len: int
) -> dict | None:
    """对一个确切前缀重算合格路由；无合格候选返回 None。"""
    rows = store.candidates_for_prefix(conn, counter, network, prefix_len)
    if not rows:
        return None
    roa_rows = store.covering_roas(conn, counter, network, prefix_len)
    roas = [dict(r) for r in roa_rows]
    for row in rows:  # SQL 已按 preference、seq 升序返回
        candidate = {"prefix": network, "prefix_len": prefix_len, "asn": row["asn"]}
        ok, status = rpki.candidate_is_eligible(candidate, roas)
        if ok:
            return {
                "prefix": f"{network}/{prefix_len}",
                "seq": row["seq"],
                "asn": row["asn"],
                "next_hop": row["next_hop"],
                "roa_status": status,
            }
    return None


def _next_batch_id(conn: sqlite3.Connection, counter: Counter) -> int:
    raw = store.meta_get(conn, counter, META_BATCH_SEQ)
    next_id = 1 if raw is None else int(raw) + 1
    store.meta_upsert(conn, counter, META_BATCH_SEQ, str(next_id))
    return next_id


# ---------------------------------------------------------------------------
# 取批
# ---------------------------------------------------------------------------
def fetch_batch() -> dict:
    counter = Counter()
    with store.transaction() as conn:
        # 1) 已有未确认批次：原样返回，不产生任何新读写
        pending = store.batch_get_pending(conn, counter)
        if pending is not None:
            payload = json.loads(pending["payload"])
            payload["returned_from"] = "pending_batch"
            return payload

        # 2) 首次同步：目录中的存量候选前缀全部纳入待核对标记
        if store.meta_get(conn, counter, META_INITIAL_SYNC) is None:
            for row in store.dir_all(conn):
                store.dirty_upsert(
                    conn,
                    counter,
                    row["prefix_len"],
                    row["prefix_int"],
                    row["prefix"],
                    "initial_sync",
                )
            store.meta_upsert(conn, counter, META_INITIAL_SYNC, "1")

        # 3) 最多读取 64 条待处理变更标记：ROA 事件与前缀标记按到达顺序混合
        budget = BATCH_LIMIT
        events = store.roa_event_fetch(conn, counter, budget)
        budget -= len(events)
        dirty_rows = store.dirty_fetch(conn, counter, budget) if budget > 0 else []
        # 展开前已在队列中的前缀标记数（事件展开新并入的标记在下方补计）
        marks_read = len(events) + len(dirty_rows)
        direct_keys = {(r["prefix_len"], r["prefix_int"]) for r in dirty_rows}

        # 4) ROA 事件按前缀目录展开为受影响候选前缀（只查目录，不读候选明细）
        expanded_keys: set[tuple[int, int]] = set()
        for event in events:
            for length, lo, hi in rpki.roa_cover_bounds(
                event["prefix"], event["prefix_len"], event["max_len"]
            ):
                for dir_row in store.dir_range(conn, counter, length, lo, hi):
                    key = (dir_row["prefix_len"], dir_row["prefix_int"])
                    inserted = store.dirty_upsert(
                        conn,
                        counter,
                        dir_row["prefix_len"],
                        dir_row["prefix_int"],
                        dir_row["prefix"],
                        f"roa_{event['reason']}",
                    )
                    # 本批新并入的标记也是本批读取的待处理变更；已在队列中的不重复计
                    if inserted and key not in direct_keys:
                        expanded_keys.add(key)
        marks_read += len(expanded_keys)

        # 5) 最多重算 64 个前缀（展开后再取一次，覆盖事件新并入的前缀）
        targets = store.dirty_fetch(conn, counter, BATCH_LIMIT)
        entries: list[dict] = []
        for target in targets:
            network, plen, pfx_int = (
                target["prefix"],
                target["prefix_len"],
                target["prefix_int"],
            )
            winner = best_route_for_prefix(conn, counter, network, plen)
            existing = store.route_get(conn, counter, plen, pfx_int)
            entry: dict = {
                "prefix": f"{network}/{plen}",
                "reason": target["reason"],
            }
            if winner is not None:
                entry.update(
                    {
                        "asn": winner["asn"],
                        "next_hop": winner["next_hop"],
                        "winning_seq": winner["seq"],
                        "roa_status": winner["roa_status"],
                    }
                )
                if existing is None or (
                    existing["asn"] != winner["asn"]
                    or existing["next_hop"] != winner["next_hop"]
                ):
                    entry["action"] = "announce"
                else:
                    entry["action"] = "unchanged"
            else:
                entry["action"] = "withdraw" if existing is not None else "idle"
            entries.append(entry)

        # 6) 消费本批标记（事务提交后才真正生效；失败整体回滚、进度不丢）
        for event in events:
            store.roa_event_delete(conn, counter, event["event_id"])
        for target in targets:
            store.dirty_delete(
                conn, counter, target["prefix_len"], target["prefix_int"]
            )

        # 7) 是否还有待核对项（两个队列任一非空即为 True）
        has_more = store.dirty_remaining(
            conn, counter
        ) or store.roa_event_remaining(conn, counter)

        batch_id = _next_batch_id(conn, counter)
        payload = {
            "batch_id": batch_id,
            "status": "pending",
            "returned_from": "new_batch",
            "limits": {
                "max_pending_marks": BATCH_LIMIT,
                "max_prefixes_recomputed": BATCH_LIMIT,
            },
            "marks_read": marks_read,
            "prefixes_recomputed": len(targets),
            "has_more": has_more,
            "announcements": [e for e in entries if e["action"] == "announce"],
            "withdrawals": [e for e in entries if e["action"] == "withdraw"],
            "unchanged": [e for e in entries if e["action"] == "unchanged"],
            "idle": [e for e in entries if e["action"] == "idle"],
            "entries": entries,
            "index_reads": counter.index_reads,
            "index_writes": counter.index_writes,
        }
        store.batch_insert(
            conn,
            counter,
            batch_id,
            json.dumps(payload, ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(),
        )

    return payload


# ---------------------------------------------------------------------------
# 按批号确认（只应用一次）
# ---------------------------------------------------------------------------
def confirm_batch(batch_id: int) -> dict:
    counter = Counter()
    with store.transaction() as conn:
        batch = store.batch_get(conn, counter, batch_id)
        if batch is None:
            raise NotFoundError(f"批次 {batch_id} 不存在")
        if batch["status"] == "confirmed":
            raise ConflictError(f"批次 {batch_id} 已确认，确认只应用一次")

        payload = json.loads(batch["payload"])
        applied_announcements = 0
        applied_withdrawals = 0
        for entry in payload["entries"]:
            network, plen_text = entry["prefix"].split("/")
            plen = int(plen_text)
            pfx_int = rpki.prefix_to_int(network, plen)
            if entry["action"] == "announce":
                store.route_upsert(
                    conn,
                    counter,
                    plen,
                    pfx_int,
                    network,
                    entry["asn"],
                    entry["next_hop"],
                )
                applied_announcements += 1
            elif entry["action"] == "withdraw":
                store.route_delete(conn, counter, plen, pfx_int)
                applied_withdrawals += 1
            # unchanged / idle：邻居视图无需变动
        store.batch_mark_confirmed(conn, counter, batch_id)

    return {
        "batch_id": batch_id,
        "status": "confirmed",
        "applied_announcements": applied_announcements,
        "applied_withdrawals": applied_withdrawals,
        "index_reads": counter.index_reads,
        "index_writes": counter.index_writes,
    }


# ---------------------------------------------------------------------------
# 邻居已确认路由
# ---------------------------------------------------------------------------
def list_neighbor_routes() -> dict:
    counter = Counter()
    with store.snapshot() as conn:
        rows = store.route_list(conn, counter)
    return {
        "count": len(rows),
        "items": [
            {
                "prefix": f"{r['prefix']}/{r['prefix_len']}",
                "asn": r["asn"],
                "next_hop": r["next_hop"],
            }
            for r in rows
        ],
        "index_reads": counter.index_reads,
        "index_writes": counter.index_writes,
    }
