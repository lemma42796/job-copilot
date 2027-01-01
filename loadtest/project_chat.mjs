import { spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { Worker } from 'node:worker_threads';

import { readSseFrames } from '../apps/web/src/lib/sse-frames.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
let rabbitHA;
let composeArgs;

function selectStack() {
  const override = process.env.PROJECT_CHAT_RABBITMQ_HA;
  rabbitHA = override === undefined
    ? docker(['compose', 'config', '--services']).split(/\s+/).includes('rabbitmq-2')
    : override === '1';
  composeArgs = [
    'compose', '-p', rabbitHA ? 'jobcopilot-rabbit-ha-loadtest' : 'jobcopilot-project-chat-loadtest',
    '-f', 'docker-compose.yml', '-f', 'loadtest/project_chat.compose.yml',
    ...(rabbitHA ? ['-f', 'docker/rabbitmq.compose.yml'] : []),
  ];
}

const api = 'http://127.0.0.1:18000/api';
const web = 'http://localhost:13000';
const prefix = '[project-chat-loadtest]';
const fixtureFile = 'loadtest-queue.md';
const fixtureKeyword = 'queue-fixture-token';
const activeStates = new Set(['queued', 'running', 'pausing']);
const terminalStates = new Set(['succeeded', 'failed', 'paused', 'interrupted']);

const help = `用法：node loadtest/project_chat.mjs <up|run|probe|rabbit-bench|down> [参数]
  up      构建并启动独立 Compose 环境，执行 Alembic 迁移
          RabbitMQ 默认跟随主 Compose，指定 PROJECT_CHAT_RABBITMQ_HA=0 或 1 可单独对照
          副本数和并发继承主 Compose，使用相同的 JOBCOPILOT_API_REPLICAS、
          JOBCOPILOT_WORKER_REPLICAS、JOBCOPILOT_JOB_WORKER_CONCURRENCY 和
          JOBCOPILOT_LLM_MAX_CONCURRENCY。PROJECT_CHAT_STUB_LATENCY_S 默认 2 秒
  run     按固定到达率逐档压测，任一门槛触发即停止
          主机 CPU 或内存压力达到门槛时停止发压和专用 API、Worker
          --scenario notes          notes 查笔记（默认），direct 空项目直接回答
          --profile fixed           固定基准（默认），notes 可选 qwen 或 deepseek 回放实测样本
          --seconds 30              每档按固定速率持续发送的秒数
          --start-rate 16           起始速率（任务/秒）
          --rate-step 1             每档增加的任务/秒，省略时翻倍
          --max-rate 128            最高到达率，deepseek 默认 400，其余默认 128
          --expect-prefetch 450     核对 RabbitMQ 上每个项目对话消费者的 Prefetch
          --first-visible-ms 10000  首个可见 SSE 文本 P95 上限
          --completion-ms 30000     从实际提交到 SSE 成功终态的 P95 上限
          --max-queue-growth 5       最后一段相比中段允许增加的平均排队数
          --timeout-ms 60000        每条消息从计划发送时刻到 SSE 终态的超时
          --min-samples 100         每档所需的最少有效完成样本
          --max-failure-rate 0.01   失败、漏发及缺少证据的比例上限
          --max-lag-ms 100          负载发生器允许的最大发送迟到时间
          --max-in-flight 4096      负载发生器允许的最大在途任务数
  rabbit-bench  串行发布 1000 条探针消息，统计发布确认延迟与吞吐
  probe   创建独立浏览器探针账号并打印登录信息和测试消息
  down    清理专用环境和专用数据卷`;

const runDefaults = {
  seconds: 30,
  'start-rate': 16,
  'rate-step': null,
  'max-rate': 128,
  'expect-prefetch': null,
  'first-visible-ms': 10000,
  'completion-ms': 30000,
  'max-queue-growth': 5,
  'timeout-ms': 60000,
  'min-samples': 100,
  'max-failure-rate': 0.01,
  'max-lag-ms': 100,
  'max-in-flight': 4096,
};

function docker(args, { input, live = false, timeout = 30000, env = process.env } = {}) {
  const result = spawnSync('docker', args, {
    cwd: root, env, input, encoding: 'utf8', timeout,
    stdio: live ? 'inherit' : ['pipe', 'pipe', 'pipe'],
    maxBuffer: 16 * 1024 * 1024,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(result.stderr?.trim() || `Docker 命令退出，状态 ${result.status ?? result.signal}`);
  }
  return result.stdout?.trim();
}

function compose(args, options) {
  return docker([...composeArgs, ...args], options);
}

function sql(query, vars = {}) {
  const args = Object.entries(vars).flatMap(([name, value]) => ['-v', `${name}=${value}`]);
  return compose([
    'exec', '-T', 'postgres', 'psql', '-XAtq', '-U', 'jobcopilot', '-d', 'jobcopilot',
    '-v', 'ON_ERROR_STOP=1', ...args,
  ], { input: `SET statement_timeout = '20s';\n${query}` });
}

function startStack() {
  const env = { ...process.env, PROJECT_CHAT_LOCAL_AUTH_SECRET: randomUUID() + randomUUID() };
  if (rabbitHA) {
    env.JOBCOPILOT_RABBITMQ_USER = 'jobcopilot';
    env.JOBCOPILOT_RABBITMQ_PASSWORD = 'jobcopilot';
  }
  const live = { env, live: true, timeout: 900000 };
  compose(['up', '-d', '--wait', '--wait-timeout', '180', 'postgres', 'rabbitmq',
    ...(rabbitHA ? ['rabbitmq-2', 'rabbitmq-3'] : [])], live);
  compose(['build', 'api', 'worker'], live);
  compose(['run', '--rm', '--no-deps', '-w', '/app/apps/api', 'api', 'alembic', 'upgrade', 'head'], live);
  compose(['up', '-d', '--wait', '--wait-timeout', '180', 'nginx', 'api', 'worker'], live);
}

function stackSettings(model = 'qwen3.8-flash') {
  const settingsCode = `
import json
from jobcopilot_api.settings import settings

keys = """env llm_provider stub_project_chat_loadtest llm_cache_enabled llm_max_concurrency
          stub_latency_s stub_max_concurrency job_worker_concurrency job_queue_name rabbitmq_queue_type
          job_poll_interval_s job_sse_idle_timeout_s queue_high_watermark db_pool_size db_max_overflow""".split()
config = {key: getattr(settings, key) for key in keys}
config["quota"] = next(
    ({"group": name, **group.model_dump(exclude_none=True)}
     for name, group in settings.llm_quota_groups.items() if ${JSON.stringify(model)} in group.models),
    {"rpm": settings.llm_rpm, "tpm": settings.llm_tpm},
)
config["quota"]["warmup_s"] = settings.llm_warmup_seconds
config["quota"]["lease_s"] = settings.llm_quota_lease_seconds
print(json.dumps(config))
`;
  function readService(service) {
    const ids = compose(['ps', '-q', '--status', 'running', service]).split(/\s+/).filter(Boolean);
    if (!ids.length) throw new Error(`没有运行中的 ${service}，先执行 up`);
    return ids.map(id => {
      const settings = JSON.parse(docker(['exec', id, 'python', '-c', settingsCode]));
      if (settings.env !== 'test' || settings.llm_provider !== 'stub'
          || !settings.stub_project_chat_loadtest || settings.llm_cache_enabled) {
        throw new Error(`${service} ${id.slice(0, 12)} 未启用专用 stub 或仍启用模型缓存`);
      }
      return { container: id.slice(0, 12), ...settings };
    });
  }
  // Only compare capacity settings. Never emit the rendered environment or credentials.
  const base = JSON.parse(docker(['compose', 'config', '--format', 'json'])).services;
  function checkCapacity(service, instances, fields) {
    const expected = base[service];
    if (instances.length !== Number(expected.deploy.replicas)) {
      throw new Error(service + ' 副本数与主 Compose 不一致，请重建压测环境');
    }
    for (const field of fields) {
      const value = Number(expected.environment['JOBCOPILOT_' + field.toUpperCase()]);
      if (instances.some(instance => instance[field] !== value)) {
        throw new Error(service + ' ' + field + ' 与主 Compose 不一致，请重建压测环境');
      }
    }
  }
  const apis = readService('api');
  const common = ['llm_max_concurrency', 'db_pool_size', 'db_max_overflow'];
  checkCapacity('api', apis, [...common, 'queue_high_watermark']);
  if (compose(['port', 'nginx', '8000']) !== '127.0.0.1:18000') {
    throw new Error('专用 API 未监听 127.0.0.1:18000，请重新执行 up');
  }
  const workerInstances = readService('worker');
  checkCapacity('worker', workerInstances, [...common, 'job_worker_concurrency']);
  const workers = workerInstances.map(({ job_worker_concurrency, ...settings }) => ({
    ...settings, prefetch: job_worker_concurrency,
  }));
  if (new Set([...apis, ...workers].map(s => JSON.stringify(s.quota))).size !== 1) {
    throw new Error('API 和 Worker 的模型配额配置不一致');
  }
  const settings = workers.map(({ container, ...config }) => config);
  if (new Set(settings.map(config => JSON.stringify(config))).size !== 1) {
    throw new Error('Worker 参数不一致，请重新启动压测环境');
  }
  const migration = sql(`SELECT version_num FROM alembic_version
    WHERE EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='project_turn_runs'::regclass
      AND attname='preview' AND NOT attisdropped);`);
  if (!migration) throw new Error('数据库缺少项目对话 SSE 迁移，请先执行 up');
  const taskSlots = workers.reduce((sum, w) => sum + w.prefetch, 0);
  const modelSlots = workers.reduce((sum, w) => sum + Math.min(w.prefetch, w.llm_max_concurrency), 0);
  const activeLimit = Math.min(...apis.map(a => a.queue_high_watermark));
  if (workers.some(w => w.stub_max_concurrency < Math.min(w.prefetch, w.llm_max_concurrency))) {
    throw new Error('模拟模型并发低于 Worker 可用并发，请核对 JOBCOPILOT_STUB_MAX_CONCURRENCY');
  }
  return { migration, task_slots: taskSlots, worker_model_slots: modelSlots, active_limit: activeLimit,
    api: apis[0], api_count: apis.length, worker_count: workers.length, worker: settings[0] };
}

function brokerPrefetch(stack, expectedPrefetch) {
  const queue = `${stack.worker.job_queue_name}.project-chat`;
  const consumers = JSON.parse(compose([
    'exec', '-T', 'rabbitmq', 'rabbitmqctl', '--formatter', 'json', 'list_consumers',
    'queue_name', 'prefetch_count', 'active',
  ])).filter(consumer => consumer.queue_name === queue && consumer.active);
  const prefetch = expectedPrefetch ?? stack.worker.prefetch;
  if (consumers.length !== stack.worker_count || consumers.some(consumer => consumer.prefetch_count !== prefetch)) {
    const actual = consumers.map(consumer => consumer.prefetch_count).join(', ') || '无活跃消费者';
    throw new Error(`${queue} 预期 ${stack.worker_count} 个消费者且 Prefetch 均为 ${prefetch}，实测 ${actual}`);
  }
  return { queue, active_consumers: consumers.length, prefetch_per_consumer: prefetch };
}

async function createFixture(signal = new AbortController().signal, scenario = scenarios.notes) {
  const tag = randomUUID();
  const email = `loadtest+${tag}@jobcopilot.local`;
  const password = randomUUID();
  async function post(route, payload, token) {
    const headers = { 'Content-Type': 'application/json' };
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await fetch(api + route, {
      method: 'POST', headers, body: JSON.stringify(payload),
      signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]), redirect: 'error',
    });
    if (response.status !== 201) {
      await response.body?.cancel();
      throw new Error(`准备测试数据失败，POST ${route} 返回 ${response.status}`);
    }
    return response.json();
  }
  const { access_token: token } = await post('/auth/register', { email, password, name: '项目对话压测' });
  const { id: project } = await post('/projects', { name: `项目对话压测 ${tag.slice(0, 8)}` }, token);
  if (scenario.document) await post(`/projects/${project}/documents`, scenario.document, token);
  else if (scenario === scenarios.notes) await post(`/projects/${project}/documents`, {
    name: fixtureFile, content: `# 队列\n\n${fixtureKeyword}：消息由 Worker 消费，执行进度通过 SSE 返回。\n`,
  }, token);
  return { email, password, token, project, scenario };
}

function prepareSessions(project, count) {
  // 空会话 API 会复用现有草稿。批量准备独立会话，定时窗口只提交消息和订阅 SSE。
  const ids = sql(`INSERT INTO project_sessions(project_id,title)
    SELECT :project, '压测会话' FROM generate_series(1, :count) RETURNING id;`, { project, count })
    .split(/\s+/).map(Number).sort((a, b) => a - b);
  if (ids.length !== count || ids.some(id => !Number.isSafeInteger(id) || id < 1)) {
    throw new Error('独立会话准备失败');
  }
  return ids;
}

const scenarios = {
  notes: {
    message: `${prefix} 请从测试笔记解释队列流程。`,
    tools: ['list_files', 'read_section', 'search_notes'],
  },
  direct: {
    message: `${prefix} [direct] 请直接解释队列的作用。`,
    tools: [],
  },
};

function workload({ scenario, profile }) {
  if (profile === 'fixed') return scenarios[scenario];
  const data = JSON.parse(readFileSync(new URL(
    '../apps/api/src/jobcopilot_api/llm/providers/project_chat_samples.json', import.meta.url), 'utf8'));
  return { ...data[profile], profile, document: data.document, message: data.message };
}

function expectations(scenario) {
  const fixed = [...(scenario.tools ?? []).map(name => ({ tools: [{ name }] })), { tools: [] }];
  return (scenario.samples ?? [{ calls: fixed }]).map(({ calls }) => ({
    steps: calls.flatMap(call => ['AssistantMessage', ...call.tools.flatMap(({ name }) => [`start:${name}`, name])]),
    count: calls.length,
    usage: scenario.samples && calls.map(c => [c.tokens_in, c.cached_tokens, c.tokens_out]),
  }));
}

function auditStage(project, sessions, scenario) {
  const expected = expectations(scenario);
  const rows = JSON.parse(sql(`
WITH scheduled AS (
  -- 按预建会话分配样本，漏发和提交失败都不能改变后续任务的序号。
  SELECT id, :'expected'::jsonb -> (((row_number() OVER (ORDER BY id) - 1) % :cycle)::int) AS sample
  FROM project_sessions WHERE project_id=:project AND id BETWEEN :first AND :last
), runs AS (
  SELECT r.*, s.sample FROM project_turn_runs r JOIN scheduled s ON s.id=r.session_id
), observed AS (
  SELECT e.run_id, jsonb_agg(
    CASE WHEN e.kind='model_result' THEN e.data->>'schema'
         WHEN e.kind='tool_started' THEN 'start:' || (e.data->>'tool')
         ELSE e.data->>'tool' END ORDER BY e.id
  ) FILTER (WHERE e.kind IN ('model_result','tool_started','tool_result')) AS steps,
  min(e.created_at) FILTER (WHERE e.kind='queued') AS queued_at,
  min(e.created_at) FILTER (WHERE e.kind='running') AS started_at,
  count(*) FILTER (WHERE e.kind='running') AS claims,
  count(*) FILTER (WHERE e.kind='assistant_message') AS replies,
  min(e.created_at) FILTER (WHERE e.kind IN ('succeeded','failed','paused','interrupted')) AS terminal_at
  FROM project_session_events e JOIN runs r ON r.id=e.run_id
  WHERE e.kind IN ('model_result','tool_started','tool_result','queued','running','assistant_message',
                   'succeeded','failed','paused','interrupted')
  GROUP BY e.run_id
), calls AS (
  SELECT trace_id, count(*) AS total, count(*) FILTER (WHERE success AND NOT cached AND l.model=:'model') AS uncached,
    jsonb_agg(jsonb_build_array(l.tokens_in,l.cached_tokens,l.tokens_out) ORDER BY l.id) AS usage,
    count(*) FILTER (WHERE (l.billing_status='charged' AND l.cost_cny>0 AND b.amount_cny=-l.cost_cny)
      OR (l.billing_status='released' AND l.cost_cny=0 AND b.id IS NULL)) AS settled
  FROM llm_calls l LEFT JOIN balance_transactions b ON b.llm_call_id=l.id
  WHERE l.related_entity='project' AND l.related_id=:project AND l.feature='project_chat'
  GROUP BY trace_id
)
SELECT coalesce(json_agg(json_build_object(
  'session', r.session_id, 'state', r.state,
  'queued_at_ms', extract(epoch FROM o.queued_at) * 1000,
  'started_at_ms', extract(epoch FROM o.started_at) * 1000,
  'queue_exit_at_ms', extract(epoch FROM least(o.started_at, o.terminal_at)) * 1000,
  'verified', coalesce(r.published AND r.state='succeeded'
    AND o.steps=(r.sample->'steps') AND c.total=(r.sample->>'count')::int
    AND (r.sample->'usage' IS NULL OR c.usage=(r.sample->'usage'))
    AND o.started_at >= o.queued_at
    AND o.claims=1 AND o.replies=1 AND c.uncached=c.total AND c.settled=c.total, false)
)), '[]'::json)
FROM runs r LEFT JOIN observed o ON o.run_id=r.id
LEFT JOIN calls c ON c.trace_id=replace(r.turn_id::text, '-', '');`, {
    project, first: sessions[0], last: sessions.at(-1), model: scenario.model ?? 'qwen3.8-flash',
    expected: JSON.stringify(expected), cycle: expected.length,
  }));
  return new Map(rows.map(row => [row.session, row]));
}

async function sampleTurn({ project, token, scenario }, session, scheduled, timeout, index, resourceSignal) {
  const deadline = scheduled + timeout;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), Math.max(0, deadline - performance.now()));
  const path = `${api}/projects/${project}/sessions/${session}/turns`;
  const request = { signal: AbortSignal.any([controller.signal, resourceSignal]), redirect: 'error' };
  const headers = { Authorization: `Bearer ${token}` };
  const submittedAt = performance.now();
  const sample = { session, submittedAt, lag: submittedAt - scheduled };
  let phase = 'submit';
  try {
    const submitted = await fetch(path, {
      ...request, method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        content: scenario.samples
          ? `${prefix} [replay] ${scenario.profile} ${index % scenario.samples.length} ${scenario.message} 样本 ${index}`
          : `${scenario.message} 样本 ${index}`,
        model: scenario.model ?? 'qwen3.8-flash', turn_id: randomUUID(), reasoning_effort: scenario.effort ?? 'medium',
      }),
    });
    if (performance.now() >= deadline) return { ...sample, outcome: 'timeout_submit' };
    sample.status = submitted.status;
    if (submitted.status !== 202) {
      return { ...sample, outcome: 'submit_rejected' };
    }
    sample.accepted = true;
    const run = await submitted.json();
    phase = 'sse';
    const stream = await fetch(`${path}/${run.id}/stream`, {
      ...request, headers: { ...headers, Accept: 'text/event-stream' }, cache: 'no-store',
    });
    if (performance.now() >= deadline) return { ...sample, outcome: 'timeout_sse' };
    sample.status = stream.status;
    if (!stream.ok) return { ...sample, outcome: 'sse_rejected' };
    if (!stream.body || !stream.headers.get('content-type')?.startsWith('text/event-stream')) {
      return { ...sample, outcome: 'invalid_sse' };
    }
    for await (const { event, data } of readSseFrames(stream.body)) {
      const now = performance.now();
      if (now >= deadline) return { ...sample, outcome: 'timeout_sse' };
      if (event !== 'turn') continue;
      if (typeof data !== 'object' || data === null
          || (!activeStates.has(data.state) && !terminalStates.has(data.state))) {
        return { ...sample, outcome: 'invalid_sse' };
      }
      const latency = now - scheduled;
      if (data.state === 'running' || data.state === 'pausing') {
        if (typeof data.reply === 'string' && data.reply.trim()) sample.body ??= latency;
        if (sample.body !== undefined || (typeof data.summary === 'string' && data.summary.trim())) {
          sample.visible ??= latency;
        }
      }
      if (!terminalStates.has(data.state)) continue;
      if (data.state !== 'succeeded') return { ...sample, outcome: `turn_${data.state}` };
      sample.completed = now;
      return { ...sample, outcome: sample.body === undefined ? 'missing_body_sse' : 'completed' };
    }
    return { ...sample, outcome: performance.now() >= deadline ? 'timeout_sse' : 'sse_ended_before_terminal' };
  } catch {
    const timeout = controller.signal.aborted || performance.now() >= deadline;
    return { ...sample, outcome: timeout ? `timeout_${phase}` : `transport_${phase}` };
  } finally {
    clearTimeout(timer);
    controller.abort(); // 终态即释放连接，拒绝响应也不占用连接。
  }
}

function percentile(samples, readValue) {
  const available = samples.map(readValue).filter(Number.isFinite).sort((a, b) => a - b);
  // 缺测样本排在最后，P95 落到缺测样本时返回 null。
  const value = available[Math.ceil(samples.length * 0.95) - 1];
  return { observed: available.length, p95_ms: value === undefined ? null : Number(value.toFixed(2)) };
}

function queueBacklog(queued, duration) {
  if (!queued.length) return null;
  const changes = new Map();
  for (const row of queued) {
    const entered = row.queued_at_ms;
    const exited = row.queue_exit_at_ms;
    changes.set(entered, (changes.get(entered) ?? 0) + 1);
    if (exited !== null && exited >= entered) {
      changes.set(exited, (changes.get(exited) ?? 0) - 1);
    }
  }
  const timeline = [...changes.entries()].sort(([left], [right]) => left - right);
  // 三段都用数据库时间。队列深度按持续时间加权，避免短暂峰值左右趋势。
  const start = timeline[0][0];
  const period = duration / 3;
  let previous = start;
  let depth = 0;
  let peak = 0;
  let index = 0;
  const averages = [];
  for (let part = 1; part <= 3; part++) {
    const until = start + part * period;
    let area = 0;
    while (index < timeline.length && timeline[index][0] < until) {
      const [time, change] = timeline[index++];
      area += depth * (time - previous);
      depth += change;
      peak = Math.max(peak, depth);
      previous = time;
    }
    area += depth * (until - previous);
    previous = until;
    averages.push(area / period);
  }
  return {
    peak_queued: peak,
    queued_at_window_end: depth,
    average_queued_by_third: averages.map(value => Number(value.toFixed(2))),
    late_growth: Number((averages[2] - averages[1]).toFixed(2)),
  };
}

async function runStage(rate, options, fixture, signal) {
  const duration = options.seconds * 1000;
  signal.throwIfAborted();
  const sessions = prepareSessions(fixture.project, rate * options.seconds);
  // 让资源监控线程在准备完成后有机会传递停止信号。
  await sleep(0, undefined, { signal });
  const inFlight = new Set();
  const samples = new Array(sessions.length);
  report('stage_start', { target_msg_per_second: rate, started_at: new Date().toISOString() });
  const start = performance.now();
  const arrivalEnd = start + duration;
  const lastThirdStart = arrivalEnd - duration / 3;
  let peakInFlight = 0;
  for (const [index, session] of sessions.entries()) {
    const scheduled = start + index * 1000 / rate;
    for (let remaining = scheduled - performance.now(); remaining > 0; remaining = scheduled - performance.now()) {
      await sleep(remaining, undefined, { signal });
    }
    signal.throwIfAborted();
    const lag = performance.now() - scheduled;
    const late = lag > options['max-lag-ms'] || lag >= options['timeout-ms'];
    if (late || inFlight.size >= options['max-in-flight']) {
      const outcome = late ? 'generator_late' : 'generator_in_flight_limit';
      samples[index] = { outcome, session, lag };
      continue;
    }
    const pending = sampleTurn(fixture, session, scheduled, options['timeout-ms'], index, signal)
      .then(sample => { samples[index] = sample; })
      .finally(() => { inFlight.delete(pending); });
    inFlight.add(pending);
    peakInFlight = Math.max(peakInFlight, inFlight.size);
  }
  await Promise.all(inFlight);
  signal.throwIfAborted();
  const end = Math.max(performance.now(), arrivalEnd);
  let audit = new Map();
  let auditError = null;
  try {
    audit = auditStage(fixture.project, sessions, fixture.scenario);
  } catch (error) {
    auditError = error.message;
  }
  let submittedInWindow = 0;
  let successfulInWindow = 0;
  let successfulInLastThird = 0;
  const failures = {};
  const rejectionStatuses = {};
  for (const sample of samples) {
    const observed = audit.get(sample.session);
    if (sample.submittedAt !== undefined && sample.submittedAt < arrivalEnd) submittedInWindow++;
    if (sample.outcome === 'completed' && !observed?.verified) {
      sample.outcome = auditError ? 'workflow_audit_unavailable' : 'missing_workflow_evidence';
    }
    if (sample.outcome === 'completed') {
      if (sample.completed < arrivalEnd) {
        successfulInWindow++;
        if (sample.completed >= lastThirdStart) successfulInLastThird++;
      }
      continue;
    }
    failures[sample.outcome] = (failures[sample.outcome] ?? 0) + 1;
    if (sample.outcome.endsWith('_rejected')) {
      const key = `${sample.outcome}:${sample.status}`;
      rejectionStatuses[key] = (rejectionStatuses[key] ?? 0) + 1;
    }
  }
  const failureCount = Object.values(failures).reduce((total, count) => total + count, 0);
  const firstVisible = percentile(samples, sample => sample.visible);
  const completion = percentile(samples, sample => sample.outcome === 'completed'
    ? sample.completed - sample.submittedAt : undefined);
  const queued = [...audit.values()].filter(row => row.queued_at_ms !== null);
  const queueWait = percentile(queued, row => row.started_at_ms === null
    ? undefined : row.started_at_ms - row.queued_at_ms);
  const backlog = queueBacklog(queued, duration);
  const failureRate = failureCount / samples.length;
  const valid = samples.length - failureCount;
  const stillActive = auditError ? null : [...audit.values()].filter(row => activeStates.has(row.state)).length;
  const stopReasons = [];
  if (auditError) stopReasons.push('workflow_audit_unavailable');
  if (firstVisible.p95_ms === null || firstVisible.p95_ms >= options['first-visible-ms']) stopReasons.push('first_visible_p95');
  if (completion.p95_ms === null || completion.p95_ms >= options['completion-ms']) stopReasons.push('completion_p95');
  if (backlog && backlog.late_growth > options['max-queue-growth']) stopReasons.push('queue_backlog_growth');
  if (failureRate > options['max-failure-rate']) stopReasons.push('failure_rate');
  if (valid < options['min-samples']) stopReasons.push('insufficient_valid_samples');
  if (stillActive) stopReasons.push('unfinished_server_turns');
  return {
    target_msg_per_second: rate,
    scheduled: samples.length,
    attempted: samples.length - (failures.generator_late ?? 0) - (failures.generator_in_flight_limit ?? 0),
    accepted: samples.filter(sample => sample.accepted).length,
    valid,
    submitted_msg_per_second_in_arrival_window: Number((submittedInWindow / options.seconds).toFixed(2)),
    successful_msg_per_second_in_arrival_window: Number((successfulInWindow / options.seconds).toFixed(2)),
    successful_msg_per_second_in_last_third: Number((successfulInLastThird / (options.seconds / 3)).toFixed(2)),
    drain_seconds: Number(((end - arrivalEnd) / 1000).toFixed(2)),
    failure_count: failureCount,
    failure_rate: failureRate,
    failures,
    failure_rates: Object.fromEntries(Object.entries(failures)
      .map(([reason, count]) => [reason, count / samples.length])),
    rejection_statuses: rejectionStatuses,
    first_visible_sse: firstVisible,
    first_visible_sse_after_submit: percentile(samples, sample => sample.visible === undefined
      ? undefined : sample.visible - sample.lag),
    first_body_sse: percentile(samples, sample => sample.body),
    completion_sse_after_submit: completion,
    queue_wait: queueWait,
    queue_backlog: backlog,
    peak_in_flight_tasks: peakInFlight,
    generator_lag: percentile(samples, sample => sample.lag),
    ...(auditError ? { workflow_audit_error: auditError } : { still_active_on_server: stillActive }),
    passed: stopReasons.length === 0,
    stop_reasons: stopReasons,
  };
}

function report(record, data) {
  console.log(JSON.stringify({ record, ...data }));
}

function reportStop(lastPassing, result) {
  report('stop', {
    last_passing_msg_per_second: lastPassing?.target_msg_per_second ?? null,
    last_passing_successful_msg_per_second_in_last_third:
      lastPassing?.successful_msg_per_second_in_last_third ?? null,
    ...result,
  });
}

function recordResourcePeak(peaks, sample) {
  if (sample.host_cpu_percent !== null) {
    peaks.peak_host_cpu_percent = Math.max(peaks.peak_host_cpu_percent ?? 0, Math.round(sample.host_cpu_percent));
  }
  const dockerMemory = Math.round(sample.docker_available_memory_percent);
  peaks.min_docker_available_memory_percent = Math.min(peaks.min_docker_available_memory_percent ?? 100, dockerMemory);
  if (sample.host_memory_pressure !== undefined) peaks.host_memory_pressure = sample.host_memory_pressure;
  if (sample.host_available_memory_percent !== undefined) {
    const hostMemory = Math.round(sample.host_available_memory_percent);
    peaks.min_host_available_memory_percent = Math.min(peaks.min_host_available_memory_percent ?? 100, hostMemory);
  }
}

async function run(options) {
  const scenario = workload(options);
  const stack = stackSettings(scenario.model);
  const broker = brokerPrefetch(stack, options['expect-prefetch']);
  const active = sql(`SELECT count(*) FROM project_turn_runs WHERE state IN ('queued','running','pausing');`);
  if (Number(active)) throw new Error(`环境有 ${active} 个未结束的 Agent 任务，等待清空后再开始`);
  const guard = new Worker(new URL('./project_chat_resources.mjs', import.meta.url), { workerData: { root, composeArgs } });
  const controller = new AbortController();
  const { signal } = controller;
  let resourceStop;
  let shuttingDown = false;
  let resourcePeaks = {};
  const guardExited = new Promise(resolve => guard.once('exit', code => {
    if (!shuttingDown) controller.abort(new Error(`资源保护线程退出，状态 ${code}`));
    resolve();
  }));
  guard.on('error', error => controller.abort(error));
  guard.on('message', ({ record, ...data }) => {
    if (record === 'resource_sample') {
      recordResourcePeak(resourcePeaks, data);
      return;
    }
    if (record === 'resource_limit') {
      resourceStop = data.reason;
      controller.abort(new Error(data.error ?? data.reason));
    }
    if (record === 'resource_cleanup' && !data.stopped_api_and_workers) process.exitCode = 1;
    report(record, data);
  });
  let lastPassing = null;
  let currentRate = null;
  try {
    await once(guard, 'message', { signal });
    signal.throwIfAborted();
    const fixture = await createFixture(signal, scenario);
    report('benchmark_setup', {
      project: fixture.project, stack, broker, options,
      assumptions: '首字门槛从计划发送计时，完整任务耗时从实际提交计时。排队从数据库写入待执行记录到 Worker 开始执行，待执行任务数从首条登记起按发压时长分三段统计。',
      scenario: options.scenario,
      message: fixture.scenario.message,
      tools: fixture.scenario.tools,
      model: scenario.model ?? 'qwen3.8-flash', reasoning_effort: scenario.effort ?? 'medium',
      expected_model_requests_per_task: scenario.samples
        ? scenario.samples.reduce((sum, sample) => sum + sample.calls.length, 0) / scenario.samples.length
        : scenario.tools.length + 1,
      replay_cycle: scenario.samples?.map(sample => sample.calls),
    });
    const step = options['rate-step'];
    for (let rate = options['start-rate']; ; rate = Math.min(step ? rate + step : rate * 2, options['max-rate'])) {
      currentRate = rate;
      resourcePeaks = {};
      const result = await runStage(rate, options, fixture, signal);
      await sleep(0, undefined, { signal });
      report('stage', { ...result, resources: resourcePeaks });
      if (result.passed) lastPassing = result;
      if (!result.passed || rate === options['max-rate']) {
        reportStop(lastPassing, {
          reason: result.passed ? 'rate_cap_reached' : 'threshold_triggered',
          last_tested_msg_per_second: rate,
          triggering_msg_per_second: result.passed ? null : rate,
          stop_reasons: result.stop_reasons,
        });
        return;
      }
    }
  } catch (error) {
    if (!signal.aborted) throw error;
    if (resourceStop) {
      await guardExited;
    } else {
      compose(['stop', '--timeout', '2', 'nginx', 'api', 'worker'], { timeout: 15000 });
      console.error(signal.reason.message);
      process.exitCode = 1;
    }
    reportStop(lastPassing, {
      reason: 'resource_guard_triggered',
      triggering_msg_per_second: currentRate,
      stop_reasons: [resourceStop ?? 'resource_guard_unavailable'],
    });
  } finally {
    shuttingDown = true;
    await guard.terminate();
  }
}

async function main() {
  const { values, positionals } = parseArgs({
    allowPositionals: true,
    options: {
      help: { type: 'boolean', short: 'h' },
      scenario: { type: 'string' },
      profile: { type: 'string' },
      ...Object.fromEntries(Object.keys(runDefaults).map(key => [key, { type: 'string' }])),
    },
  });
  if (values.help || !positionals.length) return console.log(help);
  const [command, ...extra] = positionals;
  if (extra.length || !['up', 'run', 'probe', 'rabbit-bench', 'down'].includes(command)
      || (command !== 'run' && Object.keys(values).length)) {
    throw new Error('参数无效，使用 --help 查看用法');
  }
  selectStack();
  if (command === 'up') return startStack();
  if (command === 'down') return compose(['down', '--volumes'], { live: true, timeout: 120000 });
  if (command === 'rabbit-bench') {
    const input = readFileSync(new URL('./rabbitmq_probe.py', import.meta.url));
    return console.log(compose(['exec', '-T', 'api', 'python', '-u', '-', 'bench'], { input, timeout: 120000 }));
  }
  if (command === 'probe') {
    stackSettings();
    const { email, password, project } = await createFixture();
    const next = encodeURIComponent(`/?project=${project}&session=new`);
    return report('browser_probe', {
      login_url: `${web}/login?manual=1&next=${next}`,
      email, password, message: scenarios.notes.message,
    });
  }
  const { scenario = 'notes', profile = 'fixed', ...numeric } = values;
  if (!Object.hasOwn(scenarios, scenario)) throw new Error('--scenario 仅支持 notes 或 direct');
  if (!['fixed', 'qwen', 'deepseek'].includes(profile) || (scenario === 'direct' && profile !== 'fixed')) {
    throw new Error('--profile 仅支持 fixed、qwen、deepseek，direct 只支持 fixed');
  }
  const options = { ...runDefaults, scenario, profile };
  if (profile === 'deepseek') options['max-rate'] = 400;
  for (const [key, input] of Object.entries(numeric)) {
    const value = Number(input);
    const min = key === 'max-queue-growth' ? 0 : 1;
    if (key === 'max-failure-rate' ? !(value >= 0 && value < 1) : !Number.isSafeInteger(value) || value < min) {
      throw new Error(`--${key} 参数无效`);
    }
    options[key] = value;
  }
  if (options['max-rate'] < options['start-rate'] || options['max-rate'] * options.seconds > 50000
      || options['timeout-ms'] > 300000 || options['min-samples'] > options['start-rate'] * options.seconds) {
    throw new Error('最高速率不能低于起始速率，每档最多 50000 个任务，请求超时最多 300000 ms，最少样本须能在首档取得');
  }
  await run(options);
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
