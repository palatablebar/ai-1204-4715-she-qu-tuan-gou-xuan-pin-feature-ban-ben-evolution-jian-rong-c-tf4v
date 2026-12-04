# 契约与架构规范 (`SPEC.md`)

## 1. 模块依赖拓扑（严格有向无环图 DAG）

所有跨模块调用仅经由各子包公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止穿透内部引擎文件：

```text
core/mesh_vault.py (SQLite WAL 共享持久化层)
  ├── M1 contract_catalog
  ├── M2 window_extractor
  ├── M3 transform_migrator  ---> M1.contracts, M2.contracts
  ├── M4 staleness_guard     ---> M1.contracts, M3.contracts
  ├── M5 repurchase_rank     ---> M3.contracts, M4.contracts
  ├── M6 timeout_cushion     ---> M5.contracts
  └── M7 lineage_voucher     ---> M1.contracts, M4.contracts, M5.contracts, M6.contracts
```

## 2. SQLite WAL 持久化表结构

位于 `src/grocery_feat_mesh/core/mesh_vault.py`，默认启用 `PRAGMA journal_mode=WAL`：

| 表名 | 主键 | 核心用途 |
| --- | --- | --- |
| `feature_contracts` | `(contract_id, schema_version)` | 特征契约定义、半开生效窗、`schema_fingerprint` 与 `lock_version` |
| `order_logs` | `order_id` | 团长历史订单流水，支持按 `(captain_id, event_ts)` 索引执行 PIT 回溯 |
| `feature_cache` | `cache_key` | 特征矩阵快照，记录 `schema_version`、`schema_fingerprint`、`transform_digest`、`reference_stats_digest`、`candidate_set_fingerprint`、`region`、`ttl_seconds` 与失效标记；`cache_key` 由 团长+契约+时刻+区域+候选集指纹 派生（TRAP-61/62） |
| `reference_stats_registry` | `(stats_key, stats_version)` | 按 `(契约, 契约版本, 区域)` 分系列的不可变版本参考统计，含 Welford 均值/方差、`stats_digest`、样本量与单调递增 `stats_version`（TRAP-63/64） |
| `cushion_switches` | `switch_key` | 熔断/强制兜底开关状态、预算阈值、连续失败计数与 `lock_version` |
| `static_fallback_items` | `sku_id` | 按大区/团长等级分层的静态热销兜底商品清单 |
| `lineage_vouchers` | `voucher_id` | 每次推荐签发的血缘凭证（含 `reference_stats_digest`、`region`、`candidate_set_fingerprint`）、`top_skus_json` 与防篡改 `voucher_digest`；SQLite `rowid` 作为签发顺序用于对账（TRAP-65） |

> 旧版 SQLite 文件在打开时通过 `ALTER TABLE ... ADD COLUMN` 幂等补齐新增列（`reference_stats_digest` / `candidate_set_fingerprint` / `region`），无需手工迁移。

## 3. 状态传播链路

1. **契约升版传播**：`contract_catalog.upgrade_contract()` 在 SQLite 事务内校验 `expected_lock_version` 并发布 `v2` 契约，随后 `staleness_guard.invalidate_stale_entries()` 标记旧版本缓存失效，下一次选品请求在 `staleness_guard` 命中 `STALE_CONTRACT_VERSION` / `INVALIDATED` 并重新执行 `window_extractor` + `transform_migrator` 生成新矩阵，最终 `repurchase_rank` 按 `v2` 权重精排并由 `lineage_voucher` 记录新指纹。
2. **熔断兜底传播**：在线特征拉取超出 `timeout_budget_ms` 或缺失率超过 `max_missing_ratio` 时，`timeout_cushion` 立即返回 `DEGRADED_STATIC_FALLBACK` 并递增 SQLite `consecutive_failures`；达到阈值后自动持久化为 `circuit_open`，后续请求直接走静态热销兜底表，并由 `lineage_voucher` 写入降级原因供审计对账。
3. **候选池/区域缓存隔离传播（TRAP-61/62）**：`recommend_captain()` 对当次候选 SKU 集合计算 SHA-256 候选集指纹，并与区域一并纳入 `cache_key`。换池（含缺货移除一件）或跨区域请求必然落到不同缓存槽， freshness 校验另对候选指纹与区域给出 `STALE_CANDIDATE_POOL` / `STALE_REGION`，杜绝脏命中。
4. **参考统计版本传播（TRAP-63/64）**：首次按 `(契约版本, 区域)` 用稳定区域池拟合 Welford 参考统计并持久化为不可变版本快照；标准化始终锚定该快照（`standardization_scope=persisted_reference`），因此单次候选变化不改变其余 SKU 的 z 分与排位。重新发布的统计若 `stats_digest` 变化则递增版本并经 `invalidate_on_reference_change()` 作废旧缓存；摘要不变的重复发布幂等返回当前版本。
5. **参考摘要血缘对账传播（TRAP-65）**：`reference_stats_digest`、区域与候选集指纹进入凭证 SHA-256 载荷；`/api/audit` 以 `(schema_version, region)` 复合键比对活跃摘要，对最新凭证与未失效缓存的漂移分别报 `REFERENCE_STATS_DRIFT` 与 `STALE_REFERENCE_CACHE_ENTRY`，历史凭证作为不可变事实保留。

## 4. HTTP JSON 接口规范

| Method | Path | 说明 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 服务健康状态、WAL 模式与当前熔断开关状态 | `200` |
| `GET` | `/routes` | 接口路由元信息 | `200` |
| `GET` | `/api/contracts` | 查询特征契约版本列表 | `200` |
| `POST` | `/api/contracts/migrate` | 乐观锁升版特征契约并失效陈旧缓存 | `200` / `409` / `400` |
| `POST` | `/api/recommend` | 单条团长选品推荐与血缘凭证签发 | `200` / `400` |
| `POST` | `/api/recommend/batch` | 批量拼批推荐（与单条输出严格逐项一致） | `200` / `400` |
| `POST` | `/api/cushion` | 乐观锁更新熔断兜底开关状态 | `200` / `409` / `400` |
| `GET` | `/api/vouchers` | 查询历史血缘回执 | `200` |
| `GET` | `/api/audit` | 跨模块契约窗、缓存、熔断状态与凭证一致性对账 | `200` |
| `POST` | `/api/eval` | 离线排序指标安全评测（NDCG@K、Recall@K、MRR、HitRate） | `200` / `400` |

## 5. CLI 子命令规范

入口：`python3 -m grocery_feat_mesh.cli [--db PATH] <subcommand>`

- `demo`：运行完整基线演进与对账流程（v1 首次计算 -> 缓存命中 -> v2 升版 -> 重算 -> 审计）。
- `degraded`：运行脏数据与降级演练（未来订单阻断、超时降级、高缺失率降级、空候选与零正样本评测）。
- `migrate-contract`：执行 v1 -> v2 契约升版。
- `recommend`：针对指定团长执行在线特征抽取、缓存检查、精排、熔断判断与凭证签发。
- `set-cushion`：通过乐观锁切换持久化兜底开关。
- `audit`：输出窗口重叠、熔断开关与血缘凭证对账报告。
