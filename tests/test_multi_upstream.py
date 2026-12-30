#!/usr/bin/env python3
"""多上游服务器（按编码）离线测试。

验证：
- .env 中 UPSTREAM_SERVERS 多服务器解析与旧单服务器字段兼容
- 同协议仅一台时可用协议名（jellyfin/ugreen）寻址；多台时必须用唯一编码
- 代理请求按 X-Upstream-Code 或 ?server= 路由到对应上游
- GET/POST /api/upstream 多服务器增删改默认、密钥不下发、旧兼容字段同步
"""
import http.server
import importlib.util
import json
import os
import shutil
import socket
import tempfile
import threading
import urllib.error
import urllib.request

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src', 'media_server.py')
FAILURES = []
PASSES = []


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:240] if extra != '' else ''))
    (PASSES if cond else FAILURES).append(name)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    def _json(self, status, obj):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        tag = self.server.tag
        p = self.path.partition('?')[0]
        if p == '/Users':
            auth = self.headers.get('Authorization') or ''
            if 'good-key' not in auth and 'Token=' in auth:
                self._json(401, {'error': 'bad key'})
                return
            self._json(200, [{'Name': 'alice', 'Id': 'uid-' + tag}])
            return
        if p == '/System/Info/Public':
            self._json(200, {'ServerName': 'srv-' + tag})
            return
        if p == '/Users/' + ('uid-' + tag) + '/Items':
            self._json(200, {'Items': [{'Id': 'item-' + tag, 'Name': '来自 ' + tag, 'Type': 'Movie'}]})
            return
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        req = json.loads(self.rfile.read(n).decode('utf-8') or '{}')
        if self.path.rstrip('/').endswith('/Users/AuthenticateByName') and req.get('Username') == 'alice' and req.get('Pw') == 'good-pass':
            self._json(200, {'AccessToken': 'tok-' + self.server.tag, 'User': {'Id': 'uid-' + self.server.tag}})
        else:
            self._json(401, {'error': 'bad credentials'})

    def log_message(self, *a):
        pass


def start_fake(tag):
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', free_port()), FakeUpstream)
    srv.tag = tag
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, 'http://127.0.0.1:%d' % srv.server_address[1]


def parse_ms(ms, env_lines):
    return ms.parse_upstream_servers(ms.load_env(os.environ['HCG_TEST_ENV_FILE']))


def load_server(env_lines, tag, app_port):
    tmp = tempfile.mkdtemp(prefix='hcg_multisrv_')
    shutil.copyfile(SRC, os.path.join(tmp, 'media_server.py'))
    with open(os.path.join(tmp, '.env'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(env_lines) + '\n')
    os.environ['HCG_TEST_ENV_FILE'] = os.path.join(tmp, '.env')
    spec = importlib.util.spec_from_file_location('hcg_multisrv_' + tag, os.path.join(tmp, 'media_server.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp, app_port


def api_call(port, path, data=None, method=None, headers=None):
    payload = json.dumps(data).encode('utf-8') if data is not None else None
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), data=payload,
                                 method=method or ('POST' if data is not None else 'GET'))
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8')
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {'raw': raw}


def main():
    os.environ['HCG_NO_RESTART'] = '1'
    f1, u1 = start_fake('A')
    f2, u2 = start_fake('B')
    f3, u3 = start_fake('C')
    app_port = free_port()
    try:
        # --- 1. 旧单服务器 .env 兼容 ---
        old, tmp_old, _ = load_server([
            'UPSTREAM_MODE=jellyfin', 'JELLYFIN_BASE=' + u1, 'JELLYFIN_USERNAME=alice',
            'JELLYFIN_API_KEY=good-key', 'JELLYFIN_USER_ID=uid-A',
            'HOST=127.0.0.1', 'PORT=%d' % app_port,
        ], 'legacy', app_port)
        chk('旧单服务器配置默认编码为 Jellyfin',
            list(old.UPSTREAM_SERVERS.keys()) == ['Jellyfin'] and old.DEFAULT_UPSTREAM_CODE == 'Jellyfin')
        chk('旧配置可用协议名 jellyfin 寻址',
            old.resolve_upstream('jellyfin').code == 'Jellyfin')
        chk('旧配置 GET /api/upstream 返回 servers',
            old.upstream_config_payload()['servers'][0]['code'] == 'Jellyfin')
        shutil.rmtree(tmp_old, ignore_errors=True)

        # --- 2. 多服务器解析 ---
        entries = [
            {'code': 'Jellyfin', 'protocol': 'jellyfin', 'url': u1, 'username': 'alice', 'apiKey': 'good-key'},
            {'code': 'Jellyfin-2', 'protocol': 'jellyfin', 'url': u2, 'username': 'alice', 'apiKey': 'good-key'},
            {'code': 'Ugreen', 'protocol': 'ugreen', 'url': u3, 'username': 'alice', 'password': 'good-pass'},
        ]
        env_lines = [
            'UPSTREAM_SERVERS=' + json.dumps(entries, ensure_ascii=False, separators=(',', ':')),
            'UPSTREAM_DEFAULT_CODE=Jellyfin-2',
            'HOST=127.0.0.1', 'PORT=%d' % app_port,
        ]
        ms, tmp, _ = load_server(env_lines, 'multi', app_port)
        chk('多服务器解析出 3 台', len(ms.UPSTREAM_SERVERS) == 3)
        chk('默认编码由 UPSTREAM_DEFAULT_CODE 指定', ms.DEFAULT_UPSTREAM_CODE == 'Jellyfin-2')
        chk('默认上游全局别名同步',
            ms.UPSTREAM == u2 and ms.UPSTREAM_MODE == 'jellyfin' and ms.USER == 'alice')
        chk('精确 code 寻址', ms.resolve_upstream('Jellyfin').base == u1
            and ms.resolve_upstream('Jellyfin-2').base == u2
            and ms.resolve_upstream('Ugreen').base == u3)
        chk('同协议仅一台时协议名可寻址（ugreen）', ms.resolve_upstream('ugreen').code == 'Ugreen')
        ms.UPSTREAM_SERVERS['JF-A'] = ms.Upstream('JF-A', 'jellyfin', u1, 'alice', api_key='good-key')
        ms.UPSTREAM_SERVERS['JF-B'] = ms.Upstream('JF-B', 'jellyfin', u2, 'alice', api_key='good-key')
        del ms.UPSTREAM_SERVERS['Jellyfin']
        del ms.UPSTREAM_SERVERS['Jellyfin-2']
        chk('同协议多台时协议名歧义拒绝',
            '未知上游' in str(_err(lambda: ms.resolve_upstream('jellyfin')) or ''))
        ms.UPSTREAM_SERVERS, ms.DEFAULT_UPSTREAM_CODE = parse_ms(ms, env_lines)
        chk('未知 code 抛错', '未知上游' in str(_err(lambda: ms.resolve_upstream('no-such')) or ''))

        # --- 3. upstream_request / upstream_json 按 server 路由 ---
        r1 = ms.upstream_json('/Users/' + ('uid-A') + '/Items', server='Jellyfin')
        r2 = ms.upstream_json('/Users/' + ('uid-B') + '/Items', server='Jellyfin-2')
        chk('upstream_json 按 code 命中对应服务器',
            r1.get('Items', [{}])[0].get('Id') == 'item-A'
            and r2.get('Items', [{}])[0].get('Id') == 'item-B', (r1, r2))
        chk('upstream_json 协议名命中 ugreen 服务器',
            ms.resolve_upstream('ugreen').base == u3)

        # --- 4. HTTP 代理按 X-Upstream-Code / ?server= 路由 ---
        srv = ms.ThreadingHTTPServer(('127.0.0.1', app_port), ms.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st, j = api_call(app_port, '/api/upstream')
            chk('GET /api/upstream 返回 servers 与 defaultCode',
                st == 200 and len(j.get('servers') or []) == 3
                and j.get('defaultCode') == 'Jellyfin-2'
                and set(x['code'] for x in j['servers']) == {'Jellyfin', 'Jellyfin-2', 'Ugreen'}, j)
            chk('GET /api/upstream 不下发密钥',
                'good-key' not in json.dumps(j) and 'good-pass' not in json.dumps(j))
            chk('GET /api/upstream 标记默认服务器',
                [x['isDefault'] for x in j['servers']] == [False, True, False])

            st, j = api_call(app_port, '/Users/uid-B/Items', headers={'X-Upstream-Code': 'Jellyfin-2'})
            chk('代理按 X-Upstream-Code 路由', st == 200
                and j.get('Items', [{}])[0].get('Id') == 'item-B', j)
            st, j = api_call(app_port, '/Users/uid-A/Items?server=Jellyfin')
            chk('代理按 ?server= 路由', st == 200
                and j.get('Items', [{}])[0].get('Id') == 'item-A', j)
            st, j = api_call(app_port, '/Users/uid-C/Items', headers={'X-Upstream-Code': 'ugreen'})
            chk('代理按协议名 ugreen 路由', st == 200 and j.get('Items'), j)
            st, j = api_call(app_port, '/Users/uid-B/Items', headers={'X-Upstream-Code': 'Jellyfin'})
            chk('跨服务器 /Users/{uid} 改写为目标服务器 uid', st == 200
                and j.get('Items', [{}])[0].get('Id') == 'item-A', j)
            st, j = api_call(app_port, '/Users/uid-A/Items', headers={'X-Upstream-Code': 'nope'})
            chk('未知编码返回 502', st == 502, j)

            # --- 5. 多服务器管理 API ---
            envp = os.path.join(tmp, '.env')
            st, j = api_call(app_port, '/api/upstream', {
                'action': 'add', 'code': 'Jellyfin-3', 'protocol': 'jellyfin',
                'url': u1, 'username': 'alice', 'apiKey': 'good-key', 'setDefault': True,
            })
            chk('add 新增服务器并设为默认', st == 200 and j.get('ok')
                and j.get('defaultCode') == 'Jellyfin-3', j)
            e = ms.load_env(envp)
            saved = json.loads(e['UPSTREAM_SERVERS'])
            chk('add 写入 UPSTREAM_SERVERS 与兼容字段',
                len(saved) == 4 and e['UPSTREAM_DEFAULT_CODE'] == 'Jellyfin-3'
                and e['JELLYFIN_BASE'] == u1 and e['JELLYFIN_API_KEY'] == 'good-key')
            chk('add 响应不回显 API Key', 'good-key' not in json.dumps(j))

            st, j = api_call(app_port, '/api/upstream', {'action': 'default', 'code': 'Ugreen'})
            chk('default 切换默认服务器', st == 200 and j.get('defaultCode') == 'Ugreen', j)
            e = ms.load_env(envp)
            chk('default 同步旧兼容字段到 ugreen',
                e['UPSTREAM_MODE'] == 'ugreen' and e['UGREEN_BASE'] == u3
                and e['UGREEN_PASS'] == 'good-pass', e.get('UPSTREAM_MODE'))

            st, j = api_call(app_port, '/api/upstream', {
                'action': 'update', 'code': 'Jellyfin-3', 'protocol': 'jellyfin',
                'url': u2, 'username': 'alice',
            })
            chk('update 留空密钥沿用原值', st == 200 and j.get('ok'), j)
            saved = json.loads(ms.load_env(envp)['UPSTREAM_SERVERS'])
            rec = [x for x in saved if x['code'] == 'Jellyfin-3'][0]
            chk('update 改 URL 且保留 Key', rec['url'] == u2 and rec['apiKey'] == 'good-key', rec)

            st, j = api_call(app_port, '/api/upstream', {'action': 'delete', 'code': 'Jellyfin-3'})
            chk('delete 删除服务器', st == 200 and j.get('ok'), j)
            chk('delete 已从 .env 移除',
                'Jellyfin-3' not in [x['code'] for x in json.loads(ms.load_env(envp)['UPSTREAM_SERVERS'])])

            st, j = api_call(app_port, '/api/upstream', {
                'action': 'add', 'code': 'bad', 'protocol': 'jellyfin',
                'url': u1, 'username': 'alice', 'apiKey': 'wrong-key',
            })
            chk('add 校验凭据失败返回 400', st == 400 and 'API Key' in (j.get('error') or ''), j)
            chk('校验失败不污染 .env',
                'bad' not in [x['code'] for x in json.loads(ms.load_env(envp)['UPSTREAM_SERVERS'])])
            for code in ('Jellyfin-2', 'Ugreen'):
                st, j = api_call(app_port, '/api/upstream', {'action': 'delete', 'code': code})
                chk('delete %s 成功' % code, st == 200 and j.get('ok'), j)
            st, j = api_call(app_port, '/api/upstream', {'action': 'delete', 'code': 'Jellyfin'})
            chk('至少保留一台服务器', st == 400 and '至少保留' in (j.get('error') or ''), j)
        finally:
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)
    finally:
        for f in (f1, f2, f3):
            f.shutdown()
            f.server_close()
    print('\n合计 %d 项：PASS %d，FAIL %d' % (len(PASSES) + len(FAILURES), len(PASSES), len(FAILURES)))
    raise SystemExit(1 if FAILURES else 0)


def _err(fn):
    try:
        fn()
        return ''
    except Exception as e:
        return str(e)


if __name__ == '__main__':
    main()
