# Gypsum Kettle 数值对齐契约与系统规格说明书

## 1. 领域实体与核心字段定义

| 术语 / 字段 | 单位 / 类型 | 物理与业务含义 |
|---|---|---|
| `kettle_id` | `str` | 流态化炒锅编号，例如 `KETTLE-01` |
| `chamber_id` | `str` | 流化风室编号，例如 `CH-A1`、`CH-B2`、`CH-C3` |
| `calcine_lot` | `str` | 煅烧生产批次号，例如 `LOT-20261211-01` |
| `bed_temp_c` | `float` (°C) | 沸腾料床温度，典型稳态区间 148°C–162°C |
| `airflow_kpa` | `float` (kPa) | 流化床布风板风压，典型稳态区间 18–26 kPa |
| `crystal_water_pct` | `float` (%) | 结晶水含量，理想 $\beta$-半水石膏理论值约 6.21% |
| `hemihydrate_pct` | `float` (%) | 半水相结晶纯度估计值，目标区间 90%–96% |
| `anhydrite_pct` | `float` (%) | 过烧无水相含量占比，超过规则上限触发风室降权隔离 |
| `steam_bar` | `float` (bar) | 盘管蒸汽供给压力设定值 |
| `feed_tph` | `float` (t/h) | 生石膏投料流量，用作分片归约加权系数 |

## 2. 数值与状态不变量规格

1. **五态归约等价性**：同一组有效探头数据经以下 5 种路径归约后，`hemihydrate_pct`、`anhydrite_pct`、`purity_std_pct` 最大漂移必须为 `0.0`（绝对容差严格 `<= 1e-12`），且 `canonical_digest` 完全一致：
   - 逐条流式（`batch_size=1`）
   - 常规微批（`batch_size=4`）
   - 全量单批
   - 随机乱序排列
   - 含不等量空料槽填充的多分片集合
2. **空槽与堵料零贡献**：任意数量 `is_padding=True` 空料槽及 `is_choked=True`（或非有限值、哨兵 `<= -900.0`）记录对纯度均值、无水相均值、标准差与总投料流量贡献严格为 `0`。
3. **半开时间窗切分**：窗口 `[window_start_ms, window_end_ms)` 仅接收满足 `window_start_ms <= event_ts_ms < window_end_ms` 的样本；边界点 `event_ts_ms == window_end_ms` 归属相邻下一窗口。
4. **平移方差与零方差稳健性**：全常数样本序列返回标准差 `0.0`，禁止出现 `NaN`、`Inf` 或微小负方差引发的开方异常；高基线低起伏序列（如集中在 `94.50000x`）通过基准平移避免大数抵消。
5. **账本幂等性与并发乐观锁**：
   - 相同 `commit_key` 且 `payload_digest` 一致的重复提交返回已有记录（幂等）。
   - 相同 `commit_key` 但 `payload_digest` 冲突的提交必须拒绝并抛出冲突异常。
   - 检查点更新必须携带 `expected_revision`；过期修订号更新必须失败且不得修改持久化状态。
6. **版本回滚与脏缓存隔离**：回滚炒锅参数版本后，原有版本下尚未提交的微批热负荷累积器必须拒绝继续叠加，携带旧 `rule_version` 的新进批次必须被拦截，确保激活检查点不被脏数据污染。

## 3. SQLite WAL 持久化表结构

| 表名 | 关键主键与约束 | 用途 |
|---|---|---|
| `kiln_rule_versions` | `version_id` PK, `(kettle_id, status)` 索引 | 存储各版本煅烧温压校准参数、漂移上限、无水相阈值与激活状态 |
| `calcine_batch_commits` | `commit_key` PK | 记录批次幂等提交摘要、纯度结果及撤回状态（`COMMITTED` / `RETRACTED`） |
| `kiln_checkpoints` | `kettle_id` PK + `revision` 乐观锁 | 维护激活版本下最新修订号、热负荷累积基准、蒸汽目标压力与纯度指数均线 |
| `quarantine_shards` | `quarantine_id` PK | 持久化过烧无水相风室隔离明细、降权系数与原因 |

## 4. 命令行与 HTTP 接口契约

### 4.1 CLI 子命令
- `python3 -m gypsum_kettle.cli demo`：执行完整多风室模拟批次与过烧隔离对账，输出 JSON 诊断摘要。
- `python3 -m gypsum_kettle.cli bench --items 1000 --batch-size 32`：输出吞吐量（items/s）、P95 批次延迟（ms）、`tracemalloc` 内存峰值（KB）与线性扩展比。
- `python3 -m gypsum_kettle.cli fault-replay`：执行五态数值等价性验证及版本回滚脏批次隔离验证。
- `python3 -m gypsum_kettle.cli serve --host 0.0.0.0 --port 18606`：启动多线程 HTTP 服务。

### 4.2 HTTP 端点
- `GET /healthz` -> `200 OK`，返回服务状态与默认炒锅激活版本。
- `GET /routes` -> `200 OK`，返回所有 HTTP 路由清单。
- `POST /api/kettles/batches` -> `200 OK` / `409 Conflict` / `400 Bad Request`，提交探头批次并返回归约、隔离及检查点更新结果。
- `GET /api/kettles/checkpoints` -> `200 OK` / `404 Not Found`，按 `kettle_id` 查询检查点与激活版本。
- `POST /api/kettles/versions/rollback` -> `200 OK` / `400 Bad Request`，执行参数版本回滚与累积器隔离。
- `POST /api/kettles/reconcile` -> `200 OK`，执行批次对账报告或五态等价回放审计。

## 5. 演进与兼容性约束

二阶段扩展（多锅母管协同调度、在线标样自动重标定、异步 XRD 撤回回调）均以增量可选字段方式接入上述数据契约与表结构，保持现有 CLI 参数与 HTTP 响应字段向后兼容。
