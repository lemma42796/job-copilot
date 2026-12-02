'use client';

import { PanelLeftClose, PanelLeftOpen } from 'lucide-react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useEffect, useState } from 'react';
import { cn } from '@/lib/utils';

import { AccountSettings } from './account-settings';

export function Sidebar() {
  const pathname = usePathname();
  const [collapsed, setCollapsed] = useState(false);

  useEffect(() => {
    const raw = window.localStorage.getItem('jobcopilot.sidebar.collapsed');
    if (raw === 'true') setCollapsed(true);
  }, []);

  const toggleCollapsed = () => {
    setCollapsed((value) => {
      const next = !value;
      window.localStorage.setItem('jobcopilot.sidebar.collapsed', String(next));
      return next;
    });
  };

  return (
    <aside
      className={cn(
        'flex shrink-0 flex-col border-border transition-[width] duration-200 ease-apple',
        pathname === '/'
          ? 'chat-glass relative z-0 my-3 ml-2 rounded-apple-lg border [--chat-glass-tint:var(--color-system-gray-6)]'
          : 'vibrancy-sidebar h-screen border-r',
        collapsed ? 'w-16' : 'w-[220px]',
      )}
    >
      <div className={cn('px-3 pt-3 pb-2', collapsed ? 'flex justify-center' : '')}>
        <button
          type="button"
          onClick={toggleCollapsed}
          className={cn(
            'flex size-8 items-center justify-center rounded-lg text-muted transition-colors hover:bg-black/[0.05] hover:text-foreground',
            collapsed ? '' : 'ml-auto',
          )}
          title={collapsed ? '展开边栏' : '收起边栏'}
          aria-label={collapsed ? '展开边栏' : '收起边栏'}
        >
          {collapsed ? <PanelLeftOpen className="size-4" /> : <PanelLeftClose className="size-4" />}
        </button>
      </div>

      <nav className={cn('flex-1 overflow-y-auto pb-6', collapsed ? 'px-2' : 'px-3')}>
        {pathname !== '/' && <Link href="/">面试项目</Link>}
        {pathname === '/' && <div id="project-list-slot" hidden={collapsed} />}
      </nav>
      <AccountSettings collapsed={collapsed} />
    </aside>
  );
}
