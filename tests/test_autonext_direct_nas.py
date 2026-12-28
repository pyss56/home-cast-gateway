"""原画直推自动下一集测试：NAS 上独立临时实例 + 假电视 SOAP，不碰线上服务与线上进度。

覆盖：
1. auto_next_remaining_delay：直推不按 300s 截断；转码仍按 300s 截断
2. 直推待续投在停止/换投屏/上下文变化时可中止
3. 端到端：/api/dlna/play(transcode=false) → 假电视拉取原画流（近结尾 Range）
   → 送达完成 → 剩余播放时长后向假电视推下一集 /videos/<next>/stream.mp4
   → 新上下文 transcode=False，且上一集进度记为已看完
4. 链式：继续以电视身份拉下一集近结尾流 → 再推下下集
5. 非投屏直连（无上下文）原样透传 206，不写进度；投屏期间的小 Range 探测不写进度也不续集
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
import urllib.request

BASE = '/tmp/autonext_direct_test'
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
spec = importlib.util.spec_from_file_location('ms_autonext_direct', BASE + '/media_server.py')
ms = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ms)
ms.ensure_token()
chk('module token/login', bool(ms.USER_ID), 'uid=%s' % ms.USER_ID)

# 注意：AUTO_NEXT_DELAY=2（见临时 .env）
d_direct = ms.auto_next_remaining_delay({'kind': 'direct', 'duration': 600.0}, 10.0)
chk('direct delay not capped at 300', abs(d_direct - 592.0) < 0.01, d_direct)
d_trans = ms.auto_next_remaining_delay({'duration': 600.0}, 10.0)
chk('transcode delay stays capped at 300', abs(d_trans - 302.0) < 0.01, d_trans)

CUR = '2222-episode-17505'
nxt = ms.next_episode_after(CUR)
chk('CUR next ep resolved', bool(nxt), nxt and (nxt['itemId'], nxt['season'], nxt['episode']))


def mkctx(item, transcode=False, uid=0):
    return {'uid': uid, 'speaker': 'test', 'device': '127.0.0.1', 'deviceName': 'FakeTV',
            'controlURL': 'http://127.0.0.1:%d/control' % SOAP_PORT,
            'avService': 'urn:schemas-upnp-org:service:AVTransport:1',
            'title': 'test', 'transcode': transcode, 'duration': 10.0, 'source': 'test'}


def mkdirect(item, dur=10.0, pos=0.0, uid=0):
    now = time.time()
    return {'kind': 'direct', 'offset': 0.0, 'start_ts': now - pos, 'end_ts': None,
            'uid': uid, 'item': item, 'meta': {}, 'duration': dur,
            'paused_at': None, 'paused_total': 0.0, 'last_ug_ts': 0.0,
            'last_tick': now, 'position': pos, 'stopped': False}


# 中止判定
s0 = mkdirect(CUR)
ms.remember_cast_context(CUR, mkctx(CUR))
c0 = ms.get_cast_context(CUR)
chk('aborted check valid -> empty', ms._auto_next_aborted(CUR, s0, c0) == '')
s0['stopped'] = True
chk('aborted check stopped', ms._auto_next_aborted(CUR, s0, c0) == 'stopped')

# 直推 pending 可被停止取消
before = len(soap_log)
s1 = mkdirect(CUR, dur=8.0, pos=0.0)
ms.remember_cast_context(CUR, mkctx(CUR))
ms._DIRECT_SESSIONS[('127.0.0.1', CUR)] = s1
ok = ms.maybe_auto_next(CUR, s1, True, 0.0)
chk('direct maybe_auto_next schedules', ok is True)
time.sleep(1.0)
ms.session_stop_host('127.0.0.1')
time.sleep(2.5)
new_pushes = [b for b in soap_log[before:] if '<CurrentURI>' in b]
chk('direct stop cancels pending', len(new_pushes) == 0, len(new_pushes))
ms._DIRECT_SESSIONS.clear()
ms._AUTO_NEXT_PENDING.clear()
ms._CAST_CONTEXT.clear()

# 端到端之前清理测试进度文件
for fn in ('.play_progress.json', 'server.log'):
    try:
        os.remove(os.path.join(BASE, fn))
    except FileNotFoundError:
        pass

# ---------- 2) 端到端：独立实例 + 假电视 ----------
env = os.environ.copy()
env.update({'PORT': str(APP_PORT), 'HOST': '0.0.0.0', 'DLNA_STREAM_HOST': '127.0.0.1',
            'AUTO_NEXT': '1', 'AUTO_NEXT_DELAY': '2'})
logf = open(os.path.join(BASE, 'server.log'), 'wb')
proc = subprocess.Popen([sys.executable, os.path.join(BASE, 'media_server.py')],
                        cwd=BASE, env=env, stdout=logf, stderr=logf)

APP = 'http://127.0.0.1:%d' % APP_PORT


def get_stream(item, rng=None, timeout=120):
    url = '%s/videos/%s/stream.mp4' % (APP, item)
    hdr = {'Range': rng} if rng else {}
    req = urllib.request.Request(url, headers=hdr)
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        st = r.status
        h = dict((k.lower(), v) for k, v in r.headers.items())
        data = r.read()
    return st, h, data, time.time() - t0


def parse_total(h):
    m = re.search(r'bytes\s+\d+-\d+/(\d+)', h.get('content-range', ''))
    return int(m.group(1)) if m else 0


def read_progress():
    try:
        with open(os.path.join(BASE, '.play_progress.json'), encoding='utf-8') as f:
            db = json.load(f)
        return db.get('records') or {}
    except Exception:
        return {}


def rec_for(item, uid=1020):
    for v in read_progress().values():
        if isinstance(v, dict) and str(v.get('itemId')) == str(item) and int(v.get('uid') or 0) == uid:
            return v
    return None


def wait_push_after(before_idx, expect_item, timeout=35):
    end = time.time() + timeout
    while time.time() < end:
        for b in soap_log[before_idx:]:
            if '<CurrentURI>' not in b:
                continue
            m = re.search(r'<CurrentURI>(.*?)</CurrentURI>', b)
            if m and ('/videos/%s/stream.mp4' % expect_item) in m.group(1):
                return m.group(1)
        time.sleep(0.5)
    return ''


try:
    up = False
    for _ in range(50):
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/health' % APP_PORT, timeout=2) as r:
                up = (r.status == 200)
                if up:
                    break
        except Exception:
            pass
        time.sleep(0.4)
    chk('temp instance up', up)

    dur = float(ms.item_duration_seconds(CUR) or 0)
    chk('CUR duration known', dur > 100, dur)

    # A. 非投屏直连（无上下文）：原样透传 206 / 1 字节，不写进度
    st, h, data, _ = get_stream(CUR, 'bytes=0-0')
    total = parse_total(h)
    chk('non-cast direct passthrough 206', st == 206 and len(data) == 1 and total > 0,
        (st, len(data), total))
    chk('non-cast direct no progress', rec_for(CUR) is None, rec_for(CUR))

    # B. 直推投屏
    before = len(soap_log)
    body = json.dumps({
        'controlURL': 'http://127.0.0.1:%d/control' % SOAP_PORT,
        'avTransportService': 'urn:schemas-upnp-org:service:AVTransport:1',
        'itemId': CUR, 'start': 0, 'transcode': False, 'speaker': 'test',
    }).encode('utf-8')
    req = urllib.request.Request('%s/api/dlna/play' % APP, data=body,
                                 headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=25) as r:
        resp = json.loads(r.read().decode('utf-8', 'ignore'))
    chk('direct cast accepted', bool(resp.get('ok')) and resp.get('transcode') is False
        and ('/videos/%s/stream.mp4' % CUR) in str(resp.get('url')),
        {k: resp.get(k) for k in ('ok', 'url', 'transcode', 'uid')})
    time.sleep(0.6)
    first = [b for b in soap_log[before:] if '<CurrentURI>' in b]
    chk('SOAP SetAVTransportURI direct url', bool(first) and
        ('/videos/%s/stream.mp4' % CUR) in first[0], len(first))

    # C. 投屏期间小 Range 探测：有上下文但不该写进度/续集
    st, h, data, _ = get_stream(CUR, 'bytes=0-1023')
    chk('small probe returns 1024 bytes', st == 206 and len(data) == 1024, (st, len(data)))
    time.sleep(2.5)
    pushes = [b for b in soap_log[before:] if '<CurrentURI>' in b and '/videos/' in b]
    chk('small probe does not schedule auto-next', len(pushes) == 1, len(pushes))
    chk('small probe does not write progress', rec_for(CUR) is None, rec_for(CUR))

    # D. 假电视拉取近结尾 Range（剩余约 3 秒）
    tail_bytes = max(65536, int(total * 3.0 / dur))
    start_byte = max(0, total - tail_bytes)
    before = len(soap_log)
    st, h, data, elapsed = get_stream(CUR, 'bytes=%d-' % start_byte)
    chk('tail range 206 full tail', st == 206 and len(data) == total - start_byte,
        (st, len(data), total - start_byte, round(elapsed, 2)))

    pushed = wait_push_after(before, nxt['itemId'], timeout=35)
    chk('E2E direct auto-next pushes next ep', bool(pushed), pushed)
    chk('push url is direct stream of next ep',
        bool(pushed) and pushed == ('%s/videos/%s/stream.mp4' % (APP, nxt['itemId'])), pushed)

    time.sleep(1.0)
    rcur = rec_for(CUR)
    chk('prev ep progress marked finished', bool(rcur) and
        float(rcur.get('position') or 0) >= dur * 0.95,
        rcur and {k: rcur.get(k) for k in ('position', 'duration', 'updatedAt')})

    # E. 链式：继续拉下一集约 3 秒尾部，验证下一集上下文为直推且再推下下集
    nxt2 = ms.next_episode_after(nxt['itemId'])
    if nxt2:
        dur2 = float(ms.item_duration_seconds(nxt['itemId']) or 0)
        st, h2, d2, _ = get_stream(nxt['itemId'], 'bytes=0-0')
        total2 = parse_total(h2)
        chk('next ep total known', total2 > 0 and dur2 > 100, (total2, dur2))
        if total2 > 0 and dur2 > 0:
            tail2 = max(65536, int(total2 * 3.0 / dur2))
            start2 = max(0, total2 - tail2)
            before = len(soap_log)
            st, h3, d3, el3 = get_stream(nxt['itemId'], 'bytes=%d-' % start2)
            chk('chain tail range 206', st == 206 and len(d3) == total2 - start2,
                (st, len(d3), total2 - start2))
            pushed2 = wait_push_after(before, nxt2['itemId'], timeout=35)
            chk('chain auto-next pushes N+2 direct', bool(pushed2) and
                pushed2 == ('%s/videos/%s/stream.mp4' % (APP, nxt2['itemId'])), pushed2)
    else:
        print('chain skipped: next ep is last or no next2')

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
        raw = open(os.path.join(BASE, 'server.log'), 'rb').read().decode('utf-8', 'ignore')
        keep = [ln for ln in raw.splitlines()
                if ('auto-next' in ln or 'direct' in ln.lower() or 'Traceback' in ln or 'Error' in ln)][-20:]
        print('SERVER_LOG_TAIL:', keep)
    except Exception:
        pass
    soap_srv.shutdown()

print('FAILURES:', failures)
sys.exit(1 if failures else 0)
