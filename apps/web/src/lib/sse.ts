import { ApiError } from './api';
import { readSseFrames } from './sse-frames.mjs';

export type SseFrame<TName extends string = string, TData = unknown> = {
  event: TName;
  data: TData;
};

export async function* streamSse<TFrame extends SseFrame>(
  input: RequestInfo,
  init: RequestInit = {},
): AsyncGenerator<TFrame, void, void> {
  const headers = new Headers(init.headers);
  if (!headers.has('Accept')) headers.set('Accept', 'text/event-stream');

  const res = await fetch(input, { ...init, headers, cache: 'no-store' });
  if (!res.ok) {
    const problem = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    throw new ApiError(res.status, problem);
  }
  if (!res.body) throw new Error('SSE response has no body');

  for await (const frame of readSseFrames(res.body)) {
    yield frame as TFrame;
  }
}
