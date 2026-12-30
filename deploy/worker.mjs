const reads = new Set(['/health', '/verify', '/static/verify.css', '/static/verify.js', '/privacy', '/terms']);
const writes = new Set(['/api/verify/precheck', '/api/verify/submit']);

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const post = request.method === 'POST';
    if (!(post ? writes.has(url.pathname) : request.method === 'GET' && reads.has(url.pathname))) {
      return new Response('Not found', {status: 404});
    }
    if (url.protocol !== 'https:') return new Response('HTTPS required', {status: 403});
    const ip = request.headers.get('cf-connecting-ip');
    if (!ip) return new Response('Missing client address', {status: 400});
    const headers = new Headers({'x-forwarded-for': ip, 'x-forwarded-proto': 'https'});
    for (const key of ['content-type', 'user-agent', 'cookie', 'accept', 'accept-language', 'origin']) {
      if (request.headers.has(key)) headers.set(key, request.headers.get(key));
    }
    const limit = 256 * 1024;
    if (Number(request.headers.get('content-length')) > limit) return new Response(null, {status: 413});
    let body = null;
    if (post && request.body) {
      const reader = request.body.getReader();
      const buffer = new Uint8Array(limit);
      let used = 0;
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        if (used + value.length > limit) {
          await reader.cancel();
          return new Response(null, {status: 413});
        }
        buffer.set(value, used);
        used += value.length;
      }
      body = buffer.subarray(0, used);
    }
    const upstream = new Request('http://app:8000' + url.pathname + url.search, {
      method: request.method, headers, body, redirect: 'manual'
    });
    const result = await env.APP.fetch(upstream);
    const response = new Response(result.body, result);
    response.headers.set('cache-control', 'no-store');
    response.headers.set('referrer-policy', 'no-referrer');
    return response;
  }
};
