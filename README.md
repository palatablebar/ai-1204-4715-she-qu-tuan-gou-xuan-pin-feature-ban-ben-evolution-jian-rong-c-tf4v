> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 社区团购选品特征版本演进兼容与超时兜底引擎 (`grocery_feat_mesh`)

纯 Python 3.11 标准库实现的社区团购团长选品线上特征版本演进兼容、陈旧缓存自动重算、批量一致精排与超时熔断兜底引擎。

## 核心能力

- **特征契约版本演进 (`contract_catalog`)**：管理团长选品特征 v1/v2 Schema、半开生效时间窗 `[effective_from, effective_to)` 冲突检测与基于 SQLite WAL 乐观锁的原子升版。
- **时间点回溯特征抽取 (`window_extractor`)**：按半开时间区间 `[start, end)` 回溯团长近 7/14/30 日复购率与 14 日核销率，严格阻断请求时刻及之后未来订单日志的特征穿越。
- **跨版本映射与稳健标准化 (`transform_migrator`)**：完成 v1/v2 特征列映射、缺失字段回填与 Welford 单遍在线标准化，防止大额交易偏移量相消与全同价零方差除零异常；标准化锚定按「契约版本+区域」持久化的版本参考统计（含 SHA-256 摘要），缺货移除一件后其余 SKU 的 z 分与排位保持不变。
- **陈旧特征缓存拦截 (`staleness_guard`)**：缓存键由「团长 + 契约时刻 + 区域 + 候选商品集指纹」联合派生，并基于「契约版本 + Schema 指纹 + 转换参数哈希 + 参考统计摘要 + TTL」校验快照新鲜度；换池/跨区/版本或参考摘要变化时自动失效旧缓存并重算，杜绝命中其他候选池的脏结果。
- **批量一致复购精排与安全评测 (`repurchase_rank`)**：逐请求固定顺序累加保证单条与批量推理逐项一致（Batch Invariance），同时对空候选集与零正样本查询返回显式状态码。
- **超时/缺失熔断与静态兜底 (`timeout_cushion`)**：在线特征拉取超预算或缺失率超限时自动降级至静态热销选品单，并以乐观锁持久化熔断开关状态。
- **版本血缘凭证与对账 (`lineage_voucher`)**：为每次推荐签发含 SHA-256 摘要的血缘回执（纳入参考统计摘要、区域与候选集指纹），跨模块对账契约版本、缓存快照、参考统计摘要、兜底开关与历史凭证一致性。

## 快速运行（零第三方依赖）

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与脏数据降级验证

```bash
# 正常演进演示：v1 首次计算 -> 缓存命中 -> 升版 v2 -> 自动失效重算 -> 跨模块对账
PYTHONPATH=src python3 -m grocery_feat_mesh.cli demo

# 脏数据与降级演练：未来订单拦截、超时熔断、高缺失率降级、空候选与零正样本评测
PYTHONPATH=src python3 -m grocery_feat_mesh.cli degraded

# 单独发起推荐 / 契约升版 / 开关切换 / 对账
PYTHONPATH=src python3 -m grocery_feat_mesh.cli recommend --captain CAP-HZ-001 --top-k 4
PYTHONPATH=src python3 -m grocery_feat_mesh.cli migrate-contract --expected-lock 1
PYTHONPATH=src python3 -m grocery_feat_mesh.cli set-cushion --mode forced_fallback --expected-lock 1 --reason peak_drill
PYTHONPATH=src python3 -m grocery_feat_mesh.cli audit
```

### 3. 启动 HTTP 服务或容器部署

```bash
PYTHONPATH=src python3 -m grocery_feat_mesh.server
# 或使用 Docker Compose（宿主端口 18215 -> 容器端口 8000）
docker compose up --build
```

健康检查与路由清单：

```bash
curl -s http://127.0.0.1:18215/healthz
curl -s http://127.0.0.1:18215/routes
```

## 目录结构

- `configs/mesh_policy.json`：时间窗、缓存 TTL、标准化裁剪、精排权重与熔断阈值配置
- `docs/DEPTH.md`：7 个独立业务模块清单与工程陷阱登记表
- `docs/SPEC.md`：数据契约、SQLite WAL 状态表、HTTP/CLI 接口规范
- `sample_data/`：社区团购基线目录、v2 升版包、脏数据降级样例与离线评测基准
- `src/grocery_feat_mesh/`：核心 SQLite 存储 `core/mesh_vault.py`、7 个独立子包、`cli.py` 与 `server.py`
- `tests/`：7 个模块独立单测文件与 1 个端到端集成测试文件
