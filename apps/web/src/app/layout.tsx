import type { Metadata } from 'next';
import { Inter } from 'next/font/google';
import type { ReactNode } from 'react';

import { Sidebar } from '@/components/shell/sidebar';

import './globals.css';

const inter = Inter({
  subsets: ['latin'],
  display: 'swap',
  variable: '--font-inter',
});

export const metadata: Metadata = {
  title: 'JobCopilot',
  description: 'AI 求职助手',
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="zh-CN" className={inter.variable}>
      <body className="h-screen overflow-hidden">
        <div className="flex h-screen">
          <Sidebar />
          <main className="min-w-0 flex-1 overflow-x-hidden overflow-y-auto bg-surface">{children}</main>
        </div>
      </body>
    </html>
  );
}
