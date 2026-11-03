// Ollama 兼容代理：监听 11434，转发给 lab-ollama(ollama:11434)
// 作用：①把客户端发来的不兼容 reasoning_effort（如 AutoClaw 的 "high"，模板只认 xhigh/medium/low，
//      直接转发会 500 重试死循环）统一转成 "none"（关思考，本机 4060 Ti 跑 27B 以快为先）；
//      合法档位 xhigh/medium/low 原样放行。②输出上限超过 16384 时压到 16384，防「提示词+输出」超上下文 400。
import http from 'node:http';

const TARGET_HOST = process.env.TARGET_HOST || 'ollama';
const TARGET_PORT = Number(process.env.TARGET_PORT || 11434);
const LISTEN_PORT = Number(process.env.LISTEN_PORT || 11434);
const VALID_EFFORTS = new Set(['xhigh', 'medium', 'low']);
const MAX_TOKENS_CAP = 16384;

const server = http.createServer((req, res) => {
  const chunks = [];
  req.on('data', (c) => chunks.push(c));
  req.on('end', () => {
    let body = Buffer.concat(chunks);
    const ct = String(req.headers['content-type'] || '');
    if (body.length && ct.includes('json')) {
      try {
        const j = JSON.parse(body.toString('utf8'));
        let changed = false;
        if ('reasoning_effort' in j && !VALID_EFFORTS.has(j.reasoning_effort)) {
          j.reasoning_effort = 'none';
          changed = true;
        }
        for (const k of ['max_tokens', 'max_completion_tokens']) {
          if (typeof j[k] === 'number' && j[k] > MAX_TOKENS_CAP) {
            j[k] = MAX_TOKENS_CAP;
            changed = true;
          }
        }
        if (changed) body = Buffer.from(JSON.stringify(j), 'utf8');
      } catch { /* 解析失败原样转发 */ }
    }
    const headers = { ...req.headers };
    headers.host = TARGET_HOST + ':' + TARGET_PORT;
    delete headers['content-length'];
    if (body.length) headers['content-length'] = Buffer.byteLength(body);
    const up = http.request(
      { host: TARGET_HOST, port: TARGET_PORT, path: req.url, method: req.method, headers },
      (ures) => {
        res.writeHead(ures.statusCode || 502, ures.headers);
        ures.pipe(res);
      },
    );
    up.on('error', (e) => {
      if (!res.headersSent) res.writeHead(502, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: { message: 'ollama-proxy upstream error: ' + e.message } }));
    });
    up.end(body);
  });
});

server.listen(LISTEN_PORT, () => {
  console.log('[ollama-proxy] listening on ' + LISTEN_PORT + ' -> ' + TARGET_HOST + ':' + TARGET_PORT);
});
