"""流地址签名专项测试（离线，不碰线上/上游）。

验证 HMAC 覆盖路径 + 规范化查询参数 + 过期时间，以及 /api/cast/link
公网分享链接独立的短 TTL 配置。
"""
import http.cookiejar
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src', 'media_server.py')
failures = []


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:220] if extra != '' else ''))
    if not cond:
        failures.append(name)


def load_server(env_lines, tag):
    tmp = tempfile.mkdtemp(prefix='ugw_sign_')
    shutil.copyfile(SRC, os.path.join(tmp, 'media_server.py'))
    with open(os.path.join(tmp, '.env'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(env_lines) + '\n')
    spec = importlib.util.spec_from_file_location('ugw_sign_' + tag, os.path.join(tmp, 'media_server.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, tmp


def qs_of(url):
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query, keep_blank_values=True)


def http_status(url, cookiejar=None, method='GET', data=None):
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cookiejar) if cookiejar is not None else urllib.request.HTTPHandler())
    try:
        with opener.open(req, timeout=5) as r:
            return r.status, r.read().decode('utf-8', 'ignore')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'ignore')


def http_checks(m):
    """端到端 HTTP 门禁 / 分享链接短 TTL / 查询参数篡改（可选，需允许本地监听）。"""
    def no_upstream(*a, **k):
        raise RuntimeError('offline test: upstream disabled')
    m.upstream_request = no_upstream
    m.login = no_upstream
    srv = m.ThreadingHTTPServer(('127.0.0.1', 0), m.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:%d' % port
    try:
        st, _ = http_status(base + '/health')
        chk('HTTP /health 公开', st == 200, st)
        st, _ = http_status(base + '/api/config')
        chk('HTTP 未登录 /api/config 401', st == 401, st)
        st, _ = http_status(base + '/api/cast/link', method='POST', data=b'{}')
        chk('HTTP 未登录 /api/cast/link 401', st == 401, st)

        jar = http.cookiejar.CookieJar()
        st, body = http_status(base + '/api/login', jar, 'POST', b'{"password":"test-password"}')
        chk('HTTP 登录成功', st == 200 and json.loads(body).get('ok'), st)
        st, _ = http_status(base + '/api/config', jar)
        chk('HTTP Cookie 访问 /api/config 200', st == 200, st)

        st, body = http_status(base + '/api/cast/link', jar, 'POST',
                               json.dumps({'itemId': 'item-1', 'mode': 'mid', 'audioTrack': 1}).encode())
        d = json.loads(body) if st == 200 else {}
        chk('HTTP /api/cast/link 返回短 TTL', st == 200 and 7190 <= d.get('expiresIn', 0) <= 7200,
            (st, d.get('expiresIn')))
        url = d.get('url') or ''
        chk('HTTP 转码分享链接签名有效', bool(qs_of(url).get('sig')) and m.verify_stream_sig(
            urllib.parse.urlparse(url).path, qs_of(url)), url)

        # 用 /videos 直连入口做 HTTP 门禁实测（上游被禁用，放行后只会返回 502）
        signed = m.signed_stream_url(base, '/videos/item-1/stream.mp4', 'start=0&quality=original')
        st, _ = http_status(signed)
        chk('HTTP 原始签名链接通过门禁（非 401）', st != 401, st)
        st, _ = http_status(signed.replace('quality=original', 'quality=low'))
        chk('HTTP 改档位后 401', st == 401, st)
        st, _ = http_status(signed + '&extra=1')
        chk('HTTP 加参数后 401', st == 401, st)
        st, _ = http_status(signed.replace('start=0', 'start=60'))
        chk('HTTP 改起点后 401', st == 401, st)
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    base_env = [
        'HOST=127.0.0.1', 'PORT=18098', 'UPSTREAM_MODE=ugreen',
        'UGREEN_BASE=http://127.0.0.1:1', 'UGREEN_USER=u', 'UGREEN_PASS=p',
        'WEB_PASSWORD=test-password', 'AUTH_SECRET=test-secret',
        'STREAM_SIGN_TTL=43200', 'CAST_LINK_SIGN_TTL=7200',
    ]
    m, tmp = load_server(base_env, 'main')
    try:
        chk('auth_enabled', m.auth_enabled())
        chk('TTL 配置', m.STREAM_SIGN_TTL == 43200 and m.CAST_LINK_SIGN_TTL == 7200,
            (m.STREAM_SIGN_TTL, m.CAST_LINK_SIGN_TTL))
        chk('分享 TTL 不超过媒体流 TTL', m.CAST_LINK_SIGN_TTL <= m.STREAM_SIGN_TTL)

        path = '/dlna/abc123'
        extra = 'start=42&quality=high&atrack=1&sub=track:0'
        url = m.signed_stream_url('http://127.0.0.1:18098', path, extra)
        qs = qs_of(url)
        chk('签名生成 exp/sig', bool(qs.get('exp')) and bool(qs.get('sig')), url)
        chk('原生查询参数验签通过', m.verify_stream_sig(path, qs), qs)

        # 参数顺序 / 编码差异不应该影响验签（规范化后一致）
        reordered = dict(qs)
        reordered['exp'] = qs['exp']
        reordered['sig'] = qs['sig']
        chk('参数顺序无关', m.verify_stream_sig(path, reordered))
        chk('百分号编码等价',
            m._canonical_stream_query('start=42&atrack=1&quality=high&sub=track%3A0')
            == m._canonical_stream_query(extra))

        # 篡改任意业务参数或路径必须失效
        for k, v in [('quality', 'low'), ('atrack', '2'), ('start', '0'), ('sub', 'off')]:
            bad = dict(qs, **{k: [v]})
            chk('篡改 %s 失效' % k, not m.verify_stream_sig(path, bad))
        chk('新增查询参数失效', not m.verify_stream_sig(path, dict(qs, extra=['1'])))
        chk('换片号失效', not m.verify_stream_sig('/dlna/other999', qs))

        # st 媒体令牌是独立鉴权参数，不参与 HMAC 规范化
        chk('st 不影响签名', m.verify_stream_sig(path, dict(qs, st=['some.session.token'])))
        chk('strip_stream_auth_query', m.strip_stream_auth_query('start=42&exp=1&sig=x&st=y&quality=high')
            == 'start=42&quality=high')

        # 过期时间
        past = int(time.time()) - 10
        exp_sig = m._stream_sig(path, m._canonical_stream_query(extra), past)
        chk('过期签名失效', not m.verify_stream_sig(path, {'exp': [str(past)], 'sig': [exp_sig],
                                                     'quality': ['high'], 'start': ['42'],
                                                     'atrack': ['1'], 'sub': ['track:0']}))

        # TTL 差异：默认 12h，分享链接 2h
        u_default = m.signed_stream_url('http://x', path)
        u_share = m.signed_stream_url('http://x', path, ttl=m.CAST_LINK_SIGN_TTL)
        d_def = int(qs_of(u_default)['exp'][0]) - int(time.time())
        d_share = int(qs_of(u_share)['exp'][0]) - int(time.time())
        chk('默认 TTL ≈ 12h', 43190 <= d_def <= 43200, d_def)
        chk('分享 TTL ≈ 2h', 7190 <= d_share <= 7200, d_share)

        # 未启用鉴权时签名串为空且默认放行
        m2, tmp2 = load_server([l for l in base_env if not l.startswith(('WEB_PASSWORD=', 'AUTH_SECRET='))], 'noauth')
        try:
            chk('未启用鉴权不签名', m2.signed_stream_url('http://x', path) == 'http://x' + path)
            chk('未启用鉴权验签放行', m2.verify_stream_sig(path, {}))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

        # CAST_LINK_SIGN_TTL 超过 STREAM_SIGN_TTL 时自动收敛
        m3, tmp3 = load_server([l for l in base_env if not l.startswith('CAST_LINK_SIGN_TTL=')]
                               + ['CAST_LINK_SIGN_TTL=99999'], 'clamp')
        try:
            chk('分享 TTL 自动收敛', m3.CAST_LINK_SIGN_TTL == m3.STREAM_SIGN_TTL,
                (m3.CAST_LINK_SIGN_TTL, m3.STREAM_SIGN_TTL))
        finally:
            shutil.rmtree(tmp3, ignore_errors=True)

        if os.environ.get('UGW_SIGN_HTTP') == '1':
            http_checks(m)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print('FAILURES: %d' % len(failures))
    if failures:
        print('FAILED: ' + ', '.join(failures))
        sys.exit(1)


if __name__ == '__main__':
    main()
