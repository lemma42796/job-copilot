import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { setTimeout as sleep } from 'node:timers/promises';

const origin = 'http://127.0.0.1:18080';
const signal = AbortSignal.timeout(120_000);
const headers = { 'Content-Type': 'application/json' };
async function request(path, body) {
  const response = await fetch(origin + path, {
    method: body === undefined ? 'GET' : 'POST',
    body: JSON.stringify(body),
    headers,
    redirect: 'error',
    signal,
  });
  if (!response.ok) throw new Error(`${path} HTTP ${response.status}`);
  return response.json();
}

assert.equal((await request('/v1/health')).env, 'test', '仅允许测试环境');
const user = await request('/api/auth/register', {
  email: `k8s+${randomUUID()}@jobcopilot.local`, password: randomUUID(), name: 'K8s 验收',
});
headers.Authorization = `Bearer ${user.access_token}`;
const { id } = await request('/api/projects', { name: 'K8s 验收' });
const project = `/api/projects/${id}`;
const name = 'loadtest-queue.md';
const doc = await request(project + '/documents', {
  name, content: '# 队列\n\nqueue-fixture-token：消息由 Worker 消费，执行进度通过 SSE 返回。\n',
});
await request(project + '/search', { name, query: '队列' });
for (;;) {
  const { index_state } = await request(`${project}/documents/${doc.id}/index`);
  if (index_state === 'ready') break;
  assert.equal(index_state, 'building');
  await sleep(1000);
}
console.log(`项目 ${id}，文档 ${doc.id} 索引已就绪`);
const session = await request(project + '/sessions', null);
const turns = `${project}/sessions/${session.id}/turns`;
const run = await request(turns, {
  content: '[project-chat-loadtest] 请从测试笔记解释队列流程。',
  turn_id: randomUUID(), mode: 'auto', reasoning_effort: 'medium',
});
console.log(`正在订阅对话 ${run.id}`);
const stream = await fetch(`${origin}${turns}/${run.id}/stream`, {
  headers: { ...headers, Accept: 'text/event-stream' }, signal, redirect: 'error',
});
assert.equal(stream.status, 200);
assert.match(stream.headers.get('content-type') ?? '', /^text\/event-stream/);
assert.match(await stream.text(), /^data:/m);
const latest = await request(turns + '/latest');
assert.equal(latest.id, run.id);
assert.equal(latest.state, 'succeeded', latest.error ?? '对话未成功');
console.log('收到 SSE 事件，对话已成功');
