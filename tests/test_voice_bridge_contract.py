"""跨项目联合契约测试（不依赖 NAS / Home Assistant 运行环境）。

以 docs/api-contract.json 为唯一契约事实源，同时核对两端：
1. 加载真实语音桥 tv_player.py，跑真实口令解析 + handle_command，
   验证请求字段、响应消费、HA 事件字段与故障隔离；
2. 用 AST 核对 media_server.py 的 /health、/api/voice/cast、/api/dlna/control
   实现是否覆盖契约声明的字段；
3. 核对架构不变量（语音桥不碰媒体库/DLNA，媒体服务不依赖 HA）。
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import pathlib
import sys
import types

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
CONTRACT = json.loads((ROOT / "docs" / "api-contract.json").read_text(encoding="utf-8"))
VOICE_BRIDGE = ROOT.parent / "xiaomi_voice_bridge"
TV_PLAYER = VOICE_BRIDGE / "custom_components" / "xiaomi_voice_bridge" / "tv_player.py"
MEDIA_SERVER = ROOT / "src" / "media_server.py"

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (("  " + extra) if extra and not cond else ""))


# ---- stub HA/aiohttp 以加载真实 tv_player.py --------------------------------
class _ClientTimeout:
    def __init__(self, **kw):
        self.kw = kw


class _FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return self._payload


class _FakeSession:
    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        status, payload = self.queue.pop(0) if self.queue else (500, {"ok": False, "error": "无预设响应"})
        return _FakeResponse(status, payload)


def install_stubs(session):
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientTimeout = _ClientTimeout
    sys.modules["aiohttp"] = aiohttp
    ha = types.ModuleType("homeassistant")
    helpers = types.ModuleType("homeassistant.helpers")
    aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    aiohttp_client.async_get_clientsession = lambda hass: session
    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.aiohttp_client"] = aiohttp_client


class _Bus:
    def __init__(self):
        self.events = []

    def async_fire(self, name, payload):
        self.events.append((name, payload))


class _Hass:
    def __init__(self):
        self.bus = _Bus()


def load_tv_player():
    spec = importlib.util.spec_from_file_location("xv_bridge_tv_player", TV_PLAYER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- 1. 口令解析契约 ---------------------------------------------------------
session = _FakeSession([])
install_stubs(session)
tv = load_tv_player()
cfg = {"tv_cast_enabled": True, "tv_cast_base": "http://127.0.0.1:18098"}

parse_cases = [
    ("用电视看现在就出发", {"action": "play", "query": "现在就出发", "transcode": True}),
    ("用电视看现在就出发 原画", {"action": "play", "query": "现在就出发", "transcode": False}),
    # 显式影视类型口令（不带“电视/投屏”也要走投屏，不能掉进点歌）
    ("播放电影欢迎来龙餐馆", {"action": "play", "query": "欢迎来龙餐馆", "transcode": True, "kind": "movie"}),
    ("我想看电影《欢迎来龙餐馆》", {"action": "play", "query": "欢迎来龙餐馆", "transcode": True, "kind": "movie"}),
    ("播放电影 欢迎来龙餐馆 原画", {"action": "play", "query": "欢迎来龙餐馆", "transcode": False, "kind": "movie"}),
    ("用电视看电影欢迎来龙餐馆", {"action": "play", "query": "欢迎来龙餐馆", "transcode": True, "kind": "movie"}),
    ("播放电视剧庆余年", {"action": "play", "query": "庆余年", "transcode": True, "kind": "series"}),
    ("用电视看电视剧庆余年", {"action": "play", "query": "庆余年", "transcode": True, "kind": "series"}),
    ("播放综艺天赐的声音", {"action": "play", "query": "天赐的声音", "transcode": True, "kind": "variety"}),
    ("播放脱口秀和Ta的朋友们", {"action": "play", "query": "脱口秀和Ta的朋友们", "transcode": True, "kind": "variety"}),
    ("用电视看综艺天赐的声音", {"action": "play", "query": "天赐的声音", "transcode": True, "kind": "variety"}),
    ("播放纪录片书简阅中国", {"action": "play", "query": "书简阅中国", "transcode": True, "kind": "documentary"}),
    ("播放动漫罗小黑战记", {"action": "play", "query": "罗小黑战记", "transcode": True, "kind": "anime"}),
    ("播放电影", None),
    ("播放电影主题曲", None),
    ("电视暂停", {"action": "pause"}),
    ("电视继续", {"action": "resume"}),
    ("停止投屏", {"action": "stop"}),
    # 进度口令：不带片名，使用后端缓存的最近一次投屏记录
    ("快进到十分钟", {"action": "seek", "position": 600}),
    ("电视快进到十分钟", {"action": "seek", "position": 600}),
    ("跳转到1小时20分30秒", {"action": "seek", "position": 4830}),
    ("快退30秒", {"action": "seek", "delta": -30}),
    ("快进5分钟", {"action": "seek", "delta": 300}),
    ("回到开头", {"action": "seek", "position": 0}),
    # 直播频道口令（契约 v1.2）：强频道名特征，不误拦点歌/片库/晚会
    ("用电视播放 CCTV-5", {"action": "live", "query": "CCTV-5", "transcode": True}),
    ("播放 CCTV-5HD 原画", {"action": "live", "query": "CCTV-5HD", "transcode": False}),
    ("换台到湖南卫视", {"action": "live", "query": "湖南卫视", "transcode": True}),
    ("看江苏卫视直播", {"action": "live", "query": "江苏卫视", "transcode": True}),
    ("打开 CGTN English", {"action": "live", "query": "CGTN English", "transcode": True}),
    ("看湖南卫视跨年晚会", None),
    ("打开电视", None),
    ("播放晴天", None),
]
for cmd, want in parse_cases:
    got = tv.parse_command(cmd, cfg)
    check("parse_command %r" % cmd, got == want, "got=%r want=%r" % (got, want))

# ---- 2. 请求 / 响应 / 事件契约（真实 handle_command 端到端） ------------------
endpoints = CONTRACT["endpoints"]
cast_req = set(endpoints["voiceCast"]["request"].keys())
cast_ok = set(endpoints["voiceCast"]["successResponse"].keys())
ctrl_req = set(endpoints["dlnaControl"]["request"].keys())
ctrl_ok = set(endpoints["dlnaControl"]["successResponse"].keys())
event_fields = set(CONTRACT["haEvent"]["payload"].keys())

cast_reply = {
    "ok": True, "itemId": "2223-episode-17545", "title": "现在就出发",
    "display": "现在就出发 第1集", "type": "Episode", "transcode": True,
    "subtitle": "ready", "start": 0, "duration": 2700, "uid": 1000,
    "device": {"name": "客厅电视", "host": "192.0.2.10"},
    "url": "http://127.0.0.1:18098/dlna/2223-episode-17545?start=0",
    "options": {"mode": "high", "quality": "high"},
}
ctrl_reply = {
    "ok": True, "action": "pause",
    "device": {"name": "客厅电视", "host": "192.0.2.10"},
}
session.queue = [(200, cast_reply), (200, cast_reply), (200, ctrl_reply), (200, ctrl_reply)]
hass = _Hass()
for cmd in ("用电视看现在就出发", "用电视看现在就出发 原画", "电视暂停", "停止投屏"):
    taken = asyncio.run(tv.handle_command(hass, cmd, "xiaomi_voice_bridge_xuan_guan", cfg))
    check("handle_command 接管 %r" % cmd, taken is True)

check("HTTP 调用次数", len(session.calls) == 4, "got=%d" % len(session.calls))
for idx, call in enumerate(session.calls):
    path = endpoints["voiceCast"]["path"] if idx < 2 else endpoints["dlnaControl"]["path"]
    url_ok = call["url"] == cfg["tv_cast_base"] + path
    keys = set((call["json"] or {}).keys())
    allowed = cast_req if idx < 2 else ctrl_req
    required = {"query", "transcode"} if idx < 2 else {"action"}
    check("请求 %d 路径与字段" % (idx + 1),
          url_ok and required <= keys <= allowed and "speaker" in keys,
          "url=%s keys=%s" % (call["url"], keys))
check("原画口令 transcode=false", session.calls[1]["json"].get("transcode") is False)
check("转码口令 transcode=true", session.calls[0]["json"].get("transcode") is True)
# 类型提示 kind 随请求发送（旧后端会忽略该可选字段）
session.queue = [(200, cast_reply)]
_ = asyncio.run(tv.handle_command(hass, "播放电视剧庆余年", "speaker", cfg))
check("kind=series 随请求发送", len(session.calls) == 5
      and session.calls[4]["json"].get("kind") == "series")
check("announce_text 生成确认播报",
      tv.announce_text({"display": "《欢迎来龙餐馆》"}) == "好的，正在电视上播放《欢迎来龙餐馆》")
check("控制动作 pause/stop", session.calls[2]["json"].get("action") == "pause"
      and session.calls[3]["json"].get("action") == "stop")

check("事件数量", len(hass.bus.events) == 5, "got=%d" % len(hass.bus.events))
check("事件名", all(n == CONTRACT["haEvent"]["name"] for n, _ in hass.bus.events))
check("事件字段", all(event_fields <= set(p.keys()) for _, p in hass.bus.events))
check("事件 ok=true 且消费响应", all(p["ok"] is True and p["response"]["ok"] is True
                                 and p["response"]["itemId"] == cast_reply["itemId"]
                                 for _, p in hass.bus.events[:2]))

# 进度跳转：经 /api/dlna/control 发送 action=seek（无需片名/设备，由后端取最近投屏记录）
seek_reply = {
    "ok": True, "action": "seek", "itemId": "2223-episode-17545",
    "position": 600, "duration": 7200, "display": "欢迎来龙餐馆",
    "device": {"name": "客厅电视", "host": "192.0.2.10"},
}
session.queue = [(200, seek_reply)]
hass_seek = _Hass()
taken = asyncio.run(tv.handle_command(hass_seek, "快进到十分钟", "speaker", cfg))
seek_call = session.calls[-1]
check("seek 口令被接管", taken is True)
check("seek 请求 action/position",
      seek_call["url"] == cfg["tv_cast_base"] + endpoints["dlnaControl"]["path"]
      and seek_call["json"].get("action") == "seek"
      and seek_call["json"].get("position") == 600
      and "delta" not in seek_call["json"]
      and seek_call["json"].get("speaker") == "speaker",
      seek_call)
check("seek 成功事件", len(hass_seek.bus.events) == 1
      and hass_seek.bus.events[0][1]["ok"] is True
      and hass_seek.bus.events[0][1]["response"].get("position") == 600)
check("seek_announce_text 生成位置播报",
      tv.seek_announce_text(seek_reply, {"action": "seek", "position": 600})
      == "好的，已跳到10分，《欢迎来龙餐馆》")

# 房间解析：音箱实体/设备区域 → room 随请求发送（未指定 device 时后端按房间定位电视）
_er = types.ModuleType("homeassistant.helpers.entity_registry")
_dr = types.ModuleType("homeassistant.helpers.device_registry")
_ar = types.ModuleType("homeassistant.helpers.area_registry")
class _FakeEnt:
    area_id = None
    device_id = "dev-zw"
class _FakeDev:
    area_id = "zhu_wo"
class _FakeArea:
    name = "主卧"
class _FakeEr:
    def async_get(self, eid):
        return _FakeEnt()
class _FakeDr:
    def async_get(self, did):
        return _FakeDev()
class _FakeAr:
    def async_get_area(self, aid):
        return _FakeArea()
_er.async_get = lambda hass: _FakeEr()
_dr.async_get = lambda hass: _FakeDr()
_ar.async_get = lambda hass: _FakeAr()
sys.modules["homeassistant.helpers.entity_registry"] = _er
sys.modules["homeassistant.helpers.device_registry"] = _dr
sys.modules["homeassistant.helpers.area_registry"] = _ar
hass_room = _Hass()
check("speaker_room 从音箱区域解析房间",
      tv.speaker_room(hass_room, "media_player.xiaomi_l7a_a1b9_play_control") == "主卧")
session.queue = [(200, cast_reply), (200, ctrl_reply), (200, seek_reply)]
_ = asyncio.run(tv.handle_command(hass_room, "用电视看现在就出发",
                                  "media_player.xiaomi_l7a_a1b9_play_control", cfg))
check("投屏请求携带 room", session.calls[-1]["json"].get("room") == "主卧"
      and session.calls[-1]["json"].get("speaker") == "media_player.xiaomi_l7a_a1b9_play_control")
_ = asyncio.run(tv.handle_command(hass_room, "电视暂停",
                                  "media_player.xiaomi_l7a_a1b9_play_control", cfg))
check("控制请求携带 room", session.calls[-1]["json"].get("room") == "主卧"
      and session.calls[-1]["json"].get("action") == "pause")
_ = asyncio.run(tv.handle_command(hass_room, "快进到十分钟",
                                  "media_player.xiaomi_l7a_a1b9_play_control", cfg))
check("seek 请求携带 room", session.calls[-1]["json"].get("room") == "主卧"
      and session.calls[-1]["json"].get("action") == "seek")

# 故障隔离：服务端异常不得阻断语音主流程，仍发 ok=false 事件
hostile = _FakeSession([])
install_stubs(hostile)
tv_err = load_tv_player()
hass_err = _Hass()
taken = asyncio.run(tv_err.handle_command(hass_err, "电视暂停", "speaker", cfg))
check("请求异常时仍返回接管且不抛错", taken is True)
check("请求异常时发 ok=false 事件",
      len(hass_err.bus.events) == 1 and hass_err.bus.events[0][1]["ok"] is False)

# ---- 3. 服务端实现与契约一致性（AST 静态核对） -------------------------------
media_src = MEDIA_SERVER.read_text(encoding="utf-8")
tree = ast.parse(media_src)


def json_dict_keys(func_name, require_ok=True):
    keys = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == func_name):
            continue
        for call in ast.walk(node):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "_json" and call.args
                    and isinstance(call.args[0], ast.Dict)):
                d = call.args[0]
                kv = {k.value: v for k, v in zip(d.keys, d.values)
                      if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                if require_ok and not (isinstance(kv.get("ok"), ast.Constant) and kv["ok"].value is True):
                    continue
                keys |= set(kv.keys())
    return keys


check("契约版本与 /health 声明一致",
      "'castApiVersion': '%s'" % CONTRACT["contractVersion"] in media_src)
for fn, ep in (("_voice_cast", "voiceCast"), ("_dlna_control", "dlnaControl"),
               ("_live_cast", "liveCast")):
    got = json_dict_keys(fn)
    spec = endpoints[ep]
    check("%s 成功响应覆盖契约" % spec["path"],
          set(spec["successResponse"].keys()) <= got
          and not (set(spec.get("forbiddenOnSuccess", [])) & got))
for fn, fields in (("_voice_cast", cast_req), ("_dlna_control", ctrl_req),
                   ("_live_cast", set(endpoints["liveCast"]["request"].keys()))):
    miss = [f for f in fields if ("'%s'" % f) not in media_src]
    check("%s 读取契约请求字段" % fn, not miss, "missing=%s" % miss)

# ---- 3b. 直播口令端到端契约（独立 session，不影响既有调用计数） ----------------
live_req = set(endpoints["liveCast"]["request"].keys())
live_ok = set(endpoints["liveCast"]["successResponse"].keys())
live_reply = {
    "ok": True, "live": True, "channelId": "ch-cctv5", "channelName": "CCTV-5HD",
    "display": "直播 · CCTV-5HD", "device": {"name": "客厅电视", "host": "192.0.2.10"},
    "url": "http://127.0.0.1:18098/live/ch-cctv5/transcode.ts?quality=high",
    "transcode": True, "options": {"mode": "high", "quality": "high"},
}
live_session = _FakeSession([(200, live_reply)])
install_stubs(live_session)
tv_live = load_tv_player()
hass_live = _Hass()
taken = asyncio.run(tv_live.handle_command(hass_live, "播放 CCTV-5HD", "speaker", cfg))
live_call = live_session.calls[-1]
check("直播口令被接管", taken is True)
check("直播请求路径与字段",
      live_call["url"] == cfg["tv_cast_base"] + endpoints["liveCast"]["path"]
      and {"channelName", "transcode"} <= set(live_call["json"].keys()) <= live_req
      and live_call["json"].get("channelName") == "CCTV-5HD"
      and live_call["json"].get("transcode") is True, live_call)
check("直播成功响应覆盖契约", set(live_reply.keys()) <= live_ok)
check("直播成功事件", len(hass_live.bus.events) == 1
      and hass_live.bus.events[0][1]["ok"] is True
      and hass_live.bus.events[0][1]["response"]["live"] is True)
check("直播确认播报文案",
      tv_live.announce_text(live_reply) == "好的，正在电视上播放直播频道 CCTV-5HD")

# ---- 4. 架构不变量 -----------------------------------------------------------
tv_src = TV_PLAYER.read_text(encoding="utf-8")
PRIVATE_PREFIX = "10." + "3." + "3."
PRIVATE_DOMAIN = "pyss" + ".cn"
check("语音桥不含内网地址/域名硬编码", PRIVATE_PREFIX not in tv_src and PRIVATE_DOMAIN not in tv_src)
check("语音桥不碰 SSDP/SOAP/媒体库", not any(k in tv_src for k in ("soap_call", "ssdp", "emby", "ffmpeg")))
check("媒体服务不依赖 Home Assistant", "homeassistant" not in media_src.lower())
check("契约文件标注双端", CONTRACT["owner"] == "home-cast-gateway"
      and CONTRACT["consumer"] == "xiaomi_voice_bridge")

print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
