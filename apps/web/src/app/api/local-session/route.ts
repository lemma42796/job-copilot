import { NextRequest, NextResponse } from 'next/server';

export async function POST(request: NextRequest) {
  const email = process.env.LOCAL_DEMO_EMAIL;
  const password = process.env.LOCAL_DEMO_PASSWORD;
  const host = request.headers.get('host');
  const origin = request.headers.get('origin');
  if (process.env.NODE_ENV !== 'development' || !email || !password || !host ||
      !/^(localhost|127\.0\.0\.1)(:\d+)?$/.test(host) || origin !== 'http://' + host) {
    return new Response(null, { status: 404 });
  }
  const response = await fetch('http://127.0.0.1:8000/api/auth/login', {
    method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (!response.ok) return new Response(null, { status: response.status });
  const { access_token } = await response.json();
  return NextResponse.json({ email, access_token }, { headers: { 'Cache-Control': 'no-store' } });
}
