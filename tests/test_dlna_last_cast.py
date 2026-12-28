#!/usr/bin/env python3
"""按设备分档的投屏记录 + 按音箱房间控制/跳转（/api/dlna/control seek）离线测试。

无需 NAS / ffmpeg / 电视：加载真实 media_server.py，替换 SOAP 下发与本地进度落盘，
启动本地 HTTP 实例验证接口、按设备记录、房间定位与持久化兼容。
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
    print(('PASS  ' if cond else 'FAIL  ') + name + (('  ' + str(extra)[:300]) if extra != '' and not cond else ''))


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

    # --- 2. 按设备分档持久化 + 房间/音箱映射 ---
    ctx_a = {
        'uid': 1000, 'speaker': 'speaker-zw', 'device': '192.0.2.50',
        'deviceName': '主卧电视', 'room': '主卧',
        'controlURL': 'http://192.0.2.50:49000/ctrl',
        'avService': ms._DLNA_AVT_SVC, 'title': '欢迎来龙餐馆', 'display': '欢迎来龙餐馆',
        'duration': 7200, 'transcode': True, 'mode': 'high', 'quality': 'high',
        'audioTrack': 1, 'subtitleMode': 'auto', 'subtitleTrack': 0,
        'source': 'voice_cast', 'streamBase': 'http://127.0.0.1:18098',
        'binding': {'source': 'default'},
    }
    ms.remember_cast_context('item-1', ctx_a)
    last_file = os.path.join(tmp, '.last_cast.json')
    chk('投屏记录写入 .last_cast.json', os.path.isfile(last_file))
    disk = json.load(open(last_file, encoding='utf-8'))
    rec_a = (disk.get('devices') or {}).get('192.0.2.50') or {}
    chk('落盘为按设备分档 v2 结构',
        disk.get('version') == 2 and rec_a.get('itemId') == 'item-1'
        and rec_a.get('deviceName') == '主卧电视' and rec_a.get('mode') == 'high'
        and rec_a.get('avService') == ms._DLNA_AVT_SVC, disk)
    chk('投屏时记录房间与音箱映射',
        (disk.get('rooms') or {}).get('主卧', {}).get('device') == '192.0.2.50'
        and (disk.get('speakers') or {}).get('speaker-zw', {}).get('room') == '主卧', disk)
    ms._CAST_STORE = None
    reloaded = ms.load_last_cast(device='主卧电视')
    chk('内存清空后可回读该设备记录', reloaded.get('itemId') == 'item-1'
        and reloaded.get('controlURL') == ctx_a['controlURL'], reloaded)
    ms.update_last_cast_position('item-1', 123.5, force=True, device='192.0.2.50')
    chk('进度同步到对应设备记录',
        json.load(open(last_file, encoding='utf-8'))['devices']['192.0.2.50'].get('position') == 123.5)
    ms.update_last_cast_position('other-item', 999, force=True, device='192.0.2.50')
    chk('其它条目进度不覆盖该设备记录',
        json.load(open(last_file, encoding='utf-8'))['devices']['192.0.2.50'].get('position') == 123.5)

    # 第二台电视（客厅），时间更新，用于验证“不串台”
    time.sleep(0.02)
    ctx_b = dict(ctx_a, speaker='speaker-kt', device='192.0.2.51', deviceName='客厅电视',
                 room='客厅', controlURL='http://192.0.2.51:49000/ctrl',
                 title='第二部', display='第二部', duration=3600,
                 mode='mid', quality='mid', audioTrack=0)
    ms.remember_cast_context('item-9', ctx_b)
    ms.update_last_cast_position('item-9', 42, force=True, device='192.0.2.51')
    disk = json.load(open(last_file, encoding='utf-8'))
    chk('两台电视各自保留自己的投屏记录',
        disk['devices']['192.0.2.50'].get('itemId') == 'item-1'
        and disk['devices']['192.0.2.51'].get('itemId') == 'item-9', disk.get('devices'))
    chk('load_last_cast 可按设备/房间/音箱定位',
        ms.load_last_cast(device='主卧电视').get('itemId') == 'item-1'
        and ms.load_last_cast(room='主卧').get('itemId') == 'item-1'
        and ms.load_last_cast(speaker='speaker-zw').get('itemId') == 'item-1'
        and ms.load_last_cast(device='客厅电视').get('itemId') == 'item-9'
        and ms.load_last_cast(room='客厅电视').get('itemId') == 'item-9')
    chk('不传定位条件时回退全局最近一条', ms.load_last_cast().get('itemId') == 'item-9')
    room_dev = ms.pick_cast_device_for_room('', '主卧')
    chk('按房间选投屏设备复用该房间历史设备',
        room_dev.get('controlURL') == ctx_a['controlURL']
        and room_dev.get('name') == '主卧电视', room_dev)

    # 旧版单条记录迁移
    legacy = ms._normalize_cast_store({
        'itemId': 'legacy-1', 'device': '192.0.2.60', 'deviceName': '旧电视',
        'controlURL': 'http://192.0.2.60/ctrl', 'updatedAt': 1.0,
    })
    chk('旧版 .last_cast.json 单条记录迁移为设备分档',
        (legacy.get('devices') or {}).get('192.0.2.60', {}).get('itemId') == 'legacy-1', legacy)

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
        # 3.1 不带设备、按音箱所在房间（speaker 映射到主卧）→ 用主卧电视自己的记录
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 600,
                                               'speaker': 'speaker-zw'})
        chk('seek 按音箱房间选中主卧电视', st == 200 and j.get('ok') and j.get('action') == 'seek', j)
        chk('seek 响应含该设备的位置/时长/片名',
            j.get('position') == 600 and j.get('duration') == 7200
            and j.get('display') == '欢迎来龙餐馆' and j.get('itemId') == 'item-1'
            and (j.get('device') or {}).get('host') == '192.0.2.50', j)
        chk('seek 复用主卧设备记录里的电视与档位',
            len(calls) == 1 and calls[0]['ctrl'] == ctx_a['controlURL']
            and calls[0]['item'] == 'item-1' and calls[0]['start'] == 600
            and calls[0]['transcode'] is True and calls[0]['opts']['mode'] == 'high'
            and calls[0]['opts']['audioTrack'] == 1, calls[-1:])
        chk('seek 后只更新主卧设备记录位置并落盘',
            ms.load_last_cast(device='主卧电视').get('position') == 600
            and json.load(open(last_file, encoding='utf-8'))['devices']['192.0.2.50'].get('position') == 600)
        chk('客厅设备记录未被主卧 seek 改动',
            ms.load_last_cast(device='客厅电视').get('itemId') == 'item-9'
            and ms.load_last_cast(device='客厅电视').get('position') == 42)

        # 3.2 相对秒：基于该设备记录位置 600 + 300 = 900
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'delta': 300, 'room': '主卧'})
        chk('seek 相对快进到 900（显式 room）', st == 200 and j.get('position') == 900
            and calls[-1]['start'] == 900 and calls[-1]['ctrl'] == ctx_a['controlURL'], j)

        # 3.3 活跃会话位置优先于静态 position：offset 1000 + media_pos 60 = 1060
        now = time.time()
        with ms.DLNA_RESUME_LOCK:
            ms.DLNA_RESUME[('192.0.2.50', 'item-1')] = {
                'offset': 1000, 'start_ts': now - 5, 'end_ts': None,
                'paused_total': 0, 'paused_at': None, 'duration': 7200,
                'media_pos': 60.0, 'media_pos_ts': now, 'position': 1060,
            }
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'delta': -60, 'room': '主卧'})
        chk('活跃会话进度参与相对跳转', st == 200 and j.get('position') == 1000
            and calls[-1]['start'] == 1000, j)
        sess = ms.DLNA_RESUME.get(('192.0.2.50', 'item-1')) or {}
        chk('旧流会话被标记 superseded', sess.get('superseded') is True)

        # 3.4 越界钳制：不超过时长 - 1
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 99999, 'speaker': 'speaker-zw'})
        chk('seek 超过时长被钳制', st == 200 and j.get('position') == 7199, j)
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'delta': -100000, 'room': '主卧'})
        chk('seek 负值钳制到 0', st == 200 and j.get('position') == 0, j)

        # 3.5 房间隔离：specaker 在客厅时命中客厅电视（档位 mid/item-9），不碰主卧
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 100,
                                               'speaker': 'speaker-kt'})
        chk('客厅音箱 seek 命中客厅电视自己的记录', st == 200 and j.get('itemId') == 'item-9'
            and j.get('position') == 100 and j.get('duration') == 3600
            and calls[-1]['ctrl'] == ctx_b['controlURL']
            and calls[-1]['opts']['mode'] == 'mid' and calls[-1]['opts']['audioTrack'] == 0, j)
        chk('客厅 seek 后主卧记录条目与位置不变',
            ms.load_last_cast(device='主卧电视').get('itemId') == 'item-1'
            and ms.load_last_cast(device='主卧电视').get('position') == 0)

        # 3.6 房间名归一化：客厅电视↔客厅
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 5, 'room': '客厅电视'})
        chk('房间名「客厅电视」匹配客厅设备', st == 200 and j.get('itemId') == 'item-9'
            and j.get('position') == 5 and calls[-1]['ctrl'] == ctx_b['controlURL'], j)

        # 3.7 指定 device 的 seek 只作用于该设备自己的记录
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 120, 'device': '主卧'})
        chk('显式 device seek 用该设备记录', st == 200 and j.get('itemId') == 'item-1'
            and j.get('position') == 120 and calls[-1]['ctrl'] == ctx_a['controlURL']
            and calls[-1]['opts']['mode'] == 'high', j)

        # 3.8 暂停/继续/停止：按音箱房间或显式 room 选设备
        n_before = len(soap_calls)
        st, j = api_call('/api/dlna/control', {'action': 'pause', 'speaker': 'speaker-zw'})
        chk('pause 按音箱房间定位主卧电视', st == 200 and j.get('ok')
            and len(soap_calls) == n_before + 1
            and soap_calls[-1]['ctrl'] == ctx_a['controlURL']
            and soap_calls[-1]['action'] == 'Pause', j)
        st, j = api_call('/api/dlna/control', {'action': 'resume', 'room': '客厅'})
        chk('resume 按显式 room 定位客厅电视', st == 200 and soap_calls[-1]['ctrl'] == ctx_b['controlURL']
            and soap_calls[-1]['action'] == 'Play', j)
        st, j = api_call('/api/dlna/control', {'action': 'stop', 'speaker': 'speaker-kt'})
        chk('stop 按客厅音箱定位客厅电视', st == 200 and soap_calls[-1]['ctrl'] == ctx_b['controlURL']
            and soap_calls[-1]['action'] == 'Stop', j)

        # 3.9 房间没有投屏设备：404 no_cast，不能串到别的房间电视
        n_soap, n_play = len(soap_calls), len(calls)
        st, j = api_call('/api/dlna/control', {'action': 'pause', 'room': '玄关'})
        chk('无记录房间 pause 返回 404 no_cast 且不下发', st == 404 and j.get('ok') is False
            and j.get('code') == 'no_cast' and len(soap_calls) == n_soap, j)
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 10, 'room': '玄关'})
        chk('无记录房间 seek 返回 404 no_cast 且不重投', st == 404 and j.get('ok') is False
            and j.get('code') == 'no_cast' and len(calls) == n_play, j)
        chk('无记录房间错误信息指出房间名', '玄关' in str(j.get('error') or ''), j)

        # 3.10 不传音箱/房间/设备时仍兼容：作用于全局最近一条
        latest = ms.load_last_cast()
        st, j = api_call('/api/dlna/control', {'action': 'pause'})
        chk('无任何定位条件时沿用全局最近记录', st == 200
            and soap_calls[-1]['ctrl'] == latest.get('controlURL')
            and soap_calls[-1]['action'] == 'Pause', j)

        # 3.11 显式 device 仍走 SSDP 匹配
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

        # 3.12 原画直推（direct）记录跳转：改走 video copy 的 audio 档以支持起点偏移
        ms.remember_cast_context('item-2', dict(ctx_a, transcode=False, mode='direct',
                                                quality='high', controlURL='http://192.0.2.50/direct',
                                                display='原画电影'))
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 120, 'room': '主卧'})
        chk('direct 记录跳转改走 audio 档（视频 copy + 起点）', st == 200 and j.get('itemId') == 'item-2'
            and calls[-1]['ctrl'] == 'http://192.0.2.50/direct'
            and calls[-1]['start'] == 120
            and calls[-1]['transcode'] is True
            and calls[-1]['opts']['mode'] == 'audio', calls[-1:])
        chk('跳转后主卧记录更新为实际生效档位',
            ms.load_last_cast(device='主卧电视').get('mode') == 'audio'
            and ms.load_last_cast(device='主卧电视').get('transcode') is True
            and ms.load_last_cast(device='主卧电视').get('position') == 120)
        # 回到片头（position=0）时保留 direct
        ms.remember_cast_context('item-2', dict(ctx_a, transcode=False, mode='direct',
                                                quality='high', controlURL='http://192.0.2.50/direct',
                                                display='原画电影'))
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 0, 'room': '主卧'})
        chk('direct 记录跳到 0 秒仍保持 direct', st == 200
            and calls[-1]['transcode'] is False
            and calls[-1]['opts']['mode'] == 'direct'
            and calls[-1]['start'] == 0, calls[-1:])

        # 3.13 参数缺失 → 400；指定不存在的设备/条目 → 404 no_cast
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'room': '主卧'})
        chk('seek 缺 position/delta 返回 400', st == 400 and j.get('ok') is False
            and j.get('code') == 'bad_request', j)
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 10, 'device': '不存在电视'})
        chk('指定无记录设备 seek 返回 404 no_cast', st == 404 and j.get('ok') is False
            and j.get('code') == 'no_cast', j)

        # 3.14 无任何投屏记录：默认控制/跳转返回 404；显式 device 仍可 SSDP 控制
        ms._CAST_STORE = ms._empty_cast_store()
        try:
            os.remove(last_file)
        except OSError:
            pass
        st, j = api_call('/api/dlna/control', {'action': 'seek', 'position': 10})
        chk('无投屏记录 seek 返回 404 no_cast', st == 404 and j.get('ok') is False
            and j.get('code') == 'no_cast', j)
        st, j = api_call('/api/dlna/control', {'action': 'pause', 'speaker': 'speaker-zw'})
        chk('无投屏记录 pause 返回 404 no_cast', st == 404 and j.get('ok') is False
            and j.get('code') == 'no_cast', j)
        ms.pick_dlna_device = fake_pick
        st, j = api_call('/api/dlna/control', {'action': 'pause', 'device': '卧室'})
        chk('无记录时显式 device 仍可控制', st == 200 and j.get('ok'), j)

        # 3.15 旧版 .last_cast.json 冷启动读取
        ms._CAST_STORE = None
        with open(last_file, 'w', encoding='utf-8') as f:
            json.dump({'itemId': 'legacy-9', 'device': '192.0.2.61', 'deviceName': '老电视',
                       'controlURL': 'http://192.0.2.61/ctrl', 'duration': 100, 'mode': 'low',
                       'quality': 'low', 'transcode': True, 'display': '旧片', 'updatedAt': 5}, f)
        chk('旧版单条文件冷启动可读', ms.load_last_cast().get('itemId') == 'legacy-9'
            and ms.load_last_cast(device='老电视').get('itemId') == 'legacy-9')
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)

    print('\n合计 %d 项：PASS %d，FAIL %d' % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    raise SystemExit(1 if FAIL else 0)


if __name__ == '__main__':
    main()
