# Gypsum Kettle 架构设计文档

## 1. 背景与工程目标

熟石膏流态化炒锅在连续煅烧生石膏（$CaSO_4 \cdot 2H_2O$）制备 $\beta$-半水石膏（$CaSO_4 \cdot \frac{1}{2}H_2O$）时，需要实时汇聚来自多个流化风室（如 `CH-A1`、`CH-B2`、`CH-C3`）的温度、流化风压、结晶水化验值与投料速率。现场采集链路同时存在以下数值失真风险：

1. **分片与乱序漂移**：不同风室上报延迟各异，流式逐条、微批、全量合批与乱序到达时的常规浮点累加会出现舍入差异。
2. **空料槽与堵料污染**：固定长度批次中存在空料槽填充位（padding）及堵料风室异常哨兵值（如 `-999.0`），一旦进入均值或方差统计会拉偏纯度估计。
3. **过烧无水相失稳**：局部风室过烧生成无水石膏（`anhydrite_pct` 骤升）会触发蒸汽压力调节震荡。
4. **参数版本切换与迟到复检**：在线更新煅烧配方版本或收到离线 XRD 物相复检撤回通知时，若未隔离旧版本微批累积器或缺少检查点乐观锁，会造成账本污染。

本工程采用纯 Python 3.11 标准库与 SQLite WAL 持久化，围绕“规范键排序 + 高精度十进制归约 + 版本状态隔离”构建确定性微批对齐引擎。

## 2. 模块依赖拓扑（严格 DAG）

```
kiln_registry (账本/版本/检查点)         stucco_feeder (风室分片/填充掩码/时间窗)
        \                                        /
         \--------> hydrate_norm <--------------/
                    (跨批校准/掩码零贡献)
                           |
                           v
                     calcine_merge
               (规范键排序/十进制确定性归约)
                      /         \
                     v           v
           steam_scheduler   phase_warden
           (热负荷微批累积)   (漂移门控/过烧隔离/撤回)
                      \         /
                       v       v
                     gypsum_bench
               (对账报告/五态对拍/线性基准)
```

各子包之间严格遵循门面隔离约束：跨子包调用仅允许引用目标子包的 `__init__`、`contracts` 与 `service`，禁止直接访问其他子包的内部核心算法模块（如 `chamber_pack`、`phase_scaler`、`bed_reducer`、`heat_accum`、`overburn_gate`、`registry_wal`）。

## 3. 核心数值对齐机制

### 3.1 半开煅烧时间窗与掩码封装（`stucco_feeder`）
- 煅烧统计窗采用左闭右开区间 `[window_start_ms, window_end_ms)`，恰好落在 `window_end_ms` 的探头记录归入下一窗口，杜绝跨窗重复计入。
- 定长微批打包时以显式空料槽标记（`is_padding=True`）及布尔掩码 `valid_mask` 补齐，并将异常哨兵与非有限数值标记为 `is_choked=True`。

### 3.2 跨批特征校准与零贡献保护（`hydrate_norm`）
- 每个样本基于当前激活 `KilnRuleVersion` 提供的参考中心与量纲进行无状态确定性缩放，确保单个样本的半水相纯度估计不随同批样本数量变化。
- 对 `is_padding=True` 或 `is_choked=True` 槽位强制赋予权重 `0` 与零贡献输出，完全不参与后续分子分母累积。
- 对零方差平直传感器读数启用安全分母下界与有界裁剪，避免除零、NaN 或指数溢出。

### 3.3 确定性归约与平移方差（`calcine_merge`）
- 所有有效样本按 `(kettle_id, chamber_id, probe_seq)` 生成规范键；归约核心使用 28 位精度 `Decimal` 维护加权纯度分子、加权无水相分子、总投料权重及以 `90.0` 为基准平移的加权平方和。
- 因为高精度十进制加法满足严格结合律与交换律，结合规范键集合哈希摘要，单条流式、微批、全量合批、随机乱序与含填充多分片五种执行路径产出完全一致的纯度、标准差与摘要指纹。
- 不同 `rule_version` 的中间聚合态禁止静默合并，强制抛出版本不匹配异常。

### 3.4 微批热负荷累积与版本隔离（`steam_scheduler` & `phase_warden`）
- `steam_scheduler` 将多个微批的纯度误差按投料权重精确累积至设定步数后统一执行一次蒸汽压力调节，调节量经最大步长裁剪与衰减系数约束，并通过乐观锁修订号写入 `kiln_registry`。
- `phase_warden` 识别无水相超标风室并写入隔离表，对过烧分片执行降权或零权剔除；当离线复检触发迟到批次撤回或参数版本回滚时，自动作废受影响批次并清空脏微批累积缓存，阻断旧版本批次继续污染激活检查点。

### 3.5 煅烧批边界与蒸汽设定确定性对齐（`calcine_merge`）
- 归约在版本与锅号校验之外新增 `calcine_lot` 边界：分片聚合态仅能在同一 `(kettle_id, calcine_lot, rule_version)` 内结合，混批立即抛出 `LotMismatchError`，使堵料补报、乱序分片收齐后的结果与整批直报严格一致。
- 对齐阶段以与投料量相同的量化精度保留每槽蒸汽设定 `steam_bar_est`，归约内核新增加权蒸汽分子 `weighted_steam_num`，最终 `steam_bar` 为投料加权均值；空槽/堵料零贡献，且加权蒸汽分子进入规范摘要，五态执行路径的蒸汽设定与指纹完全一致。

### 3.6 中断恢复快照与不可变调压流水（`steam_scheduler` × `kiln_registry`）
- 每个有效/缺报周期都将在途累积器以 `ThermalAccumSnapshot` 原子 upsert 到 `thermal_accum_snapshots`，摘要覆盖全部字段；重启时 `recover_accumulator` 校验摘要后无缝接续半炉热负荷，绑定非激活版本的快照判脏丢弃。
- 调压通过 `commit_checkpoint_with_step` 在单事务内完成检查点 CAS、`steam_step_records` 流水追加与快照刷新，保证检查点与调压账同生共死；恢复后重放的每条 `SteamStepRecord` 与连续运行逐字段一致。

### 3.7 系统裁定的提前调压闸门（`steam_scheduler.early_arbiter`）
- 是否提前调压由 `adjudicate_early_adjust` 依据 `EarlyAdjustPolicy` 裁定：投料基线 `last_valid_feed_tph`（上一有效周期）与当前投料率 `current_feed_tph` 的相对跳变超过 `feed_shock_ratio` 且无未决缺报才放行。
- 缺报经 `record_missing_cycle` 仅累加 `gap_cycles`，不推进投料基线、不计微批步数；闸门在缺报未齐时返回 `BLOCKED_GAP`，显式提前请求映射为 `EarlyAdjustBlockedError`，从机制上避免缺报触发阀门震荡，同时保证湿料突变不被"等齐才调"拖延控温。

## 4. 二阶段扩展预留（Roadmap Hooks）

当前版本聚焦单机多风室流态炒锅的确定性聚合与本地 WAL 账本，后续阶段可沿以下边界平滑扩展而无需修改现有公开契约：

- **多炒锅联合蒸汽母管调度**：在 `steam_scheduler.contracts` 扩展 `HeaderManifoldConstraint`，结合多台炒锅检查点总负荷执行母管压力配额分配。
- **在线红外水分仪漂移重标定**：在 `hydrate_norm.service` 接入定时参考标样校准钩子，生成新 `KilnRuleVersion` 并通过 `kiln_registry` 原子切换。
- **远端物相 XRD 异步回执流**：扩展 `phase_warden.service` 支持按批次签名回调自动触发 `retract_late_lot` 与补偿审计记录归档。
