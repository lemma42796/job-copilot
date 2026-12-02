'use client';

import { useState } from 'react';
import { getQuizSession, jsonFetch, listQuizSessions } from '@/lib/api';
import type { QuizSessionDetail, QuizSessionListItem } from '@/lib/api';

type Note = { id: number; folder_path: string[]; title: string };
type Document = { id: number; name: string };
const control = 'rounded-lg border border-border px-3 py-1.5 disabled:opacity-50';

export function ImportNote({ base, onImport }: { base: string; onImport: (doc: Document) => void }) {
  const [notes, setNotes] = useState<Note[]>();
  const [note, setNote] = useState<Note>();
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function open() {
    setBusy(true);
    setError('');
    try { setNotes(await jsonFetch<Note[]>(base + '/legacy-notes')); }
    catch (err) { setError(String(err)); }
    finally { setBusy(false); }
  }
  async function copy() {
    if (!note) return;
    setBusy(true);
    setError('');
    try {
      const saved = await jsonFetch<Document>(base + '/legacy-notes/' + note.id, {
        method: 'POST', body: JSON.stringify({ name }),
      });
      onImport(saved);
      setNotes(undefined);
      setNote(undefined);
    } catch (err) { setError(String(err)); }
    finally { setBusy(false); }
  }
  return <div className="space-y-2">
    <button className={control} disabled={busy} onClick={open}>从旧笔记导入</button>
    {notes && (notes.length ? <div className="space-y-2">
      <select className="w-full" aria-label="旧笔记" value={note?.id ?? ''} onChange={e => {
        const item = notes.find(n => n.id === Number(e.target.value));
        setNote(item);
        const title = item?.title.replace(/[/\\]/g, '-') || '笔记';
        setName(/\.md$/i.test(title) ? title : title + '.md');
      }}>
        <option value="">选择笔记</option>
        {notes.map(n => <option key={n.id} value={n.id}>{[...n.folder_path, n.title].join('/')}</option>)}
      </select>
      {note && <><input aria-label="导入文件名" className={control} value={name}
        onChange={e => setName(e.target.value)} />
        <button className={control} disabled={busy || !name.trim()} onClick={copy}>复制到项目</button></>}
    </div> : <p>没有旧笔记</p>)}
    {error && <p role="alert">{error}</p>}
  </div>;
}

export function PracticeHistory() {
  const [items, setItems] = useState<QuizSessionListItem[]>();
  const [cursor, setCursor] = useState<number | null>(null);
  const [detail, setDetail] = useState<QuizSessionDetail>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function load(id?: number) {
    setBusy(true);
    setError('');
    try {
      if (id !== undefined) setDetail(await getQuizSession(id));
      else {
        const page = await listQuizSessions({ cursor });
        setItems(previous => [...(previous ?? []), ...page.items]);
        setCursor(page.next_cursor);
      }
    } catch (err) { setError(String(err)); }
    finally { setBusy(false); }
  }
  return <details className="space-y-2 rounded-xl border border-border p-4"
    onToggle={e => { if (e.currentTarget.open && !items && !busy) void load(); }}>
    <summary className="cursor-pointer">账号历史练习</summary>
    {items?.length === 0 && <p>没有历史练习</p>}
    {items?.map(item => <button className="block text-left" key={item.id} disabled={busy}
      onClick={() => void load(item.id)}>{item.started_at.slice(0, 10)}　{item.query || '未命名练习'}</button>)}
    {cursor !== null && <button className={control} disabled={busy} onClick={() => void load()}>更多记录</button>}
    {busy && <p role="status">读取中…</p>}
    {detail && <article className="space-y-3 whitespace-pre-wrap">
      <h3 className="font-semibold">{detail.query}</h3>
      {detail.questions.map(q => <section key={q.order_index}>
        <h4>{q.question.prompt}</h4>
        {(q.answer_turns?.length ? q.answer_turns.map(t => t.text) : [q.user_answer]).map((answer, i) =>
          answer && <p key={i}>作答：{answer}</p>)}
        {q.scores?.total != null && <p>得分：{q.scores.total}</p>}
        {q.coach_message && <p>{q.coach_message}</p>}
        {q.reference_answer && <p>参考答案：{q.reference_answer}</p>}
      </section>)}
      <p>{detail.summary?.markdown || detail.summary?.headline}</p>
    </article>}
    {error && <p role="alert">{error}</p>}
  </details>;
}
