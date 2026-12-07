# yangyang-deposit-return-bulletin

饮料包装押金回收公告条码进入服务后，由包装押金公告增量发布与撤销流程输出含公告生效段和撤销理由的押金受理核对回执。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/live.sqlite3 serve
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:19704/health
docker compose down
```

Compose 默认绑定本机端口 19704，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  domain/           持久化业务状态、约束和计算
    notices.py         Manage independent, dated restrictions without republishing the source index.
    receipts.py        Validate previously issued search handoffs against current evidence.
    records.py         Admission, quarantine, and stable historical index snapshots.
    revisions.py       Build immutable index editions and switch the active pointer by compare-and-swap.
    semantics.py       Verify packaging bulletin eligibility using a check digit and dated market rules.
    workflow.py        Operator actions and transaction-owned schema setup.
    morning_plan.py    Two-station offline slip allocation under the deposit cut and guarantee cap.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
scripts/             报告生成与证据链路核验脚本
reports/             生成的站长报告与核验记录（运行脚本产出）
```

## 两站早班查询单分配（西湾 15→10、担保 30 分）

`plan-morning-allocation` 合并两个离线回收点的早班查询单名单：同一单两站重复只付一次；上游补正后旧单失效，出车前已承诺的单仍按原 15 分认；30 分财务担保（新旧差额口径，含补正前已付差额）为硬上限；目标是当天办成人数最多，并优先保住错过不再来的偏远渡口点。输出每站当班认单名单、推迟预约、冲突裁决，以及每张推迟单“换一种分配能挽回谁、挤掉谁”的精确反事实。

```sh
python3 -m service plan-morning-allocation --input fixtures/morning-shifts.json
python3 scripts/build_morning_report.py     # reports/morning-plan-<day>.md / .json
python3 scripts/verify_evidence_lifecycle.py
```

数据模式、口径与真实名单录入见[两站分配操作说明](docs/MORNING_ALLOCATION.md)，规则回归见 `tests/test_morning_plan.py`。

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [两站早班查询单分配](docs/MORNING_ALLOCATION.md)
- [备份与恢复](docs/OPERATIONS.md)
