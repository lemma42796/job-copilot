// 压测脚本共用的辅助函数(P8)。
import http from 'k6/http';
import { check } from 'k6';

export const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';

export function api(path) {
  return `${BASE_URL}/api${path}`;
}

export function jsonHeaders(token) {
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

// 注册一个压测专用账号并返回 token。邮箱带 VU/迭代号,保证互不冲突。
export function registerUser(tag) {
  const email = `loadtest+${tag}-${__VU}-${Date.now()}@jobcopilot.local`;
  const res = http.post(
    api('/auth/register'),
    JSON.stringify({ email, password: 'LoadTest!2345', name: `lt-${tag}` }),
    { headers: jsonHeaders(), tags: { name: 'auth_register' } },
  );
  check(res, { 'register 201': (r) => r.status === 201 });
  if (res.status !== 201) return null;
  return { email, token: res.json('access_token') };
}
