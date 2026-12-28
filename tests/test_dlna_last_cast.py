#!/usr/bin/env python3
"""最近一次投屏记录缓存 + 无片名控制/跳转（/api/dlna/control seek）离线测试。

无需 NAS / ffmpeg / 电视：加载真实 media_server.py，替换 SOAP 下发与本地进度落盘，
启动本地 HTTP 实例验证接口与持久化。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src', 'media_server.py')
APP_PORT = 18127
PASS, FAIL = [], []


def chk(name, cond, extra=''):
    (PASS if cond else FAIL).append(name)
    print(('PASS  ' if cond else 'FAIL  ') + name + (('  ' + str(extra)[:240]) if extra != '' and not cond else ''))


def api_call(path, data=None, method=None):
    payload = json.dumps(data).encode('utf-8') if data is not None else None
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (APP_PORT, path), data=payload,
                                 method=method or ('POST' if data is not None else 'GET'))
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode('utf-8'))


def main():
    tmp = tempfile.mkdtemp(prefix='hcg_lastcast_')
    envp = os.path.join(tmp, '.env')
    with open(envp, 'w', encoding='utf-8') as f:
        f.write('UPSTREAM_MODE=jellyfin\nJELLYFIN_BASE=http://127.0.0.1:9\n'
                'HOST=127.0.0.1\nPORT=%d\n' % APP_PORT)
    os.environ['ENV_FILE'] = envp
    os.environ['STATE_DIR'] = tmp
    import importlib.util
    spec = importlib.util.spec_from_file_location('hcg_lastcast_srv', SRC)
    ms = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ms)

    # --- 1. 纯函数：TimeSeekRange 解析 ---
    chk('解析 npt 秒', ms.parse_dlna_time_seek('npt=600-') == 600.0)
    chk('解析 npt 时:分:秒', ms.parse_dlna_time_seek('npt=00:10:30-') == 630.0)
    chk('无 npt 返回 None', ms.parse_dlna_time_seek('bytes=0-') is None)
    chk('空头返回 None', ms.parse_dlna_time_seek('') is None)

    # --- 2. 最近投屏记录持久化 ---
    ctx = {
        'uid': 1000, 'speaker': 'speaker-1', 'device': '192.0.2.50',
        'deviceName': '客厅电视', 'controlURL': 'http://192.0.2.50:49000/ctrl',
        'avService': ms._DLNA_AVT_SVC, 'title': '欢迎来龙餐馆', 'display': '欢迎来龙餐馆',
        'duration': 7200, 'transcode': True, 'mode': 'high', 'quality': 'high',
        'audioTrack': 1, 'subtitleMode': 'auto', 'subtitleTrack': 0,
        'source': 'voice_cast', 'streamBase': 'http://127.0.0.1:18098',
        'binding': {'source': 'default'},
    }
    ms.remember_cast_context('item-1', ctx)
    last_file = os.path.join(tmp, '.last_cast.json')
    chk('投屏记录写入 .last_cast.json', os.path.isfile(last_file))
    disk = json.load(open(last_file, encoding='utf-8'))
    chk('落盘记录含条目/设备/档位',
        disk.get('itemId') == 'item-1' and disk.get('deviceName') == '客厅电视'
        and disk.get('mode') == 'high' and disk.get('avService') == ms._DLNA_AVT_SVC, disk)
    ms._LAST_CAST_FULL.clear()
    reloaded = ms.load_last_cast()
    chk('内存清空后可回读记录', reloaded.get('itemId') == 'item-1'
        and reloaded.get('controlURL') == ctx['controlURL'], reloaded)
    ms.update_last_cast_position('item-1', 123.5, force=True)
    chk('进度同步到记录', json.load(open(last_file, encoding='utf-8')).get('position') == 123.5)
    ms.update_last_cast_position('other-item', 999, force=True)
    chk('其它条目进度不覆盖最近记录',
        json.load(open(last_file, encoding='utf-8')).get('position') == 123.5)

    # --- 3. 启动本地实例，替换 SOAP/落盘依赖 ---
    calls = []
    soap_calls = []

    def fake_send_play(ctrl, svc, item, start=0, transcode=True, fallback_title='', opts=None, base=None):
        calls.append({'ctrl': ctrl, 'svc': svc, 'item': item, 'start': start,
                      'transcode': transcode, 'opts': opts, 'base': base})
        return {'url': 'http://127.0.0.1:18098/dlna/%s?start=%d' % (item, int(start)),
                'title': fallback_title or item, 'transcode': transcode,
                'subtitle': 'off', 'options': opts, 'base': base}

    def fake_soap(ctrl, svc, action, args):
        soap_calls.append({'ctrl': ctrl, 'svc': svc, 'action': action, 'args': args})
        return '<ok/>'

    ms.dlna_send_play = fake_send_play
    ms.soap_call = fake_soap
    ms.save_local_progress = lambda *a, **k: None
    ms.progress_tick = lambda *a, **k: None
    ms.session_pause_host = lambda *a, **k: None
    ms.session_resume_host = lambda *a, **k: None
    ms.session_stop_host = lambda *a, **k: None

    def pick_forbidden(want=''):
        raise AssertionError('should not SSDP-discover: %r' % want)

    ms.pick_dlna_device = pick_forbidden

    srv = ms.ThreadingHTTPServer(('127.0.0.1', APP_PORT), ms.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # 3.1 无片名、无设备 seek 绝对秒 → 用最近记录重投到 600s
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 600})
        chk('seek 绝对时间 200', st == 200 and j.get('ok') and j.get('action') == 'seek', j)
        chk('seek 响应含位置/时长/片名',
            j.get('position') == 600 and j.get('duration') == 7200
            and j.get('display') == '欢迎来龙餐馆' and j.get('itemId') == 'item-1', j)
        chk('seek 复用最近投屏的电视与档位',
            len(calls) == 1 and calls[0]['ctrl'] == ctx['controlURL']
            and calls[0]['item'] == 'item-1' and calls[0]['start'] == 600
            and calls[0]['transcode'] is True and calls[0]['opts']['mode'] == 'high'
            and calls[0]['opts']['audioTrack'] == 1, calls[-1:])
        chk('seek 后记录位置更新并落盘',
            ms.load_last_cast().get('position') == 600
            and json.load(open(last_file, encoding='utf-8')).get('position') == 600)

        # 3.2 相对秒：基于记录位置 600 + 300 = 900
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'delta': 300})
        chk('seek 相对快进到 900', st == 200 and j.get('position') == 900
            and calls[-1]['start'] == 900, j)

        # 3.3 活跃会话位置优先于静态 position：offset 1000 + media_pos 60 = 1060
        now = time.time()
        with ms.DLNA_RESUME_LOCK:
            ms.DLNA_RESUME[('192.0.2.50', 'item-1')] = {
                'offset': 1000, 'start_ts': now - 5, 'end_ts': None,
                'paused_total': 0, 'paused_at': None, 'duration': 7200,
                'media_pos': 60.0, 'media_pos_ts': now, 'position': 1060,
            }
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'delta': -60})
        chk('活跃会话进度参与相对跳转', st == 200 and j.get('position') == 1000
            and calls[-1]['start'] == 1000, j)
        sess = ms.DLNA_RESUME.get(('192.0.2.50', 'item-1')) or {}
        # 被新跳转取代的旧会话应被标记作废（注意供后续模拟的新会话已被测试中 mark 标记）
        chk('旧流会话被标记 superseded', sess.get('superseded') is True)

        # 3.4 越界钳制：不超过时长 - 1
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 99999})
        chk('seek 超过时长被钳制', st == 200 and j.get('position') == 7199, j)
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'delta': -100000})
        chk('seek 负值钳制到 0', st == 200 and j.get('position') == 0, j)

        # 3.5 暂停不传 device 时使用最近投屏记录里的电视（不做 SSDP 发现）
        st, j = api_call('/api/dlna/control', {'action': 'pause'})
        chk('无设备暂停沿用最近投屏设备', st == 200 and j.get('ok')
            and soap_calls and soap_calls[-1]['ctrl'] == ctx['controlURL']
            and soap_calls[-1]['action'] == 'Pause', j)

        # 3.6 显式 device 仍走 SSDP 匹配
        found = []

        def fake_pick(want=''):
            found.append(want)
            return {'name': '卧室电视', 'host': '192.0.2.51',
                    'controlURL': 'http://192.0.2.51:49000/ctrl',
                    'avTransportService': ms._DLNA_AVT_SVC}

        ms.pick_dlna_device = fake_pick
        st, j = api_call('/api/dlna/control', {'action': 'resume', 'device': '卧室'})
        chk('显式 device 走设备匹配', st == 200 and found == ['卧室']
            and soap_calls[-1]['action'] == 'Play', j)
        ms.pick_dlna_device = pick_forbidden

        # 3.7 原画直推（direct）记录跳转：改走 video copy 的 audio 档以支持起点偏移
        ms.remember_cast_context('item-2', dict(ctx, transcode=False, mode='direct',
                                                quality='high', controlURL='http://192.0.2.50/direct',
                                                display='原画电影'))
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 120})
        chk('direct 记录跳转改走 audio 档（视频 copy + 起点）', st == 200 and j.get('itemId') == 'item-2'
            and calls[-1]['ctrl'] == 'http://192.0.2.50/direct'
            and calls[-1]['start'] == 120
            and calls[-1]['transcode'] is True
            and calls[-1]['opts']['mode'] == 'audio', calls[-1:])
        chk('跳转后记录更新为实际生效档位',
            ms.load_last_cast().get('mode') == 'audio'
            and ms.load_last_cast().get('transcode') is True
            and ms.load_last_cast().get('position') == 120)
        # 回到片头（position=0）时保留 direct
        ms.remember_cast_context('item-2', dict(ctx, transcode=False, mode='direct',
                                                quality='high', controlURL='http://192.0.2.50/direct',
                                                display='原画电影'))
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 0})
        chk('direct 记录跳到 0 秒仍保持 direct', st == 200
            and calls[-1]['transcode'] is False
            and calls[-1]['opts']['mode'] == 'direct'
            and calls[-1]['start'] == 0, calls[-1:])

        # 3.8 参数缺失 → 400；无记录 → 404 no_cast
        st, j = api_call('/api/dlna/control', {'action': 'seek'})
        chk('seek 缺 position/delta 返回 400', st == 400 and j.get('ok') is False
            and j.get('code') == 'bad_request', j)
        ms._LAST_CAST_FULL.clear()
        try:
            os.remove(last_file)
        except OSError:
            pass
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 10})
        chk('无投屏记录 seek 返回 404 no_cast', st == 404 and j.get('ok') is False
            and j.get('code') == 'no_cast', j)
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)

    print('\n合计 %d 项：PASS %d，FAIL %d' % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    raise SystemExit(1 if FAIL else 0)


if __name__ == '__main__':
    main()
