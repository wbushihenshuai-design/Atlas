import type { ContractError } from './types';

export interface ApiTransport {
  request<T>(path: string, init?: RequestInit): Promise<T>;
  requestText(path: string, init?: RequestInit): Promise<string>;
  stream(path: string, init?: RequestInit): Promise<Response>;
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly contract: ContractError,
    public readonly retryAfterMs?: number,
  ) {
    super(contract.message);
    this.name = 'ApiError';
  }
}

export async function toApiError(response: Response): Promise<ApiError> {
  let contract: ContractError;
  try {
    const body = (await response.json()) as { error?: ContractError };
    if (!body.error) throw new Error('missing error');
    contract = body.error;
  } catch {
    contract = {
      code: 'INTERNAL',
      message: `请求失败（HTTP ${response.status}）`,
      retryable: response.status === 429 || response.status >= 500,
      request_id: response.headers.get('X-Request-ID') ?? 'req_00000000-0000-7000-8000-000000000000',
    };
  }
  const retryAfter = Number(response.headers.get('Retry-After'));
  return new ApiError(response.status, contract, Number.isFinite(retryAfter) ? retryAfter * 1000 : undefined);
}

export class HttpTransport implements ApiTransport {
  constructor(
    private readonly baseUrl = '',
    // 箭头包装保证自由调用 fetch（this===undefined）；裸 fetch 引用经 this.fetchImpl() 方法调用
    // 会把 this 绑到实例上，浏览器原生 fetch 抛 "Illegal invocation"（真实浏览器验收回归）。
    private readonly fetchImpl: typeof fetch = (input, init) => fetch(input, init),
  ) {}

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
      credentials: 'include',
      ...init,
      headers: { Accept: 'application/json', ...init.headers },
    });
    if (!response.ok) throw await toApiError(response);
    if (response.status === 204) return undefined as T;
    return (await response.json()) as T;
  }

  async requestText(path: string, init: RequestInit = {}): Promise<string> {
    const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
      credentials: 'include',
      ...init,
    });
    if (!response.ok) throw await toApiError(response);
    return response.text();
  }

  async stream(path: string, init: RequestInit = {}): Promise<Response> {
    return this.fetchImpl(`${this.baseUrl}${path}`, {
      credentials: 'include',
      cache: 'no-store',
      ...init,
      headers: { Accept: 'text/event-stream', ...init.headers },
    });
  }
}
