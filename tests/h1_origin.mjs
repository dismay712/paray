// Local test fixture only. Accept TLS + h2 and forward to Xray using HTTP/1.1.
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { request } from 'node:http';
import { createSecureServer } from 'node:http2';

const [cert, key, delay] = process.argv.slice(2);
// One bridge per test client. Detect direct fallback to the loopback echo service.
const stats = {gets: 0, posts: 0, bytes: 0, maxPost: 0, downBytes: 0};
process.on('SIGTERM', () => {
  writeFileSync(join(dirname(cert), 'bridge.json'), JSON.stringify(stats));
  process.exit(0);
});
const hop = new Set(['connection', 'keep-alive', 'proxy-connection',
                     'transfer-encoding', 'upgrade', 'te', 'trailer']);
function endToEnd(headers) {
  return Object.fromEntries(Object.entries(headers)
    .filter(([name]) => !name.startsWith(':') && !hop.has(name)));
}

const server = createSecureServer({cert: readFileSync(cert), key: readFileSync(key)});
server.on('request', (incoming, outgoing) => {
  if (incoming.method === 'GET') stats.gets++;
  if (incoming.method === 'POST') {
    stats.posts++;
    let size = 0;
    incoming.on('data', chunk => {
      stats.bytes += chunk.length;
      size += chunk.length;
    });
    incoming.on('end', () => { stats.maxPost = Math.max(stats.maxPost, size); });
  }
  const headers = endToEnd(incoming.headers);
  headers.host = incoming.headers[':authority'];
  const upstream = request({
    host: '127.0.0.1', port: 8488, method: incoming.method, path: incoming.url, headers,
  }, response => {
    response.on('error', () => outgoing.destroy());
    outgoing.on('close', () => response.destroy());
    const forward = () => {
      if (outgoing.destroyed) return;
      outgoing.writeHead(response.statusCode, endToEnd(response.headers));
      outgoing.flushHeaders(); // The downlink can be idle until the first upload.
      if (incoming.method === 'GET') {
        response.on('data', chunk => { stats.downBytes += chunk.length; });
      }
      response.pipe(outgoing);
    };
    // Hold POST replies in the long test so some are in flight during XMUX rotation.
    if (incoming.method === 'POST' && Number(delay)) setTimeout(forward, Number(delay));
    else forward();
  });
  upstream.on('error', () => {
    if (!outgoing.headersSent && !outgoing.destroyed) outgoing.writeHead(502).end();
    else outgoing.destroy();
  });
  incoming.on('error', () => upstream.destroy());
  outgoing.on('close', () => upstream.destroy());
  incoming.pipe(upstream);
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
