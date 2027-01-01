#!/usr/bin/env python3
"""电视直播（Live TV → DLNA 直通/转码）离线测试。

验证：
- Jellyfin LiveTV/Channels 规范化、分组与缓存
- PlaybackInfo 提取真实单播源地址（udpxy）
- 直播流签名 URL 与 ffmpeg 直播转码命令参数
- /api/live/channels、/api/live/cast、/live/{id}/stream.ts 全链路（假上游 + 假渲染器）
- 直播控制：拒绝 seek，stop 时释放直播会话；不写本地进度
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'src', 'media_server.py')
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


CHANNELS = [
    {'Id': 'ch-cctv5', 'Name': 'CCTV-5HD', 'Type': 'TvChannel',
     'ImageTags': {'Primary': 'logo1'}},
    {'Id': 'ch-js', 'Name': '江苏卫视4K', 'Type': 'TvChannel',
     'ImageTags': {'Primary': 'logo2'}},
    {'Id': 'ch-cgtn', 'Name': 'CGTN English', 'Type': 'TvChannel'},
    {'Id': 'ch-movie', 'Name': '某电影', 'Type': 'Movie'},
]


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, status, obj):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.partition('?')[0]
        if p == '/Users':
            self._json(200, [{'Name': 'alice', 'Id': 'uid-jf'}])
            return
        if p == '/LiveTV/Channels':
            self._json(200, {'Items': CHANNELS})
            return
        if p.startswith('/Items/') and p.endswith('/Images/Primary'):
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', '4')
            self.end_headers()
            self.wfile.write(b'\x89PNG')
            return
        if p == '/Items/ch-cctv5/PlaybackInfo':
            self._json(200, {'PlaySessionId': 'ps-1', 'MediaSources': [
                {'Id': 'ms-1', 'Path': self.server.udpxy_url, 'IsInfiniteStream': True,
                 'RequiresClosing': True}]})
            return
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        req = json.loads(self.rfile.read(n).decode('utf-8') or '{}')
        p = self.path.partition('?')[0]
        if p.endswith('/Users/AuthenticateByName'):
            self._json(200, {'AccessToken': 'tok-jf', 'User': {'Id': 'uid-jf'}})
            return
        if p == '/Items/ch-cctv5/PlaybackInfo':
            self._json(200, {'PlaySessionId': 'ps-1', 'MediaSources': [
                {'Id': 'ms-1', 'Path': self.server.udpxy_url, 'IsInfiniteStream': True,
                 'RequiresClosing': True}]})
            return
        if p.startswith('/LiveStreams/Close'):
            self.server.closed.append(self.path)
            self.send_response(204)
            self.end_headers()
            return
        self._json(404, {'error': 'not found'})


class FakeUdpxy(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.end_headers()
        for _ in range(8):
            self.wfile.write(b'\x47' + b'\x00' * 187)
            self.wfile.flush()


class FakeRenderer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode('utf-8', 'ignore')
        self.server.soap.append(body)
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml')
        self.end_headers()
        self.wfile.write(b'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body/></s:Envelope>')


def start(cls, tag=''):
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', free_port()), cls)
    srv.tag = tag
    srv.soap = []
    srv.closed = []
    srv.udpxy_url = ''
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def load_server(env_lines, tag, port):
    tmp = tempfile.mkdtemp(prefix='hcg_live_')
    with open(os.path.join(tmp, '.env'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(env_lines) + '\n')
    os.environ['HCG_NO_RESTART'] = '1'
    spec = importlib.util.spec_from_file_location('hcg_live_' + tag, SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ENV_FILE = os.path.join(tmp, '.env')
    mod.STATE_DIR = tmp
    mod.LAST_CAST_FILE = os.path.join(tmp, '.last_cast.json')
    mod.PORT = port
    mod.HOST = '127.0.0.1'
    mod.ENV = mod.load_env(mod.ENV_FILE)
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
    mod.WEB_PASSWORD = ''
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


def api_call(port, path, data=None, method=None, headers=None):
    payload = json.dumps(data).encode('utf-8') if data is not None else None
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), data=payload,
                                 method=method or ('POST' if data is not None else 'GET'))
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main():
    up = start(FakeUpstream, 'jf')
    udpxy = start(FakeUdpxy, 'udpxy')
    renderer = start(FakeRenderer, 'tv')
    up.udpxy_url = 'http://127.0.0.1:%d/rtp/239.49.8.18:9610' % udpxy.server_port
    app_port = free_port()
    mod, tmp = load_server([
        'UPSTREAM_MODE=jellyfin', 'JELLYFIN_BASE=http://127.0.0.1:%d' % up.server_port,
        'JELLYFIN_USERNAME=alice', 'JELLYFIN_API_KEY=good-key', 'JELLYFIN_USER_ID=uid-jf',
        'HOST=127.0.0.1', 'PORT=%d' % app_port,
    ], 'app', app_port)
    srv = mod.make_server()
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # 1. 纯函数
        chk('频道分组: 央视', mod._live_group('CCTV-5HD') == '央视')
        chk('频道分组: 4K 优先', mod._live_group('江苏卫视4K') == '4K')
        chk('频道分组: CGTN', mod._live_group('CGTN English') == 'CGTN')
        chk('频道分组: 江苏本地', mod._live_group('江苏卫视') == '江苏本地')
        cmd = mod.build_live_ffmpeg_cmd(up.udpxy_url, {'transcode': True, 'quality': 'mid'})
        chk('直播转码命令为 QSV + H264/AAC + mpegts',
            'h264_qsv' in cmd and 'aac' in cmd and 'mpegts' in cmd
            and 'scale_qsv=w=1280:h=720:format=nv12' in cmd)
        chk('直播转码命令含低延迟与超时', '-fflags' in cmd and '-rw_timeout' in cmd)
        u_direct = mod.live_stream_url('http://127.0.0.1:18098', 'ch-cctv5', False)
        u_trans = mod.live_stream_url('http://127.0.0.1:18098', 'ch-cctv5', True, 'low', 'Jellyfin')
        chk('直播直推 URL', u_direct.endswith('/live/ch-cctv5/stream.ts'), u_direct)
        chk('直播转码 URL 带档位与服务器',
            'transcode.ts' in u_trans and 'quality=low' in u_trans and 'server=Jellyfin' in u_trans, u_trans)

        # 2. 频道列表
        st, raw = api_call(app_port, '/api/live/channels')
        data = json.loads(raw.decode('utf-8'))
        names = [c['name'] for c in data['channels']]
        chk('GET /api/live/channels 过滤非 TvChannel',
            st == 200 and names == ['江苏卫视4K', 'CGTN English', 'CCTV-5HD'], names)
        chk('频道 Logo 带 server 参数',
            all(('server=Jellyfin' in c['logo']) for c in data['channels'] if c['logo']))
        chk('频道列表带 live 标记', all(c.get('live') for c in data['channels']))

        # 3. 直播源解析
        src = mod.live_channel_source('ch-cctv5')
        chk('PlaybackInfo 提取 udpxy 单播源', src['path'] == up.udpxy_url, src['path'])
        chk('直播源包含 mediaSourceId 与 RequiresClosing',
            src['mediaSourceId'] == 'ms-1' and src['requiresClosing'])
        try:
            mod.live_channel_source('../bad')
            chk('非法频道 ID 被拒绝', False)
        except mod.VoiceCastError as e:
            chk('非法频道 ID 被拒绝', e.status == 400)

        # 4. 直播流直推
        st, raw = api_call(app_port, '/live/ch-cctv5/stream.ts')
        chk('GET /live/{id}/stream.ts 直推 TS 数据',
            st == 200 and raw[:8] == b'\x47' + b'\x00' * 7, (st, len(raw)))

        # 5. 直播投屏（假 DLNA 渲染器）
        ctrl = 'http://127.0.0.1:%d/avt/control' % renderer.server_port
        st, raw = api_call(app_port, '/api/live/cast', {
            'channelId': 'ch-cctv5', 'controlURL': ctrl, 'deviceName': '客厅电视',
            'room': '客厅', 'transcode': True, 'quality': 'high',
        })
        res = json.loads(raw.decode('utf-8'))
        chk('POST /api/live/cast 成功', st == 200 and res.get('ok') and res.get('live'), res)
        chk('直播投屏 URL 指向转码流', 'transcode.ts' in res.get('url', ''), res.get('url'))
        chk('DLNA SetAVTransportURI + Play 已下发',
            any('SetAVTransportURI' in s for s in renderer.soap)
            and any('<Play>' in s or 'Play' in s for s in renderer.soap))
        rec = mod.load_last_cast(room='客厅')
        chk('投屏记录按房间保存且标记 live',
            rec.get('live') and rec.get('channelId') == 'ch-cctv5' and rec.get('room') == '客厅', rec)
        chk('直播投屏不写本地进度', not mod.list_local_progress(rec.get('uid', 0)))

        # 6. 直播控制：拒绝 seek，stop 释放会话
        st, raw = api_call(app_port, '/api/dlna/control', {
            'action': 'seek', 'delta': 30, 'room': '客厅',
        })
        res = json.loads(raw.decode('utf-8'))
        chk('直播 seek 被拒绝', st == 400 and res.get('code') == 'live_no_seek', res)
        st, raw = api_call(app_port, '/api/dlna/control', {
            'action': 'stop', 'room': '客厅',
        })
        res = json.loads(raw.decode('utf-8'))
        chk('直播 stop 正常', st == 200 and res.get('ok'), res)
        chk('直播 stop 下发 SOAP Stop', any('Stop' in s for s in renderer.soap))

        # 7. 频道名投屏
        st, raw = api_call(app_port, '/api/live/cast', {
            'channelName': 'CCTV-5HD', 'controlURL': ctrl, 'deviceName': '客厅电视',
            'room': '客厅', 'transcode': False,
        })
        res = json.loads(raw.decode('utf-8'))
        chk('按频道名投屏成功且直推', st == 200 and res.get('ok')
            and res.get('channelId') == 'ch-cctv5' and 'stream.ts' in res.get('url', ''), res)
    finally:
        srv.shutdown()
        up.shutdown()
        udpxy.shutdown()
        renderer.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print('\n合计 %d 项：PASS %d，FAIL %d' % (len(PASSES) + len(FAILURES), len(PASSES), len(FAILURES)))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    raise SystemExit(main())
