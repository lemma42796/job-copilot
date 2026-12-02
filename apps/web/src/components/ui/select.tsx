'use client';

import * as SelectPrimitive from '@radix-ui/react-select';
import { Check, ChevronDown, ChevronUp } from 'lucide-react';

import { cn } from '@/lib/utils';

type SelectProps = {
  label: string;
  value: string;
  options: readonly { value: string; label: string }[];
  onValueChange: (value: string) => void;
  disabled?: boolean;
  showLabel?: boolean;
  className?: string;
};

const scrollButton = 'flex h-5 shrink-0 items-center justify-center text-muted';

export function Select({ label, value, options, onValueChange, disabled, showLabel, className }: SelectProps) {
  return (
    <SelectPrimitive.Root value={value} onValueChange={disabled ? undefined : onValueChange} disabled={disabled}>
      <SelectPrimitive.Trigger
        aria-label={label}
        className={cn(
          'inline-flex min-w-0 max-w-full cursor-pointer items-center gap-2 rounded-apple border border-border px-3 py-1.5 text-left outline-offset-2 focus-visible:outline-2 focus-visible:outline-accent disabled:cursor-default disabled:opacity-50',
          className,
        )}
      >
        {showLabel && <span className="shrink-0 font-normal text-muted">{label}</span>}
        <span className="min-w-0 flex-1 truncate"><SelectPrimitive.Value /></span>
        <SelectPrimitive.Icon asChild>
          <ChevronDown size={14} className="shrink-0 text-muted" />
        </SelectPrimitive.Icon>
      </SelectPrimitive.Trigger>
      <SelectPrimitive.Portal>
        <SelectPrimitive.Content
          aria-label={label}
          position="popper"
          sideOffset={6}
          className="z-50 flex max-h-[min(18rem,var(--radix-select-content-available-height))] min-w-[var(--radix-select-trigger-width)] max-w-[min(26rem,var(--radix-select-content-available-width))] flex-col overflow-hidden rounded-apple border border-border bg-surface text-sm text-foreground shadow-apple"
        >
          <SelectPrimitive.ScrollUpButton className={scrollButton}>
            <ChevronUp size={14} />
          </SelectPrimitive.ScrollUpButton>
          <SelectPrimitive.Viewport className="min-h-0 p-1">
            {options.map(option => (
              <SelectPrimitive.Item
                key={option.value}
                value={option.value}
                className="flex cursor-default items-center justify-between gap-2 rounded-lg px-2 py-1.5 outline-none data-[state=checked]:bg-selection data-[state=unchecked]:data-highlighted:bg-input"
              >
                <span className="min-w-0 flex-1 [overflow-wrap:anywhere]"><SelectPrimitive.ItemText>{option.label}</SelectPrimitive.ItemText></span>
                <span className="size-4 shrink-0">
                  <SelectPrimitive.ItemIndicator>
                    <Check size={16} className="text-accent" />
                  </SelectPrimitive.ItemIndicator>
                </span>
              </SelectPrimitive.Item>
            ))}
          </SelectPrimitive.Viewport>
          <SelectPrimitive.ScrollDownButton className={scrollButton}>
            <ChevronDown size={14} />
          </SelectPrimitive.ScrollDownButton>
        </SelectPrimitive.Content>
      </SelectPrimitive.Portal>
    </SelectPrimitive.Root>
  );
}
