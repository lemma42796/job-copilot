'use client';

import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ArrowUp, FolderOpen, SquarePen, X } from 'lucide-react';
import { jsonFetch } from '@/lib/api';
import { getStoredSession } from '@/lib/auth';

import { ImportNote } from './import-note';
import { ProjectSources } from './project-sources';

type Item = { id: number; name: string };
const indexLabels = {
  unindexed: '尚未向量化', pending: '等待向量化', building: '正在向量化',
  partial: '部分章节可语义搜索', ready: '可语义搜索', failed: '向量化失败',
};
type IndexStatus = { version: number; index_state: keyof typeof indexLabels };
type Document = Item & IndexStatus & { content: string };
type Message = { id: number; role: string; content: string; interview_id?: string; interview_action?: string };
type SourcesStatus = { resume_id: number | null; targets: unknown[]; has_notes: boolean };
type CoachMode = 'auto' | 'chat' | 'plan' | 'resume';
const coachActions = [
  { label: '简历分析', mode: 'resume', content: '请结合当前目标岗位分析我的简历。' },
  { label: '备考咨询', mode: 'chat', content: '请结合我的岗位、简历和笔记，告诉我备考时应该优先关注哪些问题。' },
  { label: '制定复习计划', mode: 'plan', content: '请根据当前岗位、简历和项目笔记，制定或更新复习计划。' },
] as const;
const reasoningEffortLabels = { low: '低', medium: '中', xhigh: '极高' } as const;
type ReasoningEffort = keyof typeof reasoningEffortLabels;

function reasoningEffortStorageKey() {
  const email = getStoredSession()?.email?.trim().toLowerCase();
  return email ? `jobcopilot.reasoning-effort:${email}` : 'jobcopilot.reasoning-effort';
}

const field = 'rounded-lg border border-border px-3 py-2';
const button = 'rounded-lg bg-accent px-3 py-2 text-white disabled:opacity-50';
const panel = 'space-y-3 rounded-xl border border-border p-4';

function useResource<T>(path: string, generation = 0) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    jsonFetch<T>(path)
      .then(value => { if (active) setData(value); })
      .catch(err => { if (active) setError(String(err)); });
    return () => { active = false; };
  }, [path, generation]);
  return { data, setData, error };
}

function Editor({ base, id, generation, onSaved }: {
  base: string; id: number; generation: number; onSaved: () => void;
}) {
  const path = base + '/documents/' + id;
  const { data, setData, error } = useResource<Document>(path, generation);
  const [draft, setDraft] = useState<string>();
  const draftVersion = useRef<number | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const [statusError, setStatusError] = useState('');
  const version = data?.version;
  const state = data?.index_state;
  useEffect(() => {
    if (!version || (state !== 'pending' && state !== 'building')) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const result = await jsonFetch<IndexStatus>(path + '/index');
        if (!active) return;
        if (result.version !== version) {
          setStatusError('原文已有新版本，请重新打开文件');
          return;
        }
        setStatusError('');
        setData(current => current?.version === result.version ? { ...current, ...result } : current);
        if (result.index_state !== 'pending' && result.index_state !== 'building') return;
      } catch (err) {
        if (!active) return;
        setStatusError(String(err));
      }
      timer = setTimeout(poll, 3000);
    }
    timer = setTimeout(poll, 2000);
    return () => { active = false; clearTimeout(timer); };
  }, [path, version, state, setData]);
  if (!data) return <p role="status">{error || '读取中…'}</p>;
  const changed = draft !== undefined && draft !== data.content;
  async function save() {
    if (!data || draft === undefined) return;
    setBusy(true);
    setFailure('');
    try {
      const { version } = await jsonFetch<{ version: number }>(path, {
        method: 'PUT', body: JSON.stringify({ content: draft, version: draftVersion.current ?? data.version }),
      });
      setData({ ...data, version, content: draft, index_state: 'unindexed' });
      onSaved();
      setStatusError('');
      draftVersion.current = undefined;
      setDraft(undefined);
    } catch (err) { setFailure(String(err)); }
    finally { setBusy(false); }
  }
  return <section className={panel}>
    <h3 className="font-semibold">{data.name}</h3>
    <textarea aria-label="Markdown 原文" className={field + ' min-h-64 w-full font-mono'} disabled={busy}
      value={draft ?? data.content} onChange={e => { draftVersion.current ??= data.version; setDraft(e.target.value); }} />
    <div className="flex items-center gap-3">
      <button className={button} disabled={!changed || busy} onClick={save}>保存</button>
      <span className="text-sm text-muted">{changed ? '有未保存的修改' : '已保存'} · {indexLabels[data.index_state]}</span>
    </div>
    {(failure || statusError) && <p role="alert">{failure || statusError}</p>}
  </section>;
}

function Workspace({ project, reasoningEffort, onReasoningEffortChange }: {
  project: Item;
  reasoningEffort: ReasoningEffort;
  onReasoningEffortChange: (effort: ReasoningEffort) => void;
}) {
  const base = '/api/projects/' + project.id;
  const docs = useResource<Item[]>(base + '/documents');
  const messages = useResource<Message[]>(base + '/messages');
  const [sourcesGeneration, refreshSources] = useState(0);
  const sources = useResource<SourcesStatus>(base + '/sources', sourcesGeneration);
  const sourcesReady = sources.data?.resume_id != null && sources.data.targets.length > 0 && sources.data.has_notes;
  const sourcesSaved = () => refreshSources(n => n + 1);
  const [selected, select] = useState<number>();
  const [message, setMessage] = useState('');
  const [sending, setSending] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState('');
  const retry = useRef<{ content: string; mode: string; id: string } | null>(null);
  const [generation, refresh] = useState(0);
  const latest = messages.data?.filter(m => m.interview_id).at(-1);
  const active = latest && latest.interview_action !== 'finish' ? latest : undefined;
  const [showFiles, setShowFiles] = useState(false);
  const [pendingMessage, setPendingMessage] = useState('');
  const scroll = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [messages.data, pendingMessage]);
  async function send(content: string, mode: CoachMode) {
    if (!content.trim() || sending) return;
    setSending(true);
    setPendingMessage(content);
    setError('');
    try {
      if (retry.current?.content !== content || retry.current.mode !== mode) {
        retry.current = { content, mode, id: crypto.randomUUID() };
      }
      const turn = await jsonFetch<Message[]>(base + '/turns', {
        method: 'POST',
        body: JSON.stringify({
          content, mode, turn_id: retry.current.id, reasoning_effort: reasoningEffort,
          interview_id: active?.interview_id, reply_to: active?.id,
        }),
      });
      retry.current = null;
      messages.setData(items => [...(items ?? []).filter(m => !turn.some(t => t.id === m.id)), ...turn]);
      setPendingMessage('');
      if (mode === 'auto') setMessage('');
      docs.setData(await jsonFetch<Item[]>(base + '/documents'));
      refresh(n => n + 1);
    } catch (err) { setError(String(err)); }
    finally { setSending(false); setPendingMessage(''); }
  }
  async function upload(file: File) {
    setUploading(true);
    setError('');
    try {
      const saved = await jsonFetch<Item>(base + '/documents', {
        method: 'POST', body: JSON.stringify({ name: file.name, content: await file.text() }),
      });
      docs.setData(items => [...(items ?? []), saved]);
      select(saved.id);
      sourcesSaved();
    } catch (err) { setError(String(err)); }
    finally { setUploading(false); }
  }
  return <div className="relative flex h-full min-h-0 flex-col">
    <header className="flex h-14 shrink-0 items-center justify-between gap-2 px-5">
      <h1 className="truncate font-semibold">{project.name}</h1>
      <button className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm hover:bg-input"
        aria-expanded={showFiles} onClick={() => setShowFiles(!showFiles)}>
        <FolderOpen size={17} />项目资料
      </button>
    </header>
    <div ref={scroll} className="min-h-0 flex-1 overflow-y-auto px-5">
      <div className="mx-auto flex min-h-full max-w-3xl flex-col justify-end gap-6 py-6">
        {!messages.data?.length && !pendingMessage && <p className="my-auto text-center text-2xl font-medium">
          {messages.error || (messages.data ? '今天想练什么？' : '正在读取对话…')}
        </p>}
        {messages.data?.map(m => <div key={m.id} aria-label={m.role === 'user' ? '我' : '教练'}
          className={'whitespace-pre-wrap break-words leading-7 ' + (m.role === 'user'
            ? 'max-w-[85%] self-end rounded-3xl bg-input px-5 py-2.5' : 'w-full')}>{m.content}</div>)}
        {pendingMessage && <>
          <div className="max-w-[85%] self-end whitespace-pre-wrap break-words rounded-3xl bg-input px-5 py-2.5">{pendingMessage}</div>
          <p role="status" className="text-sm text-muted">正在生成回复…</p>
        </>}
      </div>
    </div>
    <div className="mx-auto w-full max-w-3xl px-4 pb-5">
      {(error || docs.error || messages.error || sources.error) && <p role="alert" className="mb-2 text-sm text-danger">{error || docs.error || messages.error || sources.error}</p>}
      {sourcesReady && !active && <div className="mb-3 space-y-2">
        <p className="text-sm text-muted">简历、岗位说明和笔记已准备好。想先做什么？</p>
        <div className="flex flex-wrap gap-2">
          {coachActions.map(action => <button key={action.mode} type="button"
            className={field + ' text-sm disabled:opacity-50'} disabled={sending || !messages.data}
            onClick={() => { setShowFiles(false); void send(action.content, action.mode); }}>
            {action.label}
          </button>)}
        </div>
      </div>}
      <form className="flex flex-col gap-2 rounded-3xl border border-border bg-surface p-3 shadow-apple"
        onSubmit={e => { e.preventDefault(); void send(message, 'auto'); }}>
        <textarea rows={2} aria-label="项目消息" placeholder={active ? '回答面试官…' : '给面试教练发消息…'}
          className="w-full resize-none px-2 py-1 outline-none" value={message}
          maxLength={20000} disabled={sending} onChange={e => setMessage(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing && e.nativeEvent.keyCode !== 229) {
              e.preventDefault();
              if (messages.data) void send(message, 'auto');
            }
          }} />
        <div className="flex items-center justify-end gap-2">
          <label className="inline-flex items-center gap-2 rounded-lg bg-input px-3 py-1.5 text-sm text-muted focus-within:ring-2 focus-within:ring-accent/50">
            思考强度
            <select value={reasoningEffort} disabled={sending}
              className="cursor-pointer bg-transparent font-medium text-foreground outline-none disabled:cursor-default"
              onChange={e => onReasoningEffortChange(e.target.value as ReasoningEffort)}>
              {Object.entries(reasoningEffortLabels).map(([value, label]) =>
                <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <button type="submit" aria-label="发送" className="rounded-full bg-foreground p-2 text-white disabled:opacity-30"
            disabled={!messages.data || !message.trim() || sending}><ArrowUp size={18} /></button>
        </div>
      </form>
    </div>
    <aside hidden={!showFiles} className="absolute inset-y-0 right-0 z-10 w-full max-w-md space-y-3 overflow-y-auto border-l border-border bg-surface p-4 shadow-apple">
      <button className="ml-auto block rounded-lg p-2 hover:bg-input" aria-label="关闭项目资料"
        onClick={() => setShowFiles(false)}><X size={18} /></button>
      <ProjectSources base={base} pending={sending} onSaved={sourcesSaved} />
    <section className={panel}>
      <h3 className="font-semibold">项目资料与记忆</h3>
      <ImportNote base={base} onImport={saved => {
        docs.setData(items => [...(items ?? []), saved]);
        select(saved.id);
        sourcesSaved();
      }} />
      <label className="block text-sm">上传 Markdown
        <input type="file" accept=".md" className="mt-1 block" disabled={!docs.data || uploading}
          onChange={e => { const file = e.target.files?.[0]; e.target.value = ''; if (file) void upload(file); }} />
      </label>
      <div className="flex flex-wrap gap-2">{docs.data?.map(d =>
        <button key={d.id} className={field} aria-pressed={selected === d.id}
          onClick={() => select(selected === d.id ? undefined : d.id)}>{d.name}</button>
      )}</div>
    </section>
    {selected !== undefined && <Editor key={selected} base={base} id={selected} generation={generation} onSaved={sourcesSaved} />}
    </aside>
  </div>;
}

export default function HomePage() {
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  const [adding, setAdding] = useState(false);
  const [reasoningEffort, setReasoningEffort] = useState<ReasoningEffort>('medium');
  useEffect(() => { setSlot(document.getElementById('project-list-slot')); }, []);
  useEffect(() => {
    try {
      const saved = window.localStorage.getItem(reasoningEffortStorageKey());
      if (saved && Object.prototype.hasOwnProperty.call(reasoningEffortLabels, saved)) {
        setReasoningEffort(saved as ReasoningEffort);
      }
    } catch {
      // 浏览器禁用本地存储时保留默认值。
    }
  }, []);
  function changeReasoningEffort(effort: ReasoningEffort) {
    setReasoningEffort(effort);
    try {
      window.localStorage.setItem(reasoningEffortStorageKey(), effort);
    } catch {
      // 浏览器禁用本地存储时，本次仍可切换档位。
    }
  }
  const projects = useResource<Item[]>('/api/projects');
  const [selected, select] = useState<number>();
  const [name, setName] = useState('');
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const raw = new URLSearchParams(window.location.search).get('project');
    if (raw) select(Number(raw));
  }, []);
  function open(id: number) {
    select(id);
    window.history.replaceState(null, '', '?project=' + id);
  }
  const current = projects.data?.find(p => p.id === selected) ?? projects.data?.[0];
  async function create() {
    if (!name.trim()) return;
    setCreating(true);
    setError('');
    try {
      const saved = await jsonFetch<Item>('/api/projects', {
        method: 'POST', body: JSON.stringify({ name }),
      });
      projects.setData(items => [saved, ...(items ?? [])]);
      setName('');
      setAdding(false);
      open(saved.id);
    } catch (err) { setError(String(err)); }
    finally { setCreating(false); }
  }
  const createForm = (<form className="space-y-2" onSubmit={e => { e.preventDefault(); void create(); }}>
          <input className={field + ' w-full'} aria-label="项目名称" placeholder="项目名称，如后端开发"
            value={name} maxLength={120} disabled={creating} onChange={e => setName(e.target.value)} />
          <button className={button} disabled={!projects.data || creating || !name.trim()}>创建项目</button>
        </form>);
  return <div className="h-full">
    {slot && createPortal(<section className="mt-6 border-t border-border pt-4">
      <div className="flex items-center justify-between px-2 text-sm text-muted">
        <h2>我的项目</h2>
        <button aria-label="新建项目" title="新建项目" className="rounded-lg p-2 hover:bg-input"
          onClick={() => setAdding(!adding)}><SquarePen size={16} /></button>
      </div>
      {adding && current && createForm}
        <ul>{projects.data?.map(p => <li key={p.id}>
          <button className={'w-full rounded-lg p-2 text-left ' + (p.id === current?.id ? 'font-semibold bg-black/5' : '')}
            onClick={() => open(p.id)}>{p.name}</button>
        </li>)}</ul>
        {(error || projects.error) && <p role="alert">{error || projects.error}</p>}
      </section>, slot)}
      {current ? <Workspace key={current.id} project={current} reasoningEffort={reasoningEffort}
        onReasoningEffortChange={changeReasoningEffort} /> :
        <div className="mx-auto flex h-full max-w-sm flex-col justify-center gap-4 p-5">
          <h1 className="text-xl font-semibold">{projects.data ? '创建第一个面试项目' : '正在读取项目…'}</h1>
          {projects.data && createForm}
          {(error || projects.error) && <p role="alert">{error || projects.error}</p>}
        </div>}
  </div>;
}
