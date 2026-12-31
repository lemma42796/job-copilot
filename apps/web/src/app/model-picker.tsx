'use client';

import { useEffect, useId, useRef, useState } from 'react';
import { Check, ChevronDown } from 'lucide-react';
import type { components } from '@jobcopilot/schemas';
import { getStoredSession } from '@/lib/auth';

type Input = components['schemas']['TurnInput'];
export type Model = `${Input['model']}`;
type Effort = `${NonNullable<Input['reasoning_effort']>}`;
type Selection = { model: Model; effort: Effort };
type Preferences = { model: Model; efforts: Record<Model, Effort> };

const qwen = 'qwen3.8-flash';
const deepseek = 'deepseek-flash';
const names = { [qwen]: 'Qwen3.8 Flash', [deepseek]: 'DeepSeek V4.1 Flash' };
const labels = { none: '关闭', low: '低', medium: '中', xhigh: '高', high: '高', max: '最高' };
const options: Record<Model, Effort[]> = {
  [qwen]: ['none', 'low', 'medium', 'xhigh'],
  [deepseek]: ['none', 'low', 'high', 'max'],
};

function storageKey() {
  const email = getStoredSession()?.email?.trim().toLowerCase();
  return 'jobcopilot.reasoning-effort' + (email ? ':' + email : '');
}

function validEffort(model: Model, effort?: string | null): Effort {
  return options[model].find(item => item === effort) ?? (model === qwen ? 'medium' : 'high');
}

export function useModelPicker(available?: Model[]) {
  const [prefs, setPrefs] = useState<Preferences>({
    model: qwen, efforts: { [qwen]: 'medium', [deepseek]: 'high' },
  });
  useEffect(() => {
    try {
      const key = storageKey();
      const saved = JSON.parse(localStorage.getItem(key + ':models') ?? 'null');
      setPrefs({
        model: saved?.model === deepseek ? deepseek : qwen,
        efforts: {
          [qwen]: validEffort(qwen, saved?.efforts?.[qwen] ?? localStorage.getItem(key)),
          [deepseek]: validEffort(deepseek, saved?.efforts?.[deepseek]),
        },
      });
    } catch { /* 禁用本地存储时仍可在当前页面切换。 */ }
  }, []);

  function select(model: Model, effort = prefs.efforts[model]) {
    const next = { model, efforts: { ...prefs.efforts, [model]: effort } };
    setPrefs(next);
    try {
      localStorage.setItem(storageKey() + ':models', JSON.stringify(next));
    } catch { /* 仅保留内存中的偏好。 */ }
  }
  const models: Model[] = available?.filter(model => Object.hasOwn(names, model)) ?? [qwen];
  const model = prefs.model;
  return { models, model, effort: prefs.efforts[model], select, available: models.includes(model) };
}

export type Picker = ReturnType<typeof useModelPicker>;

export function turnSelection(picker: Picker, run?: components['schemas']['RunStatus'] | null): Selection {
  if (!run) return { model: picker.model, effort: picker.effort };
  const model = run.model === deepseek ? deepseek : qwen;
  return { model, effort: validEffort(model, run.reasoning_effort) };
}

export function ModelPicker({ picker, selection, disabled }: {
  picker: Picker; selection: Selection; disabled: boolean;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const { model, effort } = selection;
  const expanded = open && !disabled;

  useEffect(() => {
    if (disabled) setOpen(false);
    if (!expanded) return;
    function outside(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [disabled, expanded]);

  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  return <div ref={root} className="sm:relative" onBlur={event => {
    if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false);
  }} onKeyDown={event => {
    if (event.key === 'Escape' && expanded) { event.preventDefault(); close(); }
  }}>
    <button ref={trigger} type="button" aria-expanded={expanded} aria-controls={expanded ? id : undefined}
      disabled={disabled} className="flex h-9 items-center gap-2 whitespace-nowrap rounded-full bg-input px-3 text-[13px] font-medium enabled:hover:bg-border max-sm:gap-1 max-sm:px-2 max-sm:text-xs"
      onClick={() => setOpen(value => !value)}>
      {names[model]}
      <span className="border-l border-border pl-2 text-muted max-sm:pl-1">{labels[effort]}</span>
      <ChevronDown size={14} className={expanded ? 'rotate-180' : ''} />
    </button>
    {expanded && <div id={id} role="group" aria-label="模型与推理强度"
      className="absolute right-0 bottom-full z-20 mb-3 max-h-[60dvh] w-[min(298px,calc(100vw-56px))] overflow-y-auto rounded-[18px] border border-border bg-surface p-2 shadow-apple max-sm:w-full">
      <p className="px-2.5 py-1.5 text-xs text-muted">模型</p>
      {picker.models.map(item => <button key={item} type="button" aria-pressed={item === model}
        onClick={() => picker.select(item)}
        className={'flex h-11 w-full items-center justify-between rounded-[10px] px-2.5 text-sm font-medium ' +
          (item === model ? 'bg-accent/8' : 'hover:bg-input')}>
        {names[item]}{item === model && <Check size={16} className="text-accent" />}
      </button>)}
      <p className="mx-1.5 mt-2 border-t border-border px-1 pt-3 pb-2 text-xs text-muted">推理强度</p>
      <div role="group" aria-label="推理强度" className="mx-1 mb-1 flex rounded-xl bg-input p-[3px]">
        {options[model].map(item => <button key={item} type="button" aria-pressed={item === effort}
          className={'h-9 flex-1 rounded-lg text-[13px] ' + (item === effort ? 'bg-surface font-medium shadow-apple-sm' : 'text-muted hover:text-foreground')}
          onClick={() => { picker.select(model, item); close(); }}>{labels[item]}</button>)}
      </div>
    </div>}
  </div>;
}
