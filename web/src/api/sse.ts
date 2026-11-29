export interface SseRecord {
  event: string;
  data: string;
  id?: string;
}

/** Parses SSE bytes without treating transient heartbeats as durable cursor updates. */
export async function* parseSse(response: Response, signal?: AbortSignal): AsyncGenerator<SseRecord> {
  if (!response.body) throw new Error('SSE 响应没有正文');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let event = 'message';
  let id: string | undefined;
  let data: string[] = [];

  const dispatch = (): SseRecord | undefined => {
    if (data.length === 0) {
      event = 'message';
      id = undefined;
      return undefined;
    }
    const record = { event, data: data.join('\n'), ...(id === undefined ? {} : { id }) };
    event = 'message';
    id = undefined;
    data = [];
    return record;
  };

  const onAbort = () => void reader.cancel();
  signal?.addEventListener('abort', onAbort, { once: true });
  try {
    let done = false;
    while (!done) {
      const chunk = await reader.read();
      done = chunk.done;
      buffer += decoder.decode(chunk.value, { stream: !done });
      while (true) {
        const lf = buffer.indexOf('\n');
        const cr = buffer.indexOf('\r');
        let index = lf === -1 ? cr : cr === -1 ? lf : Math.min(lf, cr);
        if (index === -1) break;
        if (buffer[index] === '\r' && index === buffer.length - 1 && !done) {
          buffer = buffer.slice(0, index) + buffer.slice(index + 1);
          break;
        }
        const line = buffer.slice(0, index);
        const newlineLength = buffer[index] === '\r' && buffer[index + 1] === '\n' ? 2 : 1;
        buffer = buffer.slice(index + newlineLength);
        if (line === '') {
          const record = dispatch();
          if (record) yield record;
          continue;
        }
        if (line.startsWith(':')) continue;
        const colon = line.indexOf(':');
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? '' : line.slice(colon + 1);
        if (value.startsWith(' ')) value = value.slice(1);
        if (field === 'event') event = value || 'message';
        else if (field === 'data') data.push(value);
        else if (field === 'id' && !value.includes('\0')) id = value;
      }
      if (signal?.aborted) return;
    }
    if (buffer) {
      const line = buffer;
      if (!line.startsWith(':')) {
        const colon = line.indexOf(':');
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? '' : line.slice(colon + 1);
        if (value.startsWith(' ')) value = value.slice(1);
        if (field === 'event') event = value;
        else if (field === 'data') data.push(value);
        else if (field === 'id') id = value;
      }
    }
    const record = dispatch();
    if (record) yield record;
  } finally {
    signal?.removeEventListener('abort', onAbort);
    reader.releaseLock();
  }
}
