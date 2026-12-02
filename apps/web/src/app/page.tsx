'use client';

import { Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronDown, ChevronUp, Folder, FolderOpen, List, Plus, SquarePen, X } from 'lucide-react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import type { components } from '@jobcopilot/schemas';
import { jsonFetch } from '@/lib/api';
import { getStoredSession } from '@/lib/auth';

import { ImportNote } from './import-note';
import { isReasoningEffort, ProjectChat, SessionLog } from './project-chat';
import type { ReasoningEffort, SessionItem } from './project-chat';
import { ProjectSources } from './project-sources';

type Item = { id: number; name: string };
type Project = components['schemas']['ProjectItem'];
const visibleSessions = 5;

function projectHref(project: number, session?: number | 'new'): `/?${string}` {
  return `/?project=${project}${session === undefined ? '' : `&session=${session}`}`;
}

function ProjectSection({ project, active, sessionId }: {
  project: Project;
  active: boolean;
  sessionId?: number;
}) {
  const [expanded, setExpanded] = useState(false);
  const recent = project.sessions.slice(0, visibleSessions);
  const selected = active ? project.sessions.find(item => item.id === sessionId) : undefined;
  const visible = expanded ? project.sessions : selected && !recent.includes(selected)
    ? [...recent.slice(0, -1), selected] : recent;
  const Icon = active ? FolderOpen : Folder;
  const Chevron = expanded ? ChevronUp : ChevronDown;
  return <li>
    <Link href={projectHref(project.id)} prefetch={false}
      className={'flex min-w-0 items-center gap-2 rounded-lg px-2 py-1.5 hover:bg-input ' +
        (active ? 'font-semibold' : '')}>
      <Icon size={16} className="shrink-0 text-muted" />
      <span className="truncate" title={project.name}>{project.name}</span>
    </Link>
    <ul id={`project-sessions-${project.id}`} className="ml-4 border-l border-border pl-2 text-sm">
      {visible.map(item => <li key={item.id}>
        <Link href={projectHref(project.id, item.id)} prefetch={false}
          aria-current={active && item.id === sessionId ? 'page' : undefined}
          className="block truncate rounded-md px-2 py-1.5 hover:bg-input aria-[current=page]:bg-selection aria-[current=page]:font-medium"
          title={item.title}>{item.title}</Link>
      </li>)}
      {!project.sessions.length && <li className="px-2 py-1.5 text-muted">暂无会话</li>}
    </ul>
    {project.sessions.length > visibleSessions && <button type="button" aria-expanded={expanded}
      aria-controls={`project-sessions-${project.id}`}
      className="ml-6 flex items-center gap-1 rounded-md px-2 py-1 text-xs text-muted hover:bg-input"
      onClick={() => setExpanded(value => !value)}>
      <Chevron size={13} />{expanded ? '收起' : '展开显示'}
    </button>}
  </li>;
}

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

const field = 'rounded-apple border border-border px-3 py-2';
const button = 'rounded-lg bg-accent px-3 py-2 text-white disabled:opacity-50';
const panel = 'space-y-3 rounded-apple border border-border p-4';
const toolbarButton = 'inline-flex h-9 shrink-0 items-center justify-center gap-1.5 rounded-full text-sm enabled:hover:bg-input aria-expanded:bg-input disabled:opacity-40';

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

function Workspace({ project, session, reasoningEffort, onNewSession, onSessionStarted, onReasoningEffortChange }: {
  project: Project;
  session?: SessionItem;
  reasoningEffort: ReasoningEffort;
  onNewSession: () => void;
  onSessionStarted: (session: SessionItem, open: boolean) => void;
  onReasoningEffortChange: (effort: ReasoningEffort) => void;
}) {
  const base = '/api/projects/' + project.id;
  const docs = useResource<Item[]>(base + '/documents');
  const [generation, refresh] = useState(0);
  const sessionPath = session ? base + '/sessions/' + session.id : undefined;
  const [sourcesGeneration, refreshSources] = useState(0);
  const sources = useResource<SourcesStatus>(base + '/sources', sourcesGeneration);
  const sourcesReady = sources.data?.resume_id != null && sources.data.targets.length > 0 && sources.data.has_notes;
  const sourcesSaved = () => refreshSources(n => n + 1);
  const [selected, select] = useState<number>();
  const [uploading, setUploading] = useState(false);
  const [turnOpen, setTurnOpen] = useState(false);
  const [error, setError] = useState('');
  const [drawer, setDrawer] = useState<'files' | 'log'>();
  useEffect(() => { setDrawer(value => value === 'log' ? undefined : value); }, [sessionPath]);
  const setDocuments = docs.setData;
  const onTurnFinished = useCallback(() => {
    refresh(n => n + 1);
    refreshSources(n => n + 1);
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
  return <div className="relative flex h-full min-h-0 flex-col bg-surface">
    <header className="chat-glass relative mx-4 mt-3 flex min-h-14 shrink-0 flex-wrap items-center gap-1 rounded-apple-lg border border-border px-3 py-2 sm:mx-5">
      <h1 className="mr-auto min-w-0 truncate px-2 font-semibold">{project.name}</h1>
      <button type="button" className={toolbarButton + ' px-3'}
        disabled={!session} onClick={onNewSession}>
        <Plus size={17} />新会话
      </button>
      <button type="button" className={toolbarButton + ' w-9'} aria-label="会话日志" title="会话日志"
        disabled={!sessionPath} aria-expanded={drawer === 'log'}
        onClick={() => setDrawer(drawer === 'log' ? undefined : 'log')}><List size={17} /></button>
      <button type="button" className={toolbarButton + ' px-3'}
        aria-expanded={drawer === 'files'} onClick={() => {
          if (drawer !== 'files') sourcesSaved();
          setDrawer(drawer === 'files' ? undefined : 'files');
        }}>
        <FolderOpen size={17} />项目资料
      </button>
    </header>
    {(error || docs.error || sources.error) &&
      <p role="alert" className="px-5 text-sm text-danger">{error || docs.error || sources.error}</p>}
    <ProjectChat key={sessionPath ?? 'new'} sessionsPath={base + '/sessions'} path={sessionPath} sourcesReady={sourcesReady}
      reasoningEffort={reasoningEffort} onReasoningEffortChange={onReasoningEffortChange}
      onSessionStarted={onSessionStarted} onTurnFinished={onTurnFinished} onTurnOpen={setTurnOpen} />
    {drawer === 'log' && sessionPath && <SessionLog key={sessionPath} path={sessionPath} onClose={() => setDrawer(undefined)} />}
    <aside hidden={drawer !== 'files'} className="project-drawer space-y-3">
      <button className="ml-auto block rounded-lg p-2 hover:bg-input" aria-label="关闭项目资料"
        onClick={() => setDrawer(undefined)}><X size={18} /></button>
      <ProjectSources base={base} generation={sourcesGeneration} pending={turnOpen} onSaved={sourcesSaved} />
    <section className={panel}>
      <h3 className="font-semibold">项目资料与记忆</h3>
      <ImportNote base={base} onImport={saved => {
        docs.setData(items => [...(items ?? []), saved]);
        select(saved.id);
        sourcesSaved();
      }} />
      <label className="block text-sm">上传 Markdown
        <input type="file" accept=".md" className="mt-1 block max-w-full file:mr-2 file:rounded-apple file:bg-input file:px-3 file:py-1.5" disabled={!docs.data || uploading}
          onChange={e => { const file = e.target.files?.[0]; e.target.value = ''; if (file) void upload(file); }} />
      </label>
      <div className="flex max-h-64 flex-wrap gap-2 overflow-auto">{docs.data?.map(d =>
        <button key={d.id} className={field} aria-pressed={selected === d.id}
          onClick={() => select(selected === d.id ? undefined : d.id)}>{d.name}</button>
      )}</div>
    </section>
    {selected !== undefined && <Editor key={selected} base={base} id={selected} generation={generation} onSaved={sourcesSaved} />}
    </aside>
  </div>;
}

export default function HomePage() {
  return <Suspense fallback={null}><ProjectsPage /></Suspense>;
}

function ProjectsPage() {
  const query = useSearchParams();
  const router = useRouter();
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  const [adding, setAdding] = useState(false);
  const [reasoningEffort, setReasoningEffort] = useState<ReasoningEffort>('medium');
  useEffect(() => { setSlot(document.getElementById('project-list-slot')); }, []);
  useEffect(() => {
    try {
      const saved = window.localStorage.getItem(reasoningEffortStorageKey());
      if (isReasoningEffort(saved)) setReasoningEffort(saved);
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
  const projects = useResource<Project[]>('/api/projects');
  const [name, setName] = useState('');
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState('');
  const projectId = query.get('project');
  const current = projects.data?.find(project => String(project.id) === projectId) ?? projects.data?.[0];
  const sessionId = current && String(current.id) === projectId ? query.get('session') : null;
  const session = sessionId === null ? current?.sessions[0]
    : current?.sessions.find(item => String(item.id) === sessionId);

  function closeCreate() {
    setAdding(false);
    setName('');
    setError('');
  }

  function onSessionStarted(project: Project, saved: SessionItem, open: boolean) {
    if (open) router.replace(projectHref(project.id, saved.id), { scroll: false });
    projects.setData(items => items?.map(item => item.id === project.id
      ? { ...item, sessions: [saved, ...item.sessions.filter(entry => entry.id !== saved.id)] } : item));
  }

  async function create() {
    if (!name.trim() || creating) return;
    setCreating(true);
    setError('');
    try {
      const saved = await jsonFetch<Project>('/api/projects', {
        method: 'POST', body: JSON.stringify({ name }),
      });
      projects.setData(items => [saved, ...(items ?? [])]);
      closeCreate();
      router.push(projectHref(saved.id));
    } catch (err) { setError(String(err)); }
    finally { setCreating(false); }
  }
  const createForm = <form className="space-y-2 pb-2"
    onKeyDown={event => { if (event.key === 'Escape' && !creating) closeCreate(); }}
    onSubmit={event => { event.preventDefault(); void create(); }}>
    <input autoFocus className={field + ' w-full'} aria-label="项目名称" placeholder="项目名称，如后端开发"
      value={name} maxLength={120} disabled={creating} onChange={event => setName(event.target.value)} />
    <div className="flex gap-2 text-sm">
      <button className={button} disabled={creating || !name.trim()}>创建项目</button>
      <button type="button" className="rounded-lg px-3 py-2 hover:bg-input" disabled={creating}
        onClick={closeCreate}>取消</button>
    </div>
  </form>;
  return <div className="h-full">
    {slot && createPortal(<section className="mt-2 border-t border-border pt-3">
      <div className="flex items-center justify-between px-2 text-sm text-muted">
        <h2>我的项目</h2>
        <button type="button" aria-label="新建项目" title="新建项目" aria-expanded={adding}
          disabled={creating || !projects.data} className="rounded-lg p-2 hover:bg-input"
          onClick={() => { if (adding) closeCreate(); else setAdding(true); }}><SquarePen size={16} /></button>
      </div>
      {adding && current && createForm}
      <ul className="space-y-2">{projects.data?.map(project => <ProjectSection key={project.id}
        project={project} active={project.id === current?.id} sessionId={session?.id} />)}</ul>
      {current && error && <p role="alert">{error}</p>}
    </section>, slot)}
    {current ? <Workspace key={current.id} project={current} session={session} reasoningEffort={reasoningEffort}
      onNewSession={() => router.push(projectHref(current.id, 'new'), { scroll: false })}
      onSessionStarted={(saved, open) => onSessionStarted(current, saved, open)}
      onReasoningEffortChange={changeReasoningEffort} /> :
      <div className="mx-auto flex h-full max-w-sm flex-col justify-center gap-4 p-5">
        <h1 className="text-xl font-semibold">{projects.data ? '创建第一个面试项目' : '正在读取项目…'}</h1>
        {projects.data && (adding ? createForm :
          <button type="button" className={button + ' self-start'} onClick={() => setAdding(true)}>新建项目</button>)}
        {(error || projects.error) && <p role="alert">{error || projects.error}</p>}
      </div>}
  </div>;
}
