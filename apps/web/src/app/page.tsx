'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { FolderOpen, List, Plus, SquarePen, X } from 'lucide-react';
import { jsonFetch } from '@/lib/api';
import { getStoredSession } from '@/lib/auth';

import { ImportNote } from './import-note';
import { ProjectChat, SessionLog } from './project-chat';
import type { ReasoningEffort, SessionItem } from './project-chat';
import { ProjectSources } from './project-sources';

type Item = { id: number; name: string };
const indexLabels = {
  unindexed: '尚未向量化', pending: '等待向量化', building: '正在向量化',
  partial: '部分章节可语义搜索', ready: '可语义搜索', failed: '向量化失败',
};
type IndexStatus = { version: number; index_state: keyof typeof indexLabels };
type Document = Item & IndexStatus & { content: string };
type SourcesStatus = { resume_id: number | null; targets: unknown[]; has_notes: boolean };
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
      .then(value => { if (active) { setData(value); setError(''); } })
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
  const [generation, refresh] = useState(0);
  const [sessionGeneration, refreshSessions] = useState(0);
  const sessions = useResource<SessionItem[]>(base + '/sessions', sessionGeneration);
  const [sessionId, setSessionId] = useState<number>();
  const current = sessions.data?.find(item => item.id === sessionId) ?? sessions.data?.[0];
  const sessionPath = current ? base + '/sessions/' + current.id : undefined;
  const [creatingSession, setCreatingSession] = useState(false);
  const [sourcesGeneration, refreshSources] = useState(0);
  const sources = useResource<SourcesStatus>(base + '/sources', sourcesGeneration);
  const sourcesReady = sources.data?.resume_id != null && sources.data.targets.length > 0 && sources.data.has_notes;
  const sourcesSaved = () => refreshSources(n => n + 1);
  const [selected, select] = useState<number>();
  const [uploading, setUploading] = useState(false);
  const [turnOpen, setTurnOpen] = useState(false);
  const [error, setError] = useState('');
  const [drawer, setDrawer] = useState<'files' | 'log'>();
  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    if (query.get('project') === String(project.id) && query.has('session')) {
      setSessionId(Number(query.get('session')));
    }
  }, [project.id]);
  useEffect(() => {
    if (sessionId == null && current) setSessionId(current.id);
  }, [sessionId, current]);
  function openSession(id: number) {
    setSessionId(id);
    setDrawer(undefined);
    const query = new URLSearchParams({ project: String(project.id), session: String(id) });
    window.history.replaceState(null, '', '?' + query.toString());
  }
  async function newSession() {
    setCreatingSession(true);
    setError('');
    try {
      const saved = await jsonFetch<SessionItem>(base + '/sessions', { method: 'POST' });
      sessions.setData(items => [saved, ...(items ?? [])]);
      openSession(saved.id);
    } catch (err) {
      setError(String(err));
    } finally {
      setCreatingSession(false);
    }
  }
  const setDocuments = docs.setData;
  const onTurnFinished = useCallback(() => {
    refreshSessions(n => n + 1);
    refresh(n => n + 1);
    void jsonFetch<Item[]>(base + '/documents').then(setDocuments).catch(err => setError(String(err)));
  }, [base, setDocuments]);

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
    <header className="flex min-h-14 shrink-0 flex-wrap items-center gap-2 px-5 py-2">
      <h1 className="mr-auto truncate font-semibold">{project.name}</h1>
      <select aria-label="当前会话" className="max-w-36 truncate rounded-lg bg-input px-2 py-1.5 text-sm sm:max-w-52"
        disabled={!current} value={current?.id ?? ''} onChange={event => openSession(Number(event.target.value))}>
        {!current && <option value="">读取会话…</option>}
        {sessions.data?.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
      </select>
      <button type="button" className="flex items-center gap-1 rounded-lg px-2 py-1.5 text-sm hover:bg-input disabled:opacity-40"
        disabled={creatingSession || !sessions.data} onClick={() => void newSession()}>
        <Plus size={17} />新会话
      </button>
      <button type="button" className="rounded-lg p-2 hover:bg-input" aria-label="会话日志" title="会话日志"
        disabled={!sessionPath} aria-expanded={drawer === 'log'}
        onClick={() => setDrawer(drawer === 'log' ? undefined : 'log')}><List size={17} /></button>
      <button type="button" className="flex items-center gap-2 rounded-lg px-2 py-1.5 text-sm hover:bg-input"
        aria-expanded={drawer === 'files'} onClick={() => setDrawer(drawer === 'files' ? undefined : 'files')}>
        <FolderOpen size={17} />项目资料
      </button>
    </header>
    {(error || docs.error || sessions.error || sources.error) &&
      <p role="alert" className="px-5 text-sm text-danger">{error || docs.error || sessions.error || sources.error}</p>}
    {sessionPath && <ProjectChat key={sessionPath} path={sessionPath} sourcesReady={sourcesReady}
      reasoningEffort={reasoningEffort} onReasoningEffortChange={onReasoningEffortChange}
      onTurnFinished={onTurnFinished} onTurnOpen={setTurnOpen} />}
    {drawer === 'log' && sessionPath && <SessionLog key={sessionPath} path={sessionPath} onClose={() => setDrawer(undefined)} />}
    <aside hidden={drawer !== 'files'} className="absolute inset-y-0 right-0 z-10 w-full max-w-md space-y-3 overflow-y-auto border-l border-border bg-surface p-4 shadow-apple">
      <button className="ml-auto block rounded-lg p-2 hover:bg-input" aria-label="关闭项目资料"
        onClick={() => setDrawer(undefined)}><X size={18} /></button>
      <ProjectSources base={base} pending={turnOpen} onSaved={sourcesSaved} />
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
      if (saved && ['low', 'medium', 'xhigh'].includes(saved)) {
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
