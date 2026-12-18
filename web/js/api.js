// JSON API wrapper: adds the per-start token, JSON bodies, timeouts and typed errors.
// Errors are thrown as ApiError and NOT auto-toasted (use ui.errorToast(err)).

export class ApiError extends Error {
  constructor({status = 0, code = 'error', key = null, message = '', params = {}, method = '', path = ''} = {}) {
    super(message || code);
    this.name = 'ApiError';
    this.status = status; this.code = code; this.key = key || `error.${code}`;
    this.params = params || {}; this.method = method; this.path = path;
  }
}

function readToken() {
  const m = document.querySelector('meta[name="asm-token"]');
  let tok = m ? m.getAttribute('content') : '';
  if (!tok || tok.startsWith('__')) {
    // dev fallbacks: ?token=… in the URL, or remembered from a previous load
    const q = new URLSearchParams(location.search).get('token');
    try { tok = q || sessionStorage.getItem('asm.token') || ''; } catch (e) { tok = q || ''; }
  }
  try { if (tok) sessionStorage.setItem('asm.token', tok); } catch (e) { /* ignore */ }
  return tok;
}

export const token = readToken();

async function request(method, path, body, opts = {}) {
  const url = path.startsWith('/') ? path : '/' + path;
  const headers = {'X-ASM-Token': token, 'Accept': 'application/json'};
  const init = {method, headers, credentials: 'same-origin', cache: 'no-store'};
  if (body !== undefined && method !== 'GET') {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body ?? {});
  } else if (method !== 'GET' && method !== 'HEAD') {
    headers['Content-Type'] = 'application/json';
    init.body = '{}';
  }
  const ctrl = new AbortController();
  const timeout = opts.timeout ?? 30000;
  const timer = timeout ? setTimeout(() => ctrl.abort(), timeout) : null;
  if (opts.signal) opts.signal.addEventListener('abort', () => ctrl.abort());
  init.signal = ctrl.signal;
  let res;
  try {
    res = await fetch(url, init);
  } catch (e) {
    const aborted = e && e.name === 'AbortError';
    throw new ApiError({status: 0, code: aborted ? 'timeout' : 'network', key: aborted ? 'error.timeout' : 'error.network',
      message: aborted ? 'The manager did not answer in time.' : 'The manager is not reachable.', method, path});
  } finally { if (timer) clearTimeout(timer); }
  if (opts.raw) {
    if (!res.ok) throw await toError(res, method, path);
    return res;
  }
  if (res.status === 204) return null;
  const ct = res.headers.get('Content-Type') || '';
  let data = null;
  if (ct.includes('json')) { try { data = await res.json(); } catch (e) { data = null; } }
  else { const txt = await res.text(); data = txt; }
  if (!res.ok) throw toErrorFromData(res.status, data, method, path);
  return data;
}

async function toError(res, method, path) {
  let data = null;
  try { data = await res.json(); } catch (e) { /* not json */ }
  return toErrorFromData(res.status, data, method, path);
}

function toErrorFromData(status, data, method, path) {
  const e = data && typeof data === 'object' && data.error ? data.error : {};
  const code = e.code || (status === 404 ? 'not_found' : status === 401 || status === 403 ? 'forbidden' : status >= 500 ? 'server_error' : 'http_' + status);
  return new ApiError({status, code, key: e.key || `error.${code}`, message: e.message || (typeof data === 'string' ? data.slice(0, 300) : `HTTP ${status}`),
    params: e.params || {}, method, path});
}

export const api = {
  get: (path, opts) => request('GET', path, undefined, opts),
  post: (path, body, opts) => request('POST', path, body, opts),
  put: (path, body, opts) => request('PUT', path, body, opts),
  patch: (path, body, opts) => request('PATCH', path, body, opts),
  del: (path, body, opts) => request('DELETE', path, body, opts),
  token,
  /** Download a file endpoint (token header) and save it via a blob link. */
  async download(path, filename) {
    const res = await request('GET', path, undefined, {raw: true, timeout: 0});
    const blob = await res.blob();
    const cd = res.headers.get('Content-Disposition') || '';
    const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename || (m ? decodeURIComponent(m[1]) : 'download');
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  },
  /** URL for EventSource (SSE can't send headers). */
  eventsUrl(lastId) { return `/api/events?token=${encodeURIComponent(token)}` + (lastId ? `&last_event_id=${lastId}` : ''); },
};
export default api;
