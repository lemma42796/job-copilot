import type { components } from '@jobcopilot/schemas';

import { getToken, handleUnauthorized } from './auth';

const API_BASE_URL =
  (typeof window === 'undefined' ? process.env.INTERNAL_API_BASE_URL : undefined) ??
  process.env.NEXT_PUBLIC_API_BASE_URL ??
  (typeof window !== 'undefined'
    ? `${window.location.protocol}//${window.location.hostname}:8000`
    : 'http://127.0.0.1:8000');

/**
 * P0:所有业务请求都要带身份。生产走 `Authorization: Bearer <token>`;
 * 后端只在 `JOBCOPILOT_ENV=dev` 时才接受 `X-User-Id` 兜底,便于本地调试。
 */
const DEV_USER_ID = process.env.NEXT_PUBLIC_USER_ID ?? '1';

function authHeaders(extra?: HeadersInit): Headers {
  const headers = new Headers(extra);
  const token = getToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  else if (process.env.NEXT_PUBLIC_DEV_AUTH === 'true') {
    headers.set('X-User-Id', DEV_USER_ID);
  }
  return headers;
}

export { authHeaders };

export type HealthResponse = components['schemas']['HealthResponse'];
type Problem = {
  type?: string;
  title?: string;
  detail?: string;
  status?: number;
  code?: string;
};

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly problem: Problem,
  ) {
    super(problem.detail ?? problem.title ?? `HTTP ${status}`);
    this.name = 'ApiError';
  }
}

export async function jsonFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = authHeaders(init.headers);
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const res = await fetch(`${API_BASE_URL}${path}`, {
    cache: 'no-store',
    ...init,
    headers,
  });
  if (!res.ok) {
    const problem = (await res.json().catch(() => ({}))) as Problem;
    if (res.status === 401) handleUnauthorized();
    throw new ApiError(res.status, problem);
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return (await res.json()) as T;
}

export async function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  return jsonFetch<HealthResponse>('/v1/health', { signal });
}

export type AuthTokenResponse = {
  access_token: string;
  token_type: string;
  expires_at: string;
};

export type CurrentUser = {
  id: number;
  email: string;
  name: string | null;
  locale: string;
  created_at: string;
};

export type BalanceResponse = {
  user_id: number;
  balance_cny: string;
  frozen_cny: string;
  total_topup_cny: string;
  total_spent_cny: string;
};

export type SpendSummaryResponse = {
  total_spent_cny: string;
  items: { channel: string; feature: string; spent_cny: string; calls: number }[];
};

export async function register(input: {
  email: string;
  password: string;
  name?: string;
}): Promise<AuthTokenResponse> {
  return jsonFetch<AuthTokenResponse>('/api/auth/register', {
    method: 'POST',
    body: JSON.stringify(input),
  });
}

export async function login(input: {
  email: string;
  password: string;
}): Promise<AuthTokenResponse> {
  return jsonFetch<AuthTokenResponse>('/api/auth/login', {
    method: 'POST',
    body: JSON.stringify(input),
  });
}

export async function getCurrentUser(signal?: AbortSignal): Promise<CurrentUser> {
  return jsonFetch<CurrentUser>('/api/auth/me', { signal });
}

export async function getBalance(signal?: AbortSignal): Promise<BalanceResponse> {
  return jsonFetch<BalanceResponse>('/api/billing/balance', { signal });
}

/** 模拟充值 —— 没有接支付,只是往账本里记一笔 topup。 */
export async function topupBalance(amountCny: string): Promise<BalanceResponse> {
  return jsonFetch<BalanceResponse>('/api/billing/topup', {
    method: 'POST',
    body: JSON.stringify({ amount_cny: amountCny }),
  });
}

export async function getSpendSummary(
  signal?: AbortSignal,
): Promise<SpendSummaryResponse> {
  return jsonFetch<SpendSummaryResponse>('/api/billing/spend-summary', { signal });
}

export { API_BASE_URL };
