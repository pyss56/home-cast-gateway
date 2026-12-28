"""页面配置上游服务器（/api/upstream）离线测试。

验证：
- .env 按行更新：保留注释/其它键、替换重复键、追加缺失键、权限 600、生成备份
- 保存前连通性校验：Jellyfin API Key、Jellyfin/绿联 账号密码
- HTTP 接口：GET 不下发密钥；POST 校验并写 .env；错误凭据不落盘
"""
import http.server
import importlib.util
import json
import os
import shutil
import stat
import tempfile
import threading
import urllib.error
import urllib.request

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src', 'media_server.py')
FAKE_PORT = 18124
APP_PORT = 18123
failures = []


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:240] if extra != '' else ''))
    if not cond:
        failures.append(name)


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    def _json(self, status, obj):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip('/') == '/jf/Users' or self.path.rstrip('/') == '/Users':
            auth = self.headers.get('Authorization') or ''
            xkey = self.headers.get('X-Emby-Token') or ''
            if ('Token="good-key"' in auth or auth.endswith('good-key')) and xkey in ('good-key', ''):
                if xkey == 'bad-key' or 'bad-key' in auth:
                    self._json(401, {'error': 'bad key'})
                    return
                self._json(200, [{'Name': 'alice', 'Id': 'uid-alice'}])
                return
            self._json(401, {'error': 'unauthorized'})
            return
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        try:
            req = json.loads(self.rfile.read(n).decode('utf-8') or '{}')
        except Exception:
            req = {}
        ok_pw = 'good-pass'
        if self.path.rstrip('/').endswith('/Users/AuthenticateByName') and req.get('Username') == 'alice' and req.get('Pw') == ok_pw:
            self._json(200, {'AccessToken': 'tok-1', 'User': {'Id': 'uid-alice', 'Name': 'alice'}})
        else:
            self._json(401, {'error': 'bad credentials'})

    def log_message(self, *a):
        pass


def load_server(env_lines, tag):
    tmp = tempfile.mkdtemp(prefix='hcg_upcfg_')
    shutil.copyfile(SRC, os.path.join(tmp, 'media_server.py'))
    with open(os.path.join(tmp, '.env'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(env_lines) + '\n')
    spec = importlib.util.spec_from_file_location('hcg_upcfg_' + tag, os.path.join(tmp, 'media_server.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp


def main():
    os.environ['HCG_NO_RESTART'] = '1'
    fake = http.server.ThreadingHTTPServer(('127.0.0.1', FAKE_PORT), FakeUpstream)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:%d' % FAKE_PORT

    # --- 1. update_env_file ---
    mod, tmp = load_server(['WEB_PASSWORD=x', 'HOST=0.0.0.0'], 'helpers')
    envp = os.path.join(tmp, '.env')
    with open(envp, 'w', encoding='utf-8') as f:
        f.write('# keep comment\nUPSTREAM_MODE=ugreen\nFOO=bar\nFOO=dup\nOTHER=1\n')
    os.chmod(envp, 0o600)
    mod.update_env_file(envp, {'UPSTREAM_MODE': 'jellyfin', 'JELLYFIN_BASE': base + '/jf',
                               'JELLYFIN_API_KEY': 'good-key', 'JELLYFIN_PASSWORD': ''})
    text = open(envp, encoding='utf-8').read()
    chk('env keep comment', '# keep comment' in text)
    chk('env replace mode once', text.count('UPSTREAM_MODE=') == 1 and 'UPSTREAM_MODE=jellyfin' in text)
    chk('env append new keys', 'JELLYFIN_BASE=' + base + '/jf' in text and 'JELLYFIN_API_KEY=good-key' in text)
    chk('env keep other', 'FOO=bar' in text and 'FOO=dup' in text and 'OTHER=1' in text)
    chk('env mode 600', os.name == 'nt' or stat.S_IMODE(os.stat(envp).st_mode) == 0o600)
    chk('env backup created', os.path.exists(envp + '.bak-before-ui'))

    # --- 2. URL / probe validation ---
    def err_of(fn):
        try:
            fn()
            return ''
        except Exception as e:
            return str(e)

    chk('url reject ftp', 'http' in err_of(lambda: mod._normalize_upstream_url('ftp://x')))
    chk('url trim slash', mod._normalize_upstream_url(' http://127.0.0.1:1/ ') == 'http://127.0.0.1:1')
    chk('probe jf key ok', mod._probe_upstream('jellyfin', base + '/jf', 'alice', api_key='good-key')['userId'] == 'uid-alice')
    chk('probe jf key bad', 'API Key' in err_of(lambda: mod._probe_upstream('jellyfin', base + '/jf', 'alice', api_key='bad-key')))
    chk('probe jf key unknown user', '未找到账号' in err_of(lambda: mod._probe_upstream('jellyfin', base + '/jf', 'bob', api_key='good-key')))
    chk('probe jf pw ok', mod._probe_upstream('jellyfin', base + '/jf', 'alice', password='good-pass')['userId'] == 'uid-alice')
    chk('probe jf pw bad', '账号或密码错误' in err_of(lambda: mod._probe_upstream('jellyfin', base + '/jf', 'alice', password='x')))
    chk('probe ug pw ok', mod._probe_upstream('ugreen', base + '/ug', 'alice', password='good-pass')['userId'] == 'uid-alice')

    # --- 3. HTTP /api/upstream ---
    env_lines = [
        'UPSTREAM_MODE=ugreen',
        'UGREEN_BASE=http://127.0.0.1:9/emby',
        'UGREEN_USER=old',
        'UGREEN_PASS=oldpass',
        'HOST=127.0.0.1',
        'PORT=%d' % APP_PORT,
    ]
    mod2, tmp2 = load_server(env_lines, 'http')
    srv = mod2.ThreadingHTTPServer(('127.0.0.1', APP_PORT), mod2.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def api_call(path, method='GET', data=None):
        req = urllib.request.Request('http://127.0.0.1:%d%s' % (APP_PORT, path),
                                     data=(json.dumps(data).encode() if data is not None else None),
                                     method=method)
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    st, j = api_call('/api/upstream')
    chk('GET upstream status', st == 200 and j.get('ok'))
    chk('GET upstream no secrets', 'oldpass' not in json.dumps(j) and j.get('hasPassword') is True)
    chk('GET upstream profiles', j.get('profiles', {}).get('jellyfin', {}).get('url', '').startswith('http'))

    st, j = api_call('/api/upstream', 'POST', {'mode': 'jellyfin', 'url': base + '/jf', 'username': 'alice', 'apiKey': 'good-key'})
    chk('POST jellyfin apikey ok', st == 200 and j.get('ok') and j.get('mode') == 'jellyfin', j)
    env2 = mod2.load_env(os.path.join(tmp2, '.env'))
    chk('POST wrote mode', env2.get('UPSTREAM_MODE') == 'jellyfin')
    chk('POST wrote jf base', env2.get('JELLYFIN_BASE') == base + '/jf')
    chk('POST wrote jf key/user id', env2.get('JELLYFIN_API_KEY') == 'good-key' and env2.get('JELLYFIN_USER_ID') == 'uid-alice')
    chk('POST cleared jf password', env2.get('JELLYFIN_PASSWORD') == '')

    st, j = api_call('/api/upstream', 'POST', {'mode': 'jellyfin', 'url': base + '/jf', 'username': 'alice', 'apiKey': 'bad-key'})
    chk('POST bad key 400', st == 400 and 'API Key' in (j.get('error') or ''), j)
    chk('POST bad key leaves env', mod2.load_env(os.path.join(tmp2, '.env')).get('JELLYFIN_API_KEY') == 'good-key')

    st, j = api_call('/api/upstream', 'POST', {'mode': 'ugreen', 'url': base + '/ug', 'username': 'alice', 'password': 'good-pass'})
    chk('POST ugreen ok', st == 200 and j.get('ok'), j)
    env3 = mod2.load_env(os.path.join(tmp2, '.env'))
    chk('POST ugreen wrote', env3.get('UPSTREAM_MODE') == 'ugreen' and env3.get('UGREEN_BASE') == base + '/ug'
        and env3.get('UGREEN_USER') == 'alice' and env3.get('UGREEN_PASS') == 'good-pass')
    chk('POST ugreen kept jellyfin profile', env3.get('JELLYFIN_BASE') == base + '/jf')

    st, j = api_call('/api/upstream', 'POST', {'mode': 'ugreen', 'url': 'not-a-url', 'username': 'alice', 'password': 'x'})
    chk('POST bad url 400', st == 400 and 'http' in (j.get('error') or ''), j)
    st, j = api_call('/api/upstream', 'GET')
    chk('GET still no password leak', 'good-pass' not in json.dumps(j))

    srv.shutdown()
    srv.server_close()
    fake.shutdown()
    fake.server_close()
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(tmp2, ignore_errors=True)
    print('\nRESULT: %s (%d failures)' % ('ALL PASS' if not failures else 'FAILED', len(failures)))
    raise SystemExit(1 if failures else 0)


if __name__ == '__main__':
    main()
