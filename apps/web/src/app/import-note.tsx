'use client';

import { useState } from 'react';
import { Select } from '@/components/ui/select';
import { jsonFetch } from '@/lib/api';

type Note = { id: number; folder_path: string[]; title: string };
type Document = { id: number; name: string };
const control = 'rounded-apple border border-border px-3 py-1.5 disabled:opacity-50';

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
      <Select className="w-full" label="旧笔记" value={note ? String(note.id) : 'none'}
        options={[
          { value: 'none', label: '选择笔记' },
          ...notes.map(n => ({ value: String(n.id), label: [...n.folder_path, n.title].join('/') })),
        ]}
        onValueChange={value => {
          const item = notes.find(n => n.id === Number(value));
          setNote(item);
          const title = item?.title.replace(/[/\\]/g, '-') || '笔记';
          setName(/\.md$/i.test(title) ? title : title + '.md');
        }} />
      {note && <><input aria-label="导入文件名" className={control} value={name}
        onChange={e => setName(e.target.value)} />
        <button className={control} disabled={busy || !name.trim()} onClick={copy}>复制到项目</button></>}
    </div> : <p>没有旧笔记</p>)}
    {error && <p role="alert">{error}</p>}
  </div>;
}
