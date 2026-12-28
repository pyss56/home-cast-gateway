"""Web 端投屏停播通知：独立 18099 实例 + 假 SOAP 18998 端到端测试，不碰线上 18098。"""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

BASE = '/tmp/webcast_stop_test'
SOAP_PORT = 18998
APP_PORT = 18099
failures = []


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:220] if extra != '' else ''))
    if not cond:
        failures.append(name)


class SoapHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        self.rfile.read(n)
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


env = dict(os.environ)
env['PORT'] = str(APP_PORT)
env['HOST'] = '127.0.0.1'
env['DLNA_STREAM_HOST'] = '127.0.0.1'
proc = subprocess.Popen([sys.executable, BASE + '/media_server.py'], cwd=BASE, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    for _ in range(40):
        try:
            st = get('/health')
            if st.get('ok'):
                break
        except Exception:
            time.sleep(0.25)
    else:
        raise RuntimeError('独立实例未启动: ' + proc.stderr.read().decode('utf-8', 'ignore')[-500:])

    s0 = get('/api/cast/state')
    chk('初始 cast/state seq=0', s0.get('ok') is True and s0.get('seq') == 0, s0)

    r = post('/api/dlna/play', {
        'controlURL': 'http://127.0.0.1:%d/ctrl' % SOAP_PORT,
        'itemId': '2223-episode-17545', 'start': 0, 'transcode': False, 'speaker': 'web'
    })
    chk('POST /api/dlna/play 成功', r.get('ok') is True, r)
    s1 = get('/api/cast/state')
    chk('投屏后 seq 递增到 1', s1.get('seq') == 1 and s1.get('item') == '2223-episode-17545', s1)
    chk('投屏来源/设备已记录', s1.get('source') == 'dlna_play' and s1.get('device') == '127.0.0.1', s1)

    # 同一设备再投一次（切集），seq 继续递增
    r2 = post('/api/dlna/play', {
        'controlURL': 'http://127.0.0.1:%d/ctrl' % SOAP_PORT,
        'itemId': '2223-episode-17537', 'start': 0, 'transcode': True, 'speaker': 'web'
    })
    s2 = get('/api/cast/state')
    chk('再次投屏 seq 递增到 2', r2.get('ok') is True and s2.get('seq') == 2
        and s2.get('item') == '2223-episode-17537', s2)

    # 语音投屏 / 自动续集同样调用 remember_cast_context（进程内验证广播钩子）
    import importlib.util
    spec = importlib.util.spec_from_file_location('ms_wc', BASE + '/media_server.py')
    ms = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ms)
    ms.remember_cast_context('2223-episode-17537', {
        'uid': 1000, 'speaker': 'media_player.xiaomi_x6a_1fd9_play_control',
        'device': '192.0.2.10', 'source': 'voice_cast',
    })
    chk('语音投屏/续集共用钩子递增 seq', ms._WEB_CAST_NOTICE.get('seq') == 1
        and ms._WEB_CAST_NOTICE.get('source') == 'voice_cast'
        and ms._WEB_CAST_NOTICE.get('uid') == 1000, ms._WEB_CAST_NOTICE)

    # 静态首页仍可访问，且包含新的轮询函数
    with urllib.request.urlopen('http://127.0.0.1:%d/index.html' % APP_PORT, timeout=20) as r:
        html = r.read().decode('utf-8')
    chk('index.html 含 initWebCastWatch / /api/cast/state',
        'initWebCastWatch' in html and '/api/cast/state' in html and 'stopWebPlayback' in html)
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()

print('PASS %d / %d, failures=%s' % (len(failures) and 0 or 0, 0, failures)) if False else None
print('RESULT: failures=%d %s' % (len(failures), failures))
sys.exit(1 if failures else 0)
