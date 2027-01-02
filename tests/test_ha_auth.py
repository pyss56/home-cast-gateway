"""Home Assistant 令牌鉴权专项测试（离线，假 HA 服务，不碰线上/上游）。

覆盖：
  - HA 令牌换取本服务 httpOnly Cookie，随后 API 门禁放行
  - 非法令牌拒绝
  - HA_AUTH_URL=0 关闭、WEB_PASSWORD 兜底、X-API-Key 语音桥通道不受影响
  - 令牌校验短缓存，避免每次登录都打 HA
"""
import http.cookiejar
import http.server
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'src', 'media_server.py')
failures = []

HA_TOKEN = 'ha-test-token-0123456789abcdef'
HA_USER = 'ha-user-id-1'


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:220] if extra != '' else ''))
    if not cond:
        failures.append(name)


class FakeHA(http.server.BaseHTTPRequestHandler):
    hits = 0

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        tok = (self.headers.get('Authorization') or '').replace('Bearer ', '').strip()
        if tok != HA_TOKEN:
            self.send_response(401)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')
            return
        FakeHA.hits += 1
        body = json.dumps({'message': 'API running.'}).encode()  # 与真实 HA /api/ 一致
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_fake_ha():
    FakeHA.hits = 0
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeHA)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return 'http://127.0.0.1:%d' % srv.server_address[1], srv


def load_server(env_lines, tag):
    tmp = tempfile.mkdtemp(prefix='hcg_ha_')
    shutil.copyfile(SRC, os.path.join(tmp, 'media_server.py'))
    with open(os.path.join(tmp, '.env'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(env_lines) + '\n')
    spec = importlib.util.spec_from_file_location('hcg_ha_' + tag, os.path.join(tmp, 'media_server.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp


def call(base, path, method='GET', payload=None, headers=None, cookiejar=None):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cookiejar) if cookiejar is not None else urllib.request.HTTPHandler())
    try:
        with opener.open(req, timeout=5) as r:
            return r.status, r.read().decode('utf-8', 'ignore'), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'ignore'), e.headers


def start_media(mod):
    def no_upstream(*a, **k):
        raise RuntimeError('offline test: upstream disabled')
    mod.upstream_request = no_upstream
    mod.login = no_upstream
    srv = mod.ThreadingHTTPServer(('127.0.0.1', 0), mod.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return 'http://127.0.0.1:%d' % srv.server_address[1], srv


def main():
    ha_url, ha_srv = start_fake_ha()
    try:
        # ---- 1. HA-only 鉴权（无 WEB_PASSWORD） ----
        mod, tmp = load_server([
            'HA_AUTH_URL=' + ha_url,
            'VOICE_API_KEY=voice-key-test',
            'UPSTREAM_SERVERS=[{"code":"Jellyfin","protocol":"jellyfin","url":"http://127.0.0.1:8096","username":"u","password":"p"}]',
        ], 'ha_only')
        base, srv = start_media(mod)
        try:
            jar = http.cookiejar.CookieJar()
            st, body, _ = call(base, '/api/auth', cookiejar=jar)
            d = json.loads(body)
            chk('HA-only: /api/auth 标记启用', st == 200 and d.get('enabled') and d.get('haAuth')
                and not d.get('passwordAuth') and not d.get('authed'), d)

            st, _, _ = call(base, '/api/config', cookiejar=jar)
            chk('HA-only: 未登录访问 /api/config 401', st == 401, st)

            st, body, _ = call(base, '/api/ha-login', 'POST', {'token': 'bad-token-1234567890'}, cookiejar=jar)
            chk('HA-only: 非法 HA 令牌 401', st == 401 and json.loads(body).get('code') == 'bad_ha_token', st)

            st, body, hdr = call(base, '/api/ha-login', 'POST', {'token': HA_TOKEN}, cookiejar=jar)
            d = json.loads(body)
            set_cookie = hdr.get('Set-Cookie') or ''
            chk('HA-only: 合法 HA 令牌登录成功', st == 200 and d.get('ok') and d.get('via') == 'ha'
                and 'ugw_auth=' in set_cookie and 'HttpOnly' in set_cookie, (st, set_cookie[:120]))

            st, body, _ = call(base, '/api/config', cookiejar=jar)
            chk('HA-only: Cookie 放行 /api/config', st == 200 and json.loads(body).get('ok'), st)

            st, body, _ = call(base, '/api/auth', cookiejar=jar)
            d = json.loads(body)
            chk('HA-only: 已登录返回媒体令牌', st == 200 and d.get('authed') and bool(d.get('mediaToken')), d)

            st, _, _ = call(base, '/api/upstream', cookiejar=jar)
            chk('HA-only: Cookie 放行 /api/upstream', st == 200, st)

            st, _, _ = call(base, '/api/upstream')
            chk('HA-only: 无 Cookie 拒绝 /api/upstream', st == 401, st)

            st, _, _ = call(base, '/api/upstream', headers={'X-API-Key': 'voice-key-test'})
            chk('HA-only: 语音桥 X-API-Key 仍可用', st == 200, st)

            st, body, _ = call(base, '/api/login', 'POST', {'password': 'anything'})
            chk('HA-only: 口令登录提示走 HA', st == 401 and 'Home Assistant' in json.loads(body).get('error', ''), body)

            hits_before = FakeHA.hits
            call(base, '/api/ha-login', 'POST', {'token': HA_TOKEN})
            chk('HA-only: 令牌校验命中短缓存', FakeHA.hits == hits_before, (hits_before, FakeHA.hits))
        finally:
            srv.shutdown()
            shutil.rmtree(tmp, ignore_errors=True)

        # ---- 2. 关闭 HA 鉴权 + WEB_PASSWORD 兜底 ----
        mod, tmp = load_server(['HA_AUTH_URL=0'], 'no_auth')
        base, srv = start_media(mod)
        try:
            st, body, _ = call(base, '/api/auth')
            d = json.loads(body)
            chk('HA_AUTH_URL=0: 不启用鉴权', st == 200 and not d.get('enabled') and not d.get('haAuth'), d)
            st, _, _ = call(base, '/api/config')
            chk('HA_AUTH_URL=0: 页面直接可用', st == 200, st)
        finally:
            srv.shutdown()
            shutil.rmtree(tmp, ignore_errors=True)

        mod, tmp = load_server(['HA_AUTH_URL=0', 'WEB_PASSWORD=secret-pw'], 'pw_only')
        base, srv = start_media(mod)
        try:
            jar = http.cookiejar.CookieJar()
            st, _, _ = call(base, '/api/config', cookiejar=jar)
            chk('WEB_PASSWORD 兜底: 未登录 401', st == 401, st)
            st, body, hdr = call(base, '/api/login', 'POST', {'password': 'secret-pw'}, cookiejar=jar)
            chk('WEB_PASSWORD 兜底: 口令登录成功', st == 200 and 'ugw_auth=' in (hdr.get('Set-Cookie') or ''), st)
            st, _, _ = call(base, '/api/config', cookiejar=jar)
            chk('WEB_PASSWORD 兜底: Cookie 放行', st == 200, st)
        finally:
            srv.shutdown()
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        ha_srv.shutdown()

    print('\nRESULT:', 'ALL PASS' if not failures else 'FAILED: ' + ', '.join(failures))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
