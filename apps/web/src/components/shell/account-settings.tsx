'use client';

import { Settings } from 'lucide-react';
import { useEffect, useId, useRef, useState } from 'react';

import { getBalance, getCurrentUser } from '@/lib/api';
import { clearSession, getStoredSession, subscribe } from '@/lib/auth';
import { cn } from '@/lib/utils';

type Account = { email: string | null; balance?: string | null; frozen?: string };

function AccountDetails() {
  const [account, setAccount] = useState<Account | null>();

  useEffect(() => {
    let request: AbortController | undefined;

    async function refresh() {
      request?.abort();
      const session = getStoredSession();
      if (!session) {
        setAccount(null);
        return;
      }

      setAccount({ email: session.email });
      request = new AbortController();
      const { signal } = request;
      const [user, balance] = await Promise.allSettled([getCurrentUser(signal), getBalance(signal)]);
      if (signal.aborted) return;
      setAccount({
        email: user.status === 'fulfilled' ? user.value.email : session.email,
        frozen: balance.status === 'fulfilled' ? balance.value.frozen_cny : undefined,
        balance: balance.status === 'fulfilled' ? balance.value.balance_cny : null,
      });
    }

    void refresh();
    const unsubscribe = subscribe(() => { void refresh(); });
    return () => {
      unsubscribe();
      request?.abort();
    };
  }, []);

  if (account === undefined) return <p role="status" className="text-muted">正在读取账号…</p>;
  if (account === null) return <a href="/login" className="text-accent hover:underline">登录</a>;

  const balanceText = account.balance === undefined ? '读取中…'
    : account.balance === null ? '暂不可用' : `¥${Number(account.balance).toFixed(2)}`;

  return (
    <>
      <dl className="space-y-3">
        <div>
          <dt className="text-muted">账号</dt>
          <dd className="mt-1 wrap-anywhere">{account.email ?? '已登录'}</dd>
        </div>
        <div className="flex items-center justify-between gap-2">
          <dt className="text-muted">可用余额</dt>
          <dd className="tabular-nums">{balanceText}</dd>
        </div>
        {Number(account.frozen) > 0 && (
          <div className="flex items-center justify-between gap-2">
            <dt className="text-muted">冻结金额</dt>
            <dd className="tabular-nums">¥{account.frozen}</dd>
          </div>
        )}
      </dl>
      <button
        type="button"
        className="mt-3 w-full rounded-apple px-2 py-1.5 text-left text-danger hover:bg-input"
        onClick={() => {
          clearSession();
          window.location.href = '/login?manual=1';
        }}
      >
        退出登录
      </button>
    </>
  );
}

export function AccountSettings({ collapsed }: { collapsed: boolean }) {
  const id = useId();
  const panel = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);

  return (
    <div className="mx-3 shrink-0 border-t border-border pt-2 pb-8">
      <button
        type="button"
        aria-label="设置"
        title={collapsed ? '设置' : undefined}
        popoverTarget={id}
        className={cn(
          'flex h-8 items-center rounded-lg text-sm hover:bg-input focus-visible:outline-2 focus-visible:outline-accent',
          collapsed ? 'mx-auto w-8 justify-center' : 'w-full gap-2 px-2',
        )}
        onClick={event => {
          if (!panel.current) return;
          const bounds = event.currentTarget.getBoundingClientRect();
          panel.current.style.left = `${bounds.left}px`;
          panel.current.style.bottom = `${window.innerHeight - bounds.top + 8}px`;
        }}
      >
        <Settings size={16} className="shrink-0 text-muted" />
        {!collapsed && '设置'}
      </button>
      <div
        id={id}
        ref={panel}
        popover="auto"
        aria-label="设置"
        role="region"
        className="fixed inset-auto m-0 max-h-[calc(100dvh-6rem)] w-64 max-w-[calc(100%-2rem)] overflow-y-auto rounded-apple-lg border border-border bg-surface p-4 text-sm text-foreground shadow-apple"
        onToggle={event => setOpen(event.newState === 'open')}
      >
        {open && <AccountDetails />}
      </div>
    </div>
  );
}
