#!/usr/bin/env python3
"""m3u 直播源、双源切换、Web 配置与 HLS 网页播放离线测试。"""
import http.cookiejar
import http.server
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'src', 'media_server.py')
FAILURES = []
PASSES = []

M3U_TEXT = """#EXTM3U
#EXTINF:-1 tvg-id="ch001" tvg-name="CCTV-1HD" tvg-logo="logo/CCTV-1.png" group-title="央视",CCTV-1HD
http://127.0.0.1:9999/rtp/239.49.8.19:9614
#EXTINF:-1 tvg-id="ch005" tvg-name="CCTV-5HD" tvg-logo="https://cdn.example.com/iptv/logo/CCTV-5.png" group-title="央视",CCTV-5HD
http://127.0.0.1:9999/rtp/239.49.8.75:8000
#EXTINF:-1 tvg-name="江苏卫视4K" group-title="4K",江苏卫视4K
http://127.0.0.1:9999/rtp/239.49.8.90:8000
#EXTINF:-1 tvg-name="CCTV-5HD" group-title="央视",CCTV-5HD
http://127.0.0.1:9999/rtp/239.49.8.76:8000
#EXTGRP:特色频道
#EXTINF:-1 tvg-name="梨园",梨园
http://127.0.0.1:9999/rtp/239.49.8.99:8000
"""


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:240] if extra != '' else ''))
    (PASSES if cond else FAILURES).append(name)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeM3uServer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == '/jsitv.m3u':
            body = M3U_TEXT.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith('/rtp/'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.end_headers()
            for _ in range(6):
                self.wfile.write(b'\x47' + b'\x00' * 187)
                self.wfile.flush()
            return
        self.send_response(404)
        self.end_headers()


class FakeRenderer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        self.server.soap.append(self.rfile.read(n).decode('utf-8', 'ignore'))
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml')
        self.end_headers()
        self.wfile.write(b'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body/></s:Envelope>')


def load_server(env_lines, port):
    tmp = tempfile.mkdtemp(prefix='hcg_m3u_')
    with open(os.path.join(tmp, '.env'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(env_lines) + '\n')
    os.environ['HCG_NO_RESTART'] = '1'
    spec = importlib.util.spec_from_file_location('hcg_m3u_app', SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ENV_FILE = os.path.join(tmp, '.env')
    mod.STATE_DIR = tmp
    mod.LIVE_CONFIG_FILE = os.path.join(tmp, '.live_config.json')
    mod.LIVE_HLS_DIR = os.path.join(tmp, '.livehls')
    mod.LAST_CAST_FILE = os.path.join(tmp, '.last_cast.json')
    mod.PORT = port
    mod.HOST = '127.0.0.1'
    mod.ENV = mod.load_env(mod.ENV_FILE)
    mod.LIVE_CONFIG_DEFAULTS['m3uPath'] = os.path.join(tmp, 'iptv', 'jsitv.m3u')
    mod.LIVE_CONFIG_CACHE.update({'mtime': -1.0, 'cfg': dict(mod.LIVE_CONFIG_DEFAULTS)})
    mod.UPSTREAM_SERVERS, mod.DEFAULT_UPSTREAM_CODE = mod.parse_upstream_servers(mod.ENV)
    mod.DEFAULT_UP = mod.UPSTREAM_SERVERS[mod.DEFAULT_UPSTREAM_CODE]
    mod.UPSTREAM_MODE = mod.DEFAULT_UP.protocol
    mod.UPSTREAM = mod.DEFAULT_UP.base
    mod.USER = ''
    mod.PASSWORD = ''
    mod.USER_ID = mod.DEFAULT_UP.user_id
    mod.SERVER_NAME = 'home-cast-gateway'
    mod.DLNA_STREAM_BASE = 'http://127.0.0.1:%d' % port
    mod.PUBLIC_STREAM_BASE = ''
    mod.PUBLIC_HOSTS = set()
    mod.WEB_PASSWORD = 'secret-pass'
    mod.AUTH_SECRET = 'test-auth-secret'
    mod.VOICE_API_KEY = ''
    mod.SESSION_TTL = 3600
    mod.STREAM_SIGN_TTL = 3600
    mod.CAST_LINK_SIGN_TTL = 7200
    mod.HCG_NO_RESTART = '1'
    mod._CAST_CONTEXT = {}
    mod._LAST_CAST = {'item': '', 'ts': 0}
    mod._WEB_CAST_NOTICE = {'seq': 0, 'ts': 0, 'item': '', 'uid': 0,
                            'source': '', 'device': ''}
    mod._CAST_STORE_LOCK = threading.Lock()
    mod._WEB_CAST_LOCK = threading.Lock()
    mod._DIRECT_LOCK = threading.Lock()
    mod.DLNA_RESUME_LOCK = threading.Lock()
    mod.DLNA_RESUME = {}
    mod._DIRECT_PENDING = {}
    mod._DIRECT_STREAM = {}
    mod._SESSION_LOCK = threading.Lock()
    mod._SESSIONS = {}
    mod._PROGRESS_LOCK = threading.Lock()
    mod._LOCAL_PROGRESS = {}
    mod._SUB_LOCKS = {}
    mod._SUB_STATES = {}
    mod._PENDING_AUTO_NEXT = {}
    mod._AUTO_NEXT_LOCK = threading.Lock()
    mod.make_server = lambda: http.server.ThreadingHTTPServer((mod.HOST, port), mod.Handler)
    return mod, tmp


COOKIE_JAR = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIE_JAR))


def api_call(port, path, data=None, method=None, headers=None, use_cookie=True):
    payload = json.dumps(data).encode('utf-8') if data is not None else None
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), data=payload,
                                 method=method or ('POST' if data is not None else 'GET'))
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with (OPENER if use_cookie else urllib.request.build_opener()).open(req, timeout=25) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def fake_ffmpeg_factory(mod, tmp):
    """用假 ffmpeg 脚本模拟 HLS 输出，便于在无 ffmpeg 环境验证鉴权与播放列表改写。"""
    script = os.path.join(tmp, 'fake_ffmpeg.py')
    with open(script, 'w', encoding='utf-8') as f:
        f.write("""import sys, os, time
seg_tmpl = sys.argv[-1]
pl = sys.argv[-2]
seg0 = seg_tmpl % 0
with open(seg0, 'wb') as f:
    f.write((b'\\x47' + b'\\x00' * 187) * 4)
with open(pl, 'w', encoding='utf-8') as f:
    f.write('#EXTM3U\\n#EXT-X-VERSION:3\\n#EXT-X-TARGETDURATION:2\\n')
    f.write('#EXT-X-MEDIA-SEQUENCE:0\\n#EXTINF:2.000,\\n')
    f.write(os.path.basename(seg0) + '\\n')
time.sleep(120)
""")
    def build(url, mode, quality, playlist_path, seg_tmpl):
        return [sys.executable, script, url, playlist_path, seg_tmpl]
    mod.build_live_hls_ffmpeg_cmd = build


def main():
    m3u = http.server.ThreadingHTTPServer(('127.0.0.1', free_port()), FakeM3uServer)
    renderer = http.server.ThreadingHTTPServer(('127.0.0.1', free_port()), FakeRenderer)
    renderer.soap = []
    for s in (m3u, renderer):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    app_port = free_port()
    mod, tmp = load_server([
        'UPSTREAM_MODE=jellyfin', 'JELLYFIN_BASE=http://127.0.0.1:1',
        'JELLYFIN_USERNAME=alice', 'JELLYFIN_API_KEY=good-key',
        'HOST=127.0.0.1', 'PORT=%d' % app_port,
    ], app_port)
    iptv_dir = os.path.join(tmp, 'iptv')
    os.makedirs(iptv_dir, exist_ok=True)
    local_m3u = os.path.join(iptv_dir, 'jsitv.m3u')
    with open(local_m3u, 'w', encoding='utf-8') as f:
        f.write(M3U_TEXT.replace('127.0.0.1:9999', '127.0.0.1:%d' % m3u.server_port))
    mod.LIVE_CONFIG_DEFAULTS['m3uPath'] = local_m3u
    mod.LIVE_CONFIG_CACHE.update({'mtime': -1.0, 'cfg': dict(mod.LIVE_CONFIG_DEFAULTS)})
    orig_build_hls = mod.build_live_hls_ffmpeg_cmd
    fake_ffmpeg_factory(mod, tmp)
    srv = mod.make_server()
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    cookie = ''
    headers = {}
    try:
        # 1. 纯函数解析与校验
        chs = mod.parse_m3u(M3U_TEXT, base_url='http://cdn.local/iptv/list.m3u')
        names = [c['name'] for c in chs]
        chk('m3u 解析去重并按顺序输出', names == ['CCTV-1HD', 'CCTV-5HD', '江苏卫视4K', '梨园'], names)
        chk('m3u EXTINF 属性 group-title/tvg-logo',
            chs[0]['group'] == '央视' and chs[0]['logo'] == 'http://cdn.local/iptv/logo/CCTV-1.png'
            and chs[1]['logo'] == 'https://cdn.example.com/iptv/logo/CCTV-5.png', chs[:2])
        chk('m3u ID 命名空间隔离 Jellyfin', all(c['id'].startswith('m3u-') and c['server'] == 'm3u' for c in chs))
        chk('m3u #EXTGRP 生效', chs[3]['group'] == '特色频道', chs[3]['group'])
        chk('m3u 频道带直连 URL', chs[0]['url'].startswith('http://127.0.0.1:9999/rtp/'))
        outside = '/nonexistent/outside.m3u'
        ok, _p, err = mod.validate_live_playlist_path(outside)
        chk('白名单拒绝任意本地路径', not ok and ('允许目录' in err or '不在允许目录' in err), err)
        ok, p, _err = mod.validate_live_playlist_path(local_m3u)
        chk('白名单允许数据目录 m3u', ok and p == local_m3u)
        ok, _u, _e = mod.validate_live_playlist_url('file:///nonexistent/outside.m3u')
        chk('拒绝非 http/https URL', not ok)
        ok, _u, _e = mod.validate_live_playlist_url('http://169.254.169.254/latest/meta-data')
        chk('拒绝元数据地址', not ok)

        # 2. 鉴权门禁
        st, _raw = api_call(app_port, '/api/live/channels')
        chk('未登录访问直播频道 401', st == 401, st)
        st, raw = api_call(app_port, '/api/login', {'password': 'secret-pass'})
        chk('登录成功', st == 200 and json.loads(raw.decode()).get('ok'), st)
        headers = {'Sec-Fetch-Site': 'same-origin'}

        st, raw = api_call(app_port, '/api/live/config', headers=headers)
        cfg = json.loads(raw.decode())
        chk('GET /api/live/config 返回默认配置', st == 200 and cfg['config']['source'] == 'jellyfin', cfg)

        # 3. test 与 save m3u 本地文件
        st, raw = api_call(app_port, '/api/live/config',
                           {'action': 'test', 'source': 'm3u', 'm3uPath': local_m3u,
                            'm3uUseUrl': False}, headers=headers)
        d = json.loads(raw.decode())
        chk('POST /api/live/config action=test 解析成功', st == 200 and d['count'] == 4, d)
        st, raw = api_call(app_port, '/api/live/config',
                           {'action': 'save', 'source': 'm3u', 'm3uPath': outside},
                           headers=headers)
        chk('非法 path 保存被拒绝', st == 400 and not json.loads(raw.decode())['ok'], raw[:160])
        st, raw = api_call(app_port, '/api/live/config',
                           {'action': 'save', 'source': 'm3u', 'm3uPath': local_m3u,
                            'm3uUseUrl': False, 'hlsMode': 'copy', 'hlsQuality': 'high'},
                           headers=headers)
        d = json.loads(raw.decode())
        chk('POST /api/live/config action=save 成功且立即生效',
            st == 200 and d['config']['source'] == 'm3u' and d['config']['m3uPath'] == local_m3u, d)

        st, raw = api_call(app_port, '/api/live/channels', headers=headers)
        d = json.loads(raw.decode())
        chk('切换后 /api/live/channels 来自 m3u', st == 200 and d['source'] == 'm3u'
            and d['count'] == 4 and [c['name'] for c in d['channels']] == ['江苏卫视4K', 'CCTV-1HD', 'CCTV-5HD', '梨园'], d)
        cctv5 = next(c for c in d['channels'] if c['name'] == 'CCTV-5HD')

        # 4. m3u 源解析与直推流
        src = mod.live_channel_source(cctv5['id'])
        chk('m3u 频道源直接取清单 URL', src['server'] == 'm3u'
            and src['path'].endswith('/rtp/239.49.8.75:8000'), src)
        st, raw = api_call(app_port, '/live/%s/stream.ts?st=%s' % (
            cctv5['id'], mod.make_session_token(3600)), use_cookie=False)
        chk('m3u 直播 TS 直推（签名 st 访问）', st == 200 and raw[:4] == b'\x47\x00\x00\x00', (st, len(raw)))

        # 5. m3u 直播投屏（按频道名）
        ctrl = 'http://127.0.0.1:%d/avt/control' % renderer.server_port
        st, raw = api_call(app_port, '/api/live/cast', {
            'channelName': 'CCTV-5HD', 'controlURL': ctrl, 'deviceName': '客厅电视',
            'transcode': False}, headers=headers)
        d = json.loads(raw.decode())
        chk('m3u 频道名投屏成功', st == 200 and d.get('ok') and d.get('channelId') == cctv5['id'], d)
        chk('m3u 投屏 URL 指向签名 TS', '/live/m3u-' in d.get('url', '') and 'sig=' in d.get('url', ''), d.get('url'))
        chk('DLNA 下发 SetAVTransportURI', any('SetAVTransportURI' in s for s in renderer.soap))

        # 6. HLS 网页播放：签名 playlist + 签名分片 + 鉴权门禁
        sid = 'sess_test_001'
        token = mod.make_session_token(3600)
        pl_path = '/live/%s/index.m3u8?hls=%s&mode=copy&quality=high&st=%s' % (cctv5['id'], sid, token)
        st, raw = api_call(app_port, pl_path, use_cookie=False)
        txt = raw.decode('utf-8', 'ignore')
        chk('HLS 播放列表 200 且为 m3u8', st == 200 and txt.startswith('#EXTM3U'), (st, txt[:160]))
        seg_line = next((l for l in txt.splitlines() if l.strip() and not l.startswith('#')), '')
        chk('HLS 分片 URL 已签名', seg_line.startswith('/live/m3u-') and '/segment/%s/' % sid in seg_line
            and 'sig=' in seg_line and 'exp=' in seg_line, seg_line)
        st, seg_raw = api_call(app_port, seg_line, use_cookie=False)
        chk('HLS 分片可访问且为 TS 数据', st == 200 and seg_raw[:4] == b'\x47\x00\x00\x00', (st, len(seg_raw)))
        st, _raw = api_call(app_port, '/live/%s/segment/%s/seg0.ts' % (cctv5['id'], sid), use_cookie=False)
        chk('未签名访问 HLS 分片 401', st == 401, st)
        chk('HLS 会话在表中且记录频道',
            sid in mod.LIVE_HLS_SESSIONS and mod.LIVE_HLS_SESSIONS[sid]['channelId'] == cctv5['id'])
        st, raw = api_call(app_port, '/api/live/hls/stop', {'channelId': cctv5['id']}, headers=headers)
        chk('停止直播释放 HLS 会话', st == 200 and sid not in mod.LIVE_HLS_SESSIONS, raw[:160])

        # 7. HTTP URL 直播源
        url = 'http://127.0.0.1:%d/jsitv.m3u' % m3u.server_port
        st, raw = api_call(app_port, '/api/live/config',
                           {'action': 'save', 'source': 'm3u', 'm3uUrl': url,
                            'm3uUseUrl': True, 'hlsMode': 'transcode', 'hlsQuality': 'mid'},
                           headers=headers)
        chk('HTTP URL 直播源保存成功', st == 200 and json.loads(raw.decode())['config']['m3uUseUrl'], raw[:160])
        st, raw = api_call(app_port, '/api/live/channels?refresh=1', headers=headers)
        d = json.loads(raw.decode())
        chk('HTTP URL 清单频道正确加载', st == 200 and d['count'] == 4, d)

        # 8. HLS ffmpeg 命令纯函数
        cmd = orig_build_hls('http://x/live.ts', 'copy', 'high', '/tmp/i.m3u8', '/tmp/seg%d.ts')
        chk('HLS copy 模式零转码', '-c' in cmd and 'copy' in cmd and '-f' in cmd and 'hls' in cmd
            and '-hls_flags' in cmd and any('delete_segments' in str(x) for x in cmd), cmd[-6:])
        cmd2 = orig_build_hls('http://x/live.ts', 'transcode', 'mid', '/tmp/i.m3u8', '/tmp/seg%d.ts')
        chk('HLS transcode 模式 QSV + AAC',
            'h264_qsv' in cmd2 and 'aac' in cmd2 and 'scale_qsv=w=1280:h=720:format=nv12' in cmd2)
    finally:
        for sid in list(mod.LIVE_HLS_SESSIONS):
            mod.stop_live_hls_session(sid)
        srv.shutdown()
        m3u.shutdown()
        renderer.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print('\n合计 %d 项：PASS %d，FAIL %d' % (len(PASSES) + len(FAILURES), len(PASSES), len(FAILURES)))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    raise SystemExit(main())
