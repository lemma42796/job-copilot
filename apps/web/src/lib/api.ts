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
  if (init.body && !headers.has('Content-Type')) {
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

export type QuizMode = 'topic' | 'job' | 'auto';
export type QuizQuestionType = 'open_ended' | 'definition';

export type QuizSessionCreateInput = {
  query: string;
  mode: QuizMode;
  question_count: number;
  jd_ids?: number[] | null;
};

export type QuizQuestionPublic = {
  id: number;
  type: QuizQuestionType;
  prompt: string;
  evidence_chunk_ids: number[];
};

export type QuizQuestionReady = {
  order_index: number;
  question: QuizQuestionPublic;
};

export type QuizTypeMix = {
  open_ended: number;
  definition: number;
  rationale?: string;
};

export type QuizProgress = {
  phase: string;
  expanded_queries?: string[];
  candidate_count?: number;
  chunk_count?: number;
  model?: string;
  type_mix?: QuizTypeMix;
  order_index?: number;
};

export type QuizScores = {
  coverage: number;
  fidelity: number;
  depth: number;
  total: number;
};

export type QuizNullableScores = {
  coverage: number | null;
  fidelity: number | null;
  depth: number | null;
  total: number | null;
};

export type QuizEvidence = {
  coverage_evidence?: unknown;
  fidelity_evidence?: unknown;
  depth_evidence?: unknown;
};

export type QuizNextAction = 'ask_next' | 'remediate' | 'summarize' | 'finish';

export type QuizRemediationPrompt = {
  text?: string;
  triggered_by?: string;
  missing_scoring_point_ids?: string[];
  fabricated_claim_ids?: number[];
  missing_depth_dimensions?: string[];
  supporting_chunk_ids?: number[];
  unresolved_gaps?: unknown[];
};

export type QuizAnswerTurn = {
  round_index?: number;
  turn_type?: 'initial' | 'remediation' | string;
  text?: string;
  client_turn_id?: string | null;
  submitted_at?: string;
};

export type QuizCoachTurn = {
  round_index?: number;
  turn_type?: 'coach_question' | string;
  text?: string;
  client_turn_id?: string | null;
  submitted_at?: string;
  answered_at?: string;
  coach_message?: string | null;
};

export type QuizJudgeTurn = {
  round_index?: number;
  turn_type?: 'judge_feedback' | string;
  answer_turn_type?: 'initial' | 'remediation' | string | null;
  judged_at?: string;
  scores?: QuizScores;
  coach_message?: string | null;
  next_action?: QuizNextAction | string | null;
  triggered_by?: string | null;
  decision_reason?: string | null;
  exit_reason?: string | null;
  remediation_prompt?: QuizRemediationPrompt | null;
  unresolved_gaps?: unknown[];
};

export type QuizSessionSummaryGap = {
  type?: string;
  key?: string;
  label?: string;
  count?: number;
  examples?: string[];
};

export type QuizSessionQuestionSummary = {
  order_index?: number;
  question_id?: number;
  prompt?: string;
  scores?: QuizScores;
  round_count?: number;
  improved_by_remediation?: boolean;
  score_delta?: number;
  coverage_gaps?: unknown[];
  fabricated_claims?: string[];
  missing_depth_dimensions?: string[];
  coach_message?: string | null;
  status?: string;
};

export type QuizSessionSummary = {
  session_id?: number;
  query?: string;
  mode?: QuizMode | string;
  finished_at?: string;
  headline?: string;
  scores?: QuizScores;
  strengths?: string[];
  recurring_gaps?: QuizSessionSummaryGap[];
  remediation_wins?: string[];
  review_suggestions?: string[];
  question_summaries?: QuizSessionQuestionSummary[];
  context_pack?: Record<string, unknown>;
  markdown?: string;
};

export type QuizRemediationState = {
  last_decision?: QuizNextAction | string;
  triggered_by?: string;
  decision_reason?: string;
  exit_reason?: string | null;
  remediation_prompt?: QuizRemediationPrompt | null;
  unresolved_gaps?: unknown[];
};

export type QuizSessionQuestionDetail = {
  order_index: number;
  question: QuizQuestionPublic;
  user_answer: string | null;
  answer_turns?: QuizAnswerTurn[];
  judge_turns?: QuizJudgeTurn[];
  coach_turns?: QuizCoachTurn[];
  answer_submitted_at: string | null;
  judged: boolean;
  scores: QuizNullableScores | null;
  evidence: QuizEvidence | null;
  remediation_state?: QuizRemediationState | null;
  next_action?: QuizNextAction | string | null;
  remediation_prompt?: QuizRemediationPrompt | null;
  coach_message?: string | null;
  reference_answer?: string | null;
  scoring_points?: unknown[] | null;
};

export type QuizSessionDetail = {
  id: number;
  query: string;
  mode: QuizMode;
  jd_ids: number[] | null;
  status: 'in_progress' | 'submitted' | 'abandoned';
  agent_state?: Record<string, unknown> | null;
  started_at: string;
  submitted_at: string | null;
  abandoned_at: string | null;
  scores: QuizNullableScores | null;
  recall_md_path: string | null;
  summary?: QuizSessionSummary | null;
  questions: QuizSessionQuestionDetail[];
};

export type QuizSessionListItem = {
  id: number;
  query: string;
  mode: QuizMode;
  status: 'in_progress' | 'submitted' | 'abandoned';
  started_at: string;
  submitted_at: string | null;
  total_score: number | null;
  question_count: number;
};

export type QuizSessionListResponse = {
  items: QuizSessionListItem[];
  next_cursor: number | null;
  has_more: boolean;
};

export async function getQuizSession(
  sessionId: number,
  signal?: AbortSignal,
): Promise<QuizSessionDetail> {
  return jsonFetch<QuizSessionDetail>(`/api/quiz/sessions/${sessionId}`, { signal });
}

export async function listQuizSessions(
  opts: {
    status?: 'in_progress' | 'submitted' | 'abandoned';
    cursor?: number | null;
    limit?: number;
    signal?: AbortSignal;
  } = {},
): Promise<QuizSessionListResponse> {
  const params = new URLSearchParams();
  if (opts.status) params.set('status', opts.status);
  if (opts.cursor) params.set('cursor', String(opts.cursor));
  if (opts.limit) params.set('limit', String(opts.limit));
  const qs = params.toString();
  return jsonFetch<QuizSessionListResponse>(`/api/quiz/sessions${qs ? `?${qs}` : ''}`, {
    signal: opts.signal,
  });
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
