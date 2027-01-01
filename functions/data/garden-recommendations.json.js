const unavailable = () => Response.json({ error: 'Recommendation asset unavailable' }, {
  status: 503, headers: { 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' },
});

// Keep the public JSON contract byte-for-byte while Pages stores a gzip asset.
export async function onRequest({ request, env }) {
  if (!['GET', 'HEAD'].includes(request.method)) {
    return new Response(null, { status: 405, headers: { allow: 'GET, HEAD' } });
  }
  try {
    const url = new URL(request.url);
    url.pathname = '/data/garden-recommendations.payload.gz';
    const asset = await env.ASSETS.fetch(new Request(url, { method: 'GET' }));
    if (asset.status !== 200) return unavailable();
    const bytes = new Uint8Array(await asset.arrayBuffer());
    if (bytes.length < 18 || bytes[0] !== 0x1f || bytes[1] !== 0x8b || bytes[2] !== 8) return unavailable();
    // Buffer fully so checksum/truncation failures become an uncached 503 for GET and HEAD.
    // Memory use scales with the complete uncompressed payload per request.
    const decompressed = await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
    const body = request.method === 'HEAD' ? null : decompressed;
    return new Response(body, { headers: {
      'content-type': 'application/json; charset=utf-8',
      'cache-control': 'public, max-age=60, s-maxage=60',
      'x-content-type-options': 'nosniff',
    } });
  } catch {
    return unavailable();
  }
}
