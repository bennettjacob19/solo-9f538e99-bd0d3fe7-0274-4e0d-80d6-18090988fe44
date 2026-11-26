# RPKI 授权撤回本地演练 · BGP 邻居增量同步

网关值班员在 RPKI 授权（ROA）撤回后，需要确认流量实际走哪个下一跳。本项目用
FastAPI + SQLite 做本地演练：维护 IPv4 路由候选与模拟授权，支持授权批量增撤期间
持续查路，并对每次增、撤、查返回**实际索引键读写次数**。

第二阶段加入 **BGP 邻居断线重连后的增量同步**：在 `/docs` 取批、按批号确认、
查看邻居已确认路由；每个确切前缀沿用与查路完全相同的 RPKI 校验和同前缀选优规则。

## 一、启动方式

### docker compose（推荐）

```bash
docker compose up --build
# 文档与演练台：http://localhost:8000/docs
# 健康检查：     http://localhost:8000/health
```

SQLite 数据文件落在命名卷 `rpki_data`（容器内 `/data/drill.db`），容器重建不丢数据；
同步所需的新表在启动时幂等创建，**沿用旧 SQLite 卷、旧候选与授权数据原样保留**，
首次取批会把存量候选前缀纳入首次同步。

### 本地直接运行

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 数据库路径可用环境变量 RPKI_DRILL_DB 覆盖，默认 ./data/drill.db
```

### 跑测试与端到端演练

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q                       # 43 passed
python3 scripts/smoke_sync.py             # 真实 uvicorn 进程，含杀进程重启重取
```

## 二、数据模型与接口

### 表（全部在启动时幂等建表，旧卷自动升级）

| 表 | 关键字段 | 索引 / 用途 |
| --- | --- | --- |
| `candidates` | prefix、prefix_len、seq、asn、next_hop、preference | 聚簇主键 `(prefix, prefix_len, seq)`；选路复合索引 `(prefix, prefix_len, preference, seq)` |
| `roas` | id、prefix、prefix_len、asn、max_len | 聚簇主键 `(prefix, prefix_len, id)`；`UNIQUE(id)` |
| `prefix_dir` | prefix_len、prefix_int、prefix | 聚簇主键 `(prefix_len, prefix_int)`；存在候选的去重前缀目录，ROA 增撤只展开它，不读 candidates 明细 |
| `sync_dirty` | prefix_len、prefix_int、prefix、reason | 聚簇主键同上；待核对前缀标记，键顺序即取批顺序 |
| `roa_events` | event_id 自增、reason(add/revoke)、ROA 五元组 | 增撤 ROA 事件流，取批前原样留存、重启不丢 |
| `sync_batches` | batch_id、status(pending/confirmed)、payload(JSON)、created_at | 未确认批次完整负载落库，重取/重启原样返回 |
| `sync_routes` | prefix_len、prefix_int、prefix、asn、next_hop | 邻居已确认路由视图，确认事务内 upsert/delete |
| `sync_meta` | key、value | 首次同步标记、批次序号 |

热点 SQL 经 `EXPLAIN QUERY PLAN` 核对：点查/区间查全部为 `SEARCH ... USING 索引`，
无原始表全表 `SCAN`；`ORDER BY 聚簇键 LIMIT n` 的取批在 SQLite 3.40 计划里标注为
`SCAN`，但 WITHOUT ROWID 的表体本身即聚簇索引，属索引有序遍历，无回表、无临时
B 树排序（测试中显式断言无 `TEMP B-TREE`）。

### 路由候选 / 授权 / 查路接口

- `POST /candidates`：录入候选。同一前缀最多 4 条，`(prefix, seq)` 唯一；
  前缀自动规范化（主机位清零）并保留长度。写入同时维护 `prefix_dir` 并把该前缀
  写入 `sync_dirty`。
- `DELETE /candidates?prefix=&seq=`：删除单条候选；前缀已无候选时移除目录项，
  无论如何都把该前缀标脏（取批时决定换路或撤回）。
- `GET /candidates?prefix=`：列出候选（可选前缀过滤）。
- `POST /roas`：**同批**添加授权，整批成功才切换；每条授权同时向 `roa_events`
  追加 `add` 事件，**不读取 candidates 明细**。
- `POST /roas/revoke`：按编号批量撤销；任一编号不存在即整批回滚、状态照旧；
  删除经 `DELETE ... RETURNING` 带出授权明细并追加 `revoke` 事件。
- `GET /roas?prefix=`：列出授权。
- `GET /lookup/{destination}`：查路，返回下一跳或无路由（行为与计数口径不变）。
- `POST /admin/reset`：清空**全部表**（含同步状态），演练重置。

### BGP 邻居同步接口（标签「BGP 邻居同步」）

- `POST /sync/batches`：取一批待核对变更。
  - 已存在未确认批次 → 原样返回（`returned_from=pending_batch`，重取/重启内容一致）；
  - 否则在**单个 `BEGIN IMMEDIATE` 事务**内基于同一已提交状态：
    1. 首次同步先把 `prefix_dir` 中的存量候选前缀全部装入待核对标记；
    2. 最多读取 **64 条待处理变更标记**（ROA 事件按目录区间展开为待核对前缀）；
    3. 最多**重算 64 个确切前缀**，重算逻辑与 `/lookup` 同一套 RPKI + 同前缀选优；
    4. 与 `sync_routes` 比对产出 `announcements` / `withdrawals` / `unchanged` / `idle`；
    5. 消费本批标记并把批次负载 JSON 落库。
  - 响应报实际数量 `marks_read`（本批读取的原始事件/标记数 + ROA 事件展开新并入
    的候选前缀标记数，去重后合计 ≤64）、`prefixes_recomputed`（≤64）与 `has_more`；
    **通告为空也返回可确认批次**。
- `POST /sync/batches/{batch_id}/confirm`：按批号确认，**只应用一次**
  （重复确认 409、批号不存在 404）；邻居路由 upsert/delete 与批次状态在同一事务内
  提交，任一步失败整体回滚，**原路由与进度保留**，可重新确认。
- `GET /sync/neighbor-routes`：查看邻居已确认的全部路由。

### 通告 / 撤回裁决（每个确切前缀）

- 有合格路由，且邻居尚无该前缀，或 **ASN、下一跳任一有变** → `announce`；
- 有合格路由且 ASN、下一跳均未变 → `unchanged`（不发通告）；
- 已确认前缀没有合格候选（候选删空或全部 RPKI invalid）→ `withdraw`；
- 无合格候选且邻居也从未持有该前缀 → `idle`（空操作）。

## 三、选路与 RPKI 规则

1. **最长前缀匹配**：对目的 IP 从 `/32` 到 `/0` 逐长度探测候选。
2. **RPKI 校验**（仅对命中的候选前缀做）：
   - 无任何覆盖授权 → 候选照常参与，状态 `no_roa`；
   - 有覆盖授权 → 必须存在一条授权满足 `授权 ASN == 候选 ASN` 且
     `候选前缀长度 <= 授权 max_len`，候选才 `valid`；否则 `invalid`，不参与。
   - 覆盖授权沿候选前缀的祖先链逐键探测（粗粒度授权的网络地址与候选不同也能命中，
     例如候选 `198.20.4.0/24` 能被 `198.20.0.0/16` 覆盖）。
   - 某长度候选全部失效时，继续向更短前缀选路，而不是直接返回无路由。
3. **同前缀裁决**：最小 `preference`，再平手取最小 `seq`（由复合索引保证顺序，无临时排序）。
4. 同步重算确切前缀时复用同一判定：先取该前缀全部候选（1 次主键探测），
   再取覆盖授权（L+1 次祖先键探测），按相同顺序选第一个合格候选。

## 四、增量同步的一致性与重启语义

- **同一已提交状态**：取批全程在单个写事务内完成，事件展开、前缀重算、标记消费
  读到的是同一快照；写事务进行时其它连接的读快照不阻塞。
- **只核对变化的前缀**：首次同步纳入存量候选；此后 `sync_dirty` 只由候选增删写入，
  ROA 增撤只追加事件、取批时按 `(prefix_len, prefix_int)` 复合索引区间把覆盖范围内
  的目录前缀并入标记——不读 candidates 明细，与目录之外的前缀零接触。
- **批次生成后的变更不丢**：生成批次只消费本批 64 条标记；新候选增删/ROA 事件在
  事务外继续累积，确认当前批次后的下一批继续核对。
- **未确认批次原样返回**：完整负载以 JSON 存入 `sync_batches`，进程重启（容器重建
  挂同一命名卷）后重取得到相同 batch_id、条目与计数。
- **确认失败安全**：确认事务内任何异常都回滚，`sync_routes` 与批次 pending 状态
  均保持原样（有 monkeypatch 注入失败的自动化用例与真实重启冒烟覆盖）。
- **演练重置**：`/admin/reset` 清空全部 8 张表，批次号从 1 重新开始。

## 五、索引键计数口径（未命中也计入）

- **index_reads**：一条带参数、走索引的点查/区间查 SQL 计 1 次，命中与未命中都计。
  - 查路候选：每个长度 1 次主键探测（最多 33 次，未命中也计）。
  - 覆盖授权：对长度为 L 的候选，沿 L+1 个祖先键各探测 1 次（L+1 次，未命中也计）。
  - 同步：pending 批次探测、每条标记/事件取批、每个 ROA 覆盖长度的目录区间扫描、
    每个重算前缀的候选+授权探测、邻居路由点查、剩余标记存在性探测，各按 1 次计。
- **index_writes**：按一条 INSERT/DELETE 实际维护的索引数计。
  - candidates / roas 各 2 个索引，单条增/删 2 次键写；
  - `prefix_dir`、`sync_dirty`、`sync_routes`、`sync_meta` 为 WITHOUT ROWID 单聚簇键，
    单次插入/删除/upsert 1 次键写（`ON CONFLICT DO NOTHING` 未命中不写、不计）；
  - `roa_events`、`sync_batches` 为 rowid 表，单次插入/更新 1 次写。

### 写路径计数变化（相对第一阶段，已同步更新测试）

| 操作 | 第一阶段 | 现在 | 说明 |
| --- | --- | --- | --- |
| 录入候选（新前缀） | 读 3 / 写 2 | 读 3 / 写 4 | 多 dirty 标记 1 + 目录登记 1 |
| 删除候选（前缀删空） | 读 2 / 写 2 | 读 4 / 写 3 | 多 dirty 1 写、候选存在性 1 读、目录删除 1 写 |
| 每条 ROA 增 | 读 1 / 写 2 | 读 1 / 写 3 | 多事件流 1 写 |
| 每条 ROA 撤 | 读 1 / 写 2 | 读 1 / 写 3 | RETURNING 复用同一点查，多事件流 1 写 |

### 探测预算（查路硬约束 ≤ 2500，未变）

最坏情况：目的 IP 的 33 个祖先长度全部存在候选、且全部 RPKI 失效：

```
33（候选探测） + Σ(L+1), L=0..32（授权祖先键） = 33 + 561 = 594 次
```

实测 594 次，远低于 2500 上限；每次查路后自检，超预算直接报错而非静默放行。

## 六、实测记录

- 单元/接口测试 `python3 -m pytest -q`：**45 passed**
  （原 25 个用例保留并按新计数口径更新；`tests/test_sync.py` 15 个同步场景、
  `tests/test_store.py` 4 个同步持久层/覆盖边界用例、
  `tests/test_legacy_upgrade.py` 1 个旧卷升级回填用例）。
- 重点同步场景：首次同步存量候选、通告/不变/换路重通告/撤回/空闲、ROA 增撤展开
  （含粗粒度 `/16` 覆盖 `/24`、不相关前缀零接触）、64 上限与 `has_more`、
  空通告批次可确认、确认幂等、批次生成后变更下批核对、确认失败回滚、重置清空、
  重启 pending 原样返回。
- `scripts/smoke_sync.py` 真实 uvicorn 进程端到端：**20 项检查全部 PASS**，
  其中包含 `SIGINT` 杀掉进程后用同一 DB 文件重启、未确认批次与待处理标记原样返回。
- `EXPLAIN QUERY PLAN`：全部热点点查/区间查为 `SEARCH ... USING`，取批类全序
  遍历为聚簇键有序扫描且无 `TEMP B-TREE`。
- 查路最坏探测 594、空库 33 等原口径保持不变。

## 七、已知缺项与取舍

1. **未做认证/鉴权、限流**：定位为本地演练服务，默认只暴露在演练环境。
2. **计数是应用层口径**：统计的是「按索引键发起的探测/维护次数」，未深入 SQLite
   B-Tree 页级 IO；未命中键也按一次探测计入，属保守可审计口径。
3. **仅 IPv4**：模型与 0–32 长度校验均按 IPv4 实现，未支持 IPv6。
4. **ROA 不支持过期时间/信任锚层级**：只模拟「编号 + 前缀 + ASN + max_len」四元组。
5. **每前缀 4 条上限在录入时计数实现**：计数本身是一次索引区间统计（计入读），
   未用触发器维护物化计数。
6. **单邻居模型**：同步状态按一个 BGP 邻居设计（一套批次与已确认路由视图），
   未做多邻居隔离；同时只允许一个 pending 批次，符合「取批—确认」串行演练语义。
7. **docker compose 未在本环境实跑**：当前环境无 Docker 守护进程，仅完成
   `Dockerfile`/`compose` 编写与 YAML 结构校验；镜像内依赖版本与本机实测一致，
   重启语义已用真实 uvicorn 进程 + 同一 SQLite 文件等价验证。
8. **批次负载以 JSON 文本整存**：重取免重算、重启原样返回，但未对超大批次做分片；
   受 64 上限约束，单批体积有界。
