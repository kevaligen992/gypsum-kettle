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
7. **煅烧批边界与蒸汽设定对齐**：
   - 仅允许合并同一 `(kettle_id, calcine_lot, rule_version)` 的分片聚合态；不同 `calcine_lot`（同锅混批）抛出 `LotMismatchError`，不同锅即使批名相同也禁止合并，从源头杜绝分风室分片静默串批。
   - `ReducedPurityReport.steam_bar` 为有效样本按投料量加权的蒸汽设定均值，空槽与堵料槽位贡献严格为 `0`；分风室分片收齐、乱序到达与整批直报三条路径产出的纯度、无水相、标准差与蒸汽设定必须完全一致，并共同进入 `canonical_digest`。
   - HTTP 提交以路径级 `kettle_id` 为权威值并强制戳记到每条探头记录，缺失锅号的负载不会被错误归入默认炒锅账本。
8. **中断恢复与调压流水一致性**：在途微批热负荷累积器（含投料基线、当前投料率、缺报周期计数、待决批名）在每个周期原子快照至 `thermal_accum_snapshots`；每次蒸汽调压以不可变流水写入 `steam_step_records`。进程重启后经摘要校验恢复半炉热负荷，恢复后调压记录（步号、触发类型、裁剪量、衰减、目标压力、EMA）与连续运行逐条一致；绑定到已回滚版本的快照按脏数据丢弃。
9. **系统裁定的提前调压**：是否允许在收齐微批配额前提前调压由系统策略 `EarlyAdjustPolicy` 裁定，调用方无权强制：
   - 湿料投料率相对上一有效周期的跳变达到 `feed_shock_ratio`（默认 25%）且无未决缺报时，允许提前调压（触发类型 `EARLY_WET_FEED_SHOCK`），以及时控温；
   - 存在未决缺报（`gap_cycles>0`）、投料变化低于阈值、或尚无基线时一律抑制提前动作（`BLOCKED_GAP`/`BLOCKED_STABLE`/`BLOCKED_NO_BASELINE`），显式提前请求被驳回时抛出 `EarlyAdjustBlockedError`（HTTP 409），避免阀门反复动作；
   - 缺报周期不推进投料基线、不计入微批步数；收齐配额后的常规调压触发类型为 `FULL_ACCUM`，操作员强制动作为 `FORCED`。

## 3. SQLite WAL 持久化表结构

| 表名 | 关键主键与约束 | 用途 |
|---|---|---|
| `kiln_rule_versions` | `version_id` PK, `(kettle_id, status)` 索引 | 存储各版本煅烧温压校准参数、漂移上限、无水相阈值与激活状态 |
| `calcine_batch_commits` | `commit_key` PK | 记录批次幂等提交摘要、纯度结果及撤回状态（`COMMITTED` / `RETRACTED`） |
| `kiln_checkpoints` | `kettle_id` PK + `revision` 乐观锁 | 维护激活版本下最新修订号、热负荷累积基准、蒸汽目标压力与纯度指数均线 |
| `quarantine_shards` | `quarantine_id` PK | 持久化过烧无水相风室隔离明细、降权系数与原因 |
| `thermal_accum_snapshots` | `kettle_id` PK | 在途微批热负荷累积器恢复快照（热负荷、投料基线/当前值、缺报计数、待决批名与完整性摘要） |
| `steam_step_records` | `(kettle_id, step_index)` 复合 PK | 不可变蒸汽调压流水（触发类型、裁剪量、衰减、前后压力、EMA、待决批名、摘要） |

> `kiln_rule_versions` 采用 `(version_id, kettle_id)` 复合主键，使多台炒锅可各自持有同名版本号（如各自的 `v1`）而互不冲突。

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
