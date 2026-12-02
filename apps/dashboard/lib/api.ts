export class ApiError extends Error {
  status: number;
  code?: string;
  constructor(status: number, message: string, code?: string) {
    super(message); this.status = status; this.code = code;
  }
}

const base = process.env.NEXT_PUBLIC_API_BASE || 'http://127.0.0.1:8000';

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
  const response = await fetch(`${base}${path}`, { ...init, headers, credentials: 'include', cache: 'no-store' });
  if (!response.ok) {
    let message = `HTTP ${response.status}`; let code: string | undefined;
    try {
      const data = await response.json();
      message = data?.error?.message || data?.detail?.message || data?.detail || message;
      code = data?.error?.code || data?.detail?.code;
    } catch { /* non-JSON error response */ }
    throw new ApiError(response.status, String(message), code);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export const apiBase = base;
