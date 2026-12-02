'use client';

import { useEffect, useState } from 'react';
import { Select } from '@/components/ui/select';
import { jsonFetch } from '@/lib/api';

type Choice = { id: number; title: string | null };
type Target = { jd_id: number; interview_date: string | null; priority: boolean };
type Sources = { jobs: Choice[]; resumes: Choice[]; resume_id: number | null; targets: Target[] };
type Job = { id?: number; title: string; raw_text: string; updated_at?: string };
type Resume = { id?: number; title: string; content: string; updated_at?: string };

export function ProjectSources({ base, pending, onSaved }: {
  base: string; pending: boolean; onSaved: () => void;
}) {
  const [sources, setSources] = useState<Sources>();
  const [jobDraft, setJobDraft] = useState<Job>();
  const [editor, setEditor] = useState<Resume>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  useEffect(() => {
    let active = true;
    jsonFetch<Sources>(base + '/sources').then(data => { if (active) setSources(data); })
      .catch(err => { if (active) setError(String(err)); });
    return () => { active = false; };
  }, [base]);

  function change(next: Sources) {
    setSources(next);
    setStatus('选择尚未保存');
  }
  async function action(fn: () => Promise<void>) {
    setBusy(true);
    setError('');
    try { await fn(); } catch (err) { setError(String(err)); }
    finally { setBusy(false); }
  }
  async function save() {
    if (!sources) return;
    await jsonFetch(base + '/sources', { method: 'PUT',
      body: JSON.stringify({ targets: sources.targets, resume_id: sources.resume_id }) });
    setStatus('选择已保存');
    onSaved();
  }
  async function saveResume() {
    if (!sources || !editor) return;
    const url = base + '/resumes' + (editor.id ? '/' + editor.id : '');
    const saved = await jsonFetch<Choice>(url, { method: editor.id ? 'PUT' : 'POST', body: JSON.stringify(editor) });
    change({ ...sources, resumes: [saved, ...sources.resumes.filter(r => r.id !== saved.id)], resume_id: saved.id });
    setEditor(undefined);
  }
  async function saveJob() {
    if (!sources || !jobDraft) return;
    const saved = await jsonFetch<Choice>(base + '/jobs' + (jobDraft.id ? '/' + jobDraft.id : ''), {
      method: jobDraft.id ? 'PUT' : 'POST', body: JSON.stringify(jobDraft),
    });
    setSources({ ...sources, jobs: [saved, ...sources.jobs.filter(j => j.id !== saved.id)],
      targets: jobDraft.id ? sources.targets : [...sources.targets,
        { jd_id: saved.id, interview_date: null, priority: false }] });
    setJobDraft(undefined);
    onSaved();
  }
  const btn = 'rounded-apple border border-border px-3 py-1 disabled:opacity-50';
  const textarea = 'block min-h-32 w-full rounded-apple border border-border p-2';
  return <section className="space-y-3 rounded-apple border border-border p-4">
    <h3 className="font-semibold">目标岗位与简历</h3>
    {sources && <fieldset disabled={busy || pending} className="space-y-3">
      <button className={btn} onClick={() => setJobDraft({ title: '', raw_text: '' })}>添加岗位</button>
      {jobDraft && <div className="space-y-2">
        <input className={btn} aria-label="岗位名称" placeholder="岗位名称" value={jobDraft.title ?? ''}
          maxLength={255} onChange={e => setJobDraft({ ...jobDraft, title: e.target.value })} />
        <textarea className={textarea} aria-label="岗位说明" placeholder="粘贴岗位说明"
          value={jobDraft.raw_text} onChange={e => setJobDraft({ ...jobDraft, raw_text: e.target.value })} />
        <button className={btn} disabled={!jobDraft.title?.trim() || !jobDraft.raw_text.trim()}
          onClick={() => void action(saveJob)}>保存岗位</button>
        <button className={btn} onClick={() => setJobDraft(undefined)}>取消</button>
      </div>}
      <ul className="max-h-56 space-y-2 overflow-auto">{sources.jobs.map(job => {
        const target = sources.targets.find(t => t.jd_id === job.id);
        return <li key={job.id} className="flex flex-wrap items-center gap-3">
          <label><input type="checkbox" checked={!!target} onChange={e => change({ ...sources,
            targets: e.target.checked ? [...sources.targets, { jd_id: job.id, interview_date: null, priority: false }]
              : sources.targets.filter(t => t.jd_id !== job.id) })} /> {job.title || '岗位 #' + job.id}</label>
          <button className={btn} onClick={() => void action(async () =>
            setJobDraft(await jsonFetch<Job>(base + '/jobs/' + job.id)))}>编辑共用岗位</button>
          {target && <>
            <label>面试日期 <input type="date" className={btn} value={target.interview_date ?? ''} onChange={e =>
              change({ ...sources, targets: sources.targets.map(t => t === target ? { ...t, interview_date: e.target.value || null } : t) })} /></label>
            <label><input type="checkbox" checked={target.priority} onChange={e =>
              change({ ...sources, targets: sources.targets.map(t => ({ ...t, priority: t === target && e.target.checked })) })} /> 优先准备</label>
          </>}
        </li>;
      })}</ul>
      <div className="flex flex-wrap items-center gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="shrink-0">简历</span>
          <Select label="简历" value={sources.resume_id == null ? 'none' : String(sources.resume_id)}
            disabled={busy || pending} className="py-1"
            options={[
              { value: 'none', label: '暂不选用' },
              ...sources.resumes.map(r => ({ value: String(r.id), label: r.title || '简历 #' + r.id })),
            ]}
            onValueChange={value => {
              change({ ...sources, resume_id: Number(value) || null });
              setEditor(undefined);
            }} />
        </div>
        <button className={btn} onClick={() => setEditor({ title: '', content: '' })}>新增简历</button>
        {sources.resume_id && <button className={btn} onClick={() => void action(async () =>
          setEditor(await jsonFetch<Resume>(base + '/resumes/' + sources.resume_id)))}>编辑共用简历</button>}
      </div>
      {editor && <div className="space-y-2">
        <input className={btn} placeholder="简历名称" aria-label="简历名称" value={editor.title ?? ''}
          onChange={e => setEditor({ ...editor, title: e.target.value })} />
        <textarea className={textarea} aria-label="简历原文" placeholder="粘贴简历原文"
          value={editor.content} onChange={e => setEditor({ ...editor, content: e.target.value })} />
        <button className={btn} disabled={!editor.title?.trim() || !editor.content.trim()}
          onClick={() => void action(saveResume)}>保存简历</button>
        <button className={btn} onClick={() => setEditor(undefined)}>取消</button>
      </div>}
      <div className="flex flex-wrap items-center gap-2">
        <button className={btn} disabled={!!editor} onClick={() => void action(save)}>保存选择</button>
        <span className="text-sm text-muted">{status}</span>
      </div>
    </fieldset>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
