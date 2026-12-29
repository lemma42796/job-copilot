---
title: RabbitMQ 高可用评测方法
owner: lemma42796
last_updated: 2026-12-29
purpose: 定义 RabbitMQ 单机性能对照、故障演练和证据边界。
---

# RabbitMQ 高可用评测方法

消息探针按一次持久化消息的发布确认计，单位为毫秒、条/秒。端到端按完整 Agent 任务计，单位为秒、任务/秒。每个任务预期 5 次 stub 模型请求。数据库登记、RabbitMQ 发布、Worker 领取分别观察。[2026-12-29 单机验收报告](../../reports/rabbitmq-ha-20261229-134501.md)记录实测结果。

## 隔离环境

在仓库根目录操作。需要 Docker Compose v2.24.4 以上。两组用不同项目和数据卷，共用宿主端口 18000，不能同时启动。已有同名压测环境先保存证据，停掉占用端口的服务。以下 stop 保留数据卷。不要在开发环境注入故障。

```bash
export JOBCOPILOT_LLM_RPM=6000 JOBCOPILOT_LLM_WARMUP_SECONDS=1 PROJECT_CHAT_STUB_LATENCY_S=0.1
rabbit_compare() {
  node loadtest/project_chat.mjs rabbit-bench &&
  node loadtest/project_chat.mjs run --seconds 30 --start-rate 4 --max-rate 4 --max-failure-rate 0
}

export PROJECT_CHAT_RABBITMQ_HA=0
node loadtest/project_chat.mjs up
rabbit_compare
docker compose -p jobcopilot-project-chat-loadtest -f docker-compose.yml -f loadtest/project_chat.compose.yml stop

export PROJECT_CHAT_RABBITMQ_HA=1
node loadtest/project_chat.mjs up
rabbit_compare
.venv/bin/python loadtest/rabbitmq_ha.py
```

可直接从 HA 组开始做故障演练，但没有基线不能下性能结论。基线组和 HA 组各执行一次 `rabbit_compare`，直接比较本轮指标。保存标准输出和错误日志，报告按[评测规范](../../评测规范与组件索引.md)归档。只在不再需要对应环境数据时用同一环境变量执行 `node loadtest/project_chat.mjs down`，该命令会删除该压测项目的数据卷。

## 性能对照

- [消息探针](../../../loadtest/rabbitmq_probe.py)每轮新建独立队列，预热 100 条，串行逐条等待 1000 条确认，不含消费和数据库。报告确认 P95 和每秒确认数。目标为确认失败 0、HA 确认 P95 ≤ 20 ms。串行结果不能代表并发峰值。
- [项目对话压测](../../../loadtest/project_chat.mjs)每轮按 4 个 Agent 任务/秒提交 30 秒。两组配置保持一致。要求每轮 120 个任务全部通过，沿用脚本的资源保护和延迟门槛。每个任务只领取一次、只生成一条最终回复，五次成功的非缓存模型请求均完成结算，正费用对应等额扣款，零费用无扣款。比较首段和完成 P95、排队时间以及到达窗口最后三分之一的成功吞吐。目标为 HA 成功吞吐达到基线的 90% 以上。资源保护触发时该轮不能作为容量结论。

## 故障演练

[宿主机脚本](../../../loadtest/rabbitmq_ha.py)只控制 `jobcopilot-rabbit-ha-loadtest`。先确认旧通用队列及其死信队列不存在，项目对话、索引及其死信队列共四个队列都是仲裁队列且各有三个在线成员。另建随机探针队列及其死信队列，结束后清理，异常时保留现场。

1. 探针发布并确认 100 条消息，第一条已交给消费者但暂不 ACK。切断探针直连的 Leader，要求原处理函数能结束、第一条发生重投、已确认 ID 缺失数为 0。从发出停机指令到新消息 101 发布确认、消费且观察到重投，合计 ≤ 30 秒。
2. 再停一个节点，消息 102 不得收到成功确认。未确认不等于未写入，恢复后单列其实际投递次数。启动第二个节点后，30 秒内应能发布并消费 103。最后启动旧 Leader，检查三副本在线和 104 的收发。节点重新上线不要求抢回 Leader。脚本失败时会尝试启动停掉的节点，强行中断后按需重新执行 HA 组的 up。
3. 另做业务演练。HA 组重新运行上面的 run 命令，在输出 `stage_start` 后约 5 秒，另开终端在根目录执行下方命令。停机期间确认仍有新任务完成，恢复后核对 `valid=120`、`failure_count=0` 和 `still_active_on_server=0`。若没有覆盖运行中任务，重复演练。业务演练要独立于探针运行。

```bash
rabbit_lab() { docker compose -p jobcopilot-rabbit-ha-loadtest -f docker-compose.yml -f loadtest/project_chat.compose.yml -f docker/rabbitmq.compose.yml "$@"; }
rabbit_lab stop -t 0 rabbitmq
rabbit_lab exec -T postgres psql -U jobcopilot -c "SELECT state, published, count(*) FROM project_turn_runs WHERE state IN ('queued','running') GROUP BY state, published"
# 等压测结束再启动
rabbit_lab start rabbitmq
rabbit_lab exec -T rabbitmq-2 rabbitmqctl list_queues name type leader members online consumers
```

单机容器停机只覆盖进程与连接失效，无法证明跨主机容灾、磁盘损坏后恢复或网络分区下的表现。探针验证消息收发，不能替代业务幂等和计费验收。
