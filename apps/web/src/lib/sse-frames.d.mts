export function readSseFrames(
  body: ReadableStream<Uint8Array>,
): AsyncGenerator<{ event: string; data: unknown }, void, void>;
