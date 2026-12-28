import json, os, pathlib, sys
sys.path.insert(0, os.environ.get('HCG_SRC_DIR', str(pathlib.Path(__file__).resolve().parent.parent / 'src')))
import media_server as m

# --- 1) 模拟 SSDP 发现两台设备，验证选电视打分 ---
devs = [
    {'name': '当贝投屏V4', 'host': '192.0.2.21', 'controlURL': 'http://192.0.2.21:1234/ctrl', 'location': 'http://192.0.2.21:1234/d.xml'},
    {'name': '客厅电视', 'host': '192.0.2.20', 'controlURL': 'http://192.0.2.20:1234/ctrl', 'location': 'http://192.0.2.20:1234/d.xml'},
]
m.dlna_discover = lambda: devs
print('pick default:', m.pick_dlna_device()['name'])
print('pick by name:', m.pick_dlna_device('当贝')['name'])

# --- 2) mock SOAP + item_file_path，走完整 _voice_cast 处理函数 ---
calls = []
def fake_soap(ctrl, svc, action, args):
    calls.append({'ctrl': ctrl, 'svc': svc, 'action': action, 'args': args})
    return 200, ''
m.soap_call = fake_soap
m.item_file_path = lambda item: (None, None)

class H(m.Handler):
    def __init__(self):
        self.client_address = ('127.0.0.1', 0)
        self.resp = []
    def _json(self, obj, status=200):
        self.resp.append((status, obj))

h = H()
h._voice_cast({'query': '两京十五日 第三集'})
status, obj = h.resp[-1]
print('HTTP', status)
print(json.dumps(obj, ensure_ascii=False, indent=1))
print('SOAP calls:', [(c['action'], c['ctrl']) for c in calls])
assert status == 200 and obj['ok'] and obj['itemId'] == '2487-episode-19238'
assert obj['episode'] == 3 and obj['season'] == 1 and obj['url'].endswith('/dlna/2487-episode-19238?start=0')
assert calls[0]['action'] == 'SetAVTransportURI' and calls[1]['action'] == 'Play'
assert 'object.item.videoItem' in calls[0]['args'] and 'video/mpeg' in calls[0]['args']
assert 'http://127.0.0.1:18098/dlna/2487-episode-19238?start=0' in calls[0]['args']

# --- 3) 原画直推 ---
calls.clear(); h2 = H()
h2._voice_cast({'query': '龙猫', 'transcode': False})
st2, o2 = h2.resp[-1]
print('HTTP', st2, o2['display'], o2['url'], o2['transcode'], o2['subtitle'])
assert st2 == 200 and o2['itemId'] == '2210' and '/videos/2210/stream.mp4' in calls[0]['args']
assert 'video/x-matroska' in calls[0]['args']

# --- 4) 非 LAN controlURL 走 /api/dlna/play 仍被拒 ---
h3 = H()
h3._dlna_play({'controlURL': 'http://127.0.0.1:1/x', 'itemId': '2210', 'transcode': True})
print('dlna_play validation:', h3.resp[-1])
assert h3.resp[-1][0] == 400
print('ALL_ASSERTIONS_OK')
