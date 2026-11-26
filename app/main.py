"""FastAPI 入口：RPKI 撤回本地演练。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from . import service, store, sync
from .errors import ConflictError, NotFoundError
from .rpki import ValidationError
from .schemas import (
    CandidateIn,
    ListOut,
    LookupOut,
    NeighborRoutesOut,
    RoaBatchIn,
    RoaRevokeIn,
    SyncBatchOut,
    SyncConfirmOut,
    WriteOut,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    store.init_db()
    yield


app = FastAPI(
    title="RPKI 授权撤回本地演练 · BGP 邻居增量同步",
    description=(
        "录入 IPv4 路由候选与模拟 RPKI 授权（ROA），"
        "在授权增撤期间基于同一已提交状态查路，并返回实际索引键读写次数；"
        "另提供 BGP 邻居重连后的批次化增量同步：取批、按批号确认、查看已确认路由。"
    ),
    version="2.0.0",
    lifespan=lifespan,
)


@app.exception_handler(ConflictError)
def _conflict_handler(_request, exc: ConflictError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(NotFoundError)
def _not_found_handler(_request, exc: NotFoundError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(ValidationError)
def _validation_handler(_request, exc: ValidationError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.get("/health", tags=["运维"])
def health() -> dict:
    return {"status": "ok"}


@app.post("/candidates", response_model=WriteOut, status_code=201, tags=["路由候选"])
def add_candidate(item: CandidateIn):
    """录入一条候选；同一前缀最多 4 条，(prefix, seq) 唯一。"""
    return service.add_candidate(item)


@app.delete("/candidates", response_model=WriteOut, tags=["路由候选"])
def delete_candidate(
    prefix: str = Query(..., description="候选前缀，如 10.1.0.0/16"),
    seq: int = Query(..., ge=0, le=4_294_967_295, description="候选编号"),
):
    return service.delete_candidate(prefix, seq)


@app.get("/candidates", response_model=ListOut, tags=["路由候选"])
def list_candidates(prefix: str | None = Query(None, description="可选，按前缀过滤")):
    return service.list_candidates(prefix)


@app.post("/roas", response_model=WriteOut, tags=["模拟授权 ROA"])
def add_roas(batch: RoaBatchIn):
    """同批添加授权：整批成功才切换，任一条冲突则全部回滚。"""
    return service.add_roas_batch(batch.roas)


@app.post("/roas/revoke", response_model=WriteOut, tags=["模拟授权 ROA"])
def revoke_roas(batch: RoaRevokeIn):
    """按编号撤销（可批量）：任一编号不存在即整批回滚、状态照旧。"""
    return service.revoke_roas(batch.ids)


@app.get("/roas", response_model=ListOut, tags=["模拟授权 ROA"])
def list_roas(prefix: str | None = Query(None, description="可选，按授权前缀过滤")):
    return service.list_roas(prefix)


@app.get("/lookup/{destination}", response_model=LookupOut, tags=["查路"])
def lookup(destination: str):
    """最长前缀 → 最小优先值 → 最小编号；返回下一跳或无路由。"""
    return service.lookup(destination)


# ---------------------------------------------------------------------------
# BGP 邻居增量同步
# ---------------------------------------------------------------------------
@app.post("/sync/batches", response_model=SyncBatchOut, tags=["BGP 邻居同步"])
def fetch_sync_batch():
    """取一批待核对变更。

    - 存在未确认批次时原样返回（重取或重启后内容不变，returned_from=pending_batch）；
    - 否则基于同一已提交状态：最多读取 64 条待处理变更标记、重算 64 个前缀，
      通告为空也可返回可确认批次；has_more 标明是否仍有待核对项。
    """
    return sync.fetch_batch()


@app.post(
    "/sync/batches/{batch_id}/confirm",
    response_model=SyncConfirmOut,
    tags=["BGP 邻居同步"],
)
def confirm_sync_batch(batch_id: int):
    """按批号确认：只应用一次；确认失败（事务回滚）时原路由与进度保留。"""
    return sync.confirm_batch(batch_id)


@app.get(
    "/sync/neighbor-routes",
    response_model=NeighborRoutesOut,
    tags=["BGP 邻居同步"],
)
def neighbor_routes():
    """查看邻居已确认的全部路由（确认事务落库后的视图）。"""
    return sync.list_neighbor_routes()


@app.post("/admin/reset", response_model=WriteOut, tags=["运维"])
def admin_reset():
    """清空候选、授权与全部同步状态，恢复空库（演练重置）。"""
    store.reset_db()
    return {
        "status": "committed",
        "affected": 0,
        "detail": "候选、授权与邻居同步状态已全部清空（DDL 不计索引键读写）",
        "index_reads": 0,
        "index_writes": 0,
    }
