'use client';

import { useEffect, useRef, useState } from 'react';
import { ArrowUp, Check, CircleAlert, FileUp, LoaderCircle, Mic, Paperclip, Play, Square, X } from 'lucide-react';
import { ModelPicker, turnSelection, type Picker } from './model-picker';
import { API_BASE_URL, authHeaders, jsonFetch } from '@/lib/api';
import { streamSse, type SseFrame } from '@/lib/sse';
import type { components } from '@jobcopilot/schemas';

type SessionView = components['schemas']['SessionView'];
type Run = components['schemas']['RunStatus'];
type SessionEvent = components['schemas']['SessionEvent'];
export type SessionItem = components['schemas']['SessionItem'];
type TurnOutput = { summary: string; reply: string };
type ToolStatus = { tool?: string | null; tool_state?: 'running' | 'completed' | 'failed' | 'indexing' | null };
type TurnPosition = { lease: string; seq: number; message_id: string };
type TurnFrame = SseFrame<'turn', Pick<Run, 'state' | 'error'> &
  Partial<TurnOutput & TurnPosition> & ToolStatus & { append?: boolean }>;
type TurnPreview = TurnOutput & TurnPosition & ToolStatus & { id: number };
type Attachment = { uri: string; bytes: number; name: string };
const NO_ATTACHMENTS: Attachment[] = [];
const imageTypes = ['image/png', 'image/jpeg', 'image/webp'];
const megabyte = 1024 * 1024;

const chatActions = [
  { label: '简历分析', content: '请帮我分析简历。如果还没有简历，可以先告诉我怎么准备。' },
  { label: '备考咨询', content: '请帮我梳理面试备考的重点。' },
  { label: '制定复习计划', content: '请帮我制定或更新复习计划。' },
] as const;

const composerAction = 'flex h-10 shrink-0 items-center justify-center rounded-full bg-accent text-white enabled:hover:bg-accent-hover disabled:opacity-40';

const statusLabels: Record<Run['state'], string> = {
  queued: '等待执行…',
  running: '正在生成回复…',
  pausing: '正在保存当前步骤…',
  paused: '已暂停。点「继续」恢复原任务，发送新消息将结束本轮。',
  interrupted: '本轮中断。点「继续」恢复原任务，发送新消息将结束本轮。',
  succeeded: '',
  failed: '本轮执行失败。',
};

const toolLabels = new Map([
  ['read_resume', '读取简历'],
  ['read_jd', '读取岗位说明'],
  ['read_section', '读取项目资料'],
  ['list_files', '查看文件列表'],
  ['search_notes', '检索项目资料'],
  ['rag_search', '混合检索项目资料'],
  ['web_search', '联网查阅公开资料'],
  ['edits', '暂存文档修改'],
  ['save_jobs', '暂存岗位信息'],
]);

function ToolActivity({ tool, tool_state: state }: ToolStatus) {
  const label = tool && toolLabels.get(tool);
  if (!label || !state) return null;
  if (state === 'indexing') return <p role="status" className="text-sm text-muted">资料索引尚未就绪，本次语义检索未完成</p>;
  const Icon = state === 'running' ? LoaderCircle : state === 'failed' ? CircleAlert : Check;
  return <p role="status" className={'flex items-center gap-2 text-sm ' + (state === 'failed' ? 'text-danger' : 'text-muted')}>
    <Icon aria-hidden size={15} className={state === 'running' ? 'motion-safe:animate-spin' : undefined} />
    {state === 'running' ? '正在' + label : label + (state === 'failed' ? '失败' : '完成')}
  </p>;
}

function advanceText(shown: string, target: string, elapsed: number) {
  if (!target.startsWith(shown)) shown = '';
  const remaining = target.length - shown.length;
  // Show the first phrase immediately. Drain large bursts and background-tab backlog.
  if (remaining > 160 || elapsed >= 300) return target;
  const count = shown ? Math.ceil(elapsed * Math.max(0.05, remaining / 180)) : 8;
  let end = shown.length + count;
  if (end >= target.length) return target;
  if (/[\uD800-\uDBFF]/.test(target.charAt(end - 1))) end++;
  return target.slice(0, end);
}

// The SSE cursor always tracks the full received text, independent of animation.
function useSmoothPreview(target?: TurnPreview) {
  const [visible, setVisible] = useState<TurnPreview>();
  const last = useRef<TurnPreview | undefined>(undefined);
  useEffect(() => {
    if (!target) {
      last.current = undefined;
      setVisible(undefined);
      return;
    }
    const output = target;
    let tick = performance.now();
    let frame: number;
    function draw(now: number) {
      const prev = last.current;
      const same = prev?.lease === output.lease && prev.id === output.id;
      const elapsed = Math.max(0, now - tick);
      const summary = advanceText(same ? prev.summary : '', output.summary, elapsed);
      const reply = advanceText(same ? prev.reply : '', output.reply, elapsed);
      if (!same || summary !== prev.summary || reply !== prev.reply) {
        tick = now;
        last.current = { ...output, summary, reply };
        setVisible(last.current);
      }
      if (summary !== output.summary || reply !== output.reply) frame = requestAnimationFrame(draw);
    }
    draw(tick);
    return () => cancelAnimationFrame(frame);
  }, [target]);
  if (!target) return undefined;
  const same = visible?.lease === target.lease && visible.id === target.id;
  return {
    ...target,
    summary: same && target.summary.startsWith(visible.summary) ? visible.summary : '',
    reply: same && target.reply.startsWith(visible.reply) ? visible.reply : '',
  };
}

function readImage(file: File): Promise<Attachment> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ uri: String(reader.result), bytes: file.size, name: file.name });
    reader.onerror = () => reject(new Error('无法读取图片，请重新选择'));
    reader.readAsDataURL(file);
  });
}

function StoredImage({ path, index }: { path: string; index: number }) {
  const [uri, setUri] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const request = new AbortController();
    jsonFetch<string>(path + '/' + index, { signal: request.signal }).then(setUri).catch(() => {
      if (!request.signal.aborted) setFailed(true);
    });
    return () => request.abort();
  }, [path, index]);
  if (!uri) return <span className="text-sm text-muted">{failed ? '图片加载失败' : '正在加载图片…'}</span>;
  return <img src={uri} alt={'图片 ' + (index + 1)} className="max-h-56 max-w-full rounded-lg object-contain" />;
}

function MessageImages({ path, runId, count }: { path?: string; runId?: number | null; count: number }) {
  if (!path || !runId || !count) return null;
  const imagesPath = `${path}/turns/${runId}/images`;
  return <div className="flex flex-wrap gap-2">{Array.from({ length: count }, (_, index) =>
    <StoredImage key={`${imagesPath}/${index}`} path={imagesPath} index={index} />)}</div>;
}

function ReasoningSummary({ text, live = false }: { text: string; live?: boolean }) {
  return <details open={live} className="mb-2 rounded-lg border border-border px-3 py-2 text-sm text-muted">
    <summary className="cursor-pointer font-medium">推理摘要</summary>
    <div className="mt-1 whitespace-pre-wrap break-words">{text}</div>
  </details>;
}

type SpeechResult = { results: ArrayLike<ArrayLike<{ transcript: string }>> };
type SpeechRecognition = {
  lang: string;
  onresult: ((event: SpeechResult) => void) | null;
  onerror: (() => void) | null;
  onend: (() => void) | null;
  start: () => void;
  abort: () => void;
};
type SpeechWindow = Window & {
  SpeechRecognition?: new () => SpeechRecognition;
  webkitSpeechRecognition?: new () => SpeechRecognition;
};

function speechRecognition() {
  const browser = window as SpeechWindow;
  return browser.SpeechRecognition ?? browser.webkitSpeechRecognition;
}

function VoiceInput({ onTranscript }: { onTranscript: (transcript: string) => void }) {
  const [available, setAvailable] = useState(false);
  const [listening, setListening] = useState(false);
  const [error, setError] = useState('');
  const recognition = useRef<SpeechRecognition | null>(null);
  useEffect(() => {
    setAvailable(Boolean(speechRecognition()));
    return () => {
      const instance = recognition.current;
      if (instance) {
        instance.onresult = instance.onerror = instance.onend = null;
        instance.abort();
      }
    };
  }, []);
  function listen() {
    const Recognition = speechRecognition();
    if (!Recognition || listening) return;
    setError('');
    const instance = new Recognition();
    recognition.current = instance;
    instance.lang = 'zh-CN';
    instance.onresult = event => {
      const transcript = event.results[0]?.[0]?.transcript ?? '';
      if (transcript.trim()) onTranscript(transcript);
      else setError('未听清，请再说一次。');
    };
    instance.onerror = () => setError('语音识别不可用，可以直接输入文字。');
    instance.onend = () => { recognition.current = null; setListening(false); };
    try {
      instance.start();
      setListening(true);
    } catch {
      recognition.current = null;
      setError('无法启动语音识别，可以直接输入文字。');
    }
  }
  if (!available) return null;
  return <>
    {error && <span role="status" className="text-xs text-muted">{error}</span>}
    <button type="button" className="rounded-full p-2 hover:bg-input" aria-label="语音输入"
      title={listening ? '正在听…' : '说出你的消息'} disabled={listening} onClick={listen}>
      <Mic size={18} className={listening ? 'text-danger' : undefined} />
    </button>
  </>;
}

export function ProjectChat({ path, sessionsPath, onUpload, picker,
  onSessionStarted, onTurnFinished, onTurnOpen }: {
  path?: string;
  sessionsPath: string;
  onUpload: (file: File) => Promise<string>;
  picker: Picker;
  onSessionStarted: (session: SessionItem, open: boolean) => void;
  onTurnFinished: () => void;
  onTurnOpen: (open: boolean) => void;
}) {
  const [view, setView] = useState<SessionView>();
  const applied = useRef<TurnPreview | undefined>(undefined);
  const [preview, setPreview] = useState<TurnPreview>();
  const [message, setMessage] = useState('');
  const [attachments, setAttachments] = useState<Attachment[]>(NO_ATTACHMENTS);
  const [readingFiles, setReadingFiles] = useState(false);
  const [action, setAction] = useState('');
  const [error, setError] = useState('');
  const [connectionError, setConnectionError] = useState(false);
  const scroll = useRef<HTMLDivElement>(null);
  const documentInput = useRef<HTMLInputElement>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const readingRef = useRef(false);
  const actionRef = useRef(false);
  const request = useRef<{ content: string; images: Attachment[]; model: string; effort: string; id: string } | null>(null);
  const actionRevision = useRef(0);
  const mounted = useRef(false);
  const current = view?.run;
  const runId = current?.id;
  const state = current?.state;
  const isActive = state === 'queued' || state === 'running';
  const streamRunId = isActive || state === 'pausing' ? runId : undefined;
  const live = useSmoothPreview(preview?.id === streamRunId ? preview : undefined);
  const showTool = live?.tool && state === 'running' && !action && !connectionError;
  const canResume = state === 'paused' || state === 'interrupted';
  const open = isActive || state === 'pausing';
  const selection = turnSelection(picker, open ? current : null);
  const showControl = isActive || (canResume && !message.trim() && !attachments.length);
  const pending = state !== 'succeeded' ? current : undefined;
  const canAttach = (!path || Boolean(view)) && !open && !action;
  const ready = !path || Boolean(view);
  const canSend = ready && !open && picker.available;
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    onTurnOpen(open || Boolean(action));
    return () => onTurnOpen(false);
  }, [open, action, onTurnOpen]);
  useEffect(() => {
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [view?.messages, pending?.id, live?.summary, live?.reply, live?.tool, live?.tool_state]);
  useEffect(() => {
    if (!path || action) return;
    const sessionPath = path;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const abort = new AbortController();
    const revision = actionRevision.current;
    async function poll() {
      try {
        const latest = ready ? await jsonFetch<Run | null>(sessionPath + '/turns/latest', { signal: abort.signal }) : null;
        if (stopped || revision !== actionRevision.current) return;
        if (!ready || (latest?.id !== runId) || (latest?.state === 'succeeded' && state !== 'succeeded')) {
          const updated = await jsonFetch<SessionView>(sessionPath, { signal: abort.signal });
          if (stopped || revision !== actionRevision.current) return;
          const submitted = request.current;
          if (submitted && submitted.id === updated.run?.turn_id) {
            request.current = null;
            setMessage(current => current === submitted.content ? '' : current);
            setAttachments(current => current === submitted.images ? NO_ATTACHMENTS : current);
            setError('');
          }
          setView(updated);
          if (updated.run?.state === 'succeeded' && (ready || runId)) onTurnFinished();
        } else if (latest?.state !== state) {
          setView(previous => previous ? { ...previous, run: latest } : previous);
        }
        setConnectionError(false);
      } catch {
        if (!stopped && revision === actionRevision.current) setConnectionError(true);
      } finally {
        if (!stopped) timer = setTimeout(streamRunId === undefined ? poll : watch, open ? 1000 : 3000);
      }
    }
    async function watch() {
      try {
        if (streamRunId === undefined) return;
        const saved = applied.current;
        const cursor = saved?.id === streamRunId ? '&cursor=' + encodeURIComponent(saved.lease + ':' + saved.message_id) : '';
        const url = `${API_BASE_URL}${sessionPath}/turns/${streamRunId}/stream?delta=true${cursor}`;
        for await (const { data } of streamSse<TurnFrame>(url, { headers: authHeaders(), signal: abort.signal })) {
          if (stopped || revision !== actionRevision.current) return;
          if (data.state === 'succeeded') break; // poll loads the committed messages and summary together.
          const { lease, seq, message_id, summary, reply } = data;
          const base = applied.current;
          if (lease && seq !== undefined && message_id && summary !== undefined && reply !== undefined) {
            if (base?.id === streamRunId && base.lease === lease && seq <= base.seq) continue;
            if (data.append && (base?.id !== streamRunId || base.lease !== lease || seq !== base.seq + 1)) {
              applied.current = undefined;
              break;
            }
            const next = {
              id: streamRunId, lease, seq, message_id, tool: data.tool, tool_state: data.tool_state,
              summary: (data.append ? base?.summary ?? '' : '') + summary,
              reply: (data.append ? base?.reply ?? '' : '') + reply,
            };
            applied.current = next;
            setPreview(next);
          } else if (base && (base.id !== streamRunId || base.lease !== lease)) {
            applied.current = undefined;
            setPreview(undefined);
          }
          setView(previous => {
            const run = previous?.run;
            if (!previous || !run || run.id !== streamRunId || (run.state === data.state && run.error === data.error)) {
              return previous;
            }
            return { ...previous, run: { ...run, state: data.state, error: data.error } };
          });
          setConnectionError(false);
        }
      } catch {
        if (!stopped && revision === actionRevision.current) setConnectionError(true);
      }
      if (!stopped && revision === actionRevision.current) void poll();
    }
    void (streamRunId === undefined ? poll() : watch());
    return () => { stopped = true; abort.abort(); clearTimeout(timer); };
  }, [path, ready, runId, state, open, action, onTurnFinished, streamRunId]);

  async function updateRun(label: string, fetchRun: () => Promise<Run>, after?: () => void) {
    if (!path || actionRef.current) return;
    actionRef.current = true;
    actionRevision.current += 1;
    setAction(label);
    setError('');
    try {
      const saved = await fetchRun();
      after?.();
      if (saved.state === 'queued') {
        applied.current = undefined;
        setPreview(undefined);
      }
      if (saved.state === 'succeeded') {
        setView(await jsonFetch<SessionView>(path));
        onTurnFinished();
      } else {
        setView(previous => previous ? { ...previous, run: saved } : previous);
      }
    } catch (err) {
      setError(String(err));
    } finally {
      actionRef.current = false;
      setAction('');
    }
  }

  async function addImages(files: File[]) {
    if (!canAttach || !files.length || readingRef.current || actionRef.current) return;
    setError('');
    if (files.some(file => !imageTypes.includes(file.type))) {
      setError('请选择 PNG、JPG 或 WebP 图片');
      return;
    }
    if (files.some(file => file.size > 4 * megabyte)) {
      setError('单张图片不能超过 4 MB');
      return;
    }
    if (files.length + attachments.length > 3) {
      setError('一次最多发送 3 张图片');
      return;
    }
    if ([...files.map(file => file.size), ...attachments.map(image => image.bytes)].reduce((a, b) => a + b, 0) > 8 * megabyte) {
      setError('图片合计不能超过 8 MB');
      return;
    }
    readingRef.current = true;
    setReadingFiles(true);
    try {
      const loaded = await Promise.all(files.map(readImage));
      setAttachments(current => [...current, ...loaded]);
    } catch (err) {
      setError(String(err));
    } finally {
      readingRef.current = false;
      setReadingFiles(false);
    }
  }

  async function uploadReference(file: File) {
    if (!canAttach || readingRef.current || actionRef.current) return;
    if (file.size > 10 * megabyte) return setError('资料文件不能超过 10 MB');
    readingRef.current = true;
    setReadingFiles(true);
    setError('');
    try {
      const name = await onUpload(file);
      setMessage(current => [current, '参考项目资料《' + name + '》'].filter(Boolean).join('\n'));
    } catch (err) {
      setError(String(err));
    } finally {
      readingRef.current = false;
      setReadingFiles(false);
    }
  }

  async function send(content: string, images = NO_ATTACHMENTS) {
    if (!canSend || (!content.trim() && !images.length) || actionRef.current || readingRef.current) return;
    if (images.length && !canAttach) return;
    if (request.current?.content !== content || request.current.images !== images ||
        request.current.model !== selection.model || request.current.effort !== selection.effort) {
      request.current = { content, images, ...selection, id: crypto.randomUUID() };
    }
    const body = JSON.stringify({
      content, turn_id: request.current.id, model: selection.model, reasoning_effort: selection.effort,
      images: images.map(image => image.uri),
    });
    if (!path) {
      actionRef.current = true;
      setAction('正在提交…');
      setError('');
      try {
        const saved = await jsonFetch<SessionItem>(sessionsPath, { method: 'POST', body });
        onSessionStarted(saved, mounted.current);
      } catch (err) {
        setError(String(err));
        setAction('');
        actionRef.current = false;
      }
      return;
    }
    await updateRun('正在提交…', () => jsonFetch<Run>(path + '/turns', {
      method: 'POST', body,
    }), () => {
      request.current = null;
      setMessage(current => current === content ? '' : current);
      setAttachments(current => current === images ? NO_ATTACHMENTS : current);
    });
  }

  function control(kind: 'pause' | 'resume') {
    if (!path || !current) return;
    void updateRun(kind === 'pause' ? '正在暂停…' : '正在恢复…',
      () => jsonFetch<Run>(path + '/turns/' + current.id + '/' + kind, { method: 'POST' }));
  }
  const visibleStatus = action || (state ? statusLabels[state] : '');
  return <div className="flex min-h-0 flex-1 flex-col">
    <div ref={scroll} className="min-h-0 flex-1 overflow-y-auto px-5">
      <div className="mx-auto flex min-h-full max-w-3xl flex-col justify-end gap-6 py-6">
        {!view?.messages.length && !pending && <p className="my-auto text-center text-2xl font-medium">
          {ready ? '今天想练什么？' : '正在读取对话…'}
        </p>}
        {view?.messages.map(item => <div key={item.id} aria-label={item.role === 'user' ? '我' : '教练'}
          className={'whitespace-pre-wrap break-words leading-7 ' + (item.role === 'user'
            ? 'max-w-[85%] self-end rounded-apple-lg bg-input px-5 py-2.5' : 'w-full')}>
          <MessageImages path={path} runId={item.image_run_id} count={item.image_count ?? 0} />
          {item.reasoning_summary && <ReasoningSummary text={item.reasoning_summary} />}
          {item.content && <div>{item.content}</div>}
        </div>)}
        {pending && <div className="max-w-[85%] self-end whitespace-pre-wrap break-words rounded-apple-lg bg-input px-5 py-2.5">
          <MessageImages path={path} runId={pending.id} count={pending.image_count ?? 0} />
          {pending.content && <div>{pending.content}</div>}
        </div>}
        {live && (showTool || live.summary || live.reply) && <div aria-label="教练正在回复" className="w-full space-y-2 leading-7">
          {showTool && <ToolActivity tool={live.tool} tool_state={live.tool_state} />}
          {live.summary && <ReasoningSummary text={live.summary} live />}
          {live.reply && <div className="whitespace-pre-wrap break-words">{live.reply}</div>}
        </div>}
        {visibleStatus && !(showTool && live?.tool_state === 'running') && (!live?.reply || action || state !== 'running') &&
          <p role="status" className="text-sm text-muted">{visibleStatus}</p>}
      </div>
    </div>
    <div className="mx-auto w-full max-w-3xl shrink-0 px-4 pb-5">
      {!open && !picker.available && <p role="status" className="mb-2 text-sm text-muted">所选模型暂不可用，请切换模型。</p>}
      {connectionError && <p role="status" className="mb-2 text-sm text-muted">连接中断，正在重连…</p>}
      {(error || current?.error) && <p role="alert" className="mb-2 text-sm text-danger">{error || current?.error}</p>}
      {!open && !canResume && !message && !attachments.length && <div className="mb-3 space-y-2">
        <p className="text-sm text-muted">可以直接开始，岗位、简历和笔记随时补充。</p>
        <div className="flex flex-wrap gap-2">
          {chatActions.map(item => <button key={item.label} type="button"
            className="rounded-lg border border-border px-3 py-2 text-sm disabled:opacity-50"
            disabled={Boolean(action) || !canSend || readingFiles} onClick={() => void send(item.content)}>
            {item.label}
          </button>)}
        </div>
      </div>}
      <form className="chat-glass flex flex-col gap-2 rounded-apple-lg border border-border p-3 focus-within:border-accent/40"
        onSubmit={event => { event.preventDefault(); void send(message, attachments); }}>
        {attachments.length > 0 && <div className="flex flex-wrap gap-2 px-2">{attachments.map((image, index) =>
          <div className="relative" key={index}>
            <img src={image.uri} alt={image.name || '待发送图片'} className="size-20 rounded-lg border border-border object-cover" />
            <button type="button" aria-label={`移除图片 ${index + 1}`} disabled={Boolean(action)}
              className="absolute right-1 top-1 rounded-full bg-surface p-1"
              onClick={() => { setAttachments(current => current.filter((_, i) => i !== index)); setError(''); }}><X size={14} /></button>
          </div>)}</div>}
        <textarea rows={2} aria-label="项目消息"
          placeholder={canResume ? '发送新消息，或点继续恢复原任务…' : '给面试教练发消息…'}
          className="w-full resize-none px-2 py-1 outline-none placeholder:text-muted" value={message}
          maxLength={20000} disabled={isActive || Boolean(action)} onChange={event => setMessage(event.target.value)}
          onPaste={event => {
            if (!canAttach) return;
            const files = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'));
            if (!files.length) return;
            if (!event.clipboardData.getData('text/plain')) event.preventDefault();
            void addImages(files);
          }}
          onKeyDown={event => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
              event.preventDefault();
              void send(message, attachments);
            }
          }} />
        <div className="relative flex flex-wrap items-center justify-end gap-2 max-sm:gap-1">
          {canAttach && <>
            <input ref={documentInput} type="file" accept=".pdf,.docx,.txt,.md" hidden onChange={event => {
              const file = event.target.files?.[0];
              event.target.value = '';
              if (file) void uploadReference(file);
            }} />
            <button type="button" className="flex items-center gap-1 rounded-full p-2 text-sm hover:bg-input disabled:opacity-40"
              title="保存到项目资料并引用（PDF、DOCX、TXT、Markdown）" disabled={readingFiles}
              onClick={() => documentInput.current?.click()}><FileUp size={18} />上传到项目</button>
            <input ref={imageInput} type="file" accept={imageTypes.join(',')} multiple hidden onChange={event => {
              const files = Array.from(event.target.files ?? []);
              event.target.value = '';
              void addImages(files);
            }} />
            <button type="button" className="mr-auto rounded-full p-2 hover:bg-input disabled:opacity-40"
              aria-label="添加图片" title="添加图片，也可直接粘贴截图" disabled={readingFiles || attachments.length >= 3}
              onClick={() => imageInput.current?.click()}><Paperclip size={19} /></button>
          </>}
          <ModelPicker picker={picker} selection={selection} disabled={open || Boolean(action)} />
          {canResume && !action && <VoiceInput onTranscript={text => setMessage(current => current + text)} />}
          {showControl ? <button type="button" aria-label={canResume ? '继续' : '暂停思考'}
            title={canResume ? '继续' : '暂停思考'}
            className={composerAction + ' w-10'}
            disabled={Boolean(action) || readingFiles} onClick={() => control(canResume ? 'resume' : 'pause')}>
            {canResume ? <Play size={16} fill="currentColor" /> : <Square size={14} fill="currentColor" />}
          </button> : <button type="submit" aria-label="发送" title="发送"
            className={composerAction + ' w-10'}
            disabled={!canSend || (!message.trim() && !attachments.length) || Boolean(action) || readingFiles}><ArrowUp size={20} /></button>}
        </div>
      </form>
    </div>
  </div>;
}

const eventLabels: Record<string, string> = {
  user_message: '用户消息', assistant_message: '教练回复', user_control: '用户指令',
  tool_started: '工具调用', tool_result: '工具结果',
  model_result: '模型结果', history_summary: '历史摘要', project_snapshot: '项目版本',
  queued: '等待执行', running: '开始执行', pausing: '正在暂停', paused: '已暂停',
  interrupted: '执行中断', succeeded: '完成', failed: '失败',
};

export function SessionLog({ path, onClose }: { path: string; onClose: () => void }) {
  const [events, setEvents] = useState<SessionEvent[]>([]);
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  async function load(before?: number, signal?: AbortSignal) {
    setLoading(true);
    setError('');
    try {
      const page = await jsonFetch<SessionEvent[]>(path + '/log' + (before ? '?before=' + before : ''), { signal });
      setEvents(previous => before ? [...previous, ...page] : page);
      setMore(page.length === 25);
    } catch (err) {
      if (!signal?.aborted) setError(String(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }
  useEffect(() => {
    const abort = new AbortController();
    void load(undefined, abort.signal);
    return () => abort.abort();
  }, [path]);
  return <aside className="project-drawer">
    <header className="mb-4 flex items-center justify-between">
      <h2 className="font-semibold">会话日志</h2>
      <div className="flex items-center gap-2">
        <button type="button" className="rounded-lg px-2 py-1 text-sm hover:bg-input" disabled={loading}
          onClick={() => void load()}>刷新</button>
        <button type="button" className="rounded-lg p-2 hover:bg-input" aria-label="关闭会话日志"
          onClick={onClose}><X size={18} /></button>
      </div>
    </header>
    {error && <p role="alert" className="mb-3 text-sm text-danger">{error}</p>}
    {loading && !events.length && <p role="status" className="text-sm text-muted">读取中…</p>}
    {!loading && !error && !events.length && <p className="text-sm text-muted">暂无记录。</p>}
    <div className="space-y-2">
      {events.map(event => <details key={event.id} className="rounded-apple border border-border p-2 text-sm">
        <summary className="cursor-pointer break-all">
          {eventLabels[event.kind] ?? event.kind}
          {typeof event.data.tool === 'string' && ' · ' + event.data.tool}
          {event.run_id != null && <span className="text-muted"> · 回合 {event.run_id}</span>}
        </summary>
        <pre className="mt-2 whitespace-pre-wrap break-all text-xs">
          {event.data.imported !== true && new Date(event.created_at).toLocaleString() + '\n'}
          {JSON.stringify(event.data, null, 2)}
        </pre>
      </details>)}
    </div>
    {more && <button type="button" className="mt-3 rounded-lg border border-border px-3 py-2 text-sm" disabled={loading}
      onClick={() => void load(events.at(-1)?.id)}>加载更早记录</button>}
  </aside>;
}
