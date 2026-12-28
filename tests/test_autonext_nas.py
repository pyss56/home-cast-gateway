"""自动下一集（DLNA）离线/端到端测试：在 NAS 上以独立临时实例运行，不碰线上服务与线上进度。

覆盖：
1. next_episode_after：S3E27→S3E28；S1E1→S1E2；电影→None；S3 最后一集→S4 第 1 集；全剧最后一集→None
2. maybe_auto_next 中止条件：未整集输出完 / 已停止 / 电影
3. maybe_auto_next 成功：延迟后向假电视 SOAP 推下一集，新上下文正确
4. 停止取消待推送；新投屏取消旧待推送
5. 端到端：独立 18099 实例 /api/dlna/play（假 SOAP 127.0.0.1:18999）→ 以电视身份拉完近结尾的 TS 流 → 自动向假电视推下一集
"""
import http.server
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

BASE = '/tmp/autonext_test'
SOAP_PORT = 18999
APP_PORT = 18099
failures = []


def chk(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:300] if extra != '' else ''))
    if not cond:
        failures.append(name)


soap_log = []


class SoapHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode('utf-8', 'ignore')
        soap_log.append(body)
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml; charset=utf-8')
        self.end_headers()
        self.wfile.write(b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body/></s:Envelope>')

    def log_message(self, *a):
        pass


soap_srv = http.server.ThreadingHTTPServer(('0.0.0.0', SOAP_PORT), SoapHandler)
threading.Thread(target=soap_srv.serve_forever, daemon=True).start()

# ---------- 1) 模块函数测试 ----------
spec = importlib.util.spec_from_file_location('ms_autonext', BASE + '/media_server.py')
ms = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ms)
ms.ensure_token()
chk('module token/login', bool(ms.USER_ID), 'uid=%s' % ms.USER_ID)

nxt = ms.next_episode_after('2222-episode-17505')
chk('S3E27 -> S3E28', bool(nxt) and nxt['season'] == 3 and nxt['episode'] == 28,
    nxt and (nxt['itemId'], nxt['season'], nxt['episode'], nxt['display']))
s1 = ms.next_episode_after('2223-episode-17545')
chk('S1E1 -> S1E2', bool(s1) and s1['season'] == 1 and s1['episode'] == 2,
    s1 and (s1['itemId'], s1['season'], s1['episode']))
chk('movie -> None', ms.next_episode_after('1551') is None)

er = ms.upstream_json('/Shows/2222/Episodes?UserId=%s' % ms.USER_ID)
eps = er.get('Items') or []
eps.sort(key=ms._episode_sort_key)
last3 = str(eps[-1].get('Id'))
nxt3 = ms.next_episode_after(last3)
chk('S3 last -> S4 first', bool(nxt3) and nxt3['season'] == 4 and nxt3['episode'] == 1,
    (last3, nxt3 and (nxt3['itemId'], nxt3['season'], nxt3['episode'])))
er4 = ms.upstream_json('/Shows/2483/Episodes?UserId=%s' % ms.USER_ID)
e4 = er4.get('Items') or []
e4.sort(key=ms._episode_sort_key)
last4 = str(e4[-1].get('Id'))
chk('S4 last -> None', ms.next_episode_after(last4) is None, last4)

CUR = '2222-episode-17505'


def mkctx(item, uid=1020):
    return {'uid': uid, 'speaker': 'test', 'device': '127.0.0.1', 'deviceName': 'FakeTV',
            'controlURL': 'http://127.0.0.1:%d/control' % SOAP_PORT,
            'avService': 'urn:schemas-upnp-org:service:AVTransport:1',
            'title': 'test', 'transcode': True, 'source': 'test'}


def mksess(item, dur=100.0, pos=None):
    now = time.time()
    dur = float(dur)
    p = dur if pos is None else float(pos)
    return {'offset': 0, 'start_ts': now - p, 'end_ts': None, 'uid': 1020, 'item': item,
            'meta': {}, 'duration': dur, 'paused_at': None, 'paused_total': 0.0,
            'last_ug_ts': 0.0, 'last_tick': now, 'position': p, 'stopped': False}


# 中止条件
ms.remember_cast_context(CUR, mkctx(CUR))
chk('not ff_finished -> False', ms.maybe_auto_next(CUR, mksess(CUR), False, 100.0) is False)
s_stop = mksess(CUR)
s_stop['stopped'] = True
chk('stopped -> False', ms.maybe_auto_next(CUR, s_stop, True, 100.0) is False)
ms.remember_cast_context('1551', mkctx('1551'))
chk('movie -> False', ms.maybe_auto_next('1551', mksess('1551'), True, 100.0) is False)

# 成功推送（dur=pos=100 -> 剩余 0 + AUTO_NEXT_DELAY 3s）
before = len(soap_log)
ms.remember_cast_context(CUR, mkctx(CUR))
ok = ms.maybe_auto_next(CUR, mksess(CUR), True, 100.0)
chk('schedule returns True', ok is True)
time.sleep(5.5)
pushes = [b for b in soap_log[before:] if '<CurrentURI>' in b and '/dlna/' in b]
chk('auto-next push happened', len(pushes) >= 1, len(pushes))
if pushes:
    m = re.search(r'<CurrentURI>(.*?)</CurrentURI>', pushes[0])
    url = m.group(1) if m else ''
    chk('push URL is next ep start=0', bool(nxt) and ('/dlna/%s?start=0' % nxt['itemId']) in url, url)
    cf = ms.get_cast_context(nxt['itemId'])
    chk('next ctx ok', cf.get('source') == 'auto_next' and int(cf.get('uid') or 0) == 1020
        and str(cf.get('controlURL') or '').endswith('/control')
        and int(cf.get('season') or 0) == int(nxt['season']) and int(cf.get('episode') or 0) == int(nxt['episode']),
        {k: cf.get(k) for k in ('source', 'uid', 'season', 'episode', 'controlURL', 'transcode')})

# 停止取消
before = len(soap_log)
ms.remember_cast_context(CUR, mkctx(CUR))
s2 = mksess(CUR)
ms.maybe_auto_next(CUR, s2, True, 100.0)
time.sleep(1.0)
ms.session_stop_host('127.0.0.1')
time.sleep(4.5)
chk('stop cancels pending', len(soap_log) == before, len(soap_log) - before)

# 新投屏取消旧待推送
before = len(soap_log)
ms.remember_cast_context(CUR, mkctx(CUR))
ms.maybe_auto_next(CUR, mksess(CUR), True, 100.0)
time.sleep(1.0)
ms.remember_cast_context('2224-episode-17643', mkctx('2224-episode-17643'))
time.sleep(4.5)
chk('newer cast cancels pending', len(soap_log) == before, len(soap_log) - before)

# ---------- 2) 端到端：独立实例 + 假电视 ----------
# 避免字幕预热：当前集与下一集都放 .none 标记
for iid in (CUR, (nxt or {}).get('itemId')):
    if iid:
        open(os.path.join(BASE, '.subcache', '%s.ass.none' % iid), 'w').close()

env = os.environ.copy()
env.update({'PORT': str(APP_PORT), 'HOST': '0.0.0.0', 'DLNA_STREAM_HOST': '127.0.0.1',
            'AUTO_NEXT': '1', 'AUTO_NEXT_DELAY': '2'})
logf = open(os.path.join(BASE, 'server.log'), 'wb')
proc = subprocess.Popen([sys.executable, os.path.join(BASE, 'media_server.py')],
                        cwd=BASE, env=env, stdout=logf, stderr=logf)


def http_get(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.read()


try:
    up = False
    for _ in range(40):
        try:
            st, _ = http_get('http://127.0.0.1:%d/health' % APP_PORT, 2)
            up = (st == 200)
            if up:
                break
        except Exception:
            pass
        time.sleep(0.5)
    chk('temp instance up', up)

    before = len(soap_log)
    body = json.dumps({
        'controlURL': 'http://127.0.0.1:%d/control' % SOAP_PORT,
        'avTransportService': 'urn:schemas-upnp-org:service:AVTransport:1',
        'itemId': CUR, 'start': 1492, 'transcode': True, 'speaker': 'test',
    }).encode('utf-8')
    req = urllib.request.Request('http://127.0.0.1:%d/api/dlna/play' % APP_PORT, data=body,
                                 headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=25) as r:
        resp = json.loads(r.read().decode('utf-8', 'ignore'))
    chk('/api/dlna/play ok', bool(resp.get('ok')) and '/dlna/%s' % CUR in str(resp.get('url')),
        {k: resp.get(k) for k in ('ok', 'url', 'uid', 'transcode')})
    stream_url = resp.get('url') or ''

    # 以电视身份把近结尾的 TS 流拉完（start=1492，本集 1494s，只剩约 2 秒内容）
    t0 = time.time()
    total = 0
    if stream_url:
        with urllib.request.urlopen(stream_url, timeout=90) as r:
            while True:
                b = r.read(65536)
                if not b:
                    break
                total += len(b)
    elapsed = time.time() - t0
    chk('TV consumed TS stream', total > 1000, (total, round(elapsed, 2)))

    found = ''
    for _ in range(40):
        time.sleep(0.5)
        for b in soap_log[before:]:
            if '<CurrentURI>' in b and 'start=0' in b:
                m = re.search(r'<CurrentURI>(.*?)</CurrentURI>', b)
                if m and ('2222-episode-17505' not in m.group(1)) and '/dlna/2222-episode-' in m.group(1):
                    found = m.group(1)
                    break
        if found:
            break
    chk('E2E auto-next pushed next ep', bool(found), found)
    chk('E2E push target matches next_episode_after', bool(found and nxt and ('/dlna/%s' % nxt['itemId']) in found),
        {'found': found, 'expected': nxt and nxt['itemId']})

    # 检查测试实例 local progress 文件（不应回写绿联：defaultUid=1020 无密码）
    try:
        with urllib.request.urlopen('http://127.0.0.1:%d/api/play/progress?uid=1020&itemId=%s'
                                    % (APP_PORT, CUR), timeout=5) as r:
            pg = json.loads(r.read().decode('utf-8', 'ignore'))
        recs = pg.get('records') or pg.get('items') or []
        chk('temp instance local progress written', bool(recs), {'keys': list(pg.keys())[:6]})
    except Exception as e:
        print('progress query skipped:', type(e).__name__, e)
finally:
    try:
        proc.terminate()
        proc.wait(timeout=6)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        logf.close()
    except Exception:
        pass
    try:
        srv_resp = open(os.path.join(BASE, 'server.log'), 'rb').read().decode('utf-8', 'ignore')
        tail = [ln for ln in srv_resp.splitlines() if 'auto-next' in ln or 'Traceback' in ln or 'Error' in ln][-8:]
        print('SERVER_LOG_AUTONEXT:', tail)
    except Exception:
        pass
    soap_srv.shutdown()

print('FAILURES:', failures)
sys.exit(1 if failures else 0)
