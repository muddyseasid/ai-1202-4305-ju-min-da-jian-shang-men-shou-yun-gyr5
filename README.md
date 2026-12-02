> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 居民大件上门收运

街区收运调度员处理居民旧物上门收运单，服务给出按楼层、电梯与转运能力可承诺的路线时窗。适用记录、词典及运营事件存放在本地 SQLite 文件中。查询响应包含对象修订号与处置原因。

## 运行与核对

```bash
PYTHONPATH=src python3 -m bulkyround demo
python3 -m unittest
```

`demo` 使用临时台账，输出 `normal`、`degraded`、`updated` 与 `restored` 四个阶段，并额外输出 `dispatch` 阶段：在同一份生效车表上对一批住户做联合派车，演示“单可选邻户受保护、有备选住户换车、占用时段顺移、运力/收工约束下改派或留空”的完整处置。`initial_import.quarantine` 给出异常行号。`versions` 对应本次使用的词典、索引和业务裁决版号。单户回执里的 `business_result` 是该户检索裁决摘要；批量响应顶层的 `dispatch` 是街区收运调度员需要读取的整批排程结果（每户可承诺时窗、车次、改派/留空原因与车表版号一致性）。

## 常用命令

```bash
PYTHONPATH=src python3 -m bulkyround bootstrap
PYTHONPATH=src python3 -m bulkyround status
PYTHONPATH=src python3 -m bulkyround dispatch --input sample_data/dispatch-batch.json
```

`bootstrap` 把随附数据写入空台账。`find-pickup --input 文件` 读取一条 JSON 查询；`dispatch --input 文件` 读取 `{"queries":[...]}` 批量查询（最多 24 条），在整批共用的同一份生效车表上输出 `decisions`（与单条查询完全一致的回执）和 `dispatch`（联合派车计划）。`import`、`publish`、`rollback`、`signal` 接受同样的输入方式。`--input -` 从标准输入读取。请求结构见 [接口与数据说明](docs/SPEC.md)，派车约束与边界见 [业务模块说明](docs/DEPTH.md)。HTTP 侧除 `POST /api/find-pickup/batch` 响应中的 `dispatch` 字段外，也提供 `POST /api/dispatch`。

## 启动服务

```bash
docker compose up -d --build
docker compose exec -T app python3 -m bulkyround bootstrap
curl -fsS http://127.0.0.1:18204/healthz
curl -fsS http://127.0.0.1:18204/routes
```

本机可执行 `PYTHONPATH=src python3 -m bulkyround serve`。HTTP 维护端点使用环境变量 `SERVICE_OPERATOR_TOKEN`，其他已配置身份使用各自的令牌。示例查询存于 `sample_data/truck-feed.json` 的 `normal` 字段。测试可用 Python 3.11 自带的 `unittest`，已有 pytest 的环境也可直接执行 `pytest -q`。
