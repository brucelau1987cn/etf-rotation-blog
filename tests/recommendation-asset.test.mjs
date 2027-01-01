import test from 'node:test';
import assert from 'node:assert/strict';
import { gzipSync } from 'node:zlib';

const load = () => import('../functions/data/garden-recommendations.json.js');
const raw = Buffer.from('{"date":"2026-12-30","watch":[{"note":"完整 空格\\n历史"}],"historical_evidence":{"旧":[null,true]}}\n');

function context(asset, { method = 'GET', headers = {} } = {}) {
  return {
    request: new Request('https://example.test/data/garden-recommendations.json?bust=123', { method, headers }),
    env: { ASSETS: { fetch: async request => {
      assert.equal(new URL(request.url).pathname, '/data/garden-recommendations.payload.gz');
      assert.equal(request.method, 'GET');
      assert.equal(request.headers.get('Range'), null);
      return asset();
    } } },
  };
}

test('original route returns exact uncompressed JSON and safe response headers', async () => {
  const { onRequest } = await load();
  const response = await onRequest(context(() => new Response(gzipSync(raw), {
    headers: { 'content-type': 'application/gzip', 'content-length': '999', etag: 'compressed', 'content-encoding': 'identity' },
  }), { headers: { Range: 'bytes=0-1', 'If-None-Match': 'stale' } }));
  assert.equal(response.status, 200);
  assert.match(response.headers.get('content-type'), /application\/json/);
  assert.equal(response.headers.get('content-encoding'), null);
  assert.equal(response.headers.get('content-length'), null);
  assert.equal(response.headers.get('etag'), null);
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), raw);
});

test('HEAD has JSON metadata and no body', async () => {
  const { onRequest } = await load();
  const response = await onRequest(context(() => new Response(gzipSync(raw)), { method: 'HEAD' }));
  assert.equal(response.status, 200);
  assert.equal(await response.text(), '');
});

for (const method of ['GET', 'HEAD']) {
  for (const damage of ['checksum', 'truncated']) {
    test(`${method} rejects ${damage} gzip with valid magic before returning cacheable success`, async () => {
      const { onRequest } = await load();
      const packed = gzipSync(raw);
      if (damage === 'checksum') packed[packed.length - 8] ^= 0xff;
      const damaged = damage === 'truncated' ? packed.subarray(0, packed.length - 4) : packed;
      assert.deepEqual([...damaged.subarray(0, 3)], [0x1f, 0x8b, 8]);
      const response = await onRequest(context(() => new Response(damaged), { method }));
      // Settle the body too: the old GET response discovers corruption here.
      const body = await response.text().catch(() => null);
      assert.equal(response.status, 503);
      assert.equal(response.headers.get('cache-control'), 'no-store');
      assert.equal(JSON.parse(body).error, 'Recommendation asset unavailable');
    });
  }
}

test('missing or wrong asset fails closed', async () => {
  const { onRequest } = await load();
  for (const asset of [() => new Response('missing', { status: 404 }), () => new Response('<html>fallback</html>')]) {
    const response = await onRequest(context(asset));
    assert.equal(response.status, 503);
    assert.equal((await response.json()).error, 'Recommendation asset unavailable');
  }
});
