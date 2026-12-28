"""Web 端统一投屏设置（转码档位/音轨/字幕）后端端到端测试。

在 NAS 独立实例 18099 + 假 SOAP 18999 上验证，不碰线上 18098。
"""
import http.server
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

BASE = '/tmp/cast_pref_test'
SOAP_PORT = 18999
APP_PORT = 18099
SOAP_LOG = []
failures = []


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:260] if extra != '' else ''))
    if not cond:
        failures.append(name)


class SoapHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode('utf-8', 'ignore')
        SOAP_LOG.append(body)
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml; charset=utf-8')
        self.end_headers()
        self.wfile.write(b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body/></s:Envelope>')

    def log_message(self, *a):
        pass


soap_srv = http.server.ThreadingHTTPServer(('0.0.0.0', SOAP_PORT), SoapHandler)
threading.Thread(target=soap_srv.serve_forever, daemon=True).start()


def get(path):
    with urllib.request.urlopen('http://127.0.0.1:%d%s' % (APP_PORT, path), timeout=20) as r:
        return json.loads(r.read().decode('utf-8'))


def post(path, obj):
    data = json.dumps(obj).encode('utf-8')
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (APP_PORT, path), data=data,
                                 headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode('utf-8'))


def last_uri():
    for body in reversed(SOAP_LOG):
        m = re.search(r'<CurrentURI>(.*?)</CurrentURI>', body)
        if m:
            return m.group(1).replace('&amp;', '&')
    return ''


env = dict(os.environ)
env['PORT'] = str(APP_PORT)
env['HOST'] = '127.0.0.1'
env['DLNA_STREAM_HOST'] = '127.0.0.1'
proc = subprocess.Popen([sys.executable, BASE + '/media_server.py'], cwd=BASE, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    for _ in range(40):
        try:
            if get('/health').get('ok'):
                break
        except Exception:
            time.sleep(0.25)
    else:
        raise RuntimeError('独立实例未启动: ' + proc.stderr.read().decode('utf-8', 'ignore')[-500:])

    # 1) 参数归一化：Web 端显式设置 vs 音响推送默认
    spec = importlib.util.spec_from_file_location('ms_cast', BASE + '/media_server.py')
    ms = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ms)
    o = ms.normalize_cast_options({'mode': 'mid', 'audioTrack': 2,
                                   'subtitleMode': 'track', 'subtitleTrack': 3})
    chk('归一化 Web 设置', o == {'mode': 'mid', 'transcode': True, 'quality': 'mid',
                                 'audioTrack': 2, 'subtitleMode': 'track', 'subtitleTrack': 3}, o)
    d = ms.normalize_cast_options({'transcode': True})  # 音响推送：无 Web 入口
    chk('音响推送默认 1080p + 自动字幕',
        d['mode'] == 'high' and d['quality'] == 'high' and d['audioTrack'] == 0
        and d['subtitleMode'] == 'auto' and d['transcode'], d)
    d2 = ms.normalize_cast_options({'transcode': False})
    chk('音响口令「原画/直推」不转码', d2['mode'] == 'direct' and not d2['transcode'], d2)
    chk('仅转音频/原画直推不烧字幕',
        not ms.cast_subtitle_required(ms.normalize_cast_options({'mode': 'audio'}))
        and not ms.cast_subtitle_required(ms.normalize_cast_options({'mode': 'direct'}))
        and ms.cast_subtitle_required(ms.normalize_cast_options({'mode': 'high'})))

    # 2) ffmpeg 命令生成：档位/音轨/字幕烧录
    c1 = ms.build_dlna_ffmpeg_cmd('/fake.mkv', {'mode': 'audio', 'audioTrack': 2}, start=0, atrack=2)
    chk('仅转音频=视频 copy + 指定音轨 AAC',
        '-c:v' in c1 and c1[c1.index('-c:v') + 1] == 'copy'
        and '0:a:2?' in c1 and '-vf' not in c1 and 'ass=' not in ' '.join(c1), c1[-10:])
    c2 = ms.build_dlna_ffmpeg_cmd('/fake.mkv', {'mode': 'mid', 'audioTrack': 1},
                                  start=12.5, atrack=1, ass='/tmp/x.ass', burn=True)
    c2s = ' '.join(c2)
    chk('720p 转码 + 指定音轨 + 烧录字幕',
        '0:a:1?' in c2s and 'global_quality 25' in c2s and 'ass=/tmp/x.ass' in c2s
        and 'setpts=PTS+12.500/TB' in c2s, c2s[-220:])
    c3 = ms.build_dlna_ffmpeg_cmd('/fake.mkv', {'mode': 'low'}, atrack=0, burn=False)
    chk('480p 无字幕不烧录', 'global_quality 27' in ' '.join(c3) and 'ass=' not in ' '.join(c3))
    c4 = ms.build_dlna_ffmpeg_cmd('/fake.mkv', {'mode': 'high'}, atrack=0, burn=False)
    chk('1080p 默认档位', 'global_quality 23' in ' '.join(c4))

    # 3) /api/dlna/play 按 Web 设置下发 URL
    ctrl = 'http://127.0.0.1:%d/ctrl' % SOAP_PORT
    r = post('/api/dlna/play', {'controlURL': ctrl, 'itemId': '2223-episode-17545',
                                'mode': 'audio', 'audioTrack': 2,
                                'subtitleMode': 'off', 'subtitleTrack': 0, 'speaker': 'web'})
    u = last_uri()
    chk('投屏：仅转音频 + 第 3 条音轨 + 无字幕',
        r.get('ok') and 'quality=audio&atrack=2&sub=off' in u
        and r.get('options', {}).get('mode') == 'audio', {'url': u, 'r': r})
    s1 = get('/api/cast/state')
    chk('投屏 seq 递增并记录上下文', s1.get('seq') == 1 and s1.get('source') == 'dlna_play', s1)

    r = post('/api/dlna/play', {'controlURL': ctrl, 'itemId': '2223-episode-17546',
                                'mode': 'mid', 'audioTrack': 1,
                                'subtitleMode': 'track', 'subtitleTrack': 3, 'speaker': 'web'})
    u = last_uri()
    chk('投屏：720p + 第 2 条音轨 + 第 4 条字幕轨',
        r.get('ok') and 'quality=mid&atrack=1&sub=track:3' in u, {'url': u, 'r': r})

    r = post('/api/dlna/play', {'controlURL': ctrl, 'itemId': '2223-episode-17547',
                                'mode': 'direct', 'audioTrack': 0,
                                'subtitleMode': 'auto', 'speaker': 'web'})
    u = last_uri()
    chk('投屏：原画直推不走 /dlna 转码流',
        r.get('ok') and '/videos/2223-episode-17547/stream.mp4' in u and 'quality=' not in u, u)

    post('/api/dlna/play', {'controlURL': ctrl, 'itemId': '2223-episode-17548',
                            'transcode': False, 'speaker': 'web'})
    chk('兼容旧 transcode=False', '/videos/2223-episode-17548/stream.mp4' in last_uri(), last_uri())
    r = post('/api/dlna/play', {'controlURL': ctrl, 'itemId': '2223-episode-17549',
                                'transcode': True, 'speaker': 'web'})
    chk('兼容旧 transcode=True = 默认 1080p/自动字幕',
        'quality=high&atrack=0&sub=auto' in last_uri()
        and r.get('options', {}).get('subtitleMode') == 'auto', last_uri())

    # 4) /api/tracks 与轨道状态接口
    tr = get('/api/tracks?id=2223-episode-17545')
    chk('/api/tracks 返回音轨/字幕轨列表',
        tr.get('ok') is True and isinstance(tr.get('audioTracks'), list)
        and isinstance(tr.get('subtitleTracks'), list), tr)
    st = get('/api/subtitle/status?id=2223-episode-17545&track=2')
    chk('/api/subtitle/status 支持 track 参数', st.get('ok') and st.get('track') == 2, st)
    pw = post('/api/subtitle/prewarm', {'itemId': '2223-episode-17545', 'track': 2})
    chk('/api/subtitle/prewarm 支持 track 参数', pw.get('ok') and pw.get('track') == 2, pw)
    chk('字幕缓存按轨隔离',
        ms.subtitle_cache_path('abc', 2) != ms.subtitle_cache_path('abc', None)
        and ms.subtitle_track_key({'subtitleMode': 'track', 'subtitleTrack': 2}) == 2
        and ms.subtitle_track_key({'subtitleMode': 'auto'}) is None)

    # 5) 自动下一集继承 Web 端设置
    ms.item_duration_seconds = lambda _i: 2400
    ms.progress_tick = lambda *a, **k: None
    ms._auto_next_aborted = lambda *a, **k: ''
    ms._auto_next_push('k1', '2223-episode-17546', {'duration': 2400}, {
        'controlURL': ctrl, 'avService': ms._DLNA_AVT_SVC, 'uid': 1000,
        'device': '192.0.2.10', 'transcode': True,
        'mode': 'low', 'quality': 'low', 'audioTrack': 2,
        'subtitleMode': 'track', 'subtitleTrack': 1,
    }, {'itemId': '2223-episode-17555', 'display': '第 10 期'}, 0)
    u = last_uri()
    ctx = ms.get_cast_context('2223-episode-17555')
    chk('自动下一集继承档位/音轨/字幕',
        'quality=low&atrack=2&sub=track:1' in u
        and ctx.get('mode') == 'low' and ctx.get('audioTrack') == 2
        and ctx.get('subtitleMode') == 'track' and ctx.get('subtitleTrack') == 1
        and ctx.get('source') == 'auto_next', {'url': u, 'ctx': ctx})
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    soap_srv.shutdown()

print('RESULT: failures=%d %s' % (len(failures), failures))
sys.exit(1 if failures else 0)
