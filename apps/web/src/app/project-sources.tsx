'use client';

import { useEffect, useRef, useState } from 'react';
import { Select } from '@/components/ui/select';
import { ApiError, jsonFetch } from '@/lib/api';

type Choice = { id: number; title: string | null };
type Target = { jd_id: number; interview_date: string | null; priority: boolean };
type Selection = { resume_id: number | null; targets: Target[]; revision: number };
type Sources = Selection & { jobs: Choice[]; resumes: Choice[] };
type Job = { id?: number; title: string; raw_text: string; updated_at?: string };
type Resume = { id: number; title: string; content: string; updated_at: string };

export function ProjectSources({ base, generation, pending, onSaved }: {
  base: string; generation: number; pending: boolean; onSaved: () => void;
}) {
  const [sources, setSources] = useState<Sources>();
  const [resumeDraft, setResumeDraft] = useState<number | null>();
  const [targetDrafts, setTargetDrafts] = useState<Record<number, Target | null>>({});
  const [jobDraft, setJobDraft] = useState<Job>();
  const [editor, setEditor] = useState<Resume>();
  const resumeFile = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  useEffect(() => {
    let active = true;
    jsonFetch<Sources>(base + '/sources').then(data => { if (active) setSources(data); })
      .catch(err => { if (active) setError(String(err)); });
    return () => { active = false; };
  }, [base, generation]);

  const resumeId = resumeDraft !== undefined && (resumeDraft === null || sources?.resumes.some(r => r.id === resumeDraft))
    ? resumeDraft : sources?.resume_id;
  const targets = sources?.jobs.flatMap(job => {
    const target = job.id in targetDrafts ? targetDrafts[job.id] : sources.targets.find(t => t.jd_id === job.id);
    return target ? [target] : [];
  }) ?? [];
  const dirty = sources != null && (sources.resume_id !== resumeId || sources.targets.length !== targets.length ||
    targets.some(target => {
      const saved = sources.targets.find(item => item.jd_id === target.jd_id);
      return !saved || saved.priority !== target.priority || saved.interview_date !== target.interview_date;
    }));

  function changeTargets(next: Record<number, Target | null>) {
    setTargetDrafts(previous => ({ ...previous, ...next }));
    setStatus('');
  }
  function chooseResume(id: number | null) {
    setResumeDraft(id === sources?.resume_id ? undefined : id);
    setStatus('');
    setEditor(undefined);
  }
  async function action(fn: () => Promise<void>) {
    setBusy(true);
    setError('');
    try { await fn(); } catch (err) { setError(String(err)); }
    finally { setBusy(false); }
  }
  async function save() {
    if (!sources || !dirty) return;
    try {
      const saved = await jsonFetch<Selection>(base + '/sources', { method: 'PUT',
        body: JSON.stringify({ targets, resume_id: resumeId, revision: sources.revision }) });
      setSources({ ...sources, ...saved });
      setTargetDrafts({});
      setResumeDraft(undefined);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) onSaved();
      throw err;
    }
    setStatus('选择已保存');
    onSaved();
  }
  async function uploadResume(file: File) {
    if (file.size > 10 * 1024 * 1024) throw new Error('简历文件不能超过 10 MB');
    const body = new FormData();
    body.append('file', file);
    const saved = await jsonFetch<Choice>(base + '/resumes/upload', { method: 'POST', body });
    setSources(previous => previous && { ...previous, resumes: [saved, ...previous.resumes] });
    chooseResume(saved.id);
  }
  async function saveResume() {
    if (!sources || !editor) return;
    await jsonFetch<Choice>(base + '/resumes/' + editor.id, { method: 'PUT', body: JSON.stringify(editor) });
    setEditor(undefined);
    onSaved();
  }
  async function saveJob() {
    if (!sources || !jobDraft) return;
    await jsonFetch<Choice>(base + '/jobs' + (jobDraft.id ? '/' + jobDraft.id : ''), {
      method: jobDraft.id ? 'PUT' : 'POST', body: JSON.stringify(jobDraft),
    });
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
        const target = targets.find(t => t.jd_id === job.id);
        return <li key={job.id} className="flex flex-wrap items-center gap-3">
          <label><input type="checkbox" checked={!!target} onChange={e => changeTargets({
            [job.id]: e.target.checked ? sources.targets.find(t => t.jd_id === job.id) ??
              { jd_id: job.id, interview_date: null, priority: false } : null,
          })} /> {job.title || '岗位 #' + job.id}</label>
          <button className={btn} onClick={() => void action(async () =>
            setJobDraft(await jsonFetch<Job>(base + '/jobs/' + job.id)))}>编辑共用岗位</button>
          {target && <>
            <label>面试日期 <input type="date" className={btn} value={target.interview_date ?? ''} onChange={e =>
              changeTargets({ [job.id]: { ...target, interview_date: e.target.value || null } })} /></label>
            <label><input type="checkbox" checked={target.priority} onChange={e =>
              changeTargets(Object.fromEntries(targets.filter(t => t.priority || t === target).map(t =>
                [t.jd_id, { ...t, priority: t === target && e.target.checked }])))} /> 优先准备</label>
          </>}
        </li>;
      })}</ul>
      <div className="flex flex-wrap items-center gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="shrink-0">简历</span>
          <Select label="简历" value={resumeId == null ? 'none' : String(resumeId)}
            disabled={busy || pending} className="py-1"
            options={[
              { value: 'none', label: '暂不选用' },
              ...sources.resumes.map(r => ({ value: String(r.id), label: r.title || '简历 #' + r.id })),
            ]}
            onValueChange={value => chooseResume(value === 'none' ? null : Number(value))} />
        </div>
        <input ref={resumeFile} type="file" accept=".pdf,.docx,.txt,.md" hidden onChange={event => {
          const file = event.target.files?.[0];
          event.target.value = '';
          if (file) void action(() => uploadResume(file));
        }} />
        <button className={btn} onClick={() => resumeFile.current?.click()}>上传简历</button>
        {resumeId && <button className={btn} onClick={() => void action(async () =>
          setEditor(await jsonFetch<Resume>(base + '/resumes/' + resumeId)))}>编辑共用简历</button>}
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
        <button className={btn} disabled={!dirty || !!editor} onClick={() => void action(save)}>保存选择</button>
        <span role="status" className="text-sm text-muted">{dirty ? '选择尚未保存' : status}</span>
      </div>
    </fieldset>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
