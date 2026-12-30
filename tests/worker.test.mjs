import test from 'node:test';
import assert from 'node:assert/strict';
import worker from '../deploy/worker.mjs';

test('reject oversized requests before buffering', async () => {
  const req = new Request('https://example.org/api/verify/precheck', {
    method: 'POST', headers: {'cf-connecting-ip': '192.0.2.8', 'content-length': '262145'}
  });
  assert.equal((await worker.fetch(req, {})).status, 413);
});

test('only public verification routes reach the app', async () => {
  for (const path of ['/api/admin/bans', '/api/internal/ban', '/docs', '/verify/extra']) {
    assert.equal((await worker.fetch(new Request('https://example.org' + path), {})).status, 404);
  }
});

test('forward only a verified visitor address and keep the token and body', async () => {
  const req = new Request('https://example.org/api/verify/submit?t=example', {
    method: 'POST', body: '{}', headers: {'cf-connecting-ip': '192.0.2.8',
      'x-forwarded-for': '192.0.2.9', 'x-admin-key': 'private'}
  });
  const res = await worker.fetch(req, {APP: {async fetch(r) {
    assert.equal(r.url, 'http://app:8000/api/verify/submit?t=example');
    assert.equal(r.headers.get('x-forwarded-for'), '192.0.2.8');
    assert.equal(r.headers.has('x-admin-key'), false);
    assert.equal(await r.text(), '{}');
    return new Response('ok');
  }}});
  assert.equal(res.headers.get('cache-control'), 'no-store');
});
