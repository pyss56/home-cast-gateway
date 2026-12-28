"""临时单测：验证仓库版 tv_player 解析/开关/请求体，以及 ai_music 的 tv 路由（不提交）。"""
import asyncio
import importlib.util
import os
import pathlib
import re
import sys
import types

REPO = os.environ.get('XIAOMI_VOICE_BRIDGE_REPO',
                      str(pathlib.Path(__file__).resolve().parent.parent.parent / 'xiaomi_voice_bridge'))
COMP = REPO + "/custom_components/xiaomi_voice_bridge"

fails = 0


def chk(name, cond):
    global fails
    if not cond:
        fails += 1
    print(("PASS " if cond else "FAIL ") + name)


# ---------- 1) tv_player 作为独立包成员导入 ----------
pkg = types.ModuleType("vbpkg")
pkg.__path__ = [COMP]
sys.modules["vbpkg"] = pkg
tv = importlib.import_module("vbpkg.tv_player")

CFG_OFF = {}
CFG_ON = {"tv_cast_base": "http://127.0.0.1:18098"}
CFG_OFF_SWITCH = {"tv_cast_base": "http://127.0.0.1:18098", "tv_cast_enabled": False}

chk("base 未配置 → 未启用", tv.enabled(CFG_OFF) is False and tv.base_url(CFG_OFF) == "")
chk("配了 base → 启用", tv.enabled(CFG_ON) is True)
chk("base 去尾斜杠", tv.base_url({"tv_cast_base": "http://h:18098/"}) == "http://h:18098")
chk("总开关关 → 不启用", tv.enabled(CFG_OFF_SWITCH) is False)
chk("未启用时不拦口令", tv.is_tv_command("用电视看现在就出发", CFG_OFF) is False)
chk("启用后拦电视口令", tv.is_tv_command("用电视看现在就出发", CFG_ON) is True)

cases = [
    ("用电视看现在就出发", {"action": "play", "query": "现在就出发", "transcode": True}),
    ("用电视播放现在就出发", {"action": "play", "query": "现在就出发", "transcode": True}),
    ("电视播放《天赐的声音》", {"action": "play", "query": "天赐的声音", "transcode": True}),
    ("用电视看现在就出发 原画", {"action": "play", "query": "现在就出发", "transcode": False}),
    ("把龙猫投屏到客厅电视", {"action": "play", "query": "龙猫", "transcode": True}),
    ("用电视直推 流浪地球", {"action": "play", "query": "流浪地球", "transcode": False}),
]
for cmd, want in cases:
    got = tv.parse_command(cmd, CFG_ON)
    chk("parse %r -> %r" % (cmd, want), got == want)

for cmd, want in [("电视暂停", {"action": "pause"}), ("暂停电视", {"action": "pause"}),
                  ("电视继续", {"action": "resume"}), ("电视继续播放", {"action": "resume"}),
                  ("停止投屏", {"action": "stop"}), ("关闭电视", None),
                  ("电视音量调小", None), ("停止电视", None), ("停止电视播放", {"action": "stop"}),
                  ("打开电视", None), ("播放晴天", None)]:
    got = tv.parse_command(cmd, CFG_ON)
    chk("parse %r -> %r" % (cmd, want), got == want)

# ---------- 2) handle_command：请求体带 speaker、事件、超时/错误 ----------
posted = []
events = []


class FakeResp:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return {"ok": True, "display": "现在就出发 S3E27", "itemId": "2222-episode-17505",
                "device": {"name": "客厅电视"}, "transcode": True, "subtitle": "burn"}


class FakeSession:
    def post(self, url, json=None, timeout=None):
        posted.append((url, json))
        return FakeResp()


class FakeBus:
    def async_fire(self, name, data):
        events.append((name, data))


class FakeHass:
    bus = FakeBus()


aiohttp_stub = types.ModuleType("aiohttp")


class ClientTimeout:
    def __init__(self, total=None):
        self.total = total


aiohttp_stub.ClientTimeout = ClientTimeout
sys.modules["aiohttp"] = aiohttp_stub
ha = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
ha.__path__ = []
helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
helpers.__path__ = []
ha_aio = sys.modules.setdefault("homeassistant.helpers.aiohttp_client",
                                types.ModuleType("homeassistant.helpers.aiohttp_client"))
ha_aio.async_get_clientsession = lambda hass: FakeSession()

hass = FakeHass()
chk("未配置时 handle 返回 False", asyncio.run(tv.handle_command(hass, "用电视看现在就出发", "speaker.x", CFG_OFF)) is False)

ok = asyncio.run(tv.handle_command(hass, "用电视看现在就出发", "media_player.xiaomi_x6a_1fd9_play_control", CFG_ON))
chk("play 命中返回 True", ok is True)
chk("play POST 到 /api/voice/cast", posted[-1][0] == "http://127.0.0.1:18098/api/voice/cast")
chk("play 请求体带 query/transcode/speaker",
    posted[-1][1] == {"query": "现在就出发", "transcode": True,
                      "speaker": "media_player.xiaomi_x6a_1fd9_play_control"})
chk("事件携带 speaker 与 ok", events[-1][0] == "xiaomi_voice_bridge_tv_result"
    and events[-1][1]["ok"] is True and events[-1][1]["speaker"] == "media_player.xiaomi_x6a_1fd9_play_control")

ok = asyncio.run(tv.handle_command(hass, "电视暂停", "speaker.y", CFG_ON))
chk("控制命中返回 True", ok is True)
chk("控制 POST 到 /api/dlna/control 带 action/speaker",
    posted[-1][0] == "http://127.0.0.1:18098/api/dlna/control"
    and posted[-1][1] == {"action": "pause", "speaker": "speaker.y"})

dev_cfg = dict(CFG_ON, tv_device="客厅")
asyncio.run(tv.handle_command(hass, "电视继续", "", dev_cfg))
chk("配了 tv_device 时带 device；空 speaker 不带 speaker 字段",
    posted[-1][1] == {"action": "resume", "device": "客厅"})

asyncio.run(tv.handle_command(hass, "原画 用电视看流浪地球", None, CFG_ON))
chk("'原画' -> transcode False；speaker=None 不带 speaker 字段",
    posted[-1][1] == {"query": "流浪地球", "transcode": False})

# ---------- 3) ai_music.classify_command 路由（复用仓库测试的 stub 手法） ----------
spkg = types.ModuleType("xiaomi_voice_bridge")
spkg.__path__ = [COMP]
spkg._LOGGER = types.SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None,
                                     warning=lambda *a, **k: None, error=lambda *a, **k: None)
spkg.DOMAIN = "xiaomi_voice_bridge"
spkg._as_list = lambda v: ([x.strip() for x in re.split(r"[,，、;；]", v) if x.strip()] if isinstance(v, str)
                           else [str(x) for x in (v or []) if x])


def _real_match(text, cfg):
    text = (text or "").strip()
    if not text or any(k in text for k in spkg._as_list(cfg.get("exclude_keywords"))):
        return None
    if not any(k in text for k in spkg._as_list(cfg.get("trigger_keywords"))):
        return None
    keyword = text
    for prefix in ["播放音乐", "播放歌曲", "播放", "放一首", "放", "来一首", "来首", "点歌"]:
        if keyword.startswith(prefix):
            keyword = keyword[len(prefix):]
            break
    keyword = keyword.strip(" ，,。")
    artist = ""
    m = re.match(r"^(.+?)的(.+)$", keyword)
    if m:
        artist, keyword = m.group(1).strip(), m.group(2).strip()
        if keyword in ("歌", "歌曲", "音乐"):
            keyword = ""
    if not keyword and not artist:
        return None
    return keyword, artist


spkg._match_voice_command = _real_match
spkg._get_config = lambda hass: {}
spkg._miot_credentials = lambda hass, spk: (None, None, {})
mp = types.ModuleType("xiaomi_voice_bridge.music_player")
mp._tts = lambda *a, **k: None
mp.push_song = lambda *a, **k: None
mp.STOP_PHRASES = ("停止播放", "别播了")
for name, mod in [("homeassistant", ha), ("homeassistant.helpers", helpers),
                  ("homeassistant.helpers.aiohttp_client", ha_aio),
                  ("xiaomi_voice_bridge", spkg), ("xiaomi_voice_bridge.music_player", mp)]:
    sys.modules[name] = mod

spec = importlib.util.spec_from_file_location("xiaomi_voice_bridge.ai_music", COMP + "/ai_music.py")
ai = importlib.util.module_from_spec(spec)
sys.modules["xiaomi_voice_bridge.ai_music"] = ai
spec.loader.exec_module(ai)

pp = types.ModuleType("xiaomi_voice_bridge.playlist_player")
pp.is_playlist_or_control = lambda cmd, cfg: any(p in cmd for p in ("播放歌单", "下一首", "暂停"))
sys.modules["xiaomi_voice_bridge.playlist_player"] = pp
ap = types.ModuleType("xiaomi_voice_bridge.appliance")
ap.enabled = lambda cfg: bool((cfg or {}).get("appliance_enabled", False))
ap.MODE_TAKEOVER = "takeover"
ap.MODE_PASSTHROUGH = "passthrough"
ap.mode = lambda cfg: (cfg or {}).get("appliance_mode", "passthrough")
ap.match = lambda cmd, cfg: None
ap.is_appliance_utterance = lambda cmd, cfg: False
sys.modules["xiaomi_voice_bridge.appliance"] = ap

BASE_CFG = {"trigger_keywords": "播放,放,来一首,点歌", "exclude_keywords": "暂停,停止,关闭,空调",
            "llm_keyword_whitelist": "", "llm_keyword_blacklist": "空调,灯,天气,闹钟", "llm_keyword_priority": "whitelist"}
ON_CFG = dict(BASE_CFG, tv_cast_base="http://127.0.0.1:18098")

chk("classify 启用时电视口令 -> tv", ai.classify_command("用电视看现在就出发", ON_CFG) == "tv")
chk("classify 启用时投屏控制 -> tv", ai.classify_command("电视暂停", ON_CFG) == "tv")
chk("classify 启用时停止投屏 -> tv", ai.classify_command("停止投屏", ON_CFG) == "tv")
chk("classify 未配置时不被投屏截走", ai.classify_command("用电视看现在就出发", BASE_CFG) != "tv")
chk("classify 总开关关也不截", ai.classify_command("用电视看现在就出发", dict(ON_CFG, tv_cast_enabled=False)) != "tv")
chk("classify 普通点歌不受影响", ai.classify_command("播放晴天", ON_CFG) != "tv")
chk("classify 关闭电视仍交回原路由", ai.classify_command("关闭电视", ON_CFG) != "tv")

print("\nRESULT fails=%d" % fails)
sys.exit(1 if fails else 0)
