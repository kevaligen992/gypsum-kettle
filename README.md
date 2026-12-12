> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Gypsum Kettle — 熟石膏流态炒锅半水相结晶纯度微批分片聚合与数值对齐

面向连续流态化熟石膏炒锅（Fluidized-Bed Gypsum Calcining Kettle）的多风室采集与微批数值对齐服务。系统仅使用 Python 3.11 标准库构建，用于将生石膏在多风室流化床煅烧过程中的料床温度、流化风压、结晶水比例与无水相含量进行确定性分片聚合、热负荷微批累积、过烧分片隔离与版本账本管理，保证逐条流式、微批、全量合批、乱序到达与含空料槽填充的多分片执行结果完全一致。

## 本地快速运行与测试

无需安装任何第三方依赖，直接使用 Python 3.11 即可运行全部单元测试与命令行诊断：

```bash
# 运行全量单元测试（unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 若本地已安装 pytest，也可运行
pytest -q

# 运行端到端炒锅示例流水线（输出 JSON 诊断指标）
PYTHONPATH=src python3 -m gypsum_kettle.cli demo

# 运行 O(N) 线性扩展与内存峰值基准测试
PYTHONPATH=src python3 -m gypsum_kettle.cli bench --items 1000 --batch-size 32

# 运行五态数值等价对拍与版本切换隔离回放
PYTHONPATH=src python3 -m gypsum_kettle.cli fault-replay

# 启动本地 HTTP API 服务（默认端口 18606）
PYTHONPATH=src python3 -m gypsum_kettle.cli serve --host 127.0.0.1 --port 18606
```

## 核心模块与数据流架构

工程采用单向无环（DAG）分层组织，各子包仅通过公开契约与服务入口协作：

- `gypsum_kettle.kiln_registry`：基于 SQLite WAL 的炒锅参数版本、检查点乐观锁与幂等提交账本。
- `gypsum_kettle.stucco_feeder`：多风室生石膏探头样本分片接入、半开煅烧时间窗切分与空料槽填充掩码封装。
- `gypsum_kettle.hydrate_norm`：结晶水/风压/温差跨批校准缩放、堵料哨兵过滤、空槽零贡献与零方差保护。
- `gypsum_kettle.calcine_merge`：基于规范风室键排序与高精度十进制归约的多分片半水相纯度确定性合并引擎。
- `gypsum_kettle.steam_scheduler`：煅烧热负荷微批累积、蒸汽压力更新步长裁剪与衰减调度。
- `gypsum_kettle.phase_warden`：批间纯度漂移裁决、过烧无水相分片降权隔离、迟到物相复检撤回与版本回滚保护。
- `gypsum_kettle.gypsum_bench`：批前后对账报告、五态等价对拍器与线性吞吐内存基准模块。

## HTTP 接口说明

服务启动后提供以下 JSON 接口：

- `GET /healthz`：健康检查与当前激活参数版本。
- `GET /routes`：查询已注册路由清单。
- `POST /api/kettles/batches`：提交风室原始探头批次，执行校准、确定性归约、漂移裁决与检查点提交。
- `GET /api/kettles/checkpoints?kettle_id=KETTLE-01`：查询炒锅检查点修订号、蒸汽设定压力与版本状态。
- `POST /api/kettles/versions/rollback`：回滚炒锅参数版本并清理脏累积器状态。
- `POST /api/kettles/reconcile`：执行批前后对账或五态等价性回放审计。

## 文档索引

- 架构设计与数据流说明：[docs/DESIGN.md](docs/DESIGN.md)
- 数值对齐契约与运维规格：[docs/SPEC.md](docs/SPEC.md)

## 容器化部署（可选）

如需在隔离容器环境中运行 HTTP 服务，可使用以下命令启动与清理：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18606/healthz
docker compose down --remove-orphans
```
