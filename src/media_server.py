#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""绿联影库 Web 播放器 — env 驱动的独立端口后端（单进程）

一个进程同时提供：
  - 静态首页 / 与 /index.html
  - GET /api/config          前端零凭据初始化（返回 userId / serverName）
  - GET /health              健康检查
  - Emby API 代理 (/*)       后端用 .env 账号自动登录、缓存 token、401 自动重登，注入鉴权头
  - 媒体流代理 (/videos/*)   透传 Range / 206，供「原画直连」拖动与 VLC 直链
  - N100 QSV 转码 (/transcode/{Id}?quality=audio|high|mid|low&start=秒)
      按场景拆分：audio=仅转音频（视频流 copy 无损 + AAC）；high/mid/low=视频转码 H.264/AAC，
      按源分辨率等比缩到 1080p/720p/480p 上限（QSV 硬解 → scale_qsv 缩放+转 8bit nv12 → h264_qsv）
      直连 9443，ffmpeg → fragmented MP4
  - 投屏 (POST /api/dlna/play)：参数由 Web 端统一设置提供
      mode=direct|audio|high|mid|low、audioTrack=0..N、subtitleMode=off|auto|track、
      subtitleTrack=0..N；自动下一集继承同一组设置。
  - 语音投屏 (POST /api/voice/cast) + DLNA 控制 (POST /api/dlna/control)
      供 Home Assistant 语音桥调用：音响推送无 Web 设置入口，沿用服务端默认策略
      （转码 1080p 上限 + 第 1 条音轨转 AAC + 自动烧录中文文本字幕；口令含「原画/直推」则不转码）。
  - GET /api/tracks?id=...    列出音轨/内封字幕轨，供 Web 端设置选择

账号密码只留在 NAS 的 .env 中，不下发到浏览器；直链亦不再携带 api_key。
"""
import http.server, socketserver, subprocess, re, sys, time, os, json, ssl, shutil
import urllib.request, urllib.parse, urllib.error
import socket, xml.etree.ElementTree as ET, threading
import hashlib, hmac, base64, difflib, copy, secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env(path):
    d = {}
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                d[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return d


# 配置默认读脚本同目录 .env；容器部署可用 ENV_FILE 指向挂载的配置文件。
ENV_FILE = os.environ.get('ENV_FILE') or os.path.join(BASE_DIR, '.env')
ENV = load_env(ENV_FILE)
# 上游底座：支持多服务器（每台唯一 code），协议 jellyfin / ugreen。
# .env 中 UPSTREAM_SERVERS 为 JSON 数组；未配置时兼容旧 UPSTREAM_MODE + JELLYFIN_*/UGREEN_* 单服务器字段。
# 同协议只有一台时可用协议名（jellyfin/ugreen）作为 server 参数；多台时必须用唯一 code。
class Upstream:
    def __init__(self, code, protocol, base, username='', password='', api_key='', user_id=''):
        self.code = code
        self.protocol = protocol
        self.is_jellyfin = protocol == 'jellyfin'
        self.base = base.rstrip('/')
        self.username = username
        self.password = password
        self.api_key = api_key
        self.user_id = user_id
        self.token = ''
        self.server_name = ''
        self.lock = threading.Lock()

    def view(self):
        return {'code': self.code, 'protocol': self.protocol, 'url': self.base,
                'username': self.username, 'hasPassword': bool(self.password),
                'hasApiKey': bool(self.api_key), 'isDefault': self.code == DEFAULT_UPSTREAM_CODE}


def _default_code_for(protocol):
    return 'Jellyfin' if protocol == 'jellyfin' else 'Ugreen'


def parse_upstream_servers(env):
    """从 .env 解析多服务器列表；返回 (servers dict, default_code)。"""
    raw = (env.get('UPSTREAM_SERVERS') or '').strip()
    entries = []
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                entries = [x for x in data if isinstance(x, dict)]
        except Exception as e:
            sys.stderr.write('invalid UPSTREAM_SERVERS: %s\n' % e)
    if not entries:
        mode = (env.get('UPSTREAM_MODE') or 'ugreen').strip().lower()
        is_jf = mode == 'jellyfin'
        url = (env.get('JELLYFIN_BASE') if is_jf else env.get('UGREEN_BASE') or '').rstrip('/')
        if is_jf and not url:
            url = 'http://127.0.0.1:8096'
        entries = [{
            'code': _default_code_for(mode), 'protocol': mode, 'url': url,
            'username': env.get('JELLYFIN_USERNAME', '') if is_jf else env.get('UGREEN_USER', ''),
            'password': (env.get('JELLYFIN_PASSWORD', '') if is_jf else env.get('UGREEN_PASS', '')).strip(),
            'apiKey': env.get('JELLYFIN_API_KEY', '').strip() if is_jf else '',
            'userId': env.get('JELLYFIN_USER_ID', '').strip() if is_jf else '',
        }]
    servers = {}
    for i, e in enumerate(entries):
        protocol = str(e.get('protocol') or 'jellyfin').strip().lower()
        if protocol not in ('jellyfin', 'ugreen'):
            protocol = 'jellyfin'
        code = str(e.get('code') or '').strip() or _default_code_for(protocol)
        if code in servers:
            code = '%s-%d' % (code, i + 1)
        url = str(e.get('url') or '').strip().rstrip('/')
        if not url:
            continue
        servers[code] = Upstream(
            code=code, protocol=protocol, base=url,
            username=str(e.get('username') or '').strip(),
            password=str(e.get('password') or '').strip(),
            api_key=str(e.get('apiKey') or '').strip() if protocol == 'jellyfin' else '',
            user_id=str(e.get('userId') or '').strip(),
        )
    if not servers:
        servers['Jellyfin'] = Upstream('Jellyfin', 'jellyfin', 'http://127.0.0.1:8096')
    default_code = (env.get('UPSTREAM_DEFAULT_CODE') or '').strip()
    if default_code not in servers:
        default_code = list(servers.keys())[0]
    return servers, default_code


UPSTREAM_SERVERS, DEFAULT_UPSTREAM_CODE = parse_upstream_servers(ENV)


def resolve_upstream(server=None):
    """按 code 选上游；同协议只有一台时允许用协议名（jellyfin/ugreen）。"""
    code = str(server or '').strip()
    if not code:
        return UPSTREAM_SERVERS[DEFAULT_UPSTREAM_CODE]
    if code in UPSTREAM_SERVERS:
        return UPSTREAM_SERVERS[code]
    low = code.lower()
    for k, u in UPSTREAM_SERVERS.items():
        if k.lower() == low:
            return u
    matches = [u for u in UPSTREAM_SERVERS.values() if u.protocol == low]
    if len(matches) == 1:
        return matches[0]
    raise ValueError('未知上游服务器：%s' % code)


def _default_upstream():
    return UPSTREAM_SERVERS[DEFAULT_UPSTREAM_CODE]


DEFAULT_UP = _default_upstream()
UPSTREAM_MODE = DEFAULT_UP.protocol
IS_JELLYFIN = DEFAULT_UP.is_jellyfin
UPSTREAM = DEFAULT_UP.base
USER = DEFAULT_UP.username
PASS = DEFAULT_UP.password
API_KEY = DEFAULT_UP.api_key
JF_USER_ID = DEFAULT_UP.user_id
# Jellyfin 容器内媒体路径 -> 运行环境可读路径（供本机 ffmpeg / 字幕抽取直读）。
# 具体映射由部署侧 .env 的 JELLYFIN_PATH_MAP 提供，例如
#   JELLYFIN_PATH_MAP=/pt/=>/media/pt/,/video/=>/media/video/
JF_PATH_MAP = {}
for _pair in ENV.get('JELLYFIN_PATH_MAP', '').split(','):
    if '=>' in _pair:
        _k, _v = _pair.split('=>', 1)
        JF_PATH_MAP[_k.strip().rstrip('/') + '/'] = _v.strip().rstrip('/') + '/'
HOST = ENV.get('HOST', '0.0.0.0')
PORT = int(ENV.get('PORT', '18098'))
FFMPEG = ENV.get('FFMPEG', '/usr/bin/ffmpeg')
# 经 HTTPS 反代/WAF 访问的域名（逗号分隔，不含端口）：后端据此生成 https 直链
HTTPS_HOSTS = set(h.strip().lower() for h in
                  ENV.get('UGREEN_HTTPS_HOSTS', '').split(',') if h.strip())
INDEX = os.path.join(BASE_DIR, 'index.html')
# 运行状态（进度/语音绑定/字幕缓存/日志）默认写脚本同目录；容器部署可用 STATE_DIR 指向挂载卷。
STATE_DIR = os.environ.get('STATE_DIR') or ENV.get('STATE_DIR', '').strip() or BASE_DIR
try:
    os.makedirs(STATE_DIR, exist_ok=True)
except Exception:
    pass
LOG_PATH = os.path.join(STATE_DIR, 'access.log')
SUB_CACHE = os.path.join(STATE_DIR, '.subcache')
FFPROBE = ENV.get('FFPROBE', '/usr/bin/ffprobe')
DLNA_MAX_HEIGHT = int(ENV.get('DLNA_MAX_HEIGHT', '1080'))
DLNA_RESUME = {}          # (client_ip, item) -> {'offset','start_ts','end_ts'}，电视重连自动续播
DLNA_RESUME_LOCK = threading.Lock()
SSL_CTX = ssl._create_unverified_context()  # 绿联 9443 自签证书

# DLNA 投屏：电视与 NAS 同局域网，直连 NAS 的 LAN IP + 本端口
DLNA_HOST = ENV.get('DLNA_STREAM_HOST', '').strip()
if not DLNA_HOST:
    try:
        _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _s.connect(('8.8.8.8', 80))
        DLNA_HOST = _s.getsockname()[0]
        _s.close()
    except Exception:
        DLNA_HOST = '127.0.0.1'
DLNA_STREAM_BASE = 'http://%s:%d' % (DLNA_HOST, PORT)
# 语音投屏默认电视（可选）：填设备名子串；留空则自动在发现结果里挑电视类设备
DLNA_DEVICE = ENV.get('DLNA_DEVICE', '').strip()

# ---- 访问鉴权：Home Assistant 令牌 / WEB_PASSWORD / 静态 API Key -------------
# 嵌入 HA 时由 HA 侧栏面板传入当前登录用户的 access_token，经 POST /api/ha-login
# 向 HA 本机 /api/ 校验后签发本服务 Cookie（httpOnly），无需再单独输入口令。
# HA_AUTH_URL 需显式配置（如 http://127.0.0.1:8123）才启用；设 0 可关闭。
# WEB_PASSWORD 留空且 HA_AUTH_URL 启用时 = 仅接受 HA 鉴权（+ X-API-Key 供语音桥）。
# 两者都空且 HA_AUTH_URL=0 = 不启用鉴权（仅内网/测试）。
WEB_PASSWORD = ENV.get('WEB_PASSWORD', '').strip()
_ha_auth_raw = ENV.get('HA_AUTH_URL', '').strip()
HA_AUTH_URL = '' if _ha_auth_raw.lower() in ('0', 'false', 'off', 'none') else _ha_auth_raw.rstrip('/')
# 经 HA 鉴权签发的本服务会话有效期（秒），到期后由 HA 面板重新传令牌续期
try:
    HA_AUTH_TOKEN_TTL = int(ENV.get('HA_AUTH_TOKEN_TTL', str(12 * 3600)) or 12 * 3600)
except Exception:
    HA_AUTH_TOKEN_TTL = 12 * 3600
_HA_TOKEN_CACHE = {}       # sha256(token) -> expire_ts（HA token 校验短缓存）
_HA_TOKEN_CACHE_TTL = 120.0
_HA_TOKEN_LOCK = threading.Lock()
# 公网流地址前缀，如 http://<ddns域名>:18098（电视/手机 DLNA App 直连拉流用）。
# 留空时外部请求按请求的 Host 与协议自动推导（例如 https://<域名>）。
PUBLIC_STREAM_BASE = ENV.get('PUBLIC_STREAM_BASE', '').strip().rstrip('/')
# 语音桥 / HA 等程序调用 /api/voice/cast、/api/dlna/control 用的静态 Key（请求头 X-API-Key）
VOICE_API_KEY = ENV.get('VOICE_API_KEY', '').strip()
# 播放进度只记在本项目（.play_progress.json），不回写绿联/Jellyfin；
# 若确需回写上游，可显式设置 UPSTREAM_PROGRESS_REPORT=1（默认关闭）。
UPSTREAM_PROGRESS_REPORT = ENV.get('UPSTREAM_PROGRESS_REPORT', '0').strip().lower() in ('1', 'true', 'yes', 'on')
# 媒体流签名地址有效期（秒），默认 12 小时，覆盖一部长片 + 自动下一集
try:
    STREAM_SIGN_TTL = int(ENV.get('STREAM_SIGN_TTL', str(12 * 3600)) or 12 * 3600)
except Exception:
    STREAM_SIGN_TTL = 12 * 3600
# /api/cast/link 生成的公网分享链接独立有效期（秒），默认 2 小时，不超过媒体流上限
try:
    CAST_LINK_SIGN_TTL = int(ENV.get('CAST_LINK_SIGN_TTL', str(2 * 3600)) or 2 * 3600)
except Exception:
    CAST_LINK_SIGN_TTL = 2 * 3600
if CAST_LINK_SIGN_TTL > STREAM_SIGN_TTL:
    CAST_LINK_SIGN_TTL = STREAM_SIGN_TTL
# 会话/流签名密钥：优先显式 AUTH_SECRET；否则沿用 WEB_PASSWORD 派生（兼容旧会话），
# 仅 HA 鉴权时回退 VOICE_API_KEY 或持久化在 STATE_DIR 的随机密钥。
AUTH_SECRET = ENV.get('AUTH_SECRET', '').strip()
if not AUTH_SECRET:
    if WEB_PASSWORD:
        AUTH_SECRET = hashlib.sha256(('ugw-session-secret:' + WEB_PASSWORD).encode('utf-8')).hexdigest()
    elif VOICE_API_KEY:
        AUTH_SECRET = hashlib.sha256(('ugw-session-secret:' + VOICE_API_KEY).encode('utf-8')).hexdigest()
    else:
        _secret_file = os.path.join(STATE_DIR, '.auth_secret')
        try:
            with open(_secret_file, encoding='utf-8') as f:
                AUTH_SECRET = f.read().strip()
        except FileNotFoundError:
            AUTH_SECRET = secrets.token_hex(32)
            try:
                fd = os.open(_secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(AUTH_SECRET)
            except FileExistsError:
                with open(_secret_file, encoding='utf-8') as f:
                    AUTH_SECRET = f.read().strip()
            except Exception:
                pass
SESSION_TTL = 30 * 86400

# 额外可识别的公网主机名（逗号分隔）；PUBLIC_STREAM_BASE 的主机名自动加入
PUBLIC_HOSTS = set()
if PUBLIC_STREAM_BASE:
    try:
        _pub_host = (urllib.parse.urlparse(PUBLIC_STREAM_BASE).hostname or '').strip().lower()
        if _pub_host:
            PUBLIC_HOSTS.add(_pub_host)
    except Exception:
        pass
for _h in ENV.get('PUBLIC_HOSTS', '').split(','):
    if _h.strip():
        PUBLIC_HOSTS.add(_h.strip().lower())
# 需要「登录/签名/媒体令牌」才能访问的流入口（电视与外部播放器没有 Cookie，走签名）
STREAM_SIGN_PATHS = re.compile(r'^/(?:dlna/|[Vv]ideos/|api/season/|live/)')
_STREAM_QUERY_DROP = ('exp', 'sig', 'st')


def auth_enabled():
    return bool(AUTH_SECRET and (WEB_PASSWORD or HA_AUTH_URL))


def verify_ha_token(token):
    """向 Home Assistant 校验 access_token；通过返回 True，否则 False。

    HA REST API 没有通用用户查询端点，权限由 HA 自身（用户/require_admin）控制；
    这里只核验令牌是否属于当前 HA 的有效登录态。
    """
    if not HA_AUTH_URL or not token:
        return False
    token = str(token).strip()
    if len(token) < 16 or len(token) > 4096 or any(c in token for c in '\r\n'):
        return False
    key = hashlib.sha256(token.encode('utf-8')).hexdigest()
    now = time.time()
    with _HA_TOKEN_LOCK:
        hit = _HA_TOKEN_CACHE.get(key)
        if hit and float(hit) > now:
            return True
    try:
        hdr = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
        req = urllib.request.Request(HA_AUTH_URL + '/api/', headers=hdr)
        with urllib.request.urlopen(req, timeout=4) as r:
            if r.status != 200:
                return False
            body = json.loads(r.read(4096).decode('utf-8', 'ignore'))
        if not isinstance(body, dict) or not (body.get('message') == 'API running.' or body.get('version')):
            return False
        with _HA_TOKEN_LOCK:
            _HA_TOKEN_CACHE[key] = now + _HA_TOKEN_CACHE_TTL
        return True
    except Exception as e:
        sys.stderr.write('[%s] ha token verify failed: %s\n' %
                         (time.strftime('%H:%M:%S'), type(e).__name__))
        return False


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def make_session_token(ttl=SESSION_TTL):
    exp = int(time.time()) + int(ttl)
    sig = _b64u(hmac.new(AUTH_SECRET.encode('utf-8'), ('sess:%d' % exp).encode(), hashlib.sha256).digest())
    return '%d.%s' % (exp, sig)


def verify_session_token(tok):
    if not auth_enabled() or not tok:
        return False
    try:
        exp_s, sig = str(tok).split('.', 1)
        exp = int(exp_s)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    good = _b64u(hmac.new(AUTH_SECRET.encode('utf-8'), ('sess:%d' % exp).encode(), hashlib.sha256).digest())
    return hmac.compare_digest(good, sig)


def _canonical_stream_query(qs):
    """规范化业务查询参数（排序、排除本服务鉴权参数），供签名与验签共用。"""
    if isinstance(qs, str):
        qs = urllib.parse.parse_qs(qs, keep_blank_values=True)
    parts = []
    for k in sorted((qs or {}).keys()):
        if k in _STREAM_QUERY_DROP:
            continue
        vals = qs[k] if isinstance(qs[k], (list, tuple)) else [qs[k]]
        for v in sorted(str(x) for x in vals):
            parts.append('%s=%s' % (k, v))
    return '&'.join(parts)


def _stream_sig(path, canon, exp):
    payload = 'stream:%s:%s:%d' % (path, canon, exp)
    return _b64u(hmac.new(AUTH_SECRET.encode('utf-8'),
                          payload.encode('utf-8'), hashlib.sha256).digest())


def sign_stream_query(path, extra_query='', ttl=None):
    """返回附加到流地址的 exp/sig 查询串；HMAC 覆盖路径 + 规范化查询参数 + 过期时间。"""
    if not auth_enabled():
        return ''
    exp = int(time.time()) + int(STREAM_SIGN_TTL if ttl is None else ttl)
    sig = _stream_sig(path, _canonical_stream_query(extra_query), exp)
    return 'exp=%d&sig=%s' % (exp, sig)


def verify_stream_sig(path, qs):
    if not auth_enabled():
        return True
    exp_s = (qs.get('exp') or [''])[0]
    sig = (qs.get('sig') or [''])[0]
    try:
        exp = int(exp_s)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    good = _stream_sig(path, _canonical_stream_query(qs), exp)
    return hmac.compare_digest(good, sig)


def signed_stream_url(base, path, extra_query='', ttl=None):
    """拼出带签名（启用鉴权时）的完整电视/外部播放地址；查询参数一并受签名保护。"""
    qs = sign_stream_query(path, extra_query, ttl)
    if extra_query and qs:
        qs = extra_query + '&' + qs
    elif extra_query:
        qs = extra_query
    return base.rstrip('/') + path + ('?' + qs if qs else '')


def strip_stream_auth_query(query):
    """从转发给上游的查询串里去掉本服务自己的鉴权参数（exp/sig/st）。"""
    if not query or not any(('&' + query).find('&' + k + '=') >= 0 for k in _STREAM_QUERY_DROP):
        return query
    keep = []
    for part in query.split('&'):
        if not part:
            continue
        k = part.split('=', 1)[0]
        if k in _STREAM_QUERY_DROP:
            continue
        keep.append(part)
    return '&'.join(keep)


def is_private_ip(ip):
    ip = str(ip or '')
    return (ip.startswith('10.') or ip.startswith('127.') or ip.startswith('192.168.')
            or re.match(r'^172\.(1[6-9]|2\d|3[01])\.', ip) is not None
            or ip.startswith('::1') or ip.startswith('169.254.'))


_LOGIN_FAILS = {}
_LOGIN_LOCK = threading.Lock()


TOKEN = ''
USER_ID = ''
SERVER_NAME = ''

MEDIA_STREAM_DEFAULTS = {
    'IsInterlaced': False,
    'IsDefault': False,
    'IsForced': False,
    'IsExternal': False,
    'IsTextSubtitleStream': False,
    'SupportsExternalStream': False,
}
TEXT_SUB_CODECS = ('srt', 'subrip', 'ass', 'ssa', 'vtt', 'webvtt', 'smi', 'sami',
                   'microdvd', 'subviewer', 'mpl2', 'pjs', 'realtext', 'mov_text', 'text')


def access_log(client, method, path, status, note=''):
    """轻量访问日志：只记路径不含 query / token，用于排查第三方客户端请求。"""
    try:
        line = '%s %s %s %s -> %s%s\n' % (
            time.strftime('%m-%d %H:%M:%S'), client or '-', method, path, status,
            (' | ' + note) if note else '')
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass


def _norm_stream(st):
    """补齐绿联缺失、但标准 Emby 客户端（如 Yamby）反序列化必填的字段。"""
    if not isinstance(st, dict):
        return st
    for k, v in MEDIA_STREAM_DEFAULTS.items():
        if st.get(k) is None:
            st[k] = v
    if str(st.get('Type', '')).lower() == 'subtitle':
        codec = str(st.get('Codec', '')).lower()
        st['IsTextSubtitleStream'] = codec in TEXT_SUB_CODECS
    return st


def _rewrite_url(s, host, scheme='http'):
    """把上游返回的 127.0.0.1:9443/emby 地址改写成客户端当前可达的后端地址。"""
    if not isinstance(s, str) or not host:
        return s
    prefixes = [UPSTREAM,
                'https://127.0.0.1:9443/emby', 'http://127.0.0.1:9443/emby',
                'https://localhost:9443/emby', 'http://localhost:9443/emby']
    if IS_JELLYFIN:
        prefixes += ['http://127.0.0.1:8096', 'http://localhost:8096']
    for pre in prefixes:
        if s.startswith(pre):
            return scheme + '://' + host + s[len(pre):]
    if s.startswith('/emby/'):
        return scheme + '://' + host + s[5:]
    return s


def normalize_payload(obj, host, scheme='http'):
    """递归规范化 Emby JSON：媒体流字段补全 + URL 改写。"""
    def fix_source(ms):
        if not isinstance(ms, dict):
            return
        sid = str(ms.get('Id') or '')
        direct = ('%s://%s/videos/%s/stream.mp4' %
                  (scheme, host, urllib.parse.quote(sid, safe=''))) if sid else ''
        p = ms.get('Path')
        if isinstance(p, str) and p.startswith(('http://', 'https://')):
            ms['Path'] = _rewrite_url(p, host, scheme)
        d = ms.get('DirectStreamUrl')
        if direct and (not d or any(x in str(d) for x in ('127.0.0.1', 'localhost'))):
            ms['DirectStreamUrl'] = direct
        elif isinstance(d, str):
            ms['DirectStreamUrl'] = _rewrite_url(d, host, scheme)

    def rec(node):
        if isinstance(node, dict):
            if isinstance(node.get('MediaSources'), list):
                for ms in node['MediaSources']:
                    fix_source(ms)
            if isinstance(node.get('MediaStreams'), list):
                for st in node['MediaStreams']:
                    _norm_stream(st)
            for k, v in list(node.items()):
                if isinstance(v, str):
                    node[k] = _rewrite_url(v, host, scheme)
                elif isinstance(v, (dict, list)):
                    rec(v)
        elif isinstance(node, list):
            for x in node:
                rec(x)

    rec(obj)
    return obj


def _sync_default_upstream(up):
    """默认上游的 token/user/server_name 同步到全局兼容别名。"""
    global TOKEN, USER_ID, SERVER_NAME
    if up is DEFAULT_UP:
        TOKEN, USER_ID, SERVER_NAME = up.token, up.user_id, up.server_name


def login_upstream(up=None):
    """登录指定上游并缓存 token/user_id/server_name（每服务器独立）。"""
    up = up or _default_upstream()
    with up.lock:
        if up.token:
            return up.token
        if up.is_jellyfin and up.api_key:
            # Jellyfin 静态 API Key：直接作为 token，无需用户名密码登录
            up.token = up.api_key
            if DEFAULT_UP is up and JF_USER_ID:
                up.user_id = JF_USER_ID
            elif up.username:
                try:
                    req = urllib.request.Request(
                        up.base + '/Users',
                        headers={'Authorization': 'MediaBrowser Token="%s"' % up.token})
                    with urllib.request.urlopen(req, timeout=10) as r:
                        for u in json.loads(r.read().decode('utf-8', 'ignore')):
                            if str(u.get('Name') or '').lower() == up.username.lower():
                                up.user_id = str(u.get('Id') or '')
                                break
                except Exception as e:
                    sys.stderr.write('jellyfin user lookup failed (%s): %s\n' % (up.code, e))
            try:
                req2 = urllib.request.Request(up.base + '/System/Info/Public')
                with urllib.request.urlopen(req2, timeout=10) as r:
                    up.server_name = json.loads(r.read().decode('utf-8', 'ignore')).get('ServerName', '')
            except Exception:
                up.server_name = ''
            sys.stderr.write('[%s] jellyfin api key login ok code=%s user=%s server=%s\n' %
                             (time.strftime('%H:%M:%S'), up.code, up.user_id, up.server_name))
            _sync_default_upstream(up)
            return up.token
        url = up.base + '/Users/AuthenticateByName'
        data = json.dumps({'Username': up.username, 'Pw': up.password, 'Password': up.password}).encode()
        hdr = {'Content-Type': 'application/json'}
        if up.is_jellyfin:
            hdr['Authorization'] = ('MediaBrowser Client="UgreenWebPlayer", '
                                    'Device="WebBrowser", DeviceId="ugreen-server", Version="1.0.0"')
            hdr['X-Emby-Authorization'] = hdr['Authorization']
        req = urllib.request.Request(url, data=data, headers=hdr, method='POST')
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=20) as r:
            a = json.loads(r.read().decode('utf-8', 'ignore'))
        up.token = a['AccessToken']
        up.user_id = (a.get('User') or {}).get('Id', '')
        try:
            req2 = urllib.request.Request(up.base + '/System/Info', headers={
                'X-Emby-Token': up.token,
                **({'Authorization': 'MediaBrowser Token="%s"' % up.token} if up.is_jellyfin else {}),
            })
            with urllib.request.urlopen(req2, context=SSL_CTX, timeout=10) as r:
                up.server_name = json.loads(r.read().decode('utf-8', 'ignore')).get('ServerName', '')
        except Exception:
            up.server_name = ''
        sys.stderr.write('[%s] login ok code=%s user=%s server=%s\n' %
                         (time.strftime('%H:%M:%S'), up.code, up.user_id, up.server_name))
        _sync_default_upstream(up)
        return up.token


def login():
    return login_upstream(_default_upstream())


def ensure_token(server=None):
    up = resolve_upstream(server)
    if not up.token:
        login_upstream(up)
    return up.token


# ---- 页面配置上游服务器（写 .env 后自重启） --------------------------------
UPSTREAM_PROFILE_KEYS = {
    'jellyfin': ('JELLYFIN_BASE', 'JELLYFIN_USERNAME', 'JELLYFIN_PASSWORD', 'JELLYFIN_API_KEY'),
    'ugreen': ('UGREEN_BASE', 'UGREEN_USER', 'UGREEN_PASS'),
}


def upstream_config_payload():
    """页面配置表单数据：只返回地址/账号与是否已配置密钥，绝不下发密码或 API Key。"""
    env = load_env(ENV_FILE)
    jf_pw = (env.get('JELLYFIN_PASSWORD') or '').strip()
    jf_key = (env.get('JELLYFIN_API_KEY') or '').strip()
    profiles = {
        'jellyfin': {
            'url': (env.get('JELLYFIN_BASE') or '').strip() or 'http://127.0.0.1:8096',
            'username': (env.get('JELLYFIN_USERNAME') or '').strip(),
            'hasPassword': bool(jf_pw),
            'hasApiKey': bool(jf_key),
        },
        'ugreen': {
            'url': (env.get('UGREEN_BASE') or '').strip(),
            'username': (env.get('UGREEN_USER') or '').strip(),
            'hasPassword': bool((env.get('UGREEN_PASS') or '').strip()),
            'hasApiKey': False,
        },
    }
    return {
        'ok': True,
        'mode': UPSTREAM_MODE,
        'url': UPSTREAM,
        'username': USER,
        'hasPassword': bool(PASS),
        'hasApiKey': bool(API_KEY) if IS_JELLYFIN else False,
        'defaultCode': DEFAULT_UPSTREAM_CODE,
        'servers': [u.view() for u in UPSTREAM_SERVERS.values()],
        'profiles': profiles,
    }


def _normalize_upstream_url(raw):
    url = str(raw or '').strip().rstrip('/')
    if not url:
        raise ValueError('请填写服务器地址')
    if len(url) > 500 or any(c in url for c in '\r\n'):
        raise ValueError('服务器地址无效')
    p = urllib.parse.urlparse(url)
    if p.scheme not in ('http', 'https') or not p.netloc:
        raise ValueError('服务器地址需以 http:// 或 https:// 开头')
    return url


def _probe_upstream(mode, url, username, password='', api_key=''):
    """保存前校验：确认地址可达、账号密码或 API Key 可用；返回解析出的用户 id。"""
    username = str(username or '').strip()
    if not username:
        raise ValueError('请填写账号')
    if mode == 'jellyfin' and api_key:
        auth = 'MediaBrowser Token="%s"' % api_key.replace('"', '')
        req = urllib.request.Request(url + '/Users', headers={
            'Authorization': auth,
            'X-Emby-Token': api_key,
            'X-Emby-Authorization': ('MediaBrowser Client="UgreenWebPlayer", Device="Config", '
                                     'DeviceId="ugreen-server", Version="1.0.0"'),
        })
        try:
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=8) as r:
                users = json.loads(r.read().decode('utf-8', 'ignore'))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ValueError('API Key 无效或无权限（需管理员 API Key）')
            raise ValueError('服务器返回 HTTP %s' % e.code)
        except Exception as e:
            raise ValueError('无法连接服务器：%s' % str(e)[:120])
        for u in users if isinstance(users, list) else []:
            if str(u.get('Name') or '').lower() == username.lower():
                return {'userId': str(u.get('Id') or '')}
        raise ValueError('API Key 可用，但服务器未找到账号「%s」' % username)
    if not password:
        raise ValueError('请填写密码')
    body = json.dumps({'Username': username, 'Pw': password, 'Password': password}).encode('utf-8')
    hdr = {'Content-Type': 'application/json'}
    if mode == 'jellyfin':
        hdr['Authorization'] = ('MediaBrowser Client="UgreenWebPlayer", Device="Config", '
                                'DeviceId="ugreen-server", Version="1.0.0"')
        hdr['X-Emby-Authorization'] = hdr['Authorization']
    req = urllib.request.Request(url + '/Users/AuthenticateByName', data=body, headers=hdr, method='POST')
    try:
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=8) as r:
            obj = json.loads(r.read().decode('utf-8', 'ignore'))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ValueError('账号或密码错误')
        raise ValueError('服务器返回 HTTP %s' % e.code)
    except Exception as e:
        raise ValueError('无法连接服务器：%s' % str(e)[:120])
    tok = str(obj.get('AccessToken') or '')
    uid = str((obj.get('User') or {}).get('Id') or '')
    if not tok or not uid:
        raise ValueError('服务器响应缺少 AccessToken / UserId')
    return {'userId': uid}


def update_env_file(path, updates):
    """按行更新 .env 中的指定键（保留注释与其它配置），原子替换并保留 600 权限。"""
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    if os.path.exists(path):
        try:
            backup = path + '.bak-before-ui'
            with open(path, 'rb') as src:
                old = src.read()
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as dst:
                dst.write(old)
        except Exception:
            pass
    out, seen = [], set()
    for line in lines:
        s = line.strip()
        if s and not s.startswith('#') and '=' in s:
            k = s.split('=', 1)[0].strip()
            if k in updates:
                if k in seen:
                    continue
                seen.add(k)
                out.append('%s=%s' % (k, updates[k]))
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append('%s=%s' % (k, v))
    content = '\n'.join(out) + '\n'
    tmp = '%s.tmp.%d' % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def schedule_self_restart(delay=0.6):
    """保存配置后原地重启当前进程，让新 .env 生效（容器内 PID 不变）。"""
    if os.environ.get('HCG_NO_RESTART') == '1':
        return

    def _restart():
        try:
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])
        except Exception as e:
            sys.stderr.write('self-restart failed: %s\n' % e)
            os._exit(1)

    t = threading.Timer(delay, _restart)
    t.daemon = True
    t.start()


def upstream_request(path, method='GET', headers=None, data=None, retry=True,
                     timeout=None, token=None, uid=None, server=None):
    """向指定上游发请求，注入后端 token；401 时自动重登并重试一次。

    server 可为服务器 code，或同协议唯一服务器时的协议名（jellyfin/ugreen），缺省为默认上游。
    token/uid 显式传入时按指定账号（语音绑定账号回写进度）请求，不在 401 时
    自动重登——由调用方清缓存后自行重试，避免把别的账号 token 混用。
    """
    up = resolve_upstream(server)
    tok = token or ensure_token(up.code)
    # 客户端始终用默认服务器 userId 拼 /Users/{uid}/...；路由到其它服务器时
    # 改写为该服务器自己的 userId，否则绿联等上游会返回 Forbidden。
    # 显式传入 token/uid 的语音绑定账号调用保持原样，不参与改写。
    if up.user_id and token is None and uid is None:
        m = re.match(r'^(/Users/)([^/?]+)(.*)$', path)
        if m and m.group(2) != up.user_id:
            path = m.group(1) + up.user_id + m.group(3)
    eff_uid = str(up.user_id if up.is_jellyfin else (uid if uid is not None else up.user_id))
    h = dict(headers or {})
    h['X-Emby-Token'] = tok
    # Jellyfin 12.x 校验 Authorization: MediaBrowser Token=...；绿联兼容层沿用 X-Emby-Token
    if up.is_jellyfin:
        h['Authorization'] = 'MediaBrowser Token="%s"' % tok
    h['X-Emby-Authorization'] = (
        'MediaBrowser Client="UgreenWebPlayer", Device="WebBrowser", '
        'DeviceId="ugreen-server", Version="1.0.0", UserId="%s", Token="%s"'
        % (eff_uid, tok)
    )
    req = urllib.request.Request(up.base + path, data=data, headers=h, method=method)
    try:
        return urllib.request.urlopen(req, context=SSL_CTX, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 401 and retry and token is None and not (up.is_jellyfin and up.api_key):
            with up.lock:
                up.token = ''
            login_upstream(up)
            return upstream_request(path, method, headers, data, retry=False,
                                    timeout=timeout, token=token, uid=uid, server=up.code)
        return e


def upstream_json(path, timeout=10.0, server=None):
    """GET 上游 JSON（带超时，语音链路不能无限等）。失败抛 RuntimeError。"""
    r = upstream_request(path, 'GET', timeout=timeout, server=server)
    try:
        status = getattr(r, 'status', getattr(r, 'code', 502))
        raw = r.read()
        if status != 200:
            raise RuntimeError('upstream HTTP %s' % status)
        return json.loads(raw.decode('utf-8-sig', 'ignore'))
    finally:
        try:
            r.close()
        except Exception:
            pass


# ---------------- DLNA / UPnP AV 控制点 ----------------
DLNA_MSEARCH = (
    'M-SEARCH * HTTP/1.1\r\n'
    'HOST: 239.255.255.250:1900\r\n'
    'MAN: "ssdp:discover"\r\n'
    'MX: 2\r\n'
    'ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n'
)


def ssdp_discover(timeout=3.0):
    """SSDP 多播发现局域网内 MediaRenderer，返回去重后的 LOCATION 列表。"""
    locs = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.settimeout(1.0)
        s.bind(('0.0.0.0', 0))
        for _ in range(2):
            try:
                s.sendto(DLNA_MSEARCH.encode(), ('239.255.255.250', 1900))
            except Exception:
                pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _addr = s.recvfrom(4096)
                txt = data.decode('utf-8', 'ignore')
                for line in txt.splitlines():
                    if line.lower().startswith('location:'):
                        u = line.split(':', 1)[1].strip()
                        if u.startswith('http://') and u not in locs:
                            locs.append(u)
            except socket.timeout:
                continue
            except Exception:
                break
        s.close()
    except Exception as e:
        sys.stderr.write('ssdp discover failed: %s\n' % e)
    return locs


def _xml_text(node, tag):
    """在 ElementTree 节点下找本地标签名（忽略命名空间）的文本。"""
    for el in node.iter():
        if el.tag.rsplit('}', 1)[-1] == tag:
            return (el.text or '').strip()
    return ''


def describe_renderer(location):
    """拉取设备描述 XML，返回 friendlyName / UDN / AVTransport controlURL。"""
    out = {'location': location}
    try:
        req = urllib.request.Request(location, headers={'User-Agent': 'UgreenWebPlayer/1.0'})
        with urllib.request.urlopen(req, timeout=4) as r:
            raw = r.read(2 * 1024 * 1024)
        root = ET.fromstring(raw)
        out['name'] = _xml_text(root, 'friendlyName') or '未知设备'
        out['udn'] = _xml_text(root, 'UDN')
        base = urllib.parse.urlparse(location)
        origin = '%s://%s' % (base.scheme, base.netloc)
        svcs = [el for el in root.iter() if el.tag.rsplit('}', 1)[-1] == 'service']
        for sv in svcs:
            stype = _xml_text(sv, 'serviceType')
            ctrl = _xml_text(sv, 'controlURL')
            if 'AVTransport' in stype and ctrl:
                out['avTransportService'] = stype
                out['controlURL'] = urllib.parse.urljoin(origin, ctrl)
                break
        # 没找到 AVTransport 就不是可用 Renderer
        if not out.get('controlURL'):
            return None
        out['host'] = base.hostname
    except Exception as e:
        sys.stderr.write('describe renderer %s failed: %s\n' % (location, e))
        return None
    return out


def dlna_discover():
    """发现并描述所有可用 MediaRenderer。"""
    devs = []
    seen = set()
    for loc in ssdp_discover():
        d = describe_renderer(loc)
        if d and d['udn'] not in seen:
            seen.add(d['udn'])
            devs.append(d)
    return devs


def soap_call(control_url, service_type, action, args_xml):
    """向 UPnP 服务发 SOAP 控制请求。"""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        '<s:Body>'
        '<u:%s xmlns:u="%s">%s</u:%s>'
        '</s:Body></s:Envelope>'
    ) % (action, service_type, args_xml, action)
    req = urllib.request.Request(
        control_url, data=body.encode('utf-8'), method='POST',
        headers={
            'Content-Type': 'text/xml; charset="utf-8"',
            'SOAPAction': '"%s#%s"' % (service_type, action),
            'User-Agent': 'UgreenWebPlayer/1.0',
        })
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.status, r.read().decode('utf-8', 'ignore')


# ---------------- 语音投屏：片名/集数解析 + 搜索 + 设备选择 + 控制 ----------------

class VoiceCastError(Exception):
    """带 HTTP 状态与机器可读 code 的语音投屏错误（给 HA 语音桥直接展示）。"""
    def __init__(self, status, message, code=''):
        super(VoiceCastError, self).__init__(message)
        self.status = status
        self.code = code or ''


# ---------------- 语音账号绑定 / 本地播放进度 / 绿联进度回写 ----------------
BINDINGS_FILE = os.path.join(STATE_DIR, '.voice_bindings.json')
PLAY_PROGRESS_FILE = os.path.join(STATE_DIR, '.play_progress.json')
LAST_CAST_FILE = os.path.join(STATE_DIR, '.last_cast.json')
BINDINGS_LOCK = threading.Lock()
ACCOUNT_TOKENS = {}        # uid -> {'token','username','ts'}，回写绿联用的非默认账号 token
ACCOUNT_TOKENS_LOCK = threading.Lock()
_HIST_CACHE = {}           # uid -> (ts, rows)，绿联 play_history 只读缓存
_HIST_CACHE_LOCK = threading.Lock()
_PROGRESS_LOCK = threading.Lock()
_PROGRESS = None           # .play_progress.json 内存镜像 {'version':1,'records':{uid|item: {...}}}
_CAST_CONTEXT = {}         # itemId -> 最近一次投屏上下文（uid/speaker/device/title/...）
_CAST_CONTEXT_LOCK = threading.Lock()
_LAST_CAST = {'item': '', 'ts': 0.0}   # 最近一次投屏（item/ts），防止旧流的自动下一集串台
_CAST_STORE = None          # 按设备分档的投屏记录 {'version':2,'devices':{},'speakers':{},'rooms':{}}，落盘 .last_cast.json
_CAST_STORE_LOCK = threading.RLock()
_LAST_CAST_SAVE_TS = 0.0
_WEB_CAST_NOTICE = {'seq': 0, 'ts': 0.0, 'item': '', 'uid': 0, 'source': '', 'device': ''}  # 投屏广播序号，Web 端据此停播
_WEB_CAST_LOCK = threading.Lock()
_DURATION_CACHE = {}       # itemId -> 秒
_AUTO_NEXT = ENV.get('AUTO_NEXT', '1').strip().lower() not in ('0', 'false', 'no', 'off', '')
_AUTO_NEXT_DELAY = float(ENV.get('AUTO_NEXT_DELAY', '3') or 3)   # 整集输出完后额外缓冲延迟（秒）
_AUTO_NEXT_PENDING = {}    # key -> {'item','host','sess','ts'}，已播完等待自动续投下一集
_AUTO_NEXT_LOCK = threading.Lock()
_AUTO_NEXT_SEQ = [0]
_DIRECT_SESSIONS = {}      # (client_ip, item) -> 原画直推会话（kind='direct'，结构同 DLNA 会话）
_DIRECT_LOCK = threading.Lock()
_DIRECT_PENDING = {}       # (device_host, item) -> ts；刚下发原画直推、等待电视来拉流（消除上下文写入竞态）


def _atomic_write_json(path, obj, mode=0o600):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def _default_uid():
    try:
        return int(ENV.get('VOICE_DEFAULT_UID') or ('' if IS_JELLYFIN else USER_ID) or 91000)
    except Exception:
        return 91000


def _is_default_uid(uid):
    """Jellyfin 单账号模式下所有本地绑定 uid 都归到同一个 Jellyfin 账号。"""
    if IS_JELLYFIN:
        return True
    try:
        return bool(USER_ID) and int(uid) == int(USER_ID)
    except Exception:
        return False


def _match_list(raw):
    """绑定规则里的 match 支持字符串（逗号分隔）或列表。"""
    if isinstance(raw, (list, tuple)):
        vals = raw
    else:
        vals = str(raw or '').replace('，', ',').split(',')
    return [str(x).strip() for x in vals if str(x).strip()]


def load_bindings():
    """读取 .voice_bindings.json（不存在则返回默认账号 + 空绑定）。"""
    cfg = {'defaultUid': 0, 'bindings': []}
    try:
        with open(BINDINGS_FILE, encoding='utf-8') as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            cfg.update(raw)
    except FileNotFoundError:
        pass
    except Exception as e:
        sys.stderr.write('load bindings failed: %s\n' % e)
    try:
        du = int(cfg.get('defaultUid') or 0)
    except Exception:
        du = 0
    cfg['defaultUid'] = du if du > 0 else _default_uid()
    out = []
    for b in cfg.get('bindings') or []:
        if not isinstance(b, dict):
            continue
        matches = _match_list(b.get('match'))
        try:
            uid = int(b.get('uid') or 0)
        except Exception:
            uid = 0
        if not matches or uid <= 0:
            continue
        nb = {'match': matches, 'uid': uid}
        for k in ('label', 'username', 'password'):
            if b.get(k):
                nb[k] = str(b.get(k))
        out.append(nb)
    cfg['bindings'] = out
    for k in ('defaultUsername', 'defaultPassword'):
        if cfg.get(k):
            cfg[k] = str(cfg.get(k))
    return cfg


def save_bindings(cfg):
    with BINDINGS_LOCK:
        _atomic_write_json(BINDINGS_FILE, cfg, 0o600)
    with ACCOUNT_TOKENS_LOCK:
        ACCOUNT_TOKENS.clear()


def public_bindings(cfg):
    """脱敏后的绑定配置（密码绝不下发；仅返回 hasPassword）。"""
    return {
        'defaultUid': int(cfg.get('defaultUid') or _default_uid()),
        'defaultUsername': cfg.get('defaultUsername') or '',
        'hasDefaultPassword': bool(cfg.get('defaultPassword')),
        'bindings': [{
            'match': list(b.get('match') or []),
            'uid': int(b.get('uid') or 0),
            'label': b.get('label') or '',
            'username': b.get('username') or '',
            'hasPassword': bool(b.get('password')),
        } for b in (cfg.get('bindings') or [])],
    }


def match_binding(speaker=''):
    """按触发音箱（HA 实体 id / 名称片段）匹配绑定账号；未命中回退默认账号。"""
    cfg = load_bindings()
    sp = str(speaker or '').strip()
    default_uid = int(cfg.get('defaultUid') or _default_uid())
    if sp:
        m = re.match(r'^uid:(\d+)$', sp, re.I)
        if m:
            return {'uid': int(m.group(1)), 'source': 'explicit', 'matched': sp, 'label': 'explicit', 'binding': None}
        spl = sp.lower()
        for b in cfg['bindings']:
            for pat in b['match']:
                if pat.lower() == spl:
                    return {'uid': int(b['uid']), 'source': 'binding', 'matched': pat,
                            'label': b.get('label') or pat, 'binding': b}
        best = None
        for b in cfg['bindings']:
            for pat in b['match']:
                pl = pat.lower()
                if pl and (pl in spl or spl in pl):
                    if best is None or len(pl) > best[0]:
                        best = (len(pl), b, pat)
        if best:
            b, pat = best[1], best[2]
            return {'uid': int(b['uid']), 'source': 'binding', 'matched': pat,
                    'label': b.get('label') or pat, 'binding': b}
    return {'uid': default_uid, 'source': 'default', 'matched': '', 'label': '默认账号', 'binding': None}


def _psql_rows(sql, timeout=6):
    """只读查询绿联影视本机 PostgreSQL（video 库，5433）；供绑定账号播放记录使用。"""
    cmd = ['su', 'postgres', '-s', '/bin/sh', '-c',
           'psql -p 5433 -d video -At -F "|" -c "%s"' % sql.replace('"', '\\"')]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b'').decode('utf-8', 'ignore').strip()[:200])
    out = []
    for line in (r.stdout or b'').decode('utf-8', 'ignore').splitlines():
        if line:
            out.append(line.split('|'))
    return out


def load_account_history(uid, max_age=5.0):
    """账号级播放历史（play_history）。返回 rows 列表；查询失败返回 None（区别于无记录 []）。"""
    if IS_JELLYFIN:
        # Jellyfin 的进度在 UserData 里，无需查绿联只读库
        return []
    try:
        uid = int(uid)
    except Exception:
        return None
    now = time.time()
    with _HIST_CACHE_LOCK:
        hit = _HIST_CACHE.get(uid)
        if hit and now - hit[0] < max_age:
            return hit[1]
    sql = ('SELECT ug_video_info_id,file_id,current_play_time,last_access_time,'
           'watch_status,progress FROM play_history WHERE uid=%d '
           'ORDER BY last_access_time DESC LIMIT 500' % uid)
    try:
        raw = _psql_rows(sql)
    except Exception as e:
        sys.stderr.write('play_history query uid=%s failed: %s\n' % (uid, e))
        return None
    rows = []
    for c in raw:
        try:
            rows.append({
                'ug_video_info_id': int(c[0]),
                'file_id': int(c[1] or 0),
                'current_play_time': float(c[2] or 0),
                'last_access_time': float(c[3] or 0),
                'watch_status': int(c[4] or 0),
                'progress': float(c[5] or 0),
            })
        except Exception:
            continue
    with _HIST_CACHE_LOCK:
        _HIST_CACHE[uid] = (now, rows)
    return rows


def known_accounts():
    if IS_JELLYFIN:
        # 单账号模式下不做绿联账号绑定；多账号映射后续按 Jellyfin UserId 设计
        return []
    try:
        rows = _psql_rows('SELECT uid,username,is_admin FROM user_info ORDER BY uid', timeout=4)
        return [{'uid': int(c[0]), 'username': c[1], 'isAdmin': str(c[2]).lower() in ('t', 'true', '1')}
                for c in rows if len(c) >= 3]
    except Exception:
        return []


def _progress_load_locked():
    global _PROGRESS
    if _PROGRESS is None:
        data = None
        try:
            with open(PLAY_PROGRESS_FILE, encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            pass
        except Exception as e:
            sys.stderr.write('load local progress failed: %s\n' % e)
        if not isinstance(data, dict) or not isinstance(data.get('records'), dict):
            data = {'version': 1, 'records': {}}
        _PROGRESS = data
    return _PROGRESS


def save_local_progress(uid, item_id, position, duration=None, meta=None, played=None):
    """记录本机 DLNA 投屏进度（绑定账号 + 条目维度），供断点续播/回写兜底。"""
    try:
        uid = int(uid)
        pos = max(0.0, float(position))
    except Exception:
        return
    item_id = str(item_id or '')
    if not item_id:
        return
    now = time.time()
    key = '%d|%s' % (uid, item_id)
    with _PROGRESS_LOCK:
        db = _progress_load_locked()
        rec = db['records'].get(key)
        if not isinstance(rec, dict):
            rec = {'uid': uid, 'itemId': item_id}
        rec['position'] = round(pos, 3)
        rec['updatedAt'] = now
        if duration is not None:
            try:
                d = float(duration)
                if d > 0:
                    rec['duration'] = round(d, 3)
            except Exception:
                pass
        d = float(rec.get('duration') or 0)
        if played is None:
            played = bool(d > 0 and pos >= d * 0.95)
        rec['played'] = bool(played)
        for k in ('title', 'seriesName', 'season', 'episode', 'speaker', 'device', 'source'):
            if meta and meta.get(k) not in (None, ''):
                rec[k] = meta.get(k)
        db['records'][key] = rec
        if len(db['records']) > 800:
            ordered = sorted(db['records'].items(), key=lambda kv: float(kv[1].get('updatedAt') or 0))
            for k, _v in ordered[:len(ordered) - 800]:
                db['records'].pop(k, None)
        try:
            _atomic_write_json(PLAY_PROGRESS_FILE, db, 0o600)
        except Exception as e:
            sys.stderr.write('save local progress failed: %s\n' % e)


def list_local_progress(uid, item_id=None):
    """读取某账号本地进度；返回记录副本列表（按 updatedAt 倒序）。"""
    try:
        uid = int(uid)
    except Exception:
        return []
    with _PROGRESS_LOCK:
        db = _progress_load_locked()
        recs = [dict(v) for v in db['records'].values()
                if isinstance(v, dict) and int(v.get('uid') or 0) == uid]
    if item_id is not None:
        recs = [r for r in recs if str(r.get('itemId')) == str(item_id)]
    recs.sort(key=lambda r: float(r.get('updatedAt') or 0), reverse=True)
    return recs


def _local_progress_map(uid):
    return {str(r.get('itemId')): r for r in list_local_progress(uid)}


def _account_login(username, password, server=None):
    up = resolve_upstream(server)
    body = json.dumps({'Username': username, 'Pw': password, 'Password': password}).encode('utf-8')
    req = urllib.request.Request(up.base + '/Users/AuthenticateByName', data=body,
                                 headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as r:
        a = json.loads(r.read().decode('utf-8', 'ignore'))
    tok = str(a.get('AccessToken') or '')
    got_uid = str((a.get('User') or {}).get('Id') or '')
    return tok, got_uid


def _account_credentials(uid):
    uid = int(uid)
    if _is_default_uid(uid):
        return {'type': 'default'}
    cfg = load_bindings()
    for b in cfg['bindings']:
        if int(b.get('uid') or 0) == uid and b.get('username') and b.get('password'):
            return {'type': 'binding', 'username': b['username'], 'password': b['password']}
    if int(cfg.get('defaultUid') or 0) == uid and cfg.get('defaultUsername') and cfg.get('defaultPassword'):
        return {'type': 'default-config', 'username': cfg['defaultUsername'],
                'password': cfg['defaultPassword']}
    return None


def account_can_write(uid):
    """该绑定账号能否回写绿联进度（默认账号或配置了账号密码）。"""
    if IS_JELLYFIN:
        return True
    return _account_credentials(uid) is not None


def account_token(uid):
    """获取绑定账号的 token（默认账号用全局 token；其他账号用绑定里的用户名/密码登录并缓存）。"""
    if IS_JELLYFIN:
        return ensure_token()
    try:
        uid = int(uid)
    except Exception:
        return None
    if _is_default_uid(uid):
        return ensure_token()
    now = time.time()
    with ACCOUNT_TOKENS_LOCK:
        hit = ACCOUNT_TOKENS.get(uid)
        if hit and hit.get('token') and now - float(hit.get('ts') or 0) < 6 * 3600:
            return hit['token']
    creds = _account_credentials(uid)
    if not creds or creds.get('type') == 'default':
        return None
    try:
        tok, got = _account_login(creds['username'], creds['password'])
    except Exception as e:
        sys.stderr.write('account login uid=%s failed: %s\n' % (uid, e))
        return None
    if not tok:
        return None
    if got and int(got) != uid:
        sys.stderr.write('account login uid=%s mismatch (got %s), skip writeback\n' % (uid, got))
        return None
    with ACCOUNT_TOKENS_LOCK:
        ACCOUNT_TOKENS[uid] = {'token': tok, 'username': creds['username'], 'ts': time.time()}
    return tok


def _report_upstream_once(uid, token, item_id, position, paused):
    ticks = int(max(0.0, float(position)) * 10000000)
    if IS_JELLYFIN and USER_ID:
        # 服务器级 API Key 的 /Sessions/Playing/Progress 归属匿名会话，不会更新用户进度；
        # Jellyfin 管理员代写 UserData 才能把进度落到指定账号。
        path = '/Users/%s/Items/%s/UserData' % (
            urllib.parse.quote(str(USER_ID), safe=''),
            urllib.parse.quote(str(item_id), safe=''))
        payload = {'PlaybackPositionTicks': ticks, 'Played': False}
    else:
        path = '/Sessions/Playing/Progress'
        payload = {
            'ItemId': str(item_id),
            'PositionTicks': ticks,
            'IsPaused': bool(paused),
            'EventName': 'timeupdate',
        }
    try:
        r = upstream_request(path, 'POST',
                             {'Content-Type': 'application/json'},
                             json.dumps(payload).encode('utf-8'),
                             retry=False, timeout=8, token=token, uid=uid)
        status = getattr(r, 'status', getattr(r, 'code', 502))
        try:
            r.read()
        except Exception:
            pass
        try:
            r.close()
        except Exception:
            pass
        return int(status), ''
    except Exception as e:
        return 0, str(e)[:160]


def report_ugreen_progress(uid, item_id, position, paused=False):
    """把 DLNA 投屏进度回写到绿联账号播放记录（/Sessions/Playing/Progress）。"""
    try:
        uid = int(uid)
    except Exception:
        return False, 'bad_uid'
    tok = account_token(uid)
    if not tok:
        return False, 'no_credentials'
    status, err = _report_upstream_once(uid, tok, item_id, position, paused)
    if status == 401:
        if _is_default_uid(uid):
            try:
                login()
            except Exception as e:
                sys.stderr.write('progress report relogin failed: %s\n' % e)
        else:
            with ACCOUNT_TOKENS_LOCK:
                ACCOUNT_TOKENS.pop(uid, None)
        tok = account_token(uid)
        if tok:
            status, err = _report_upstream_once(uid, tok, item_id, position, paused)
    if status in (200, 204):
        return True, 'ok'
    return False, ('HTTP %s' % status if status else err)


def spawn_progress_report(uid, item_id, position, paused=False):
    def work():
        ok, detail = report_ugreen_progress(uid, item_id, position, paused)
        if not ok and detail != 'no_credentials':
            sys.stderr.write('progress report uid=%s item=%s failed: %s\n' % (uid, item_id, detail))
    threading.Thread(target=work, daemon=True).start()


def _empty_cast_store():
    return {'version': 2, 'devices': {}, 'speakers': {}, 'rooms': {}, 'updatedAt': 0.0}


def _cast_device_key(rec):
    """设备维度主键：优先设备 IP/host，其次 controlURL 主机名，最后设备名。"""
    rec = rec or {}
    host = str(rec.get('device') or '').strip()
    if not host:
        ctrl = str(rec.get('controlURL') or '')
        if ctrl.startswith('http://'):
            host = urllib.parse.urlparse(ctrl).hostname or ''
    if not host:
        host = str(rec.get('deviceName') or '').strip()
    return host


def _norm_room(name):
    """房间名归一化：去空白/尾部「的」与「电视/大屏」后缀（客厅电视→客厅）。"""
    s = re.sub(r'\s+', '', str(name or '')).strip()
    if s.endswith('的'):
        s = s[:-1]
    for suf in ('电视机', '电视', '大屏'):
        if s.endswith(suf) and len(s) > len(suf):
            s = s[:-len(suf)]
            break
    return s


def _room_matches(a, b):
    na, nb = _norm_room(a), _norm_room(b)
    return bool(na and nb and na == nb)


def _normalize_cast_store(raw):
    store = _empty_cast_store()
    if not isinstance(raw, dict):
        return store
    if isinstance(raw.get('devices'), dict):
        for k, r in raw['devices'].items():
            if not isinstance(r, dict) or not r.get('itemId'):
                continue
            rec = dict(r)
            key = str(k or _cast_device_key(rec))
            if not key:
                continue
            rec.setdefault('device', key)
            rec.setdefault('room', '')
            store['devices'][key] = rec
        for k, v in (raw.get('speakers') or {}).items():
            if isinstance(v, dict):
                store['speakers'][str(k)] = dict(v)
        for k, v in (raw.get('rooms') or {}).items():
            if isinstance(v, dict):
                store['rooms'][str(k)] = dict(v)
        try:
            store['updatedAt'] = float(raw.get('updatedAt') or 0)
        except Exception:
            pass
        return store
    # 旧版单条记录（顶层直接是 itemId/device/...）→ 迁移为该设备自己的记录
    if raw.get('itemId'):
        rec = dict(raw)
        key = _cast_device_key(rec) or str(rec.get('itemId'))
        rec.setdefault('device', key)
        rec.setdefault('room', '')
        store['devices'][key] = rec
        try:
            store['updatedAt'] = float(rec.get('updatedAt') or rec.get('ts') or 0)
        except Exception:
            store['updatedAt'] = 0.0
        room = str(rec.get('room') or '')
        if room:
            store['rooms'][room] = {
                'device': key, 'deviceName': rec.get('deviceName') or '',
                'controlURL': rec.get('controlURL') or '',
                'avService': rec.get('avService') or _DLNA_AVT_SVC,
                'updatedAt': store['updatedAt'],
            }
        speaker = str(rec.get('speaker') or '')
        if speaker and speaker != 'web':
            store['speakers'][speaker] = {
                'room': room, 'device': key,
                'deviceName': rec.get('deviceName') or '',
                'updatedAt': store['updatedAt'],
            }
    return store


def _cast_store():
    """读取内存中的按设备投屏记录（首次调用懒加载 .last_cast.json 并兼容旧格式）。"""
    global _CAST_STORE
    if _CAST_STORE is not None:
        return _CAST_STORE
    raw = None
    try:
        with open(LAST_CAST_FILE, encoding='utf-8') as f:
            raw = json.load(f)
    except FileNotFoundError:
        pass
    except Exception as e:
        sys.stderr.write('load last cast failed: %s\n' % e)
    _CAST_STORE = _normalize_cast_store(raw)
    return _CAST_STORE


def _cast_store_snapshot():
    with _CAST_STORE_LOCK:
        return copy.deepcopy(_cast_store())


def _speaker_meta(store, speaker):
    sp = str(speaker or '').strip()
    if not sp:
        return None
    meta = (store.get('speakers') or {}).get(sp)
    if isinstance(meta, dict):
        return meta
    spl = sp.lower()
    for k, v in (store.get('speakers') or {}).items():
        if not isinstance(v, dict):
            continue
        kl = str(k).lower()
        if kl and (spl in kl or kl in spl):
            return v
    return None


def _match_device_record(store, want):
    """按设备名/主机/controlURL/房间子串匹配某台电视自己的投屏记录。"""
    w = str(want or '').strip().lower()
    if not w:
        return None, ''
    recs = store.get('devices') or {}
    for k, r in recs.items():
        if str(k).lower() == w:
            return dict(r), str(k)
    for k, r in recs.items():
        if str(r.get('deviceName') or '').lower() == w:
            return dict(r), str(k)
    best = None
    for k, r in recs.items():
        hay = ' '.join(str(r.get(x) or '') for x in
                       ('deviceName', 'device', 'controlURL', 'room')).lower()
        if w in hay:
            cand = (float(r.get('updatedAt') or 0), r, str(k))
            if best is None or cand[0] > best[0]:
                best = cand
    if best:
        return dict(best[1]), best[2]
    return None, ''


def _room_record(store, room):
    """按房间找设备记录：先查房间→设备映射，再退回记录自带的 room 字段。"""
    if not _norm_room(room):
        return None, ''
    for rname, meta in (store.get('rooms') or {}).items():
        if not _room_matches(rname, room):
            continue
        key = str((meta or {}).get('device') or '')
        rec = (store.get('devices') or {}).get(key)
        if isinstance(rec, dict):
            return dict(rec), key
        # 映射存在但该设备条目记录已被清掉：保留控制地址，供暂停/继续/停止使用
        return ({
            'device': key,
            'deviceName': str((meta or {}).get('deviceName') or ''),
            'controlURL': str((meta or {}).get('controlURL') or ''),
            'avService': str((meta or {}).get('avService') or _DLNA_AVT_SVC),
            'room': str(rname),
            'updatedAt': float((meta or {}).get('updatedAt') or 0),
        }, key)
    best = None
    for k, r in (store.get('devices') or {}).items():
        if _room_matches(r.get('room'), room):
            cand = (float(r.get('updatedAt') or 0), r, str(k))
            if best is None or cand[0] > best[0]:
                best = cand
    if best:
        return dict(best[1]), best[2]
    return None, ''


def _speaker_record(store, speaker):
    """按音箱找记录：优先音箱所在房间的设备记录，其次该音箱上次投屏的设备/条目。"""
    meta = _speaker_meta(store, speaker)
    if meta:
        room = str(meta.get('room') or '')
        if room:
            rec, key = _room_record(store, room)
            if rec:
                return rec, key
        key = str(meta.get('device') or '')
        rec = (store.get('devices') or {}).get(key)
        if isinstance(rec, dict):
            return dict(rec), key
    sp = str(speaker or '').strip()
    if not sp:
        return None, ''
    best = None
    for k, r in (store.get('devices') or {}).items():
        if str(r.get('speaker') or '') != sp:
            continue
        cand = (float(r.get('updatedAt') or 0), r, str(k))
        if best is None or cand[0] > best[0]:
            best = cand
    if best:
        return dict(best[1]), best[2]
    return None, ''


def _latest_cast_record(store):
    best = None
    for k, r in (store.get('devices') or {}).items():
        if not isinstance(r, dict) or not r.get('itemId'):
            continue
        cand = (float(r.get('updatedAt') or 0), r, str(k))
        if best is None or cand[0] > best[0]:
            best = cand
    if best:
        return dict(best[1]), best[2]
    return None, ''


def _speaker_room(store, speaker):
    meta = _speaker_meta(store, speaker)
    return str((meta or {}).get('room') or '').strip()


def resolve_cast_target(req, store=None):
    """按设备维度定位投屏记录：显式 device > 音箱所在房间 > 音箱自身 > 全局最近。

    返回 {'record', 'deviceKey', 'room', 'speaker', 'selector'}；请求带房间（或音箱已有
    房间映射）但该房间没有设备记录时 record 为空且 selector='room_missing'，调用方据此
    报错，不能串到别的房间的电视上。
    """
    req = req or {}
    store = store if isinstance(store, dict) else _cast_store_snapshot()
    want_dev = str(req.get('device') or '').strip()
    room = str(req.get('room') or '').strip()
    speaker = str(req.get('speaker') or '').strip()
    if want_dev:
        rec, key = _match_device_record(store, want_dev)
        return {'record': rec or {}, 'deviceKey': key or '', 'room': room,
                'speaker': speaker, 'selector': 'device' if rec else 'device_missing'}
    if not room and speaker:
        room = _speaker_room(store, speaker)
    if room:
        rec, key = _room_record(store, room)
        return {'record': rec or {}, 'deviceKey': key or '', 'room': room,
                'speaker': speaker, 'selector': 'room' if rec else 'room_missing'}
    if speaker:
        rec, key = _speaker_record(store, speaker)
        if rec:
            return {'record': rec, 'deviceKey': key, 'room': str(rec.get('room') or ''),
                    'speaker': speaker, 'selector': 'speaker'}
    rec, key = _latest_cast_record(store)
    return {'record': rec or {}, 'deviceKey': key or '',
            'room': str((rec or {}).get('room') or ''), 'speaker': speaker,
            'selector': 'latest' if rec else 'none'}


def find_cast_record_by_item(store, item_id, prefer=None):
    item_id = str(item_id or '')
    if not item_id:
        return None, ''
    pref_key = str((prefer or {}).get('deviceKey') or '')
    recs = store.get('devices') or {}
    if pref_key and isinstance(recs.get(pref_key), dict) and str(recs[pref_key].get('itemId')) == item_id:
        return dict(recs[pref_key]), pref_key
    best = None
    for k, r in recs.items():
        if str(r.get('itemId') or '') != item_id:
            continue
        cand = (float(r.get('updatedAt') or 0), r, str(k))
        if best is None or cand[0] > best[0]:
            best = cand
    if best:
        return dict(best[1]), best[2]
    return None, ''


def _cast_target_missing(target):
    sel = str((target or {}).get('selector') or '')
    room = str((target or {}).get('room') or '').strip()
    if sel == 'room_missing' and room:
        return VoiceCastError(404, '「%s」还没有投屏记录，请先投屏' % room, 'no_cast')
    if sel == 'device_missing':
        return VoiceCastError(404, '该设备还没有投屏记录，请先投屏', 'no_cast')
    return VoiceCastError(404, '还没有投屏记录，请先投屏后再控制', 'no_cast')


def pick_cast_device_for_room(want='', room=''):
    """投屏选电视：显式 device 走匹配；房间有历史映射用同一台；否则走 SSDP 默认选择。"""
    if str(want or '').strip():
        return pick_dlna_device(want)
    if str(room or '').strip():
        rec, _key = _room_record(_cast_store_snapshot(), room)
        ctrl = str((rec or {}).get('controlURL') or '')
        if ctrl.startswith('http://'):
            host = str((rec or {}).get('device') or urllib.parse.urlparse(ctrl).hostname or '')
            return {
                'name': str((rec or {}).get('deviceName') or host),
                'host': host,
                'controlURL': ctrl,
                'avTransportService': str((rec or {}).get('avService') or _DLNA_AVT_SVC),
            }
    return pick_dlna_device('')


def remember_cast_context(item_id, ctx):
    """登记一次投屏并按设备分档持久化到 .last_cast.json（v2：devices/speakers/rooms）。"""
    global _LAST_CAST_SAVE_TS
    ctx = dict(ctx or {})
    now = time.time()
    ctx['ts'] = now
    rec = dict(ctx)
    rec['itemId'] = str(item_id)
    try:
        rec.setdefault('position', float(ctx.get('start') or 0))
    except Exception:
        rec['position'] = 0.0
    rec.setdefault('display', ctx.get('display') or ctx.get('title') or '')
    rec['updatedAt'] = now
    key = _cast_device_key(rec) or str(rec.get('controlURL') or '') or str(item_id)
    rec['device'] = str(rec.get('device') or key)
    room = str(rec.get('room') or '').strip()
    speaker = str(rec.get('speaker') or '').strip()
    with _CAST_STORE_LOCK:
        store = _cast_store()
        if not room and speaker and speaker != 'web':
            room = _speaker_room(store, speaker)
        if not room:
            old = store['devices'].get(key) or {}
            room = str(old.get('room') or '').strip()
        rec['room'] = room
        ctx['room'] = room
        store['devices'][key] = rec
        store['updatedAt'] = now
        if room:
            store['rooms'][room] = {
                'device': key,
                'deviceName': str(rec.get('deviceName') or ''),
                'controlURL': str(rec.get('controlURL') or ''),
                'avService': str(rec.get('avService') or _DLNA_AVT_SVC),
                'updatedAt': now,
            }
        if speaker and speaker != 'web':
            store['speakers'][speaker] = {
                'room': room,
                'device': key,
                'deviceName': str(rec.get('deviceName') or ''),
                'updatedAt': now,
            }
        _CAST_CONTEXT[str(item_id)] = ctx
        _LAST_CAST['item'] = str(item_id)
        _LAST_CAST['ts'] = now
        _LAST_CAST_SAVE_TS = now
        with _WEB_CAST_LOCK:
            _WEB_CAST_NOTICE['seq'] += 1
            _WEB_CAST_NOTICE['ts'] = now
            _WEB_CAST_NOTICE['item'] = str(item_id)
            _WEB_CAST_NOTICE['uid'] = int(ctx.get('uid') or 0)
            _WEB_CAST_NOTICE['source'] = str(ctx.get('source') or '')
            _WEB_CAST_NOTICE['device'] = str(ctx.get('device') or '')
        if len(_CAST_CONTEXT) > 100:
            old = sorted(_CAST_CONTEXT.items(), key=lambda kv: float(kv[1].get('ts') or 0))
            for k, _v in old[:len(old) - 100]:
                _CAST_CONTEXT.pop(k, None)
        try:
            _atomic_write_json(LAST_CAST_FILE, store, 0o600)
        except Exception as e:
            sys.stderr.write('save last cast failed: %s\n' % e)


def load_last_cast(device=None, room=None, speaker=None, item_id=None):
    """读取最近投屏记录（可按设备/房间/音箱/条目定位；不传则返回全局最近一条）。"""
    with _CAST_STORE_LOCK:
        store = copy.deepcopy(_cast_store())
    if item_id:
        rec, _key = find_cast_record_by_item(store, item_id)
        if rec:
            return rec
    if device:
        rec, _key = _match_device_record(store, device)
        if rec:
            return rec
    if room:
        rec, _key = _room_record(store, room)
        if rec:
            return rec
    if speaker:
        rec, _key = _speaker_record(store, speaker)
        if rec:
            return rec
    rec, _key = _latest_cast_record(store)
    return rec or {}


def update_last_cast_position(item_id, pos, force=False, device=None):
    """同步某台电视投屏记录的播放进度；最多每 20 秒落盘一次，关键节点 force=True。"""
    global _LAST_CAST_SAVE_TS
    now = time.time()
    payload = None
    with _CAST_STORE_LOCK:
        store = _cast_store()
        changed = False
        dev = str(device or '').strip().lower()
        for k, r in (store.get('devices') or {}).items():
            if not isinstance(r, dict) or str(r.get('itemId')) != str(item_id):
                continue
            if dev:
                hay = ' '.join(str(r.get(x) or '') for x in
                               ('device', 'deviceName', 'controlURL')).lower()
                if dev != str(k).lower() and dev not in hay and str(k).lower() not in dev:
                    continue
            try:
                r['position'] = max(0.0, float(pos or 0))
            except Exception:
                continue
            r['updatedAt'] = now
            changed = True
        if changed:
            store['updatedAt'] = now
            if force or now - _LAST_CAST_SAVE_TS >= 20.0:
                _LAST_CAST_SAVE_TS = now
                payload = copy.deepcopy(store)
    if payload is not None:
        try:
            _atomic_write_json(LAST_CAST_FILE, payload, 0o600)
        except Exception as e:
            sys.stderr.write('persist last cast position failed: %s\n' % e)


def current_cast_position(last=None):
    """指定投屏记录的当前进度：优先活跃流会话，否则用记录里的 position。"""
    last = last if isinstance(last, dict) else load_last_cast()
    item = str((last or {}).get('itemId') or '')
    host = str((last or {}).get('device') or '')
    if item:
        try:
            for (cli, it), sess in list(DLNA_RESUME.items()):
                if (str(it) == item and not sess.get('end_ts')
                        and (not host or cli == host)):
                    return session_position(sess)
        except Exception:
            pass
        try:
            with _DIRECT_LOCK:
                for (cli, it), sess in list(_DIRECT_SESSIONS.items()):
                    if (str(it) == item and not sess.get('end_ts')
                            and (not host or cli == host)):
                        return session_position(sess)
        except Exception:
            pass
    try:
        return max(0.0, float((last or {}).get('position') or 0))
    except Exception:
        return 0.0


def mark_cast_sessions_superseded(item_id, host=''):
    """跳转/重投前把旧流标为作废，避免旧会话收尾时把进度写回跳转前的位置。"""
    host = str(host or '')
    item_id = str(item_id or '')
    for pool, lock in ((DLNA_RESUME, DLNA_RESUME_LOCK), (_DIRECT_SESSIONS, _DIRECT_LOCK)):
        try:
            with lock:
                for (cli, it), sess in list(pool.items()):
                    if str(it) != item_id or sess.get('end_ts'):
                        continue
                    if host and str(cli) != host:
                        continue
                    sess['superseded'] = True
        except Exception:
            pass


def get_cast_context(item_id):
    with _CAST_CONTEXT_LOCK:
        hit = _CAST_CONTEXT.get(str(item_id))
        return dict(hit) if hit else {}


def item_duration_seconds(item_id):
    """条目时长（秒），用于进度上限/回写；查不到返回 0。"""
    item_id = str(item_id or '')
    if not item_id:
        return 0
    if item_id in _DURATION_CACHE:
        return _DURATION_CACHE[item_id]
    dur = 0
    try:
        obj = upstream_json('/Users/%s/Items/%s?Fields=RunTimeTicks' % (
            urllib.parse.quote(str(USER_ID), safe=''), urllib.parse.quote(item_id, safe='')), timeout=8.0)
        dur = int(int(obj.get('RunTimeTicks') or 0) // 10000000)
    except Exception:
        dur = 0
    if dur > 0:
        _DURATION_CACHE[item_id] = dur
    return dur


def session_position(cur, now=None):
    """DLNA 流会话当前播放秒数：优先 ffmpeg -progress 输出时间戳，否则墙钟估算。"""
    now = time.time() if now is None else float(now)
    mp = cur.get('media_pos')
    mpts = float(cur.get('media_pos_ts') or 0)
    if mp is not None and now - mpts <= 30.0:
        pos = float(mp) + float(cur.get('offset') or 0)
    else:
        ref = float(cur.get('paused_at') or now)
        elapsed = max(0.0, ref - float(cur.get('start_ts') or now) - float(cur.get('paused_total') or 0))
        pos = float(cur.get('offset') or 0) + elapsed
    dur = float(cur.get('duration') or 0)
    if dur > 0:
        pos = min(pos, dur)
    return max(0.0, pos)


def progress_tick(cur, pos, paused=False, force_report=False, now=None):
    """更新本地进度并按节流间隔回写绿联。cur 来自 DLNA_RESUME 条目。"""
    now = time.time() if now is None else float(now)
    uid = int(cur.get('uid') or 0)
    item = cur.get('item')
    if not uid or not item:
        return
    meta = cur.get('meta') or {}
    save_local_progress(uid, item, pos, duration=cur.get('duration'), meta=meta)
    update_last_cast_position(item, pos, force=force_report, device=meta.get('device') or None)
    if UPSTREAM_PROGRESS_REPORT and (force_report or now - float(cur.get('last_ug_ts') or 0) >= 9.0):
        cur['last_ug_ts'] = now
        spawn_progress_report(uid, item, pos, paused)


def _sessions_for_host(host):
    host = str(host or '')
    if not host:
        return []
    out = [v for (cli, _item), v in list(DLNA_RESUME.items())
           if cli == host and isinstance(v, dict) and not v.get('end_ts')]
    with _DIRECT_LOCK:
        out += [v for (cli, _item), v in list(_DIRECT_SESSIONS.items())
                if cli == host and isinstance(v, dict) and not v.get('end_ts')]
    return out


def session_pause_host(host, now=None):
    now = time.time() if now is None else float(now)
    for cur in _sessions_for_host(host):
        if cur.get('paused_at'):
            continue
        pos = session_position(cur, now)
        cur['paused_at'] = now
        cur['position'] = pos
        progress_tick(cur, pos, paused=True, force_report=True, now=now)


def session_resume_host(host, now=None):
    now = time.time() if now is None else float(now)
    for cur in _sessions_for_host(host):
        pa = cur.get('paused_at')
        if not pa:
            continue
        cur['paused_total'] = float(cur.get('paused_total') or 0) + max(0.0, now - float(pa))
        cur['paused_at'] = None
        pos = session_position(cur, now)
        cur['position'] = pos
        progress_tick(cur, pos, paused=False, force_report=False, now=now)


def session_stop_host(host, now=None):
    now = time.time() if now is None else float(now)
    for cur in _sessions_for_host(host):
        pos = session_position(cur, now)
        cur['paused_at'] = now
        cur['position'] = pos
        cur['stopped'] = True
        progress_tick(cur, pos, paused=True, force_report=True, now=now)
    # 播完等待自动续投下一集期间若用户点停止，也一并取消
    try:
        with _AUTO_NEXT_LOCK:
            for rec in _AUTO_NEXT_PENDING.values():
                if not host or str(rec.get('host') or '') == str(host):
                    rec['sess']['stopped'] = True
    except Exception:
        pass



_CN_DIGITS = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
              '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
_CN_NUM_RE = r'[0-9零〇一二两三四五六七八九十百]+'
_SEASON_Q_RE = re.compile(r'第\s*(' + _CN_NUM_RE + r')\s*季')
_EPISODE_Q_RE = re.compile(
    r'(?:第\s*(' + _CN_NUM_RE + r')\s*[集话回]'
    r'|(?:EP|E)\s*0*(\d{1,4})(?!\d)'
    r'|S\s*0*(\d{1,2})\s*E\s*0*(\d{1,3}))', re.I)


def cn_number(text):
    """中文/阿拉伯数字小整数解析（1-999，覆盖「十二」「二十三」「一百零二」等）。"""
    s = str(text or '').strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    total, cur = 0, 0
    for ch in s:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch == '十':
            total += (cur or 1) * 10
            cur = 0
        elif ch == '百':
            total += (cur or 1) * 100
            cur = 0
        else:
            return 0
    return total + cur


def _title_key(s):
    """片名归一：去「第 N 季/Season N」、空白与标点，便于中英文模糊比对。"""
    s = str(s or '').lower()
    s = re.sub(r'第\s*[0-9零〇一二两三四五六七八九十百]+\s*季', '', s)
    s = re.sub(r'\bseason\s*\d+\b', '', s)
    s = re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', s)
    return s


def parse_media_query(raw):
    """从语音片名里解析 季/集 并清理口头词。返回 (clean_query, season_no, episode_no)。"""
    text = str(raw or '').strip()
    season, episode = 0, 0
    m = _SEASON_Q_RE.search(text)
    if m:
        season = cn_number(m.group(1))
        text = _SEASON_Q_RE.sub(' ', text, count=1)
    m = _EPISODE_Q_RE.search(text)
    if m:
        if m.group(1):
            episode = cn_number(m.group(1))
        elif m.group(2):
            episode = int(m.group(2))
        elif m.group(4):
            season = season or cn_number(m.group(3))
            episode = int(m.group(4))
        text = _EPISODE_Q_RE.sub(' ', text, count=1)
    text = re.sub(r'^(?:请|帮我|帮忙|把|给我|我想|我要|想)+', '', text.strip())
    text = re.sub(r'[，,。.!！?？吧呀啊哦呢]+$', '', text.strip())
    text = re.sub(r'[《》「」“”"\']', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text, season, episode


def _episode_file_key(item_id):
    """分集条目 id 约定 <seriesId>-episode-<fileId>；电影返回 None。"""
    m = re.match(r'^(.+)-episode-(\d+)$', str(item_id or ''))
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2))
    except Exception:
        return None


def _history_for_item(item, hist_rows):
    """在账号的 play_history 行里找当前条目的最近记录。"""
    iid = str(item.get('Id') or '')
    epk = _episode_file_key(iid)
    movie_id = None
    if not epk:
        try:
            movie_id = int(iid)
        except Exception:
            movie_id = None
    best = None
    for r in hist_rows or []:
        if epk:
            if (r.get('ug_video_info_id') == epk[0] and int(r.get('file_id') or 0) == epk[1]) \
                    or int(r.get('file_id') or 0) == epk[1]:
                cand = r
            else:
                continue
        elif movie_id is not None:
            if int(r.get('ug_video_info_id') or 0) == movie_id:
                cand = r
            else:
                continue
        else:
            continue
        if best is None or float(cand.get('last_access_time') or 0) > float(best.get('last_access_time') or 0):
            best = cand
    return best


def _item_progress_view(item, hist_rows, local_map, use_legacy_ud=False):
    """条目在当前绑定账号下的进度：Jellyfin UserData / 绿联 play_history / 本地最新记录。"""
    iid = str(item.get('Id') or '')
    if IS_JELLYFIN:
        ud = item.get('UserData') or {}
        ticks = int(ud.get('PlaybackPositionTicks') or 0)
        pos = ticks / 10000000.0 if ticks > 0 else 0.0
        watched = bool(ud.get('Played'))
        l = (local_map or {}).get(iid)
        if l:
            lts = float(l.get('updatedAt') or 0)
            if lts > 1.0:
                return {'pos': max(0.0, float(l.get('position') or 0)),
                        'watched': bool(l.get('played')), 'ts': lts,
                        'source': 'local', 'has': True}
        return {'pos': pos, 'watched': watched, 'ts': 1.0 if (pos or watched) else 0.0,
                'source': 'jellyfin', 'has': bool(pos or watched)}
    h = _history_for_item(item, hist_rows) if hist_rows else None
    pos, watched, ts, source, has = 0.0, False, 0.0, '', False
    if h:
        has = True
        pos = float(h.get('current_play_time') or 0)
        watched = bool(int(h.get('watch_status') or 0) == 2 or float(h.get('progress') or 0) >= 0.95)
        ts = float(h.get('last_access_time') or 0)
        source = 'ugreen'
    if use_legacy_ud and not h:
        ud = item.get('UserData') or {}
        ticks = int(ud.get('PlaybackPositionTicks') or 0)
        if ticks > 0 or ud.get('Played'):
            has = True
            pos = ticks / 10000000.0 if ticks > 0 else 0.0
            watched = bool(ud.get('Played'))
            ts = 1.0
            source = 'ugreen'
    l = (local_map or {}).get(iid)
    if l:
        lts = float(l.get('updatedAt') or 0)
        if not has or lts > ts:
            has = True
            pos = float(l.get('position') or 0)
            watched = bool(l.get('played'))
            ts = lts
            source = 'local'
    return {'pos': max(0.0, pos), 'watched': bool(watched), 'ts': ts, 'source': source, 'has': has}


_SNE_NAME_RE = re.compile(r'[Ss]\s*(\d{1,2})\s*[Ee]\s*(\d{1,3})')


def _episode_numbers(ep):
    """分集季/集号；Jellyfin 偶尔缺失 IndexNumber，回退从名称里的 SxxExx 提取。"""
    ep = ep or {}
    s_no = int(ep.get('ParentIndexNumber') or 0)
    e_no = int(ep.get('IndexNumber') or 0)
    if not s_no or not e_no:
        m = _SNE_NAME_RE.search(' '.join(str(ep.get(k) or '') for k in ('Name', 'Path')))
        if m:
            s_no = s_no or int(m.group(1))
            e_no = e_no or int(m.group(2))
    return s_no, e_no


def _clean_ep_display_name(name):
    """把「剧名 - SxxExx - 第 N 集 -」这类机器名压成可读尾段。"""
    s = str(name or '').strip()
    if not _SNE_NAME_RE.search(s):
        return s
    parts = [p.strip(' -－—') for p in re.split(r'\s+-\s+', s) if p.strip(' -－—')]
    tail = [p for p in parts if not _SNE_NAME_RE.search(p)]
    if tail:
        return tail[-1]
    return ''


def _episode_sort_key(ep):
    s_no, e_no = _episode_numbers(ep)
    return (s_no, e_no,
            int(ep.get('_seriesOrder') or 0),
            str(ep.get('Name') or ''))


_VOICE_KIND_ALIASES = {
    'movie': 'movie', 'film': 'movie', '电影': 'movie', '影片': 'movie',
    'series': 'series', 'tv': 'series', 'tvseries': 'series',
    '电视剧': 'series', '剧集': 'series', '连续剧': 'series', '美剧': 'series',
    'variety': 'variety', 'show': 'variety', '综艺': 'variety', '综艺节目': 'variety',
    'documentary': 'documentary', 'doc': 'documentary', '纪录片': 'documentary',
    'anime': 'anime', 'animation': 'anime', '动漫': 'anime', '动画': 'anime',
}
_VOICE_GENRE_HINTS = {
    'variety': ('真人秀', '综艺', '脱口秀', '选秀', '喜剧竞演', 'reality', 'talk show', 'variety'),
    'documentary': ('纪录', '纪录片', 'documentary'),
    'anime': ('动画', '动漫', '动画片', 'animation', 'anime'),
}


def _norm_voice_kind(kind):
    k = str(kind or '').strip().lower()
    return _VOICE_KIND_ALIASES.get(k, '')


def _item_genres(it):
    return ','.join(str(g or '') for g in (it.get('Genres') or [])).lower()


def _filter_items_for_kind(items, kind):
    """按用户口头类型提示收窄候选；收窄后为空时保留原结果，避免误伤。"""
    kind = _norm_voice_kind(kind)
    if not kind or not items:
        return items
    if kind == 'movie':
        pool = [it for it in items if str(it.get('Type') or '') == 'Movie']
    elif kind in ('series', 'variety', 'anime'):
        pool = [it for it in items if str(it.get('Type') or '') in ('Series', 'Episode')]
        hints = _VOICE_GENRE_HINTS.get(kind)
        if hints and pool:
            genre_pool = [it for it in pool
                          if any(h in _item_genres(it) for h in hints)]
            if genre_pool:
                pool = genre_pool
    elif kind == 'documentary':
        pool = [it for it in items if str(it.get('Type') or '') in ('Movie', 'Series', 'Episode')]
        hints = _VOICE_GENRE_HINTS['documentary']
        genre_pool = [it for it in pool if any(h in _item_genres(it) for h in hints)]
        if genre_pool:
            pool = genre_pool
    else:
        pool = items
    return pool or items


def _voice_search_params(term, limit=12):
    return urllib.parse.urlencode({
        'SearchTerm': term,
        'Recursive': 'true',
        'IncludeItemTypes': 'Movie,Series,Episode',
        'Limit': str(limit),
        'Fields': 'ProductionYear,UserData,RunTimeTicks,Genres',
    })


def _fuzzy_voice_search(clean, qkey):
    """口令转写误差兜底：拆出局部片段再搜一次，按标题相似度筛候选。

    例：口述/ASR 把《两京十五日》听成「两清十五日」，整词搜不到；用后三位
    「十五日」作 SearchTerm 可召回条目，再按相似度 0.8 确认。
    """
    if len(qkey) < 3:
        return []
    s = re.sub(r'[\s《》「」“”"\'·・,，。.!！?？:：;；、]+', '', str(clean or ''))
    probes = []
    for cand in (s[:3], s[-3:], s[:4], s[-4:], s[1:], s[:-1]):
        if len(cand) >= 2 and cand != s and cand not in probes:
            probes.append(cand)
    found = []
    seen = set()
    for probe in probes[:5]:
        try:
            d = upstream_json('/Users/%s/Items?%s' % (
                urllib.parse.quote(str(USER_ID), safe=''),
                _voice_search_params(probe)), timeout=8.0)
        except Exception:
            continue
        for it in d.get('Items') or []:
            typ = str(it.get('Type') or '')
            if typ not in ('Movie', 'Series', 'Episode'):
                continue
            iid = str(it.get('Id') or '')
            if not iid or iid in seen:
                continue
            nm = _title_key(it.get('SeriesName') if typ == 'Episode' else it.get('Name'))
            if not nm:
                continue
            sim = difflib.SequenceMatcher(None, qkey, nm).ratio()
            if sim < 0.62:
                continue
            seen.add(iid)
            found.append((sim, it))
        if found and max(x[0] for x in found) >= 0.75:
            break
    found.sort(key=lambda t: t[0], reverse=True)
    return [it for _sim, it in found[:16]]


def resolve_voice_query(raw, uid=None, speaker='', kind=''):
    """语音片名 → 可播放条目（按触发设备绑定的绿联账号播放记录续播；同名多季合并检索）。"""
    clean, season, episode = parse_media_query(raw)
    qkey = _title_key(clean)
    kind = _norm_voice_kind(kind)
    if not qkey:
        raise VoiceCastError(400, '没听清要播放的片名', 'bad_query')
    global USER_ID
    if not USER_ID:
        ensure_token()
    # 1) 说话设备 → 绿联账号绑定（未绑定回退默认账号 91000）
    if uid is None:
        bind = match_binding(speaker)
        eff_uid = int(bind['uid'])
    else:
        eff_uid = int(uid)
        bind = {'uid': eff_uid, 'source': 'explicit', 'matched': '', 'label': '', 'binding': None}
    hist_rows = load_account_history(eff_uid)
    use_legacy_ud = False
    if hist_rows is None:
        hist_rows = []
        if _is_default_uid(eff_uid):
            # 只读库不可用时默认账号仍可用上游 UserData 兜底
            use_legacy_ud = True
        else:
            sys.stderr.write('voice cast: history unavailable uid=%s, continue without ugreen resume\n' % eff_uid)
    local_map = _local_progress_map(eff_uid)
    try:
        data = upstream_json('/Users/%s/Items?%s' % (
            urllib.parse.quote(str(USER_ID), safe=''),
            _voice_search_params(clean)), timeout=12.0)
    except Exception as e:
        raise VoiceCastError(502, '片库搜索失败：%s' % e, 'search_failed')
    items = [it for it in (data.get('Items') or [])
             if str(it.get('Type') or '') in ('Movie', 'Series', 'Episode')]
    items = _filter_items_for_kind(items, kind)

    def _rank(pool, fuzzy=False):
        out = []
        for idx, it in enumerate(pool):
            typ = str(it.get('Type') or '')
            if typ == 'Episode':
                s_no, e_no = _episode_numbers(it)
                if season and s_no != season:
                    continue
                if episode and e_no != episode:
                    continue
                nm = _title_key(it.get('SeriesName') or it.get('Name'))
            else:
                if (season or episode) and typ == 'Movie':
                    continue
                nm = _title_key(it.get('Name'))
            if not nm:
                continue
            if fuzzy:
                sim = difflib.SequenceMatcher(None, qkey, nm).ratio()
                if sim < 0.62:
                    continue
                score = int(round(sim * 100))
            elif nm == qkey:
                score = 100
            elif nm.startswith(qkey) or qkey.startswith(nm):
                score = 80
            elif qkey in nm or nm in qkey:
                score = 60
            else:
                score = 20
            if typ == 'Movie':
                score += 4
            elif typ == 'Series':
                score += 2
            else:
                score -= 5
            if season or episode:
                score += 6 if typ == 'Series' else 0
            out.append((score, -idx, it))
        return out

    ranked = _rank(items)
    if not ranked or ranked[0][0] < 60:
        alt = _fuzzy_voice_search(clean, qkey)
        alt = _filter_items_for_kind(alt, kind)
        alt_ranked = _rank(alt, fuzzy=True) if alt else []
        if alt_ranked and (not ranked or alt_ranked[0][0] > ranked[0][0]):
            sys.stderr.write('voice query fuzzy: %r -> %r (%d candidates)\n' % (
                clean, alt_ranked[0][2].get('SeriesName') or alt_ranked[0][2].get('Name'),
                len(alt_ranked)))
            ranked = alt_ranked
    if not ranked:
        raise VoiceCastError(404, '片库中没找到「%s」' % clean, 'not_found')
    ranked.sort(key=lambda t: (t[0], t[1]), reverse=True)
    top = ranked[0][2]
    typ = str(top.get('Type') or '')

    if typ == 'Episode':
        ep_name = str(top.get('Name') or '').strip()
        s_no, e_no = _episode_numbers(top)
        series_name = str(top.get('SeriesName') or '').strip()
        pv = _item_progress_view(top, hist_rows, local_map, use_legacy_ud)
        start = int(pv['pos']) if pv['has'] and not pv['watched'] and pv['pos'] > 0 else 0
        label = series_name or ep_name
        if s_no and not _SEASON_Q_RE.search(series_name):
            label = '%s 第 %d 季' % (label, s_no)
        ep_disp = _clean_ep_display_name(ep_name)
        if e_no:
            display = '《%s》第 %d 集%s' % (label, e_no, ('「%s」' % ep_disp) if ep_disp else '')
        else:
            display = '《%s》%s' % (label, ('「%s」' % ep_disp) if ep_disp else '')
        return _voice_result(top, typ, ep_name, series_name, s_no, e_no, ep_name, display,
                             uid=eff_uid, binding=bind, start_override=start,
                             start_source=(pv['source'] if start > 0 else ''))

    if typ == 'Movie':
        name = str(top.get('Name') or '').strip()
        pv = _item_progress_view(top, hist_rows, local_map, use_legacy_ud)
        start = int(pv['pos']) if pv['has'] and not pv['watched'] and pv['pos'] > 0 else 0
        return _voice_result(top, typ, name, '', 0, 0, '', '《%s》' % name,
                             uid=eff_uid, binding=bind, start_override=start,
                             start_source=(pv['source'] if start > 0 else ''))

    # Series：同名多季可能是多个独立 Series 条目（如「现在就出发」有 4 个），全部合并检索分集
    series_name_top = str(top.get('Name') or '').strip()
    matched_series = []
    seen_series = set()
    for _score, _neg, it in ranked:
        if str(it.get('Type') or '') != 'Series':
            continue
        if _title_key(it.get('Name')) != qkey:
            continue
        sid = str(it.get('Id') or '')
        if sid in seen_series:
            continue
        seen_series.add(sid)
        matched_series.append(it)
    if not matched_series:
        matched_series = [top]
    matched_series = matched_series[:8]
    all_eps = []
    seen_eps = set()
    last_err = None
    for si, sit in enumerate(matched_series):
        sid = str(sit.get('Id') or '')
        try:
            er = upstream_json('/Shows/%s/Episodes?%s' % (
                urllib.parse.quote(sid, safe=''),
                urllib.parse.urlencode({'UserId': str(USER_ID)})), timeout=12.0)
        except Exception as e:
            last_err = e
            continue
        for e in er.get('Items') or []:
            eid = str(e.get('Id') or '')
            if not eid or eid in seen_eps:
                continue
            seen_eps.add(eid)
            e['_seriesOrder'] = si
            e['_seriesId'] = sid
            e['_baseSeriesName'] = str(sit.get('Name') or '').strip()
            all_eps.append(e)
    if not all_eps:
        raise VoiceCastError(502 if last_err else 404,
                             ('读取《%s》分集失败：%s' % (series_name_top, last_err))
                             if last_err else ('《%s》没有可播放的分集（Jellyfin 未扫到文件或文件尚未下载完整）' % series_name_top),
                             'episodes_failed' if last_err else 'no_episodes')
    cand = all_eps
    if season:
        cand = [e for e in all_eps if _episode_numbers(e)[0] == season]
        if not cand:
            raise VoiceCastError(404, '《%s》没有第 %d 季' % (series_name_top, season), 'no_season')
    if episode:
        cand = [e for e in cand if _episode_numbers(e)[1] == episode]
        if not cand:
            raise VoiceCastError(404, '《%s》没有第 %d 集' % (series_name_top, episode), 'no_episode')
    cand.sort(key=_episode_sort_key)
    pv_map = {str(e.get('Id')): _item_progress_view(e, hist_rows, local_map, use_legacy_ud) for e in cand}

    def make_ep_result(ep, start, src):
        s_no, e_no = _episode_numbers(ep)
        ep_name = str(ep.get('Name') or '').strip()
        series_name = str(ep.get('SeriesName') or ep.get('_baseSeriesName') or series_name_top).strip()
        label = series_name
        if s_no and not _SEASON_Q_RE.search(series_name):
            label = '%s 第 %d 季' % (label, s_no)
        ep_disp = _clean_ep_display_name(ep_name)
        if e_no:
            display = '《%s》第 %d 集%s' % (label, e_no, ('「%s」' % ep_disp) if ep_disp else '')
        else:
            display = '《%s》%s' % (label, ('「%s」' % ep_disp) if ep_disp else '')
        return _voice_result(ep, 'Episode', ep_name, series_name, s_no, e_no, ep_name, display,
                             uid=eff_uid, binding=bind, start_override=start, start_source=src)

    chosen, start, src = None, 0, ''
    if episode:
        # 指定了集号：多个同名季都有这一集时优先最近有记录的
        chosen = cand[0]
        if len(cand) > 1:
            chosen = max(cand, key=lambda e: pv_map[str(e.get('Id'))]['ts'])
        pv = pv_map[str(chosen.get('Id'))]
        if pv['has'] and not pv['watched'] and pv['pos'] > 0:
            start = int(pv['pos'])
            src = pv['source'] or 'ugreen'
        else:
            src = 'explicit'
        return make_ep_result(chosen, start, src)

    # 自动选集：最近未看完的条目续播 → 最近看完的下一集 → 第一部没看过的 → 第一集
    observed = [(pv_map[str(e.get('Id'))]['ts'], idx, e) for idx, e in enumerate(cand)
                if pv_map[str(e.get('Id'))]['has']
                and (pv_map[str(e.get('Id'))]['pos'] > 0 or pv_map[str(e.get('Id'))]['watched'])]
    if observed:
        observed.sort(key=lambda t: (t[0], -t[1]), reverse=True)
        _ts, idx, ep = observed[0]
        pv = pv_map[str(ep.get('Id'))]
        if not pv['watched'] and pv['pos'] > 0:
            chosen, start, src = ep, int(pv['pos']), (pv['source'] or 'ugreen')
        else:
            for j in range(idx + 1, len(cand)):
                if not pv_map[str(cand[j].get('Id'))]['watched']:
                    chosen, start, src = cand[j], 0, 'next_after_finished'
                    break
            if chosen is None:
                for e in cand:
                    if not pv_map[str(e.get('Id'))]['watched']:
                        chosen, start, src = e, 0, 'first_unwatched'
                        break
            if chosen is None:
                chosen, start, src = cand[0], 0, 'all_watched'
    if chosen is None:
        for e in cand:
            if not pv_map[str(e.get('Id'))]['watched']:
                chosen, start, src = e, 0, 'first_unwatched'
                break
    if chosen is None:
        chosen, start, src = cand[0], 0, 'first'
    return make_ep_result(chosen, start, src)


_UNSET = object()


def _voice_result(item, typ, title, series_name, season, episode, ep_name, display,
                  uid=None, binding=None, start_override=_UNSET, start_source=''):
    """统一结果结构；start 由调用方按绑定账号进度给出，未给时回退条目自带 UserData。"""
    if start_override is _UNSET:
        ud = item.get('UserData') or {}
        ticks = int(ud.get('PlaybackPositionTicks') or 0)
        start = int(ticks // 10000000) if ticks > 0 and not ud.get('Played') else 0
    else:
        start = int(max(0.0, float(start_override or 0)))
    dur = int(int(item.get('RunTimeTicks') or 0) // 10000000)
    b = binding or {}
    return {
        'itemId': str(item.get('Id') or ''),
        'type': typ,
        'title': title or series_name or display,
        'seriesName': series_name or '',
        'season': season or 0,
        'episode': episode or 0,
        'episodeName': ep_name or '',
        'display': display or title or '',
        'start': start,
        'startSource': start_source or '',
        'duration': dur,
        'uid': int(uid if uid is not None else _default_uid()),
        'binding': {
            'source': b.get('source') or 'default',
            'matched': b.get('matched') or '',
            'label': b.get('label') or '',
        },
        'writeback': account_can_write(uid if uid is not None else _default_uid()),
    }


def parse_dlna_time_seek(value):
    """解析 HTTP 头 TimeSeekRange.dlna.org（如 npt=600- 或 npt=00:10:00-）为起始秒。"""
    s = str(value or '').strip()
    if not s:
        return None
    m = re.search(r'npt\s*=\s*([0-9:.]+)\s*-', s, re.I)
    if not m:
        return None
    token = m.group(1)
    try:
        if ':' in token:
            parts = [float(x) for x in token.split(':')]
            secs = 0.0
            for p in parts:
                secs = secs * 60 + p
            return max(0.0, secs)
        return max(0.0, float(token))
    except Exception:
        return None


def pick_control_device(req, last=None):
    """控制目标设备：显式 device 优先；否则用按设备/房间定位到的投屏记录里的电视。"""
    want = str((req or {}).get('device') or '').strip()
    if want:
        return pick_dlna_device(want)
    if last is None:
        last = resolve_cast_target(req).get('record') or {}
    ctrl = str((last or {}).get('controlURL') or '')
    host = str((last or {}).get('device') or '')
    if ctrl.startswith('http://'):
        return {
            'name': str(last.get('deviceName') or host or '最近投屏设备'),
            'host': host or (urllib.parse.urlparse(ctrl).hostname or ''),
            'controlURL': ctrl,
            'avTransportService': str(last.get('avService') or _DLNA_AVT_SVC),
        }
    raise VoiceCastError(404, '还没有可控制的投屏记录，请先投屏', 'no_cast')


def pick_dlna_device(want=''):
    """从 SSDP 发现的 MediaRenderer 里选电视；want 只作设备名/主机/位置子串匹配（防 SSRF）。"""
    devs = dlna_discover()
    if not devs:
        raise VoiceCastError(409, '没有发现可投屏的电视，请确认电视已开机并在同一局域网', 'no_device')
    want = str(want or '').strip().lower()
    if want:
        for d in devs:
            hay = ' '.join(str(d.get(k) or '').lower() for k in ('name', 'host', 'location'))
            if want in hay:
                return d
        names = '、'.join(str(d.get('name') or d.get('host') or '?') for d in devs)
        raise VoiceCastError(404, '没找到名为「%s」的投屏设备（发现：%s）' % (want, names), 'no_device_match')
    if len(devs) == 1:
        return devs[0]
    pref = DLNA_DEVICE.lower()
    if pref:
        for d in devs:
            if pref in str(d.get('name') or '').lower():
                return d

    def _score(d):
        n = str(d.get('name') or '').lower()
        s = 10
        if any(k in n for k in ('电视', 'tv', '酷开', 'skyworth', '创维')):
            s += 20
        if '当贝' in n or 'dangbei' in n:
            s -= 5
        return s

    return max(devs, key=_score)


def _as_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ('0', 'false', 'no', 'off', '')
    return bool(value)


# 投屏/播放档位：direct=不转码原画直推；audio=仅转音频(视频 copy + AAC)；
# high/mid/low=视频 QSV 转码 1080p/720p/480p 上限 + 音轨转 AAC + 可选字幕烧录。
CAST_QUALITIES = ('audio', 'high', 'mid', 'low')
CAST_MODES = ('direct',) + CAST_QUALITIES


def normalize_cast_options(req):
    """把 Web 端设置归一化为统一投屏参数；无设置入口（语音/音响推送）走服务端默认。

    默认：mode='high'（转码 1080p 上限 + 第 1 条音轨转 AAC + 自动烧录中文文本字幕），
    与历史 /api/voice/cast 行为完全一致；仅当调用方显式传 transcode=False 时走 direct。
    """
    req = req or {}
    mode = str(req.get('mode') or '').strip().lower()
    if mode not in CAST_MODES:
        q = str(req.get('quality') or '').strip().lower()
        if q in CAST_QUALITIES:
            mode = q
        elif 'transcode' in req:
            mode = 'high' if _as_bool(req.get('transcode'), True) else 'direct'
        else:
            mode = 'high'
    try:
        atrack = int(req.get('audioTrack', req.get('atrack', 0)))
    except Exception:
        atrack = 0
    atrack = max(0, min(atrack, 15))
    try:
        strack = int(req.get('subtitleTrack', req.get('subTrack', 0)))
    except Exception:
        strack = 0
    strack = max(0, min(strack, 31))
    sub = str(req.get('subtitleMode') or req.get('subMode') or '').strip().lower()
    if sub not in ('off', 'auto', 'track'):
        raw_sub = str(req.get('subtitle') or '').strip().lower()
        if raw_sub == 'off':
            sub = 'off'
        elif raw_sub.startswith('track:'):
            sub = 'track'
            try:
                strack = max(0, min(int(raw_sub.split(':', 1)[1]), 31))
            except Exception:
                strack = 0
        else:
            sub = 'auto'
    return {
        'mode': mode,
        'transcode': mode != 'direct',
        'quality': 'high' if mode == 'direct' else mode,
        'audioTrack': atrack,
        'subtitleMode': sub,
        'subtitleTrack': strack,
    }


def cast_subtitle_required(opts):
    """仅「视频转码（high/mid/low）」场景按 Web 端字幕设置烧录；
    原画直推与仅转音频都不烧录字幕（视频流原样拷贝，无法合入 ASS）。"""
    if opts.get('mode') not in ('high', 'mid', 'low'):
        return False
    return opts.get('subtitleMode') != 'off'


def cast_stream_query(opts, start=0):
    """生成 /dlna/{item} 的查询串（参数化档位/音轨/字幕）。"""
    p = ['start=%d' % max(0, int(float(start or 0))),
         'quality=%s' % opts.get('quality', 'high'),
         'atrack=%d' % int(opts.get('audioTrack') or 0)]
    if cast_subtitle_required(opts):
        if opts.get('subtitleMode') == 'track':
            p.append('sub=track:%d' % int(opts.get('subtitleTrack') or 0))
        else:
            p.append('sub=auto')
    else:
        p.append('sub=off')
    return '&'.join(p)


def build_dlna_ffmpeg_cmd(path, opts, start=0.0, atrack=0, ass=None, burn=False):
    """按 Web 端设置生成电视 TS 流的 ffmpeg 命令（纯函数，便于离线验证）。"""
    opts = normalize_cast_options(opts)
    start = max(0.0, float(start or 0.0))
    if opts['mode'] == 'audio':
        # 仅转音频：视频流原样拷贝（画质无损），只把所选音轨转 AAC 128k 双声道
        cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error', '-progress', 'pipe:2']
        if start > 0:
            cmd += ['-ss', '%.3f' % start]
        cmd += ['-i', path, '-map', '0:v:0', '-map', '0:a:%d?' % atrack,
                '-c:v', 'copy', '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
                '-f', 'mpegts', 'pipe:1']
        return cmd
    # 视频转码：QSV 硬解 → 按 Web 端档位缩放（1080p/720p/480p 上限）+ 转 8bit nv12，
    # 否则 10bit HEVC 的 p010 QSV 帧会导致 h264_qsv 编码失败（0 字节）。
    max_h = {'high': 1080, 'mid': 720, 'low': 480}.get(opts['quality'], DLNA_MAX_HEIGHT)
    max_h = max_h if max_h > 0 else DLNA_MAX_HEIGHT
    try:
        sw, sh = probe_video_dims(path)
        fit = fit_dims(sw, sh, max_h) if max_h else None
    except Exception:
        fit = None
    scale = ('scale_qsv=w=%d:h=%d:format=nv12' % fit) if fit else 'scale_qsv=format=nv12'
    cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error', '-progress', 'pipe:2',
           '-hwaccel', 'qsv', '-hwaccel_output_format', 'qsv']
    if start > 0:
        cmd += ['-ss', '%.3f' % start]
    cmd += ['-i', path, '-map', '0:v:0', '-map', '0:a:%d?' % atrack]
    vf = []
    if burn and ass:
        # QSV 硬解 → GPU 缩放并转 8bit nv12 → 下载系统内存由 libass 烧录 → h264_qsv 编码
        vf.append(scale)
        vf.append('hwdownload,format=nv12')
        if start > 0:
            # 输入寻址后 PTS 从 0 起，补回偏移让 ASS 时间轴对齐，再归零输出
            vf.append('setpts=PTS+%.3f/TB' % start)
        vf.append('ass=%s' % ass)
        if start > 0:
            vf.append('setpts=PTS-STARTPTS')
    else:
        vf.append(scale)
    cmd += ['-vf', ','.join(vf)]
    cmd += [
        '-c:v', 'h264_qsv', '-preset', 'veryfast',
        '-global_quality', {'high': '23', 'mid': '25', 'low': '27'}.get(opts['quality'], '23'),
        '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
        '-f', 'mpegts', 'pipe:1',
    ]
    return cmd


# ---------------- 电视直播（Jellyfin Live TV → 网关 TS 直通 / 转码投屏） ----------------
# 直播没有本地片源文件，也不做进度记录、seek 或自动续集。
# 电视直连 NAS 拉流；停播/换台断开流即释放路由器 udpxy 连接。
LIVE_CHANNEL_TTL = 300.0
LIVE_SOURCE_TTL = 60.0
LIVE_CHANNEL_CACHE = {'ts': 0.0, 'server': '', 'channels': []}
LIVE_SOURCE_CACHE = {}
LIVE_SESSIONS = {}
LIVE_LOCK = threading.Lock()

# 直播源配置（.live_config.json，仅存 NAS 数据卷，不入库）：
#   source=jellyfin 走 Jellyfin LiveTV/Channels；source=m3u 直接读 jsitv.m3u（本地文件或 HTTP URL）
LIVE_CONFIG_FILE = os.path.join(STATE_DIR, '.live_config.json')
# 容器部署通过 docker-compose 把 NAS iptv 目录只读挂载到 /iptv；直跑 NAS 进程时兼容原宿主机路径。
LIVE_CONFIG_DEFAULT_PATH = ('/iptv/jsitv.m3u' if os.path.isfile('/iptv/jsitv.m3u')
                            else '/volume1/docker/network/www/default/iptv/jsitv.m3u')
LIVE_CONFIG_DEFAULTS = {
    'source': ENV.get('LIVE_SOURCE', 'jellyfin').strip().lower(),
    'm3uPath': ENV.get('LIVE_M3U_PATH', LIVE_CONFIG_DEFAULT_PATH).strip(),
    'm3uUrl': ENV.get('LIVE_M3U_URL', '').strip(),
    'm3uUseUrl': ENV.get('LIVE_M3U_USE_URL', '').strip().lower() in ('1', 'true', 'yes'),
    'hlsMode': ENV.get('LIVE_HLS_MODE', 'copy').strip().lower(),
    'hlsQuality': ENV.get('LIVE_HLS_QUALITY', 'high').strip().lower(),
    'hlsMaxSessions': max(1, min(12, int(ENV.get('LIVE_HLS_MAX_SESSIONS', '4') or 4))),
}
LIVE_CONFIG_CACHE = {'mtime': -1.0, 'cfg': dict(LIVE_CONFIG_DEFAULTS)}
LIVE_M3U_CACHE = {'ts': 0.0, 'key': '', 'channels': []}
# 网页直播 HLS：每路播放一个常驻 ffmpeg 输出 TS 分片，播放列表与分片均走签名鉴权
LIVE_HLS_DIR = os.path.join(STATE_DIR, '.livehls')
LIVE_HLS_MAX_SESSIONS = int(LIVE_CONFIG_DEFAULTS['hlsMaxSessions'] or 4)
LIVE_HLS_SESSION_TTL = 60.0     # 无刷新超过该秒数即回收（正常 hls.js 每 2~4s 拉一次 m3u8）
LIVE_HLS_SESSIONS = {}
LIVE_HLS_LOCK = threading.RLock()


def live_playlist_dirs():
    """允许 Web 配置读取的本地 m3u 目录白名单，防止任意文件读取。"""
    dirs = []
    for raw in ENV.get('LIVE_PLAYLIST_DIRS', '').split(','):
        if raw.strip():
            dirs.append(os.path.realpath(raw.strip()))
    for d in ('/iptv',
              '/volume1/docker/network/www/default/iptv',
              '/volume1/docker/nginx/html/default/iptv',
              os.path.join(STATE_DIR, 'iptv'), STATE_DIR):
        dirs.append(os.path.realpath(d))
    out = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def validate_live_playlist_path(raw):
    """校验本地 m3u 路径：扩展名 + 白名单目录 + 真实存在。"""
    p = str(raw or '').strip()
    if not p or '\x00' in p or any(c in p for c in '\r\n'):
        return False, '', '请填写有效的 m3u 文件路径'
    if os.path.splitext(p)[1].lower() not in ('.m3u', '.m3u8'):
        return False, '', '仅支持 .m3u / .m3u8  playlist 文件'
    real = os.path.realpath(p)
    for d in live_playlist_dirs():
        try:
            if os.path.commonpath([real, d]) == d:
                break
        except ValueError:
            continue
    else:
        return False, '', '路径不在允许目录内：%s' % ', '.join(live_playlist_dirs())
    if not os.path.isfile(real):
        return False, '', 'm3u 文件不存在：%s' % p
    return True, real, ''


def validate_live_playlist_url(raw):
    """校验远程 m3u URL：仅 http/https，禁止凭据与云元数据地址。"""
    u = str(raw or '').strip()
    try:
        p = urllib.parse.urlparse(u)
    except Exception:
        return False, '', 'URL 格式无效'
    if p.scheme.lower() not in ('http', 'https') or not p.hostname:
        return False, '', '仅支持 http/https 的 m3u 地址'
    if p.username or p.password:
        return False, '', 'URL 中不允许携带账号密码'
    if p.hostname in ('169.254.169.254', 'metadata.google.internal'):
        return False, '', '不允许访问元数据地址'
    return True, u, ''


def load_live_config():
    """读取直播源配置（按 mtime 缓存，Web 保存后立即生效，无需重启）。"""
    try:
        mtime = os.path.getmtime(LIVE_CONFIG_FILE)
    except OSError:
        with LIVE_LOCK:
            return dict(LIVE_CONFIG_CACHE['cfg'])
    with LIVE_LOCK:
        if LIVE_CONFIG_CACHE['mtime'] == mtime:
            return dict(LIVE_CONFIG_CACHE['cfg'])
    try:
        with open(LIVE_CONFIG_FILE, encoding='utf-8') as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    cfg = dict(LIVE_CONFIG_DEFAULTS)
    if isinstance(raw, dict):
        for k in ('source', 'm3uPath', 'm3uUrl'):
            if k in raw:
                cfg[k] = str(raw.get(k) or '').strip()
        if 'm3uUseUrl' in raw:
            cfg['m3uUseUrl'] = bool(raw.get('m3uUseUrl'))
        if 'hlsMode' in raw:
            cfg['hlsMode'] = str(raw.get('hlsMode') or 'copy').strip().lower()
        if 'hlsQuality' in raw:
            cfg['hlsQuality'] = str(raw.get('hlsQuality') or 'high').strip().lower()
    if cfg['source'] not in ('jellyfin', 'm3u'):
        cfg['source'] = 'jellyfin'
    if cfg['hlsMode'] not in ('copy', 'transcode'):
        cfg['hlsMode'] = 'copy'
    if cfg['hlsQuality'] not in ('high', 'mid', 'low'):
        cfg['hlsQuality'] = 'high'
    with LIVE_LOCK:
        LIVE_CONFIG_CACHE.update({'mtime': mtime, 'cfg': dict(cfg)})
    return cfg


def save_live_config(cfg):
    with LIVE_LOCK:
        _atomic_write_json(LIVE_CONFIG_FILE, cfg)
        LIVE_CONFIG_CACHE.update({'mtime': os.path.getmtime(LIVE_CONFIG_FILE),
                                  'cfg': dict(cfg)})
        LIVE_CHANNEL_CACHE.update({'ts': 0.0, 'server': '', 'channels': []})
        LIVE_M3U_CACHE.update({'ts': 0.0, 'key': '', 'channels': []})
        LIVE_SOURCE_CACHE.clear()


def public_live_config():
    cfg = load_live_config()
    return {
        'source': cfg['source'],
        'm3uPath': cfg['m3uPath'],
        'm3uUrl': cfg['m3uUrl'],
        'm3uUseUrl': cfg['m3uUseUrl'],
        'hlsMode': cfg['hlsMode'],
        'hlsQuality': cfg['hlsQuality'],
        'hlsMaxSessions': LIVE_HLS_MAX_SESSIONS,
        'defaultPath': LIVE_CONFIG_DEFAULT_PATH,
        'allowedDirs': live_playlist_dirs(),
    }


def parse_m3u(text, base_url=''):
    """解析 m3u/m3u8 频道清单，返回规范化频道对象（ID 命名空间 m3u- 隔离 Jellyfin）。"""
    out = []
    seen = set()
    pending = None
    last_group = ''
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#EXTINF:'):
            rest = line[len('#EXTINF:'):]
            attrs, name = rest.rsplit(',', 1) if ',' in rest else (rest, '')
            name = name.strip()
            kv = dict(re.findall(r'([A-Za-z0-9_-]+)="([^"]*)"', attrs))
            name = name or str(kv.get('tvg-name') or kv.get('tvg-id') or '').strip()
            pending = {'name': name, 'group': str(kv.get('group-title') or last_group or '').strip(),
                       'logo': str(kv.get('tvg-logo') or '').strip(),
                       'number': str(kv.get('tvg-id') or '').strip()}
        elif line.startswith('#EXTGRP:'):
            last_group = line[len('#EXTGRP:'):].strip()
            if pending:
                pending['group'] = pending['group'] or last_group
        elif line.startswith('#'):
            continue
        else:
            if pending and re.match(r'^https?://', line, re.I):
                name = pending['name']
                if name and name not in seen:
                    seen.add(name)
                    logo = pending['logo']
                    if logo and base_url and not re.match(r'^https?://', logo, re.I):
                        logo = urllib.parse.urljoin(base_url, logo)
                    cid = 'm3u-' + hashlib.sha256((name + '|' + line).encode('utf-8')).hexdigest()[:12]
                    out.append({
                        'id': cid, 'name': name, 'number': pending['number'],
                        'group': pending['group'] or _live_group(name),
                        'server': 'm3u', 'logo': logo, 'url': line,
                        'type': 'TvChannel', 'live': True,
                    })
            pending = None
    return out


def read_m3u_source(refresh=False):
    """按当前配置读取 m3u 清单：本地文件或 HTTP URL，缓存 5 分钟。"""
    cfg = load_live_config()
    use_url = bool(cfg['m3uUseUrl'])
    key = ('url', cfg['m3uUrl']) if use_url else ('file', cfg['m3uPath'])
    now = time.time()
    if not refresh:
        with LIVE_LOCK:
            c = LIVE_M3U_CACHE
            if c['channels'] and c['key'] == key and now - float(c['ts'] or 0) < LIVE_CHANNEL_TTL:
                return list(c['channels']), key
    if use_url:
        ok, url, err = validate_live_playlist_url(cfg['m3uUrl'])
        if not ok:
            raise VoiceCastError(400, err, 'bad_live_playlist')
        req = urllib.request.Request(url, headers={'User-Agent': 'home-cast-gateway'})
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as r:
            text = r.read(4 * 1024 * 1024).decode('utf-8-sig', 'replace')
        base_url = url
    else:
        ok, path, err = validate_live_playlist_path(cfg['m3uPath'])
        if not ok:
            raise VoiceCastError(400, err, 'bad_live_playlist')
        with open(path, encoding='utf-8-sig', errors='replace') as f:
            text = f.read(4 * 1024 * 1024)
        base_url = ''
    channels = parse_m3u(text, base_url)
    channels.sort(key=lambda x: (x['group'], x['name']))
    with LIVE_LOCK:
        LIVE_M3U_CACHE.update({'ts': now, 'key': key, 'channels': channels})
    return list(channels), key


def live_m3u_by_id(channel_id):
    """按 ID 在当前 m3u 频道池里查找频道（刷新缓存以兼容清单更新）。"""
    try:
        channels, _ = read_m3u_source()
    except Exception:
        channels = []
    return next((c for c in channels if c['id'] == channel_id), None)


def build_live_hls_ffmpeg_cmd(url, mode, quality, playlist_path, seg_tmpl):
    """直播实时流 → HLS（TS 分片）：copy 零转码或 QSV H264/AAC 转码（纯函数便于单测）。"""
    mode = 'transcode' if str(mode or 'copy').lower() in ('transcode', 'h264', 'aac') else 'copy'
    q = str(quality or 'high').lower()
    hw = [] if mode == 'copy' else ['-hwaccel', 'qsv', '-hwaccel_output_format', 'qsv']
    cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error'] + hw + [
        '-fflags', 'nobuffer', '-rw_timeout', '15000000', '-i', str(url),
        '-map', '0:v:0', '-map', '0:a:0?',
    ]
    if mode == 'copy':
        cmd += ['-c', 'copy']
    else:
        scale = {'high': 'scale_qsv=format=nv12',
                 'mid': 'scale_qsv=w=1280:h=720:format=nv12',
                 'low': 'scale_qsv=w=854:h=480:format=nv12'}.get(q, 'scale_qsv=format=nv12')
        gq = {'high': '23', 'mid': '25', 'low': '27'}.get(q, '23')
        cmd += ['-vf', scale, '-c:v', 'h264_qsv', '-preset', 'veryfast', '-global_quality', gq,
                '-c:a', 'aac', '-b:a', '128k', '-ac', '2']
    cmd += ['-f', 'hls', '-hls_time', '2', '-hls_list_size', '6',
            '-hls_flags', 'delete_segments+append_list+program_date_time',
            '-hls_segment_filename', seg_tmpl, playlist_path]
    return cmd


def stop_live_hls_session(sid):
    """停止单路 HLS 会话并清理分片目录，释放上游拉流连接。"""
    with LIVE_HLS_LOCK:
        sess = LIVE_HLS_SESSIONS.pop(str(sid or ''), None)
    if not sess:
        return False
    proc = sess.get('proc')
    if proc is not None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        shutil.rmtree(sess['dir'], ignore_errors=True)
    except Exception:
        pass
    return True


def start_live_hls_session(channel_id, sid, mode, quality, url, cli=''):
    """启动/复用一路网页直播 HLS 会话；等待首个分片写出后返回。"""
    sid = str(sid or '')
    if not re.match(r'^[A-Za-z0-9_-]{4,64}$', sid):
        raise VoiceCastError(400, '无效的播放会话 ID', 'bad_request')
    mode = 'transcode' if str(mode or 'copy').lower() in ('transcode', 'h264', 'aac') else 'copy'
    quality = str(quality or 'high').lower()
    if quality not in ('high', 'mid', 'low'):
        quality = 'high'
    now = time.time()
    with LIVE_HLS_LOCK:
        hit = LIVE_HLS_SESSIONS.get(sid)
        if (hit and hit['channelId'] == channel_id and hit['mode'] == mode
                and hit['quality'] == quality and hit['url'] == url):
            hit['last'] = now
            return hit
        if hit:
            stop_live_hls_session(sid)
        alive = [s for s in LIVE_HLS_SESSIONS.values()
                 if s.get('proc') is None or s['proc'].poll() is None]
        if len(alive) >= LIVE_HLS_MAX_SESSIONS:
            raise VoiceCastError(429, '网页直播并发已达上限（%d 路），请关闭其他播放页面' % LIVE_HLS_MAX_SESSIONS,
                                 'hls_busy')
        sdir = os.path.join(LIVE_HLS_DIR, sid)
        try:
            os.makedirs(sdir, exist_ok=True)
            # 清理旧分片，避免复用 sid 时混入上一次的片段
            for fn in os.listdir(sdir):
                try:
                    os.remove(os.path.join(sdir, fn))
                except OSError:
                    pass
            pl = os.path.join(sdir, 'index.m3u8')
            seg = os.path.join(sdir, 'seg%d.ts')
            cmd = build_live_hls_ffmpeg_cmd(url, mode, quality, pl, seg)
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except Exception as e:
            raise VoiceCastError(500, '启动直播失败: %s' % e, 'hls_failed')

        def _drain():
            try:
                for _ in proc.stderr:
                    pass
            except Exception:
                pass

        threading.Thread(target=_drain, daemon=True).start()
        sess = {'sid': sid, 'channelId': channel_id, 'mode': mode, 'quality': quality,
                'url': url, 'cli': cli, 'dir': sdir, 'playlist': pl,
                'proc': proc, 'ts': now, 'last': now}
        LIVE_HLS_SESSIONS[sid] = sess
    deadline = time.time() + 12.0
    while time.time() < deadline:
        with LIVE_HLS_LOCK:
            if LIVE_HLS_SESSIONS.get(sid) is not sess:
                raise VoiceCastError(500, '直播会话已结束', 'hls_failed')
            sess['last'] = time.time()
        try:
            with open(sess['playlist'], encoding='utf-8', errors='replace') as f:
                txt = f.read()
            if any(l.strip().endswith('.ts') for l in txt.splitlines()
                   if l.strip() and not l.startswith('#')):
                return sess
        except OSError:
            pass
        if proc.poll() is not None:
            stop_live_hls_session(sid)
            raise VoiceCastError(502, '直播拉流失败，请检查频道源或切换转码档位', 'hls_failed')
        time.sleep(0.25)
    stop_live_hls_session(sid)
    raise VoiceCastError(504, '直播首帧超时', 'hls_timeout')


def _live_hls_reaper():
    while True:
        time.sleep(15.0)
        now = time.time()
        with LIVE_HLS_LOCK:
            stale = [k for k, s in LIVE_HLS_SESSIONS.items()
                     if now - float(s.get('last') or 0) > LIVE_HLS_SESSION_TTL]
        for sid in stale:
            stop_live_hls_session(sid)


threading.Thread(target=_live_hls_reaper, daemon=True).start()


def _live_group(name):
    """按频道名推断分组，供前端分组展示（Jellyfin TvChannel 无 group-title 字段）。"""
    n = str(name or '')
    up = n.upper()
    if '4K' in up:
        return '4K'
    if up.startswith('CCTV'):
        return '央视'
    if 'CGTN' in up:
        return 'CGTN'
    if any(k in n for k in ('江苏', '南京', '无锡', '苏州', '扬州', '常州', '徐州', '南通')):
        return '江苏本地'
    if '卫视' in n:
        return '卫视'
    if any(k in n for k in ('睛彩', '天元', '梨园', '武术', '文物', '法治', '都市',
                            '生活时尚', '东方财经', '中国天气', '卡酷', '剧场', '国际')):
        return '特色'
    return '其他'


def live_channels(server=None, refresh=False):
    """按当前直播源返回规范化频道列表：m3u 清单或 Jellyfin LiveTV（缓存 5 分钟）。"""
    cfg = load_live_config()
    if cfg['source'] == 'm3u':
        try:
            channels, _key = read_m3u_source(refresh=refresh)
            return channels
        except Exception as e:
            sys.stderr.write('m3u channels fetch failed: %s\n' % e)
            with LIVE_LOCK:
                return list(LIVE_M3U_CACHE['channels'])
    return _jellyfin_live_channels(server, refresh=refresh)


def _jellyfin_live_channels(server=None, refresh=False):
    """从 Jellyfin 上游拉 LiveTV/Channels，返回规范化频道列表（缓存 5 分钟）。"""
    up = resolve_upstream(server)
    if not up.is_jellyfin:
        return []
    now = time.time()
    with LIVE_LOCK:
        c = LIVE_CHANNEL_CACHE
        if (not refresh and c['channels'] and c['server'] == up.code
                and now - float(c['ts'] or 0) < LIVE_CHANNEL_TTL):
            return list(c['channels'])
    try:
        data = upstream_json('/LiveTV/Channels', timeout=12.0, server=up.code)
    except Exception as e:
        sys.stderr.write('live channels fetch failed: %s\n' % e)
        with LIVE_LOCK:
            return list(LIVE_CHANNEL_CACHE['channels']) if LIVE_CHANNEL_CACHE['server'] == up.code else []
    out = []
    for it in (data or {}).get('Items') or []:
        if it.get('Type') != 'TvChannel':
            continue
        cid = str(it.get('Id') or '')
        if not re.match(r'^[A-Za-z0-9_-]+$', cid):
            continue
        name = str(it.get('Name') or '').strip()
        if not name:
            continue
        has_logo = bool((it.get('ImageTags') or {}).get('Primary'))
        out.append({
            'id': cid,
            'name': name,
            'number': str(it.get('ChannelNumber') or ''),
            'group': _live_group(name),
            'server': up.code,
            'logo': ('/Items/%s/Images/Primary?server=%s'
                     % (cid, urllib.parse.quote(up.code))) if has_logo else '',
            'type': 'TvChannel',
            'live': True,
        })
    out.sort(key=lambda x: (x['group'], x['name']))
    with LIVE_LOCK:
        LIVE_CHANNEL_CACHE.update({'ts': now, 'server': up.code, 'channels': out})
    return list(out)


def live_channel_source(channel_id, server=None, refresh=False):
    """取频道实际单播源：m3u 清单直取 URL，Jellyfin 走 PlaybackInfo。"""
    cid = str(channel_id or '').strip()
    if not re.match(r'^[A-Za-z0-9_-]+$', cid):
        raise VoiceCastError(400, '频道 ID 无效', 'bad_request')
    cfg = load_live_config()
    if cfg['source'] == 'm3u' or cid.startswith('m3u-'):
        if refresh:
            channels, _ = read_m3u_source(refresh=True)
            hit = next((c for c in channels if c['id'] == cid), None)
        else:
            hit = live_m3u_by_id(cid)
        if not hit:
            raise VoiceCastError(404, '频道不在当前 m3u 清单中', 'channel_not_found')
        return {'channelId': cid, 'mediaSourceId': '', 'path': hit.get('url') or '',
                'playSessionId': '', 'requiresClosing': False, 'server': 'm3u'}
    return _jellyfin_channel_source(cid, server=server, refresh=refresh)


def _jellyfin_channel_source(channel_id, server=None, refresh=False):
    """取频道实际单播源（PlaybackInfo.MediaSources[0].Path）与 mediaSourceId。"""
    cid = str(channel_id or '').strip()
    up = resolve_upstream(server)
    if not up.is_jellyfin:
        raise VoiceCastError(400, '当前上游不支持直播', 'live_unsupported')
    key = (up.code, cid)
    if not refresh:
        with LIVE_LOCK:
            hit = LIVE_SOURCE_CACHE.get(key)
        if hit and time.time() - float(hit[0] or 0) < LIVE_SOURCE_TTL:
            return dict(hit[1])
    try:
        pi = upstream_json('/Items/%s/PlaybackInfo' % cid, timeout=12.0, server=up.code)
    except Exception as e:
        raise VoiceCastError(502, '获取直播源失败: %s' % e, 'live_source_failed')
    if isinstance(pi, dict) and 'Items' in pi and 'MediaSources' not in pi:
        pi = (pi.get('Items') or [{}])[0]
    sources = (pi or {}).get('MediaSources') or []
    src = next((s for s in sources if s.get('Path')), None)
    if not src:
        raise VoiceCastError(404, '频道无可用直播源', 'no_live_source')
    path = str(src.get('Path') or '').strip()
    u = urllib.parse.urlparse(path)
    if u.scheme not in ('http', 'https') or not u.hostname:
        raise VoiceCastError(502, '直播源地址无效', 'bad_live_source')
    info = {
        'channelId': cid,
        'mediaSourceId': str(src.get('Id') or ''),
        'path': path,
        'playSessionId': str((pi or {}).get('PlaySessionId') or ''),
        'requiresClosing': bool(src.get('RequiresClosing')),
        'server': up.code,
    }
    with LIVE_LOCK:
        LIVE_SOURCE_CACHE[key] = (time.time(), info)
    return dict(info)


def live_close_stream(info):
    """若上游打开了 Jellyfin live stream，停播时调 /LiveStreams/Close 释放调谐器。"""
    if not isinstance(info, dict) or not info.get('liveStreamId'):
        return False
    try:
        q = urllib.parse.urlencode({'liveStreamId': str(info['liveStreamId'])})
        upstream_request('/LiveStreams/Close?' + q, 'POST', server=info.get('server'))
        return True
    except Exception as e:
        sys.stderr.write('live close stream failed: %s\n' % e)
        return False


def live_stop_channel(channel_id):
    """停播/换台时终止该频道在本机的所有直播流会话，释放 udpxy 连接。"""
    cid = str(channel_id or '')
    stopped = 0
    with LIVE_LOCK:
        for key, sess in list(LIVE_SESSIONS.items()):
            if key[1] == cid:
                sess['stopped'] = True
                proc = sess.get('proc')
                if proc is not None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                stopped += 1
    with LIVE_HLS_LOCK:
        for sid, sess in list(LIVE_HLS_SESSIONS.items()):
            if sess.get('channelId') == cid:
                stop_live_hls_session(sid)
    return stopped


def build_live_ffmpeg_cmd(url, opts):
    """直播实时流转 H264 + AAC MPEG-TS（无字幕/无 seek，低延迟，纯函数便于单测）。"""
    opts = normalize_cast_options(opts)
    quality = opts.get('quality') if opts.get('mode') in ('high', 'mid', 'low') else 'high'
    scale = {'high': 'scale_qsv=format=nv12',
             'mid': 'scale_qsv=w=1280:h=720:format=nv12',
             'low': 'scale_qsv=w=854:h=480:format=nv12'}.get(quality, 'scale_qsv=format=nv12')
    gq = {'high': '23', 'mid': '25', 'low': '27'}.get(quality, '23')
    return [
        FFMPEG, '-hide_banner', '-loglevel', 'error',
        '-hwaccel', 'qsv', '-hwaccel_output_format', 'qsv',
        '-fflags', 'nobuffer', '-rw_timeout', '15000000',
        '-i', str(url),
        '-map', '0:v:0', '-map', '0:a:0?',
        '-vf', scale,
        '-c:v', 'h264_qsv', '-preset', 'veryfast', '-global_quality', gq,
        '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
        '-f', 'mpegts', 'pipe:1',
    ]


def live_stream_url(base, channel_id, transcode=False, quality='high', server=''):
    """生成电视直连 NAS 的直播流地址（带签名）；直播不做进度/seek。"""
    base = (base or DLNA_STREAM_BASE).strip().rstrip('/')
    cid = urllib.parse.quote(str(channel_id), safe='')
    if transcode:
        path = '/live/%s/transcode.ts' % cid
        extra = 'quality=%s' % urllib.parse.quote(str(quality or 'high'))
    else:
        path = '/live/%s/stream.ts' % cid
        extra = ''
    if server:
        extra = (extra + '&' if extra else '') + 'server=' + urllib.parse.quote(str(server))
    return signed_stream_url(base, path, extra)


def dlna_send_live_play(ctrl, svc, channel, stream_url):
    """向渲染器下发直播频道 SetAVTransportURI + Play。"""
    ctrl = str(ctrl or '')
    svc = str(svc or _DLNA_AVT_SVC)
    title = str((channel or {}).get('name') or '电视直播')
    proto = 'http-get:*:video/mpeg:DLNA.ORG_PN=MPEG_TS_HD_NA;DLNA.ORG_OP=01;DLNA.ORG_CI=0'
    meta = (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        '<dc:title>%s</dc:title>'
        '<upnp:class>object.item.videoItem</upnp:class>'
        '<res protocolInfo="%s">%s</res>'
        '</item></DIDL-Lite>'
    ) % (xml_escape('直播 · ' + title), proto, xml_escape(stream_url))
    set_args = (
        '<InstanceID>0</InstanceID>'
        '<CurrentURI>%s</CurrentURI>'
        '<CurrentURIMetaData>%s</CurrentURIMetaData>'
    ) % (xml_escape(stream_url), xml_escape(meta))
    soap_call(ctrl, svc, 'SetAVTransportURI', set_args)
    soap_call(ctrl, svc, 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>')
    return {'url': stream_url, 'title': title}


_DLNA_AVT_SVC = 'urn:schemas-upnp-org:service:AVTransport:1'


def dlna_send_play(ctrl, svc, item, start=0, transcode=True, fallback_title='', opts=None, base=None):
    """向指定渲染器下发 SetAVTransportURI + Play；Web 端设置与语音共用同一条投屏链路。

    opts 来自 normalize_cast_options()（Web 端统一设置）；语音/音响推送无设置入口时由
    transcode 参数派生默认档位，行为与历史一致。
    """
    ctrl = str(ctrl or '')
    svc = str(svc or _DLNA_AVT_SVC)
    opts = normalize_cast_options(opts if opts is not None else {'transcode': transcode})
    transcode = bool(opts['transcode'])
    base = (base or DLNA_STREAM_BASE).strip().rstrip('/')
    qitem = urllib.parse.quote(str(item), safe='')
    try:
        start = max(0, int(float(start or 0)))
    except Exception:
        start = 0
    if transcode:
        stream_url = signed_stream_url(base, '/dlna/%s' % qitem, cast_stream_query(opts, start))
        proto = 'http-get:*:video/mpeg:DLNA.ORG_PN=MPEG_TS_HD_NA;DLNA.ORG_OP=01;DLNA.ORG_CI=0'
    else:
        stream_url = signed_stream_url(base, '/videos/%s/stream.mp4' % qitem)
        proto = 'http-get:*:video/x-matroska:DLNA.ORG_OP=01;DLNA.ORG_CI=0'
    path, name = None, None
    try:
        path, name = item_file_path(item)
    except Exception as e:
        sys.stderr.write('dlna_send_play item path %s failed: %s\n' % (item, e))
    title = name or fallback_title or str(item) or '视频'
    meta = (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        '<dc:title>%s</dc:title>'
        '<upnp:class>object.item.videoItem</upnp:class>'
        '<res protocolInfo="%s">%s</res>'
        '</item></DIDL-Lite>'
    ) % (xml_escape(title), proto, xml_escape(stream_url))
    # 仅当需要烧录字幕时预抽指定字幕轨，再让电视握手（与页面弹窗预抽同一机制，幂等）
    sub_key = subtitle_track_key(opts)
    if cast_subtitle_required(opts) and path and os.path.isfile(path):
        try:
            start_subtitle_job(item, path, sub_key)
        except Exception as e:
            sys.stderr.write('subtitle prewarm %s failed: %s\n' % (item, e))
    if not transcode:
        # 先登记「即将有原画直推过来」，电视可能在 remember_cast_context 之前就发 GET
        try:
            dhost = urllib.parse.urlparse(ctrl).hostname or ''
            if dhost:
                tnow = time.time()
                with _DIRECT_LOCK:
                    for k in [k for k, v in _DIRECT_PENDING.items() if tnow - float(v or 0) > 300]:
                        _DIRECT_PENDING.pop(k, None)
                    _DIRECT_PENDING[(dhost, str(item))] = tnow
        except Exception as e:
            sys.stderr.write('direct pending register %s failed: %s\n' % (item, e))
    set_args = (
        '<InstanceID>0</InstanceID>'
        '<CurrentURI>%s</CurrentURI>'
        '<CurrentURIMetaData>%s</CurrentURIMetaData>'
    ) % (xml_escape(stream_url), xml_escape(meta))
    soap_call(ctrl, svc, 'SetAVTransportURI', set_args)
    soap_call(ctrl, svc, 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>')
    return {
        'url': stream_url,
        'title': title,
        'transcode': transcode,
        'subtitle': (subtitle_state(item, sub_key)
                     if cast_subtitle_required(opts) else 'off'),
        'options': opts,
        'base': base,
    }


# ---------------- 自动下一集（DLNA 整集播完后自动续投） ----------------

def _episode_display(series_name, season, episode, ep_name, fallback=''):
    label = str(series_name or fallback or '').strip()
    if season and not _SEASON_Q_RE.search(label):
        label = ('%s 第 %d 季' % (label, season)).strip()
    name_disp = _clean_ep_display_name(ep_name)
    if episode:
        return '《%s》第 %d 集%s' % (label, episode, ('「%s」' % name_disp) if name_disp else '')
    return '《%s》%s' % (label, ('「%s」' % name_disp) if name_disp else '')


def next_episode_after(item_id):
    """当前分集的下一集：同名多季合并后按（季, 集）排序取紧随其后的一集。

    支持同名多季拆成多个 Series（如「现在就出发」S1..S4 = 2223/2224/2222/2483）；
    电影或已是最后一集返回 None。只读上游查询，不改任何数据。
    """
    item_id = str(item_id or '')
    if not item_id:
        return None
    if not USER_ID:
        try:
            ensure_token()
        except Exception as e:
            sys.stderr.write('auto-next login failed: %s\n' % e)
            return None
    try:
        cur = upstream_json('/Users/%s/Items/%s' % (
            urllib.parse.quote(str(USER_ID), safe=''),
            urllib.parse.quote(item_id, safe='')), timeout=8.0)
    except Exception as e:
        sys.stderr.write('auto-next detail %s failed: %s\n' % (item_id, e))
        return None
    series_id = str(cur.get('SeriesId') or '')
    if not series_id and '-episode-' in item_id:
        series_id = item_id.split('-episode-', 1)[0]
    if str(cur.get('Type') or '') != 'Episode' and not series_id:
        return None
    if not series_id:
        return None

    def _fetch_group(sid, order):
        try:
            er = upstream_json('/Shows/%s/Episodes?%s' % (
                urllib.parse.quote(str(sid), safe=''),
                urllib.parse.urlencode({'UserId': str(USER_ID)})), timeout=12.0)
        except Exception as e:
            sys.stderr.write('auto-next episodes %s failed: %s\n' % (sid, e))
            return []
        out = []
        for ep in er.get('Items') or []:
            ep['_seriesOrder'] = order
            ep['_seriesId'] = str(sid)
            out.append(ep)
        return out

    base_eps = _fetch_group(series_id, 0)
    if not base_eps:
        return None
    display_series = str(base_eps[0].get('SeriesName') or cur.get('SeriesName') or '').strip()
    qkey = _title_key(display_series or cur.get('Name') or '')
    search_term = re.sub(r'第\s*[0-9零〇一二两三四五六七八九十百]+\s*季', '', display_series).strip()
    search_term = search_term or display_series
    groups = [(series_id, base_eps)]
    if qkey and search_term:
        try:
            sr = upstream_json('/Users/%s/Items?%s' % (
                urllib.parse.quote(str(USER_ID), safe=''),
                urllib.parse.urlencode({
                    'SearchTerm': search_term, 'Recursive': 'true',
                    'IncludeItemTypes': 'Series', 'Limit': '12',
                })), timeout=10.0)
            for sit in sr.get('Items') or []:
                if str(sit.get('Type') or '') != 'Series':
                    continue
                sid = str(sit.get('Id') or '')
                if not sid or sid == series_id or any(sid == g[0] for g in groups):
                    continue
                if _title_key(sit.get('Name')) != qkey:
                    continue
                groups.append((sid, _fetch_group(sid, len(groups))))
                if len(groups) >= 8:
                    break
        except Exception as e:
            sys.stderr.write('auto-next sibling series failed: %s\n' % e)
    all_eps, seen = [], set()
    for _sid, eps in groups:
        for ep in eps:
            eid = str(ep.get('Id') or '')
            if not eid or eid in seen:
                continue
            seen.add(eid)
            all_eps.append(ep)
    all_eps.sort(key=_episode_sort_key)
    idx = next((i for i, e in enumerate(all_eps) if str(e.get('Id')) == item_id), -1)
    if idx < 0 or idx + 1 >= len(all_eps):
        return None
    nxt = all_eps[idx + 1]
    s_no, e_no = _episode_numbers(nxt)
    ep_name = str(nxt.get('Name') or '').strip()
    s_name = str(nxt.get('SeriesName') or display_series or '').strip()
    return {
        'itemId': str(nxt.get('Id')),
        'title': ep_name or s_name,
        'seriesName': s_name,
        'season': s_no,
        'episode': e_no,
        'episodeName': ep_name,
        'display': _episode_display(s_name, s_no, e_no, ep_name),
        'duration': int(int(nxt.get('RunTimeTicks') or 0) // 10000000),
    }


def auto_next_remaining_delay(sess, pos):
    """整集数据已输出完后的等待秒数：未播完的缓冲时长 + 少量起播延迟。

    转码流按实时输出，剩余时长封顶 300s 防止异常；
    原画直推下载可能远快于播放，剩余时长就是真实待播时长，不封顶。
    """
    dur = float((sess or {}).get('duration') or 0)
    remain = max(0.0, dur - float(pos or 0)) if dur > 0 else 0.0
    extra = max(0.5, _AUTO_NEXT_DELAY)
    if (sess or {}).get('kind') == 'direct':
        return remain + extra
    return min(remain, 300.0) + extra


def _auto_next_aborted(item, sess, ctx_snapshot):
    """等待续投期间检查是否应放弃：返回原因字符串（空串=仍有效）。"""
    if sess.get('stopped'):
        return 'stopped'
    cur = get_cast_context(item)
    if not cur or float(cur.get('ts') or 0) != float(ctx_snapshot.get('ts') or 0):
        return 'context'
    if (_LAST_CAST.get('item') != str(item)
            or float(_LAST_CAST.get('ts') or 0) != float(ctx_snapshot.get('ts') or 0)):
        return 'newer cast'
    return ''


def _auto_next_push(key, item, sess, ctx_snapshot, next_ep, delay):
    """后台把下一集重新投到同一电视；期间若有新投屏/用户停止则放弃，失败重试。"""
    try:
        ctrl = str(ctx_snapshot.get('controlURL') or '')
        svc = str(ctx_snapshot.get('avService') or _DLNA_AVT_SVC)
        opts = normalize_cast_options(dict(ctx_snapshot, transcode=ctx_snapshot.get('transcode', True)))
        transcode = bool(opts['transcode'])
        next_id = str(next_ep.get('itemId') or '')
        if not ctrl or not next_id:
            return
        wait = max(0.0, float(delay or 0))
        for attempt in range(4):
            end_wait = time.time() + wait
            while True:
                why = _auto_next_aborted(item, sess, ctx_snapshot)
                if why:
                    sys.stderr.write('auto-next aborted (%s) item=%s\n' % (why, item))
                    return
                left = end_wait - time.time()
                if left <= 0:
                    break
                time.sleep(min(left, 0.5))
            try:
                dlna_send_play(ctrl, svc, next_id, start=0, transcode=transcode,
                               fallback_title=next_ep.get('display') or next_ep.get('title') or '',
                               opts=opts,
                               base=str(ctx_snapshot.get('streamBase') or DLNA_STREAM_BASE))
            except Exception as e:
                sys.stderr.write('auto-next push attempt=%d %s failed: %s\n'
                                 % (attempt + 1, next_id, e))
                wait = 4.0
                continue
            # 下一集已开始，把上一集记为已看完（原画直推下载快于播放时尤其需要）
            try:
                fin_pos = float(sess.get('duration') or 0)
                if fin_pos > 0:
                    sess['position'] = fin_pos
                    progress_tick(sess, fin_pos, paused=False, force_report=True)
            except Exception as e:
                sys.stderr.write('auto-next finish report %s failed: %s\n' % (item, e))
            dur = int(next_ep.get('duration') or 0) or item_duration_seconds(next_id)
            newctx = {
                'uid': int(ctx_snapshot.get('uid') or _default_uid()),
                'display': next_ep.get('display') or next_ep.get('title') or '',
                'position': 0,
                'speaker': ctx_snapshot.get('speaker') or '',
                'device': ctx_snapshot.get('device') or '',
                'deviceName': ctx_snapshot.get('deviceName') or '',
                'room': ctx_snapshot.get('room') or '',
                'controlURL': ctrl,
                'avService': svc,
                'title': next_ep.get('title') or '',
                'episodeName': next_ep.get('episodeName') or '',
                'seriesName': next_ep.get('seriesName') or '',
                'season': next_ep.get('season') or 0,
                'episode': next_ep.get('episode') or 0,
                'duration': dur,
                'transcode': transcode,
                'mode': opts['mode'],
                'quality': opts['quality'],
                'audioTrack': opts['audioTrack'],
                'subtitleMode': opts['subtitleMode'],
                'subtitleTrack': opts['subtitleTrack'],
                'source': 'auto_next',
                'binding': ctx_snapshot.get('binding') or {},
                'fromItem': str(item),
                'streamBase': str(ctx_snapshot.get('streamBase') or DLNA_STREAM_BASE),
            }
            remember_cast_context(next_id, newctx)
            sys.stderr.write('auto-next %s -> %s (%s) transcode=%s\n'
                             % (item, next_id, next_ep.get('display') or '', transcode))
            try:
                access_log('auto-next', 'CAST', '/dlna/' + next_id, 200,
                           'from=%s dev=%s uid=%s' % (item, ctx_snapshot.get('device') or ctrl,
                                                      newctx['uid']))
            except Exception:
                pass
            return
        sys.stderr.write('auto-next giving up item=%s next=%s\n' % (item, next_id))
    finally:
        try:
            with _AUTO_NEXT_LOCK:
                _AUTO_NEXT_PENDING.pop(key, None)
        except Exception:
            pass


def maybe_auto_next(item, sess, ff_finished, pos=None):
    """DLNA 转码流收尾时调用：仅当整集被 ffmpeg 正常输出完（非用户停止/提前断开）才安排续投下一集。"""
    if not _AUTO_NEXT or not sess or not ff_finished:
        return False
    if sess.get('stopped'):
        return False
    ctx = get_cast_context(item)
    if not ctx or not ctx.get('controlURL'):
        # 无投屏上下文（直接拉流/上下文已过期）或非电视投屏：不自动下一集
        return False
    if (_LAST_CAST.get('item') != str(item)
            or float(_LAST_CAST.get('ts') or 0) != float(ctx.get('ts') or 0)):
        return False
    next_ep = next_episode_after(item)
    if not next_ep:
        return False
    if pos is None:
        pos = session_position(sess, time.time())
    delay = auto_next_remaining_delay(sess, pos)
    with _AUTO_NEXT_LOCK:
        _AUTO_NEXT_SEQ[0] += 1
        key = _AUTO_NEXT_SEQ[0]
        _AUTO_NEXT_PENDING[key] = {
            'item': str(item), 'host': str(ctx.get('device') or ''),
            'sess': sess, 'ts': time.time(),
        }
    t = threading.Thread(target=_auto_next_push,
                         args=(key, str(item), sess, dict(ctx), next_ep, delay), daemon=True)
    t.start()
    sys.stderr.write('auto-next scheduled %s -> %s in %.1fs (pos=%.1f dur=%.1f)\n' % (
        item, next_ep.get('itemId'), delay, float(pos or 0), float(sess.get('duration') or 0)))
    return True


_ITEM_PATH_CACHE = {}   # item_id -> (path, name, ts)，避免每次转码/投屏都回查上游
_VIDEO_DIMS_CACHE = {}  # (path, mtime, size) -> (width, height)


def _host_media_path(path):
    """把 Jellyfin 容器内的媒体路径映射到 NAS 宿主机路径。"""
    if not IS_JELLYFIN or not isinstance(path, str):
        return path
    for pre, host_pre in JF_PATH_MAP.items():
        if path.startswith(pre):
            return host_pre + path[len(pre):]
    return path


def item_file_path(item_id, max_age=600):
    """从上游查条目的真实文件路径（供本机 ffmpeg 直读），带短时缓存。"""
    now = time.time()
    hit = _ITEM_PATH_CACHE.get(item_id)
    if hit and now - hit[2] < max_age:
        return hit[0], hit[1]
    r = upstream_request('/Users/%s/Items/%s' % (urllib.parse.quote(USER_ID, safe=''),
                                                  urllib.parse.quote(item_id, safe='')))
    if getattr(r, 'status', getattr(r, 'code', 500)) != 200:
        return None, None
    obj = json.loads(r.read().decode('utf-8-sig', 'ignore'))
    path, name = _host_media_path(obj.get('Path')), obj.get('Name')
    if path:
        _ITEM_PATH_CACHE[item_id] = (path, name, now)
    return path, name


def subtitle_track_key(opts):
    """返回字幕轨缓存键：None=自动选轨（沿用历史 .ass 缓存），int=指定内封字幕轨序号。"""
    opts = opts or {}
    if opts.get('subtitleMode') == 'track':
        try:
            return int(opts.get('subtitleTrack') or 0)
        except Exception:
            return 0
    return None


def subtitle_cache_path(item_id, track=None):
    """按条目 id（及可选字幕轨序号）缓存抽出的内封 ASS 字幕（首次 ~18s，之后复用）。"""
    os.makedirs(SUB_CACHE, exist_ok=True)
    base = re.sub(r'[^A-Za-z0-9_-]', '', str(item_id))
    if track is None:
        return os.path.join(SUB_CACHE, '%s.ass' % base)
    return os.path.join(SUB_CACHE, '%s.t%d.ass' % (base, int(track)))


def subtitle_none_path(item_id, track=None):
    """无（可烧录）文本字幕轨的缓存标记，避免每次拉流重复尝试抽轨。"""
    return subtitle_cache_path(item_id, track) + '.none'


def probe_video_dims(path):
    """快速读源视频宽高（带缓存），用于计算 QSV 等比缩放目标。"""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime, st.st_size)
    except Exception:
        key = (path, 0, 0)
    hit = _VIDEO_DIMS_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        out = subprocess.check_output(
            [FFPROBE, '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', path],
            timeout=10)
        parts = out.decode('utf-8', 'ignore').strip().splitlines()[0].strip().split('x')
        dims = (int(parts[0]), int(parts[1]))
    except Exception:
        dims = (0, 0)
    if len(_VIDEO_DIMS_CACHE) > 256:
        _VIDEO_DIMS_CACHE.clear()
    _VIDEO_DIMS_CACHE[key] = dims
    return dims


def probe_video_height(path):
    """快速读源视频高度，用于决定是否硬件缩放。"""
    return probe_video_dims(path)[1]


def fit_dims(w, h, max_h):
    """按源宽高比缩到高度不超过 max_h 的偶数尺寸；源尺寸未知返回 None。"""
    if not w or not h or max_h <= 0:
        return None
    if h <= max_h:
        return w - (w % 2), h - (h % 2)
    ow = int(round(w * float(max_h) / h))
    ow -= ow % 2
    return max(ow, 2), int(max_h)


_SUB_LOCKS = {}
_SUB_LOCKS_GUARD = threading.Lock()
_SUB_RUNNING = set()          # 正在后台抽字幕的 itemId
_SUB_RUNNING_LOCK = threading.Lock()

# 可转成 ASS 文本烧录的字幕编码；PGS/DVD/DVB 等图形字幕无法转文本，跳过
SUB_TEXT_CODECS = ('ass', 'ssa', 'subrip', 'srt', 'mov_text', 'webvtt', 'vtt', 'text',
                   'microdvd', 'subviewer', 'mpl2', 'pjs', 'sami', 'realtext')
SUB_BITMAP_CODECS = ('hdmv_pgs_subtitle', 'dvd_subtitle', 'dvb_subtitle', 'xsub', 'dvb_teletext')


def _sub_lock(item_id, track=None):
    key = (str(item_id), track)
    with _SUB_LOCKS_GUARD:
        return _SUB_LOCKS.setdefault(key, threading.Lock())


def probe_subtitle_tracks(path):
    """列出内封字幕轨（ffprobe 只读文件头，很快）。index 为全局流序号，供 -map 0:{index} 使用。"""
    try:
        out = subprocess.check_output(
            [FFPROBE, '-v', 'error', '-select_streams', 's',
             '-show_entries',
             'stream=index,codec_name:stream_tags=language,title:stream_disposition=default,forced',
             '-of', 'json', path], timeout=30)
        data = json.loads(out.decode('utf-8', 'ignore'))
    except Exception as e:
        sys.stderr.write('subtitle probe failed: %s\n' % e)
        return []
    tracks = []
    for st in data.get('streams', []) or []:
        tags = st.get('tags') or {}
        disp = st.get('disposition') or {}
        tracks.append({
            'index': st.get('index'),
            'codec': str(st.get('codec_name') or '').lower(),
            'lang': str(tags.get('language') or '').lower(),
            'title': str(tags.get('title') or ''),
            'default': bool(disp.get('default')),
            'forced': bool(disp.get('forced')),
        })
    return tracks


def probe_audio_tracks(path):
    """列出内封音轨（ffprobe 只读文件头，track 为 0-based 音频轨序号，供 -map 0:a:N 使用）。"""
    try:
        out = subprocess.check_output(
            [FFPROBE, '-v', 'error', '-select_streams', 'a',
             '-show_entries',
             'stream=index,codec_name,channels:stream_tags=language,title:stream_disposition=default',
             '-of', 'json', path], timeout=30)
        data = json.loads(out.decode('utf-8', 'ignore'))
    except Exception as e:
        sys.stderr.write('audio probe failed: %s\n' % e)
        return []
    tracks = []
    for i, st in enumerate(data.get('streams', []) or []):
        tags = st.get('tags') or {}
        disp = st.get('disposition') or {}
        tracks.append({
            'track': i,
            'index': st.get('index'),
            'codec': str(st.get('codec_name') or '').lower(),
            'channels': st.get('channels') or 0,
            'lang': str(tags.get('language') or '').lower(),
            'title': str(tags.get('title') or ''),
            'default': bool(disp.get('default')),
        })
    return tracks


def pick_text_subtitle(tracks):
    """从字幕轨中挑一条可转文本的：优先中文（简/繁/双语），其次 ASS 样式轨，跳过 PGS 等图形字幕。"""
    best, best_score = None, -999
    for t in tracks:
        codec = t['codec']
        if codec in SUB_BITMAP_CODECS or 'pgs' in codec:
            continue
        if codec not in SUB_TEXT_CODECS:
            continue
        score = 0
        title = t['title']
        if (t['lang'] in ('chi', 'zho', 'zh', 'cmn', 'chs', 'cht')
                or any(k in title for k in ('中', '简', '繁', 'Chinese', 'CHI', 'chs', 'cht'))):
            score += 8
        if codec in ('ass', 'ssa'):
            score += 2
        if t['default']:
            score += 1
        if t['forced']:
            score -= 3
        if score > best_score:
            best, best_score = t, score
    return best


def ensure_subtitle(item_id, path, timeout=600, track=None):
    """抽取可烧录的内封文本字幕并缓存为 ASS（带锁防并发重复抽）。返回缓存路径或 None。

    track=None：自动挑中文文本字幕（历史行为）；track=int：按 Web 端所选字幕轨序号抽取。
    ASS/SSA 直接 copy；subrip 等用 `-c:s ass` 转成 ASS（PlayRes 384x288，烧录时由 libass 缩放）。
    4K 原盘（20GB+）需顺序读完整文件，首次约 2–4 分钟，故后台预抽 + UI 等待，正常路径不阻塞拉流。
    """
    ass = subtitle_cache_path(item_id, track)
    none_mark = subtitle_none_path(item_id, track)
    if os.path.isfile(ass) and os.path.getsize(ass) > 0:
        return ass
    if os.path.isfile(none_mark):
        return None
    with _sub_lock(item_id, track):
        if os.path.isfile(ass) and os.path.getsize(ass) > 0:
            return ass
        if os.path.isfile(none_mark):
            return None
        tracks = probe_subtitle_tracks(path)
        if track is not None:
            idx = int(track)
            pick = tracks[idx] if 0 <= idx < len(tracks) else None
            if pick and (pick['codec'] in SUB_BITMAP_CODECS or 'pgs' in pick['codec']
                         or pick['codec'] not in SUB_TEXT_CODECS):
                pick = None   # 选中的是图形字幕，无法转 ASS
        else:
            pick = pick_text_subtitle(tracks)
        if not pick:
            # 没有文本字幕轨（无字幕或仅 PGS/DVD 图形字幕）：写标记，后续直接跳过
            sys.stderr.write('subtitle none %s track=%s: no text track\n' % (item_id, track))
            try:
                open(none_mark, 'w').close()
            except Exception:
                pass
            return None
        tmp = ass + '.tmp.ass'   # 必须保留 .ass 后缀，否则 ffmpeg 无法推断输出封装
        try:
            os.remove(tmp)
        except Exception:
            pass
        cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error', '-y', '-i', path,
               '-map', '0:%s' % pick['index']]
        if pick['codec'] in ('ass', 'ssa'):
            cmd += ['-c:s', 'copy', tmp]
        else:
            cmd += ['-c:s', 'ass', tmp]
        ok = False
        try:
            subprocess.run(cmd, timeout=timeout, check=True)
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, ass)
                ok = True
                sys.stderr.write('subtitle ready %s: track=%s/%s %d B\n' % (
                    item_id, pick['index'], pick['codec'], os.path.getsize(ass)))
        except subprocess.TimeoutExpired:
            # 超时不写 .none：大文件只是慢，下次还可重试
            sys.stderr.write('subtitle timeout %s after %ss\n' % (item_id, timeout))
        except Exception as e:
            sys.stderr.write('subtitle extract %s failed: %s\n' % (item_id, e))
            # 格式/解码等确定性失败：标记跳过，避免每次投屏空等
            try:
                open(none_mark, 'w').close()
            except Exception:
                pass
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass
        return ass if ok else None


def subtitle_state(item_id, track=None):
    """字幕缓存状态：ready（已就绪）/ pending（后台抽取中）/ none（无文本字幕）/ idle（未开始）。"""
    ass = subtitle_cache_path(item_id, track)
    if os.path.isfile(ass) and os.path.getsize(ass) > 0:
        return 'ready'
    if os.path.isfile(subtitle_none_path(item_id, track)):
        return 'none'
    with _SUB_RUNNING_LOCK:
        if (str(item_id), track) in _SUB_RUNNING:
            return 'pending'
    return 'idle'


def start_subtitle_job(item_id, path, track=None):
    """后台启动字幕抽取（同一 item + 轨只跑一条）。返回当前状态 pending/ready/none。"""
    st = subtitle_state(item_id, track)
    if st != 'idle':
        return st
    key = (str(item_id), track)
    with _SUB_RUNNING_LOCK:
        if key in _SUB_RUNNING:
            return 'pending'
        _SUB_RUNNING.add(key)

    def work():
        try:
            ensure_subtitle(item_id, path, track=track)
        finally:
            with _SUB_RUNNING_LOCK:
                _SUB_RUNNING.discard(key)

    threading.Thread(target=work, daemon=True).start()
    return 'pending'


def _servers_env_updates(servers, default_code):
    """序列化 UPSTREAM_SERVERS 并同步默认上游的旧兼容字段（密钥只落 .env）。"""
    entries = [{
        'code': u.code, 'protocol': u.protocol, 'url': u.base,
        'username': u.username,
        'password': u.password if u.protocol == 'ugreen' else '',
        'apiKey': u.api_key if u.is_jellyfin else '',
        'userId': u.user_id,
    } for u in servers.values()]
    updates = {
        'UPSTREAM_SERVERS': json.dumps(entries, ensure_ascii=False, separators=(',', ':')),
        'UPSTREAM_DEFAULT_CODE': default_code,
    }
    du = servers[default_code]
    if du.is_jellyfin:
        updates.update({
            'UPSTREAM_MODE': 'jellyfin',
            'JELLYFIN_BASE': du.base,
            'JELLYFIN_USERNAME': du.username,
            'JELLYFIN_API_KEY': du.api_key,
            'JELLYFIN_PASSWORD': du.password,
            'JELLYFIN_USER_ID': du.user_id,
        })
    else:
        updates.update({
            'UPSTREAM_MODE': 'ugreen',
            'UGREEN_BASE': du.base,
            'UGREEN_USER': du.username,
            'UGREEN_PASS': du.password,
        })
    return updates


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        sys.stderr.write('[%s] %s\n' % (time.strftime('%H:%M:%S'), fmt % args))

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _host(self):
        h = (self.headers.get('Host') or '').strip()
        if not re.match(r'^[A-Za-z0-9.\-:\[\]]+$', h):
            h = '127.0.0.1:%d' % PORT
        return h

    def _scheme(self, host):
        """外部访问协议：优先 X-Forwarded-Proto，其次按 HTTPS 域名白名单判断。"""
        proto = (self.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
        if proto in ('http', 'https'):
            return proto
        h = (host or '').strip().lower()
        hostname = (h.split(']')[0] + ']') if h.startswith('[') else (
            h.rsplit(':', 1)[0] if ':' in h else h)
        return 'https' if hostname in HTTPS_HOSTS else 'http'

    # ---- 鉴权 / 公网流地址 ----
    def _cli_ip(self):
        try:
            return str(self.client_address[0])
        except Exception:
            return ''

    def _cookie_auth(self):
        raw = self.headers.get('Cookie') or ''
        for part in raw.split(';'):
            k, _, v = part.strip().partition('=')
            if k == 'ugw_auth' and verify_session_token(v.strip()):
                return True
        return False

    def _api_key_ok(self):
        key = (self.headers.get('X-API-Key') or '').strip()
        return bool(VOICE_API_KEY and key and hmac.compare_digest(key, VOICE_API_KEY))

    def _req_is_external(self):
        """是否外部（公网）访问：源地址非私网，或 Host 命中公网域名（DDNS/反代场景）。"""
        if not is_private_ip(self._cli_ip()):
            return True
        host = (self.headers.get('Host') or '').strip().lower()
        if host.startswith('['):
            host = host.split(']')[0] + ']'
        elif ':' in host:
            host = host.rsplit(':', 1)[0]
        return bool(host and host in PUBLIC_HOSTS)

    def _stream_base(self, external=None, force_public=False):
        """下发给电视/外部播放器的流地址前缀：内网用 LAN base，公网访问/外部投屏用公网 base。"""
        if external is None:
            external = self._req_is_external()
        if force_public or external:
            if PUBLIC_STREAM_BASE:
                return PUBLIC_STREAM_BASE
            host = self._host()
            return '%s://%s' % (self._scheme(host), host)
        return DLNA_STREAM_BASE

    def _auth_ok(self, path, query='', allow_stream_sig=True):
        """鉴权：未启用密码时全部放行；否则放行 API Key / 登录 Cookie / 流签名或媒体令牌 st。"""
        if not auth_enabled():
            return True
        if self._api_key_ok() or self._cookie_auth():
            return True
        if allow_stream_sig and STREAM_SIGN_PATHS.match(path or ''):
            qs = urllib.parse.parse_qs(query or '')
            if verify_stream_sig(path, qs):
                return True
            st = (qs.get('st') or [''])[0]
            if st and verify_session_token(st):
                return True
        return False

    def _unauthorized(self, path='', query=''):
        if STREAM_SIGN_PATHS.match(path or ''):
            self._json({'ok': False, 'error': '播放链接已失效或签名无效', 'code': 'unauthorized'}, 401)
        else:
            self._json({'ok': False, 'error': '需要登录', 'code': 'unauthorized'}, 401)

    def _set_session_cookie(self, tok, ttl=SESSION_TTL):
        secure = self._scheme(self._host()) == 'https'
        same_site = 'Lax'
        try:
            origin = (self.headers.get('Origin') or '').strip()
            if origin:
                oh = (urllib.parse.urlparse(origin).hostname or '').lower()
                sh = (urllib.parse.urlparse(self._host()).hostname or '').lower()
                if oh and sh and oh != sh and secure:
                    same_site = 'None'
        except Exception:
            pass
        cookie = 'ugw_auth=%s; Path=/; HttpOnly; SameSite=%s; Max-Age=%d%s' % (
            tok, same_site, int(ttl), '; Secure' if secure else '')
        self.send_header('Set-Cookie', cookie)

    def _ha_login(self, data):
        """用 Home Assistant 当前登录令牌换取本服务会话 Cookie。"""
        cli = self._cli_ip()
        if not HA_AUTH_URL:
            self._json({'ok': False, 'error': '未启用 Home Assistant 鉴权', 'code': 'ha_auth_disabled'}, 404)
            return
        now = time.time()
        with _LOGIN_LOCK:
            rec = _LOGIN_FAILS.get(cli)
            if rec and now - float(rec.get('ts') or 0) > 600:
                _LOGIN_FAILS.pop(cli, None)
                rec = None
            if rec and int(rec.get('n') or 0) >= 10:
                self._json({'ok': False, 'error': '尝试过于频繁，请 10 分钟后再试', 'code': 'rate_limited'}, 429)
                return
        try:
            req = json.loads((data or b'{}').decode('utf-8'))
        except Exception:
            req = {}
        tok = str((req or {}).get('token') or '').strip()
        if not tok:
            hdr = (self.headers.get('Authorization') or '').strip()
            if hdr.lower().startswith('bearer '):
                tok = hdr[7:].strip()
        if not verify_ha_token(tok):
            with _LOGIN_LOCK:
                rec = _LOGIN_FAILS.setdefault(cli, {'n': 0, 'ts': now})
                rec['n'] = int(rec.get('n') or 0) + 1
            access_log(cli, 'POST', '/api/ha-login', 401, 'bad ha token')
            self._json({'ok': False, 'error': 'Home Assistant 鉴权失败，请重新登录 HA', 'code': 'bad_ha_token'}, 401)
            return
        with _LOGIN_LOCK:
            _LOGIN_FAILS.pop(cli, None)
        sess = make_session_token(HA_AUTH_TOKEN_TTL)
        body = json.dumps({'ok': True, 'enabled': True, 'via': 'ha'}).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self._set_session_cookie(sess, HA_AUTH_TOKEN_TTL)
        self._cors()
        self.end_headers()
        self.wfile.write(body)
        access_log(cli, 'POST', '/api/ha-login', 200, 'ok via ha')

    def _login(self, data):
        cli = self._cli_ip()
        now = time.time()
        with _LOGIN_LOCK:
            rec = _LOGIN_FAILS.get(cli)
            if rec and now - float(rec.get('ts') or 0) > 600:
                _LOGIN_FAILS.pop(cli, None)
                rec = None
            if rec and int(rec.get('n') or 0) >= 10:
                self._json({'ok': False, 'error': '尝试过于频繁，请 10 分钟后再试', 'code': 'rate_limited'}, 429)
                return
        try:
            req = json.loads((data or b'{}').decode('utf-8'))
        except Exception:
            req = {}
        if not auth_enabled():
            self._json({'ok': True, 'enabled': False})
            return
        pw = str((req or {}).get('password') or '')
        if pw and hmac.compare_digest(pw, WEB_PASSWORD):
            with _LOGIN_LOCK:
                _LOGIN_FAILS.pop(cli, None)
            tok = make_session_token()
            body = json.dumps({'ok': True, 'enabled': True}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self._set_session_cookie(tok, SESSION_TTL)
            self.send_header('Cache-Control', 'no-store')
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            access_log(cli, 'POST', '/api/login', 200, 'ok')
            return
        with _LOGIN_LOCK:
            rec = _LOGIN_FAILS.setdefault(cli, {'n': 0, 'ts': now})
            rec['n'] = int(rec.get('n') or 0) + 1
        access_log(cli, 'POST', '/api/login', 401, 'bad password')
        err = '口令登录未启用，请从 Home Assistant 打开' if (HA_AUTH_URL and not WEB_PASSWORD) else '口令错误'
        self._json({'ok': False, 'error': err, 'code': 'bad_password'}, 401)

    def _logout(self):
        body = json.dumps({'ok': True}).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Set-Cookie', 'ugw_auth=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0')
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _save_upstream(self, data):
        """页面保存上游配置：校验连通性 → 更新 .env → 当前进程自重启生效。

        支持两种请求：
          - 多服务器管理：action=add|update|delete|default，带 code/protocol/url/username/password|apiKey
          - 旧表单兼容：mode/url/username/password/apiKey（更新默认上游 profile）
        """
        if (self.headers.get('Sec-Fetch-Site') or '').strip().lower() == 'cross-site':
            self._json({'ok': False, 'error': '仅允许同源页面修改服务器配置'}, 403)
            return
        if auth_enabled() and not self._cookie_auth():
            self._json({'ok': False, 'error': '请先登录后再修改服务器配置'}, 403)
            return
        try:
            req = json.loads((data or b'{}').decode('utf-8'))
            if not isinstance(req, dict):
                raise ValueError('请求格式无效')
            env = load_env(ENV_FILE)
            servers, default_code = parse_upstream_servers(env)
            action = str(req.get('action') or '').strip().lower()

            if action in ('add', 'update', 'delete', 'default'):
                code = str(req.get('code') or '').strip()
                if not code:
                    raise ValueError('请填写服务器编码')
                if action == 'delete':
                    if code not in servers:
                        raise ValueError('服务器编码不存在：%s' % code)
                    if len(servers) <= 1:
                        raise ValueError('至少保留一台服务器')
                    del servers[code]
                    if default_code == code:
                        default_code = list(servers.keys())[0]
                    updates = _servers_env_updates(servers, default_code)
                    update_env_file(ENV_FILE, updates)
                    self._json({'ok': True, 'saved': True, 'restarting': True,
                                'action': action, 'code': code, 'defaultCode': default_code})
                    access_log(self._cli_ip(), 'POST', '/api/upstream', 200,
                               'action=delete code=%s' % code)
                    schedule_self_restart()
                    return
                if action == 'default':
                    if code not in servers:
                        raise ValueError('服务器编码不存在：%s' % code)
                    default_code = code
                    updates = _servers_env_updates(servers, default_code)
                    update_env_file(ENV_FILE, updates)
                    self._json({'ok': True, 'saved': True, 'restarting': True,
                                'action': action, 'code': code, 'defaultCode': default_code})
                    access_log(self._cli_ip(), 'POST', '/api/upstream', 200,
                               'action=default code=%s' % code)
                    schedule_self_restart()
                    return
                if len(code) > 40 or any(c in code for c in '\r\n"\' ') or code in ('server',):
                    raise ValueError('服务器编码需 1-40 字符，不含空白或引号')
                if action == 'add' and code in servers:
                    raise ValueError('服务器编码已存在：%s' % code)
                if action == 'update' and code not in servers:
                    raise ValueError('服务器编码不存在：%s' % code)
                protocol = str(req.get('protocol') or 'jellyfin').strip().lower()
                if protocol not in ('jellyfin', 'ugreen'):
                    raise ValueError('服务器类型无效')
                url = _normalize_upstream_url(req.get('url'))
                if any(c.isspace() for c in url):
                    raise ValueError('服务器地址不能包含空白字符')
                username = str(req.get('username') or '').strip()
                password = str(req.get('password') or '')
                api_key = str(req.get('apiKey') or '').strip() if protocol == 'jellyfin' else ''
                if not username:
                    raise ValueError('请填写账号')
                if any(c in username or c in password or c in api_key for c in '\r\n'):
                    raise ValueError('账号或密码不能包含换行')
                old = servers.get(code)
                if api_key:
                    use_key, use_pw = api_key, ''
                elif password:
                    use_key, use_pw = '', password
                elif old:
                    use_key, use_pw = old.api_key, old.password
                elif protocol == 'jellyfin':
                    raise ValueError('请填写密码或 API Key')
                else:
                    raise ValueError('请填写密码')
                probe = _probe_upstream(protocol, url, username, password=use_pw, api_key=use_key)
                servers[code] = Upstream(
                    code=code, protocol=protocol, base=url, username=username,
                    password=use_pw if protocol == 'ugreen' else '',
                    api_key=use_key if protocol == 'jellyfin' else '',
                    user_id=probe.get('userId', ''),
                )
                if action == 'add' or req.get('setDefault'):
                    default_code = code
                updates = _servers_env_updates(servers, default_code)
                update_env_file(ENV_FILE, updates)
                self._json({'ok': True, 'saved': True, 'restarting': True,
                            'action': action, 'code': code, 'defaultCode': default_code})
                access_log(self._cli_ip(), 'POST', '/api/upstream', 200,
                           'action=%s code=%s protocol=%s url=%s' % (action, code, protocol, url))
                schedule_self_restart()
                return

            # ---- 旧表单兼容：更新默认上游 ----
            mode = str(req.get('mode') or '').strip().lower()
            if mode not in ('jellyfin', 'ugreen'):
                raise ValueError('服务器类型无效')
            url = _normalize_upstream_url(req.get('url'))
            if any(c.isspace() for c in url):
                raise ValueError('服务器地址不能包含空白字符')
            username = str(req.get('username') or '').strip()
            password = str(req.get('password') or '')
            api_key = str(req.get('apiKey') or '').strip() if mode == 'jellyfin' else ''
            if not username:
                raise ValueError('请填写账号')
            if any(c in username or c in password or c in api_key for c in '\r\n'):
                raise ValueError('账号或密码不能包含换行')
            target_code = ''
            if servers[default_code].protocol == mode:
                target_code = default_code
            else:
                for k, u in servers.items():
                    if u.protocol == mode:
                        target_code = k
                        break
            if not target_code:
                target_code = _default_code_for(mode)
                n = 2
                while target_code in servers:
                    target_code = '%s-%d' % (_default_code_for(mode), n)
                    n += 1
            old = servers.get(target_code)
            if mode == 'jellyfin':
                if api_key:
                    use_key, use_pw = api_key, ''
                elif password:
                    use_key, use_pw = '', password
                elif old and old.api_key:
                    use_key, use_pw = old.api_key, ''
                elif old and old.password:
                    use_key, use_pw = '', old.password
                elif (env.get('JELLYFIN_API_KEY') or '').strip():
                    use_key, use_pw = (env.get('JELLYFIN_API_KEY') or '').strip(), ''
                elif (env.get('JELLYFIN_PASSWORD') or '').strip():
                    use_key, use_pw = '', (env.get('JELLYFIN_PASSWORD') or '').strip()
                else:
                    raise ValueError('请填写密码或 API Key')
            else:
                use_key = ''
                use_pw = password or (old.password if old else '') or (env.get('UGREEN_PASS') or '').strip()
                if not use_pw:
                    raise ValueError('请填写密码')
            probe = _probe_upstream(mode, url, username, password=use_pw, api_key=use_key)
            servers[target_code] = Upstream(
                code=target_code, protocol=mode, base=url, username=username,
                password=use_pw if mode == 'ugreen' else '',
                api_key=use_key if mode == 'jellyfin' else '',
                user_id=probe.get('userId', ''),
            )
            default_code = target_code
            updates = _servers_env_updates(servers, default_code)
            update_env_file(ENV_FILE, updates)
            self._json({'ok': True, 'saved': True, 'restarting': True,
                        'mode': mode, 'code': target_code, 'url': url, 'username': username})
            access_log(self._cli_ip(), 'POST', '/api/upstream', 200,
                       'mode=%s code=%s url=%s user=%s' % (mode, target_code, url, username))
            schedule_self_restart()
        except ValueError as e:
            self._json({'ok': False, 'error': str(e)}, 400)
        except Exception as e:
            sys.stderr.write('save upstream failed: %s\n' % e)
            self._json({'ok': False, 'error': '保存失败：%s' % str(e)[:160]}, 500)

    def _cast_link(self, req):
        """生成可交给外部 DLNA App / 酒店电视的公网播放链接（带签名，默认 2h 有效）。"""
        item = str((req or {}).get('itemId') or '').strip()
        if not re.match(r'^[A-Za-z0-9_-]+$', item or ''):
            self._json({'ok': False, 'error': 'itemId 无效'}, 400)
            return
        try:
            start = max(0, int(float((req or {}).get('start') or 0)))
        except Exception:
            start = 0
        opts = normalize_cast_options(req)
        base = self._stream_base(force_public=True)
        if opts['transcode']:
            path = '/dlna/%s' % urllib.parse.quote(item, safe='')
            extra = cast_stream_query(opts, start)
        else:
            path = '/videos/%s/stream.mp4' % urllib.parse.quote(item, safe='')
            extra = ''
        url = signed_stream_url(base, path, extra, ttl=CAST_LINK_SIGN_TTL)
        self._json({'ok': True, 'url': url, 'mode': opts['mode'], 'base': base,
                    'publicConfigured': bool(PUBLIC_STREAM_BASE),
                    'expiresIn': CAST_LINK_SIGN_TTL if auth_enabled() else 0,
                    'transcode': bool(opts['transcode'])})
        access_log(self._cli_ip(), 'POST', '/api/cast/link', 200,
                   'item=%s base=%s mode=%s' % (item, base, opts['mode']))

    def _path_query(self):
        """解析请求路径，顺带兼容客户端自带 /emby 前缀的接入方式。"""
        p = urllib.parse.urlparse(self.path)
        path, query = p.path, p.query
        if path.startswith('/emby/'):
            path = path[5:]
        elif path == '/emby':
            path = '/'
        return path, query

    def _system_info_public(self):
        info = {}
        try:
            r = upstream_request('/System/Info')
            if getattr(r, 'status', 200) == 200:
                info = json.loads(r.read().decode('utf-8', 'ignore'))
        except Exception:
            pass
        host = self._host()
        self._json({
            'ServerName': info.get('ServerName') or SERVER_NAME,
            'Version': info.get('Version') or '4.8.0.0',
            'ProductName': info.get('ProductName') or 'Emby Server',
            'Id': info.get('Id') or 'ugreen-video-serv',
            'OperatingSystem': info.get('OperatingSystem') or 'Linux',
            'LocalAddress': '%s://%s' % (self._scheme(host), host),
            'StartupWarnings': [],
        })

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path, query = self._path_query()
        if path == '/health':
            self._json({'ok': True, 'userId': USER_ID, 'serverName': SERVER_NAME,
                        'upstream': UPSTREAM, 'upstreamMode': UPSTREAM_MODE,
                        'defaultCode': DEFAULT_UPSTREAM_CODE,
                        'servers': [u.view() for u in UPSTREAM_SERVERS.values()],
                        'castApiVersion': '1.2', 'transcoder': 'h264_qsv'})
            return
        if path == '/api/auth':
            authed = (not auth_enabled()) or self._cookie_auth() or self._api_key_ok()
            out = {'ok': True, 'enabled': auth_enabled(), 'authed': authed,
                   'haAuth': bool(HA_AUTH_URL), 'passwordAuth': bool(WEB_PASSWORD),
                   'external': self._req_is_external(),
                   'publicBase': PUBLIC_STREAM_BASE, 'lanBase': DLNA_STREAM_BASE}
            if authed and auth_enabled():
                out['mediaToken'] = make_session_token(STREAM_SIGN_TTL)
            self._json(out)
            return
        if path not in ('/', '/index.html', '/hls.min.js') and not self._auth_ok(path, query):
            self._unauthorized(path, query)
            return
        if path == '/hls.min.js':
            self._serve_static(os.path.join(BASE_DIR, 'hls.min.js'), 'application/javascript; charset=utf-8')
            return
        if path == '/api/config':
            self._json({'ok': True, 'serverName': SERVER_NAME, 'userId': USER_ID,
                        'username': USER, 'defaultCode': DEFAULT_UPSTREAM_CODE,
                        'servers': [u.view() for u in UPSTREAM_SERVERS.values()]})
            return
        if path == '/api/upstream':
            self._json(upstream_config_payload())
            return
        if path == '/api/cast/state':
            with _WEB_CAST_LOCK:
                state = dict(_WEB_CAST_NOTICE)
            state['ok'] = True
            self._json(state)
            return
        if path in ('/', '/index.html'):
            self._serve_index()
            return
        if path == '/System/Info/Public':
            self._system_info_public()
            return
        # 部分客户端用 GET 拉 PlaybackInfo，上游只支持 POST，这里代转
        if re.match(r'^/Items/[^/]+/PlaybackInfo/?$', path):
            self._proxy(path + ('?' + query if query else ''), 'POST', b'{}', json_body=True)
            return
        m = re.match(r'^/transcode/([A-Za-z0-9_-]+)/?$', path)
        if m:
            self._transcode(m.group(1), urllib.parse.parse_qs(query))
            return
        if path == '/api/dlna/devices':
            ext = self._req_is_external()
            self._json({'ok': True, 'devices': [] if ext else dlna_discover(),
                        'streamBase': self._stream_base(ext), 'external': ext,
                        'publicBase': PUBLIC_STREAM_BASE,
                        'lanBase': DLNA_STREAM_BASE})
            return
        if path == '/api/live/config':
            self._json({'ok': True, 'config': public_live_config()})
            return
        if path == '/api/live/channels':
            self._live_channels_get(urllib.parse.parse_qs(query))
            return
        m = re.match(r'^/live/([A-Za-z0-9_-]+)/index\.m3u8/?$', path)
        if m:
            self._live_hls_playlist(m.group(1), urllib.parse.parse_qs(query), query)
            return
        m = re.match(r'^/live/([A-Za-z0-9_-]+)/segment/([A-Za-z0-9_-]+)/(seg\d+\.ts)$', path)
        if m:
            self._live_hls_segment(m.group(2), m.group(3))
            return
        m = re.match(r'^/live/([A-Za-z0-9_-]+)/stream\.ts/?$', path)
        if m:
            self._live_stream(m.group(1), urllib.parse.parse_qs(query), transcode=False)
            return
        m = re.match(r'^/live/([A-Za-z0-9_-]+)/transcode\.ts/?$', path)
        if m:
            self._live_stream(m.group(1), urllib.parse.parse_qs(query), transcode=True)
            return
        if path == '/api/voice/bindings':
            self._voice_bindings_get()
            return
        if path == '/api/play/progress':
            self._play_progress_get(urllib.parse.parse_qs(query))
            return
        if path == '/api/tracks':
            q = urllib.parse.parse_qs(query)
            item = (q.get('id') or [''])[0]
            if not re.match(r'^[A-Za-z0-9_-]+$', item or ''):
                self._json({'ok': False, 'error': 'id 无效'}, 400)
                return
            try:
                fpath, _name = item_file_path(item)
            except Exception:
                fpath = None
            auds = probe_audio_tracks(fpath) if fpath and os.path.isfile(fpath) else []
            subs = probe_subtitle_tracks(fpath) if fpath and os.path.isfile(fpath) else []
            for i, s in enumerate(subs):
                s['track'] = i
                s['text'] = (s['codec'] in SUB_TEXT_CODECS
                             and s['codec'] not in SUB_BITMAP_CODECS
                             and 'pgs' not in s['codec'])
            self._json({'ok': True, 'audioTracks': auds, 'subtitleTracks': subs,
                        'subtitleState': subtitle_state(item),
                        'subtitleAutoState': subtitle_state(item)})
            return
        if path == '/api/subtitle/status':
            q = urllib.parse.parse_qs(query)
            item = (q.get('id') or [''])[0]
            if not re.match(r'^[A-Za-z0-9_-]+$', item or ''):
                self._json({'ok': False, 'error': 'id 无效'}, 400)
                return
            track = self._parse_track_param((q.get('track') or q.get('subtitleTrack') or [''])[0])
            st = subtitle_state(item, track)
            self._json({'ok': True, 'state': st, 'track': track})
            return
        m = re.match(r'^/dlna/([A-Za-z0-9_-]+)/?$', path)
        if m:
            self._dlna_stream(m.group(1), urllib.parse.parse_qs(query))
            return
        m = re.match(r'^/api/season/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)\.m3u/?$', path)
        if m:
            self._season_playlist(m.group(1), m.group(2),
                                  (urllib.parse.parse_qs(query).get('start') or [''])[0])
            return
        m = re.match(r'^/[Vv]ideos/([^/]+)/stream(?:\.[A-Za-z0-9]+)?/?$', path)
        if m:
            clean_q = strip_stream_auth_query(query)
            if self._direct_cast_stream(m.group(1), path + ('?' + clean_q if clean_q else '')):
                return
        self._proxy(path + ('?' + query if query else ''), 'GET', None)

    def do_HEAD(self):
        path, query = self._path_query()
        if path not in ('/health', '/api/auth', '/', '/index.html', '/hls.min.js') and not self._auth_ok(path, query):
            self.send_response(401)
            self.send_header('Content-Length', '0')
            self._cors()
            self.end_headers()
            return
        if path in ('/', '/index.html'):
            try:
                size = os.path.getsize(INDEX)
            except Exception:
                size = 0
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(size))
            self.send_header('Cache-Control', 'no-cache')
            self._cors()
            self.end_headers()
            return
        if path in ('/health', '/api/config'):
            body = json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self._cors()
            self.end_headers()
            return
        if re.match(r'^/[Vv]ideos/[^/]+/stream(\.[A-Za-z0-9]+)?$', path):
            # 客户端探测流地址：转成 HEAD 上游，避免出现 501
            self.send_response(200)
            self._cors()
            self.end_headers()
            return
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_POST(self):
        path, query = self._path_query()
        length = int(self.headers.get('Content-Length', '0') or '0')
        data = self.rfile.read(length) if length > 0 else None
        if path == '/api/login':
            self._login(data)
            return
        if path == '/api/ha-login':
            self._ha_login(data)
            return
        if path == '/api/logout':
            self._logout()
            return
        if not self._auth_ok(path, query, allow_stream_sig=False):
            self._unauthorized(path, query)
            return
        if path == '/api/cast/link':
            try:
                req = json.loads(data.decode('utf-8')) if data else {}
            except Exception:
                req = {}
            self._cast_link(req)
            return
        if path == '/api/upstream':
            self._save_upstream(data)
            return
        if path == '/api/play/progress':
            self._play_progress_post(data)
            return
        if path in ('/api/dlna/play', '/api/voice/cast', '/api/dlna/control',
                    '/api/voice/bindings', '/api/live/cast', '/api/live/config',
                    '/api/live/hls/stop'):
            try:
                req = json.loads(data.decode('utf-8')) if data else {}
            except Exception:
                req = {}
            if path == '/api/voice/cast':
                self._voice_cast(req)
            elif path == '/api/live/cast':
                self._live_cast(req)
            elif path == '/api/live/config':
                self._save_live_config(req)
                return
            elif path == '/api/live/hls/stop':
                sid = str(req.get('sid') or '')
                cid = str(req.get('channelId') or '')
                if cid:
                    live_stop_channel(cid)
                elif sid:
                    stop_live_hls_session(sid)
                self._json({'ok': True, 'stopped': bool(sid or cid)})
                return
            elif path == '/api/dlna/control':
                self._dlna_control(req)
            elif path == '/api/voice/bindings':
                self._voice_bindings_post(req)
            else:
                self._dlna_play(req)
            return
        if path == '/api/subtitle/prewarm':
            try:
                req = json.loads(data.decode('utf-8')) if data else {}
            except Exception:
                req = {}
            self._subtitle_prewarm(req)
            return
        self._proxy(path + ('?' + query if query else ''), 'POST', data)

    @staticmethod
    def _parse_track_param(raw):
        """解析字幕轨序号参数；'auto'/空 -> None（自动选中文文本轨）。"""
        s = str(raw or '').strip().lower()
        if s in ('', 'auto', 'none', 'null'):
            return None
        m = re.match(r'^(?:track:)?(\d+)$', s)
        if not m:
            return None
        return max(0, min(int(m.group(1)), 31))

    def _subtitle_prewarm(self, req):
        """投屏弹窗打开时后台预抽内封字幕；立即返回 ready/pending/none，不阻塞请求。"""
        item = str(req.get('itemId') or '').strip()
        if not re.match(r'^[A-Za-z0-9_-]+$', item or ''):
            self._json({'ok': False, 'error': 'itemId 无效'}, 400)
            return
        track = self._parse_track_param(req.get('track', req.get('subtitleTrack')))
        st = subtitle_state(item, track)
        if st != 'idle':
            self._json({'ok': True, 'state': st, 'track': track})
            return
        path, name = item_file_path(item)
        if not path or not os.path.isfile(path):
            self._json({'ok': True, 'state': 'none', 'track': track})
            return
        self._json({'ok': True, 'state': start_subtitle_job(item, path, track), 'track': track})

    def _voice_bindings_get(self):
        cfg = load_bindings()
        out = public_bindings(cfg)
        out['ok'] = True
        out['accounts'] = known_accounts()
        self._json(out)

    def _voice_bindings_post(self, req):
        """更新语音投屏账号绑定：{defaultUid?, defaultUsername?, defaultPassword?, bindings?}。"""
        if not isinstance(req, dict):
            self._json({'ok': False, 'error': '请求体必须是 JSON 对象'}, 400)
            return
        cur = load_bindings()
        cfg = {'defaultUid': cur['defaultUid'], 'bindings': []}
        for k in ('defaultUsername', 'defaultPassword'):
            if cur.get(k):
                cfg[k] = cur[k]
        if 'defaultUid' in req:
            try:
                du = int(req.get('defaultUid') or 0)
            except Exception:
                du = 0
            if du <= 0:
                self._json({'ok': False, 'error': 'defaultUid 必须是正整数'}, 400)
                return
            cfg['defaultUid'] = du
        if 'defaultUsername' in req:
            if req.get('defaultUsername'):
                cfg['defaultUsername'] = str(req.get('defaultUsername')).strip()
            else:
                cfg.pop('defaultUsername', None)
        if req.get('clearDefaultPassword'):
            cfg.pop('defaultPassword', None)
        elif req.get('defaultPassword'):
            cfg['defaultPassword'] = str(req.get('defaultPassword'))
        if 'bindings' in req:
            raw_list = req.get('bindings')
            if not isinstance(raw_list, list):
                self._json({'ok': False, 'error': 'bindings 必须是数组'}, 400)
                return
            old_by_match = {}
            for ob in cur['bindings']:
                old_by_match[(tuple(ob.get('match') or []), int(ob.get('uid') or 0))] = ob
            for item in raw_list:
                if not isinstance(item, dict):
                    self._json({'ok': False, 'error': 'bindings 元素必须是对象'}, 400)
                    return
                matches = _match_list(item.get('match'))
                try:
                    uid = int(item.get('uid') or 0)
                except Exception:
                    uid = 0
                if not matches or uid <= 0:
                    self._json({'ok': False, 'error': '每条绑定需要 match 与正整数 uid'}, 400)
                    return
                old = old_by_match.get((tuple(matches), uid)) or {}
                nb = {'match': matches, 'uid': uid}
                label = item.get('label') if 'label' in item else old.get('label')
                if label:
                    nb['label'] = str(label)
                username = item.get('username') if 'username' in item else old.get('username')
                if username:
                    nb['username'] = str(username).strip()
                if item.get('clearPassword'):
                    pw = ''
                elif item.get('password'):
                    pw = str(item.get('password'))
                else:
                    pw = old.get('password') or ''
                if pw:
                    nb['password'] = pw
                cfg['bindings'].append(nb)
        cfg.setdefault('bindings', [])
        save_bindings(cfg)
        out = public_bindings(load_bindings())
        out.update({'ok': True, 'saved': True})
        self._json(out)
        access_log(self.client_address[0], 'POST', '/api/voice/bindings', 200,
                   'default=%s rules=%d' % (out.get('defaultUid'), len(out.get('bindings') or [])))

    def _play_progress_get(self, q):
        """查询本地记录的 DLNA 投屏进度：/api/play/progress?uid=&itemId=。"""
        raw_uid = (q.get('uid') or [''])[0].strip()
        if raw_uid:
            try:
                uid = int(raw_uid)
            except Exception:
                self._json({'ok': False, 'error': 'uid 无效'}, 400)
                return
        else:
            uid = match_binding((q.get('speaker') or [''])[0])['uid']
        item = (q.get('itemId') or [''])[0].strip()
        recs = list_local_progress(uid, item or None)
        self._json({'ok': True, 'uid': uid, 'records': recs[:100]})

    def _play_progress_post(self, data):
        """Web 播放进度写入本项目本地文件（不回写绿联/Jellyfin）。"""
        try:
            req = json.loads((data or b'{}').decode('utf-8'))
        except Exception:
            req = {}
        if not isinstance(req, dict):
            req = {}
        item = str(req.get('itemId') or '').strip()
        if not re.match(r'^[A-Za-z0-9_.-]+$', item):
            self._json({'ok': False, 'error': 'itemId 无效'}, 400)
            return
        try:
            pos = max(0.0, float(req.get('position') or 0))
        except Exception:
            pos = 0.0
        dur = req.get('duration')
        try:
            dur = max(0.0, float(dur)) if dur is not None else None
        except Exception:
            dur = None
        uid = match_binding('')['uid']
        meta = {k: req.get(k) for k in ('title', 'seriesName', 'season', 'episode', 'speaker', 'device')
                if req.get(k) not in (None, '')}
        meta['source'] = 'web'
        save_local_progress(uid, item, pos, duration=dur, meta=meta)
        self._json({'ok': True, 'uid': uid, 'itemId': item, 'position': round(pos, 3),
                    'upstreamReport': UPSTREAM_PROGRESS_REPORT})

    def _serve_index(self):
        self._serve_static(INDEX, 'text/html; charset=utf-8')

    def _serve_static(self, path, content_type):
        try:
            with open(path, 'rb') as f:
                body = f.read()
        except Exception as e:
            body = ('<!doctype html><meta charset="utf-8"><h3>静态资源缺失: %s</h3>' % e).encode()
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _season_playlist(self, series_id, season_id, start_id):
        """生成整季 M3U 播放列表，把当前选中的一集放到第一条，其余按集号顺序跟随。"""
        items = []
        try:
            r = upstream_request('/Shows/%s/Episodes?SeasonId=%s&UserId=%s'
                                 % (series_id, season_id, USER_ID))
            if getattr(r, 'status', getattr(r, 'code', 502)) == 200:
                items = json.loads(r.read().decode('utf-8-sig', 'ignore')).get('Items') or []
        except Exception as e:
            sys.stderr.write('season playlist upstream error: %s\n' % e)
        if not items:
            self._json({'error': '未找到该季分集'}, 404)
            return
        items.sort(key=lambda x: (x.get('ParentIndexNumber') or 0,
                                  x.get('IndexNumber') or 0,
                                  x.get('Name') or ''))
        first = [x for x in items if x.get('Id') == start_id]
        ordered = first + [x for x in items if x.get('Id') != start_id]
        base = self._stream_base()
        head = first[0] if first else items[0]
        series_name = (head.get('SeriesName') or items[0].get('SeriesName') or '').strip()
        season_no = head.get('ParentIndexNumber') or items[0].get('ParentIndexNumber') or 0
        season_name = head.get('SeasonName') or ('第 %s 季' % season_no if season_no else '')
        pl_title = series_name
        if season_name and season_name not in series_name:
            pl_title = (series_name + ' ' + season_name).strip()
        lines = ['#EXTM3U', '#PLAYLIST:' + pl_title]
        for it in ordered:
            dur = int((it.get('RunTimeTicks') or 0) / 1e7)
            s = it.get('ParentIndexNumber') or season_no or 0
            e = it.get('IndexNumber') or 0
            title = ('S%02dE%02d ' % (s, e) if e else '') + (it.get('Name') or it.get('Id') or '')
            title = title.replace('\r', ' ').replace('\n', ' ')
            lines.append('#EXTINF:%d,%s' % (dur if dur > 0 else -1, title))
            vpath = '/videos/%s/stream.mp4' % urllib.parse.quote(str(it.get('Id')), safe='')
            lines.append(signed_stream_url(base, vpath))
        body = b'\xef\xbb\xbf' + ('\n'.join(lines) + '\n').encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'audio/x-mpegurl; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Content-Disposition', 'inline; filename="season.m3u"')
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _direct_cast_applies(self, item):
        """当前请求是否属于电视的原画直推流（投屏上下文 transcode=false 且来自该电视）。"""
        cli = self.client_address[0]
        now = time.time()
        ctx = get_cast_context(item)
        if (ctx and now - float(ctx.get('ts') or 0) <= 6 * 3600
                and not _as_bool(ctx.get('transcode'), True) and ctx.get('controlURL')):
            dev = str(ctx.get('device') or '')
            if not dev or dev == cli:
                return True
        with _DIRECT_LOCK:
            ts = _DIRECT_PENDING.get((cli, str(item)))
        return bool(ts and now - float(ts) <= 120.0)

    def _direct_cast_stream(self, item, full_path):
        """原画直推（/videos/{id}/stream.mp4）：透传 Range/206 的同时，
        像转码流一样记本地/绿联进度、接入暂停继续停止，整集送完后按剩余播放时长自动续投下一集。
        """
        if not self._direct_cast_applies(item):
            return False
        cli = self.client_address[0]
        t_req = time.time()
        with _DIRECT_LOCK:
            _DIRECT_PENDING.pop((cli, str(item)), None)
        ctx = get_cast_context(item)
        if ctx and t_req - float(ctx.get('ts') or 0) > 6 * 3600:
            ctx = {}
        if not ctx or _as_bool(ctx.get('transcode'), True) or not ctx.get('controlURL'):
            # 竞态：SOAP 已让电视开始拉流，但 remember_cast_context 还没写入，稍等片刻
            for _ in range(20):
                time.sleep(0.1)
                c = get_cast_context(item)
                if c and not _as_bool(c.get('transcode'), True) and c.get('controlURL'):
                    ctx = c
                    break
                if c and not ctx:
                    ctx = c
        if not ctx:
            ctx = {'uid': int(match_binding('')['uid']), 'speaker': '', 'device': cli,
                   'transcode': False, 'source': 'direct_stream'}
        uid = int(ctx.get('uid') or _default_uid())
        meta = {
            'title': ctx.get('title') or '',
            'seriesName': ctx.get('seriesName') or '',
            'season': ctx.get('season') or 0,
            'episode': ctx.get('episode') or 0,
            'speaker': ctx.get('speaker') or '',
            'device': ctx.get('device') or cli,
            'source': ctx.get('source') or 'direct_stream',
        }
        dur = float(ctx.get('duration') or 0)
        if dur <= 0:
            dur = float(item_duration_seconds(item) or 0)
        # 同机同条目的旧待续投一律作废（新请求/重新投屏/拖动都以此请求为准）
        with _AUTO_NEXT_LOCK:
            for rec in _AUTO_NEXT_PENDING.values():
                if str(rec.get('item')) == str(item) and str(rec.get('host')) == cli:
                    rec['sess']['stopped'] = True

        fwd = {}
        for k in ('Range', 'If-Range', 'Accept'):
            if self.headers.get(k):
                fwd[k] = self.headers.get(k)
        try:
            r = upstream_request(full_path, 'GET', fwd)
        except Exception as e:
            self._json({'error': str(e)}, 502)
            access_log(cli, 'GET', '/videos/' + item, 502, str(e)[:120])
            return True
        status = getattr(r, 'status', getattr(r, 'code', 502))
        if status not in (200, 206):
            # 上游异常：原样透传，不建会话、不动进度
            self.send_response(status)
            for k in ('Content-Type', 'Content-Length', 'Content-Range'):
                v = r.headers.get(k)
                if v:
                    self.send_header(k, v)
            self._cors()
            self.end_headers()
            try:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except Exception:
                pass
            finally:
                try:
                    r.close()
                except Exception:
                    pass
            access_log(cli, 'GET', '/videos/' + item, status, 'direct upstream non-stream')
            return True

        expected = 0
        clen_h = r.headers.get('Content-Length')
        if clen_h:
            try:
                expected = int(clen_h)
            except Exception:
                expected = 0
        total_bytes, range_start, range_end = 0, 0, None
        if status == 206:
            cr = r.headers.get('Content-Range', '') or ''
            mm = re.match(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', cr)
            if mm:
                range_start = int(mm.group(1))
                range_end = int(mm.group(2))
                if mm.group(3).isdigit():
                    total_bytes = int(mm.group(3))
            if expected <= 0 and range_end is not None:
                expected = range_end - range_start + 1
        elif expected > 0:
            total_bytes = expected
        reaches_end = (status == 200) or (
            range_end is not None and (total_bytes <= 0 or range_end >= total_bytes - 1))
        offset_s = 0.0
        if total_bytes > 0 and dur > 0:
            offset_s = min(dur, dur * (float(range_start) / float(total_bytes)))

        # 同一播放的连续 Range 分段：沿用原播放时间轴（首段起点 + 墙钟流逝），
        # 否则按本次起点（拖动/重投）重置时间轴。
        offset_use, start_use, paused_total = offset_s, t_req, 0.0
        with _DIRECT_LOCK:
            prev = _DIRECT_SESSIONS.get((cli, item))
            if isinstance(prev, dict):
                prev['stopped'] = True
            for k in [k for k, v in _DIRECT_SESSIONS.items()
                      if isinstance(v, dict) and v.get('end_ts')
                      and t_req - float(v.get('end_ts') or 0) > 6 * 3600]:
                _DIRECT_SESSIONS.pop(k, None)
        if (isinstance(prev, dict) and prev.get('kind') == 'direct'
                and float(prev.get('ctx_ts') or 0) == float(ctx.get('ts') or 0)
                and prev.get('delivered_end_byte') is not None
                and int(prev.get('delivered_end_byte')) == int(range_start)
                and 0 <= t_req - float(prev.get('end_ts') or 0) <= 30.0):
            offset_use = float(prev.get('offset') or 0.0)
            start_use = float(prev.get('start_ts') or t_req)
            paused_total = float(prev.get('paused_total') or 0.0) + max(
                0.0, t_req - float(prev.get('end_ts') or t_req))
        sess = {
            'kind': 'direct', 'offset': offset_use, 'start_ts': start_use, 'end_ts': None,
            'uid': uid, 'item': item, 'meta': meta, 'duration': dur,
            'paused_at': None, 'paused_total': paused_total, 'last_ug_ts': 0.0,
            'last_tick': t_req, 'position': offset_s, 'stopped': False,
            'bytes_sent': 0, 'expected_bytes': expected, 'total_bytes': total_bytes,
            'range_start_byte': range_start, 'delivered_end_byte': None,
            'reaches_end': bool(reaches_end), 'ctx_ts': float(ctx.get('ts') or 0),
        }
        with _DIRECT_LOCK:
            _DIRECT_SESSIONS[(cli, item)] = sess

        self.send_response(status)
        for k in ('Content-Type', 'Content-Length', 'Content-Range',
                  'Accept-Ranges', 'Content-Disposition'):
            v = r.headers.get(k)
            if v:
                self.send_header(k, v)
        if not r.headers.get('Content-Length'):
            self.close_connection = True
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        sent = 0
        clean_eof = False
        try:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    clean_eof = True
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                sent += len(chunk)
                sess['bytes_sent'] = sent
                sess['delivered_end_byte'] = range_start + sent
                tnow = time.time()
                if tnow - float(sess.get('last_tick') or t_req) >= 10.0:
                    sess['last_tick'] = tnow
                    if not sess.get('paused_at') and not sess.get('stopped'):
                        pos = session_position(sess, tnow)
                        sess['position'] = pos
                        try:
                            progress_tick(sess, pos, paused=False, force_report=False, now=tnow)
                        except Exception as e:
                            sys.stderr.write('direct tick %s failed: %s\n' % (item, e))
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            ended = time.time()
            try:
                r.close()
            except Exception:
                pass
            current = False
            with _DIRECT_LOCK:
                current = _DIRECT_SESSIONS.get((cli, item)) is sess
                if current:
                    sess['end_ts'] = ended
            if current:
                elapsed_stream = max(0.0, ended - t_req)
                playback_like = bool(
                    reaches_end or expected <= 0 or elapsed_stream >= 3.0
                    or (total_bytes > 0 and expected >= max(1048576, int(total_bytes * 0.05))))
                received_all = expected > 0 and sent >= expected
                finished = bool(not sess.get('stopped') and (
                    (received_all and reaches_end)
                    or (expected <= 0 and clean_eof and sent > 0)))
                pos = session_position(sess, ended)
                sess['position'] = pos
                if playback_like:
                    try:
                        progress_tick(sess, pos, paused=bool(sess.get('stopped')),
                                      force_report=True, now=ended)
                    except Exception as e:
                        sys.stderr.write('direct final progress %s failed: %s\n' % (item, e))
                if finished:
                    try:
                        if maybe_auto_next(item, sess, True, pos):
                            access_log(cli, 'AUTO-NEXT', '/videos/' + item, 200,
                                       'queued direct pos=%.1f dur=%.1f' % (
                                           pos, float(sess.get('duration') or 0)))
                    except Exception as e:
                        sys.stderr.write('direct auto-next schedule %s failed: %s\n' % (item, e))
            access_log(cli, 'GET', '/videos/' + item, status,
                       'DIRECT %d/%d range=%s uid=%s%s' % (
                           sent, expected, self.headers.get('Range') or '-', uid,
                           ' stopped' if sess.get('stopped') else ''))
        return True

    def _proxy(self, path, method, data, json_body=False):
        orig_path = path.partition('?')[0]
        # 播放流路径归一：客户端可能请求 /Videos/{id}/stream、/stream.mkv 等变体
        pp, sep, qs = path.partition('?')
        m = re.match(r'^/[Vv]ideos/([^/]+)/stream(?:\.[A-Za-z0-9]+)?/?$', pp)
        if m:
            pp = '/videos/%s/stream.mp4' % m.group(1)
        clean_qs = strip_stream_auth_query(qs) if sep else ''
        # 服务器编码走请求头或 server 查询参数，不透传给上游
        server_code = (self.headers.get('X-Upstream-Code') or '').strip()
        if clean_qs:
            qpairs = urllib.parse.parse_qsl(clean_qs, keep_blank_values=True)
            for k, v in list(qpairs):
                if k.lower() == 'server':
                    if not server_code and v:
                        server_code = v.strip()
                    qpairs.remove((k, v))
            clean_qs = urllib.parse.urlencode(qpairs)
        path = pp + ('?' + clean_qs if clean_qs else '')

        fwd = {}
        for k in ('Range', 'If-Range', 'Content-Type', 'Accept'):
            if self.headers.get(k):
                fwd[k] = self.headers.get(k)
        if json_body:
            fwd['Content-Type'] = 'application/json'
            if data is not None:
                fwd['Content-Length'] = str(len(data))
        ua = (self.headers.get('User-Agent') or '')[:48]
        note = ua + ((' range=' + self.headers.get('Range')) if self.headers.get('Range') else '')
        try:
            r = upstream_request(path, method, fwd, data, server=server_code)
        except Exception as e:
            self._json({'error': str(e)}, 502)
            access_log(self.client_address[0], method, orig_path, 502, note)
            return
        status = getattr(r, 'status', getattr(r, 'code', 502))
        ctype = r.headers.get('Content-Type', '') or ''
        host = self._host()
        scheme = self._scheme(host)

        # JSON 响应：补全媒体流必填字段、改写本机回环地址，再回给客户端
        if status == 200 and 'json' in ctype.lower():
            raw = b''
            try:
                raw = r.read(32 * 1024 * 1024)
                obj = json.loads(raw.decode('utf-8-sig', 'ignore'))
                body = json.dumps(normalize_payload(obj, host, scheme), ensure_ascii=False).encode('utf-8')
            except Exception as e:
                sys.stderr.write('normalize failed %s: %s\n' % (orig_path, e))
                body = raw
            self.send_response(status)
            self.send_header('Content-Type', ctype or 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self._cors()
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            access_log(self.client_address[0], method, orig_path, status, note)
            return

        self.send_response(status)
        for k in ('Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges', 'Content-Disposition'):
            v = r.headers.get(k)
            if v:
                self.send_header(k, v)
        self._cors()
        if not r.headers.get('Content-Length'):
            self.close_connection = True
        self.end_headers()
        sent = 0
        try:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                r.close()
            except Exception:
                pass
        access_log(self.client_address[0], method, orig_path, status, note + (' bytes=%d' % sent if sent else ''))

    def _transcode(self, item, q):
        server_code = (q.get('server') or [''])[0] or (self.headers.get('X-Upstream-Code') or '').strip()
        up = resolve_upstream(server_code)
        tok = ensure_token(up.code)
        start = q.get('start', ['0'])[0]
        try:
            float(start)
        except Exception:
            start = '0'
        quality = q.get('quality', ['high'])[0]
        src = '%s/videos/%s/stream.mp4?api_key=%s' % (
            up.base, item, urllib.parse.quote(tok, safe=''))
        if quality == 'audio':
            # 场景 A 仅转音频：视频流原样拷贝（-c:v copy，零重编码、画质无损、几乎不占 N100，
            # 实测 4K 片源 25–31x 实时），只把浏览器不支持的 DTS/EAC3/AC3/TrueHD 音轨转成 AAC。
            cmd = [
                FFMPEG, '-hide_banner', '-loglevel', 'error',
                '-tls_verify', '0',
                '-ss', start, '-i', src,
                '-map', '0:v:0', '-map', '0:a:0?',
                '-c:v', 'copy',
                '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
                '-avoid_negative_ts', 'make_zero',
                '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
                '-f', 'mp4', 'pipe:1',
            ]
        else:
            # 场景 B 视频转码（仅当视频格式/分辨率/码率确需调整，如 HEVC/AV1/4K）：
            # N100 QSV 硬解 → scale_qsv 一次完成等比缩放 + 转 8bit nv12 → h264_qsv 编码。
            # 必须显式 format=nv12：10bit HEVC 的 p010 QSV 帧若不转 8bit，h264_qsv 编码直接失败（空流）。
            # 实测 4K 10bit HEVC → 1080p ≈ 5x 实时，720p ≈ 6.7x，480p ≈ 7.3x。
            target_h = {'high': 1080, 'mid': 720, 'low': 480}.get(quality, 1080)
            gq = {'high': '23', 'mid': '25', 'low': '27'}.get(quality, '23')
            vf = 'scale_qsv=format=nv12'
            try:
                path, _ = item_file_path(item)
                if path and os.path.isfile(path):
                    sw, sh = probe_video_dims(path)
                    fit = fit_dims(sw, sh, target_h)
                    if fit:
                        vf = 'scale_qsv=w=%d:h=%d:format=nv12' % fit
            except Exception:
                pass
            cmd = [
                FFMPEG, '-hide_banner', '-loglevel', 'error',
                '-tls_verify', '0',
                '-hwaccel', 'qsv', '-hwaccel_output_format', 'qsv',
                '-ss', start, '-i', src,
                '-map', '0:v:0', '-map', '0:a:0?',
                '-vf', vf,
                '-c:v', 'h264_qsv', '-preset', 'veryfast', '-global_quality', gq,
                '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
                '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
                '-f', 'mp4', 'pipe:1',
            ]
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp4')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Accept-Ranges', 'none')
        self.close_connection = True
        self._cors()
        self.end_headers()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            err = proc.stderr.read().decode('utf-8', 'ignore')
            if err:
                sys.stderr.write('ffmpeg[%s]: %s\n' % (item, err[:600]))


    def _dlna_play(self, req):
        """控制电视：SetAVTransportURI 指向本机 TS 转码流 + Play。"""
        ctrl = str(req.get('controlURL') or '')
        svc = str(req.get('avTransportService') or _DLNA_AVT_SVC)
        item = str(req.get('itemId') or '')
        start = req.get('start', 0)
        try:
            start = max(0, float(start))
        except Exception:
            start = 0
        opts = normalize_cast_options(req)
        transcode = bool(opts['transcode'])
        if not ctrl.startswith('http://') or not item:
            self._json({'ok': False, 'error': '缺少 controlURL 或 itemId'}, 400)
            return
        # 安全：只允许控制局域网内的设备，避免被当成 SSRF 跳板
        host = urllib.parse.urlparse(ctrl).hostname or ''
        if not re.match(r'^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)', host):
            self._json({'ok': False, 'error': '仅允许局域网设备'}, 400)
            return
        try:
            base = DLNA_STREAM_BASE
            out = dlna_send_play(ctrl, svc, item, start=start, transcode=transcode, opts=opts, base=base)
            speaker = str(req.get('speaker') or 'web')
            bind = match_binding(speaker)
            uid = int(bind['uid'])
            remember_cast_context(item, {
                'uid': uid,
                'speaker': speaker,
                'device': host,
                'deviceName': '',
                'room': str(req.get('room') or ''),
                'controlURL': ctrl,
                'avService': svc,
                'title': out.get('title') or '',
                'display': out.get('title') or '',
                'position': float(start or 0),
                'duration': item_duration_seconds(item),
                'transcode': transcode,
                'mode': opts['mode'],
                'quality': opts['quality'],
                'audioTrack': opts['audioTrack'],
                'subtitleMode': opts['subtitleMode'],
                'subtitleTrack': opts['subtitleTrack'],
                'source': 'dlna_play',
                'streamBase': base,
                'binding': {'source': bind.get('source'), 'matched': bind.get('matched'),
                            'label': bind.get('label')},
            })
            self._json({'ok': True, 'url': out['url'], 'title': out['title'],
                        'transcode': out['transcode'], 'uid': uid,
                        'options': opts, 'subtitle': out.get('subtitle')})
            access_log(self.client_address[0], 'POST', '/api/dlna/play', 200,
                       'to=%s item=%s mode=%s atrack=%s sub=%s:%s uid=%s' % (
                           host, item, opts['mode'], opts['audioTrack'],
                           opts['subtitleMode'], opts['subtitleTrack'], uid))
        except Exception as e:
            sys.stderr.write('dlna play failed: %s\n' % e)
            self._json({'ok': False, 'error': str(e)}, 502)
            access_log(self.client_address[0], 'POST', '/api/dlna/play', 502, str(e)[:120])

    def _voice_cast(self, req):
        """语音投屏：片名→Emby 条目（含剧集选集/续播）→SSDP 找电视→同一 DLNA 播放链路。"""
        raw = str(req.get('query') or req.get('q') or '').strip()
        kind = str(req.get('kind') or '').strip().lower()
        if not raw:
            self._json({'ok': False, 'error': '缺少片名 query', 'code': 'bad_request'}, 400)
            return
        # 音响/语音推送没有 Web 设置入口：沿用服务端默认策略（transcode=True → 1080p 上限 +
        # 第 1 条音轨转 AAC + 自动烧录中文文本字幕；口令含「原画/直推」时才不转码）。
        opts = normalize_cast_options({'transcode': _as_bool(req.get('transcode'), True)})
        transcode = bool(opts['transcode'])
        want_dev = str(req.get('device') or '').strip()
        speaker = str(req.get('speaker') or '').strip()
        room = str(req.get('room') or '').strip()
        try:
            res = resolve_voice_query(raw, speaker=speaker, kind=kind)
            if not room and speaker:
                room = _speaker_room(_cast_store_snapshot(), speaker)
            dev = pick_cast_device_for_room(want_dev, room)
            base = DLNA_STREAM_BASE
            out = dlna_send_play(
                dev.get('controlURL'), dev.get('avTransportService') or _DLNA_AVT_SVC,
                res['itemId'], start=res.get('start') or 0, transcode=transcode,
                fallback_title=res.get('display') or res.get('title') or raw, opts=opts,
                base=base)
            dev_info = {'name': dev.get('name') or '', 'host': dev.get('host') or ''}
            dur = int(res.get('duration') or 0) or item_duration_seconds(res['itemId'])
            remember_cast_context(res['itemId'], {
                'uid': int(res.get('uid') or _default_uid()),
                'speaker': speaker,
                'device': dev_info['host'],
                'deviceName': dev_info['name'],
                'room': room,
                'controlURL': dev.get('controlURL') or '',
                'avService': dev.get('avTransportService') or _DLNA_AVT_SVC,
                'title': res.get('title') or '',
                'display': res.get('display') or res.get('title') or '',
                'position': float(res.get('start') or 0),
                'episodeName': res.get('episodeName') or '',
                'seriesName': res.get('seriesName') or '',
                'season': res.get('season') or 0,
                'episode': res.get('episode') or 0,
                'duration': dur,
                'transcode': transcode,
                'mode': opts['mode'],
                'quality': opts['quality'],
                'audioTrack': opts['audioTrack'],
                'subtitleMode': opts['subtitleMode'],
                'subtitleTrack': opts['subtitleTrack'],
                'source': 'voice_cast',
                'streamBase': base,
                'binding': res.get('binding') or {},
            })
            self._json({
                'ok': True,
                'options': opts,
                'query': raw,
                'parsedQuery': parse_media_query(raw)[0],
                'kind': kind,
                'itemId': res['itemId'],
                'type': res['type'],
                'title': res['title'],
                'seriesName': res.get('seriesName') or '',
                'season': res.get('season') or 0,
                'episode': res.get('episode') or 0,
                'episodeName': res.get('episodeName') or '',
                'display': res.get('display') or '',
                'start': int(res.get('start') or 0),
                'startSource': res.get('startSource') or '',
                'duration': dur,
                'uid': int(res.get('uid') or _default_uid()),
                'binding': res.get('binding') or {},
                'writeback': bool(res.get('writeback')),
                'device': dev_info,
                'transcode': transcode,
                'url': out['url'],
                'subtitle': out['subtitle'],
            })
            access_log(self.client_address[0], 'POST', '/api/voice/cast', 200,
                       'query=%s -> %s item=%s dev=%s %s uid=%s start=%s(%s)%s' % (
                           raw[:30], (res.get('display') or '')[:40], res['itemId'],
                           dev_info['name'], 'transcode' if transcode else 'direct',
                           res.get('uid'), res.get('start'), res.get('startSource') or '-',
                           (' kind=' + kind) if kind else ''))
        except VoiceCastError as e:
            self._json({'ok': False, 'error': str(e), 'code': e.code}, e.status)
            access_log(self.client_address[0], 'POST', '/api/voice/cast', e.status,
                       'query=%s err=%s' % (raw[:30], str(e)[:120]))
        except Exception as e:
            sys.stderr.write('voice cast failed: %s\n' % e)
            self._json({'ok': False, 'error': '投屏失败: %s' % e, 'code': 'cast_failed'}, 502)
            access_log(self.client_address[0], 'POST', '/api/voice/cast', 502,
                       'query=%s err=%s' % (raw[:30], str(e)[:120]))

    def _dlna_seek_info(self, req, target=None):
        """跳转到指定时间：按设备维度取该设备的投屏记录（条目/电视/档位），重投到目标起点。"""
        target = target if isinstance(target, dict) else resolve_cast_target(req)
        want_item = str(req.get('itemId') or '').strip()
        store = _cast_store_snapshot()
        ctx = None
        if want_item:
            rec, _key = find_cast_record_by_item(store, want_item, prefer=target)
            if rec:
                ctx = dict(rec)
            elif str((target.get('record') or {}).get('itemId') or '') == want_item:
                ctx = dict(target.get('record') or {})
            else:
                hit = get_cast_context(want_item)
                if hit:
                    ctx = dict(hit)
            if not ctx:
                raise VoiceCastError(404, '没有找到该条目的投屏记录，请重新投屏', 'no_cast')
        else:
            rec = target.get('record') or {}
            if not rec or not rec.get('itemId'):
                raise _cast_target_missing(target)
            ctx = dict(rec)
        item = str(ctx.get('itemId') or want_item or '').strip()
        if not item:
            raise _cast_target_missing(target)
        if not str(ctx.get('controlURL') or '').startswith('http://'):
            raise VoiceCastError(404, '没有找到该设备的投屏地址，请重新投屏', 'no_cast')
        raw_pos = req.get('position')
        raw_delta = req.get('delta')
        if raw_pos is None and raw_delta is None:
            raise VoiceCastError(400, '缺少 position 或 delta', 'bad_request')
        curpos = current_cast_position(ctx)
        relative = False
        try:
            if raw_pos is not None:
                target_pos = float(raw_pos)
            else:
                target_pos = curpos + float(raw_delta)
                relative = True
        except Exception:
            raise VoiceCastError(400, 'position/delta 不是有效秒数', 'bad_request')
        dur = float(ctx.get('duration') or 0) or float(item_duration_seconds(item) or 0)
        if target_pos < 0:
            target_pos = 0.0
        if dur > 0:
            target_pos = min(target_pos, max(0.0, dur - 1.0))
        opts = normalize_cast_options({
            'mode': ctx.get('mode') or ('high' if _as_bool(ctx.get('transcode'), True) else 'direct'),
            'audioTrack': ctx.get('audioTrack') or 0,
            'subtitleMode': ctx.get('subtitleMode') or 'auto',
            'subtitleTrack': ctx.get('subtitleTrack') or 0,
        })
        if opts['mode'] == 'direct' and target_pos > 0:
            # 原画直推地址没有时间偏移参数；跳转改用「仅转音频」档：
            # 视频流原样 copy（不重编码），音频转 AAC，起点由 ffmpeg -ss 精确指定。
            opts = normalize_cast_options({
                'mode': 'audio',
                'audioTrack': opts['audioTrack'],
                'subtitleMode': opts['subtitleMode'],
                'subtitleTrack': opts['subtitleTrack'],
            })
        ctrl = str(ctx.get('controlURL') or '')
        svc = str(ctx.get('avService') or _DLNA_AVT_SVC)
        host = str(ctx.get('device') or urllib.parse.urlparse(ctrl).hostname or '')
        base = str(ctx.get('streamBase') or DLNA_STREAM_BASE)
        mark_cast_sessions_superseded(item, host)
        dlna_send_play(ctrl, svc, item, start=target_pos, transcode=bool(opts['transcode']),
                       fallback_title=str(ctx.get('display') or ctx.get('title') or ''),
                       opts=opts, base=base)
        newctx = dict(ctx)
        for k in ('itemId', 'ts', 'updatedAt'):
            newctx.pop(k, None)
        newctx['start'] = target_pos
        newctx['position'] = target_pos
        newctx['display'] = newctx.get('display') or ctx.get('title') or ''
        newctx['transcode'] = bool(opts['transcode'])
        newctx['mode'] = opts['mode']
        newctx['quality'] = opts['quality']
        newctx['audioTrack'] = opts['audioTrack']
        newctx['subtitleMode'] = opts['subtitleMode']
        newctx['subtitleTrack'] = opts['subtitleTrack']
        newctx['lastAction'] = 'seek'
        if not newctx.get('room'):
            newctx['room'] = str(target.get('room') or '')
        remember_cast_context(item, newctx)
        try:
            uid = int(newctx.get('uid') or _default_uid())
            save_local_progress(uid, item, target_pos, duration=dur or None, meta={
                'title': newctx.get('title') or '',
                'seriesName': newctx.get('seriesName') or '',
                'season': newctx.get('season') or 0,
                'episode': newctx.get('episode') or 0,
                'speaker': newctx.get('speaker') or '',
                'device': newctx.get('device') or '',
                'source': 'seek',
            })
        except Exception as e:
            sys.stderr.write('seek save progress failed: %s\n' % e)
        dev_info = {'name': str(newctx.get('deviceName') or host or ''), 'host': host}
        access_log(self.client_address[0], 'POST', '/api/dlna/control', 200,
                   'Seek item=%s pos=%.1f (from=%.1f rel=%s) dev=%s room=%s' % (
                       item, target_pos, curpos, relative, dev_info['name'],
                       newctx.get('room') or '-'))
        return {
            'device': dev_info,
            'itemId': item,
            'position': round(float(target_pos), 1),
            'duration': int(dur or 0),
            'display': str(newctx.get('display') or ''),
        }

    def _dlna_control(self, req):
        """已投屏电视的播放控制：暂停/继续/停止/跳转。

        投屏记录按设备分档；未指定 device 时按触发音箱所在房间定位设备
        （请求带 room，或此前该音箱投屏时记下的房间映射），不会串到别的房间。
        """
        act = str(req.get('action') or '').strip().lower()
        room = str(req.get('room') or '').strip()
        speaker = str(req.get('speaker') or '').strip()
        table = {
            'pause': ('Pause', '<InstanceID>0</InstanceID>'),
            'resume': ('Play', '<InstanceID>0</InstanceID><Speed>1</Speed>'),
            'play': ('Play', '<InstanceID>0</InstanceID><Speed>1</Speed>'),
            'continue': ('Play', '<InstanceID>0</InstanceID><Speed>1</Speed>'),
            'stop': ('Stop', '<InstanceID>0</InstanceID>'),
        }
        if act not in table and act != 'seek':
            self._json({'ok': False, 'error': '不支持的 action（支持 play/pause/resume/stop/seek）',
                        'code': 'bad_request'}, 400)
            return
        try:
            target = resolve_cast_target(req)
            live_rec = target.get('record') or {}
            is_live = bool(live_rec.get('live')) or bool(req.get('live'))
            if is_live and act == 'seek':
                raise VoiceCastError(400, '直播不支持进度跳转', 'live_no_seek')
            if act == 'seek':
                info = self._dlna_seek_info(req, target)
                self._json({'ok': True, 'action': 'seek',
                            'device': info.get('device') or {},
                            'itemId': info.get('itemId') or '',
                            'position': info.get('position') or 0,
                            'duration': info.get('duration') or 0,
                            'display': info.get('display') or ''})
                return
            soap_act, args = table[act]
            if not str(req.get('device') or '').strip() and not target.get('record'):
                raise _cast_target_missing(target)
            dev = pick_control_device(req, target.get('record') or None)
            svc = dev.get('avTransportService') or _DLNA_AVT_SVC
            soap_call(dev.get('controlURL'), svc, soap_act, args)
            host = str(dev.get('host') or '')
            if act == 'pause':
                session_pause_host(host)
            elif act in ('resume', 'play', 'continue'):
                session_resume_host(host)
            elif act == 'stop':
                session_stop_host(host)
                if is_live:
                    live_stop_channel(live_rec.get('channelId'))
            dev_info = {'name': dev.get('name') or '', 'host': host}
            self._json({'ok': True, 'action': act, 'device': dev_info})
            access_log(self.client_address[0], 'POST', '/api/dlna/control', 200,
                       '%s dev=%s room=%s speaker=%s' % (
                           soap_act, dev_info['name'], room or '-', speaker or '-'))
        except VoiceCastError as e:
            self._json({'ok': False, 'error': str(e), 'code': e.code}, e.status)
            access_log(self.client_address[0], 'POST', '/api/dlna/control', e.status, str(e)[:120])
        except Exception as e:
            sys.stderr.write('dlna control failed: %s\n' % e)
            self._json({'ok': False, 'error': '电视控制失败: %s' % e, 'code': 'control_failed'}, 502)
            access_log(self.client_address[0], 'POST', '/api/dlna/control', 502, str(e)[:120])

    def _save_live_config(self, req):
        """Web 配置直播源：save / test / refresh；路径白名单与 URL 校验均由后端强制。"""
        if (self.headers.get('Sec-Fetch-Site') or '').strip().lower() == 'cross-site':
            self._json({'ok': False, 'error': '仅允许同源页面修改直播源配置'}, 403)
            return
        if auth_enabled() and not self._cookie_auth():
            self._json({'ok': False, 'error': '请先登录后再修改直播源配置'}, 403)
            return
        action = str((req or {}).get('action') or 'save').strip().lower()
        cfg = load_live_config()
        source = str(req.get('source') or cfg['source']).strip().lower()
        m3u_path = str(req.get('m3uPath') if req.get('m3uPath') is not None else cfg['m3uPath']).strip()
        m3u_url = str(req.get('m3uUrl') if req.get('m3uUrl') is not None else cfg['m3uUrl']).strip()
        m3u_use_url = bool(req.get('m3uUseUrl', cfg['m3uUseUrl']))
        hls_mode = str(req.get('hlsMode') or cfg['hlsMode']).strip().lower()
        hls_quality = str(req.get('hlsQuality') or cfg['hlsQuality']).strip().lower()
        try:
            if source not in ('jellyfin', 'm3u'):
                raise ValueError('直播源类型无效')
            if hls_mode not in ('copy', 'transcode'):
                raise ValueError('网页播放模式无效')
            if hls_quality not in ('high', 'mid', 'low'):
                raise ValueError('网页转码档位无效')
            new_cfg = {'source': source, 'm3uPath': m3u_path, 'm3uUrl': m3u_url,
                       'm3uUseUrl': m3u_use_url, 'hlsMode': hls_mode, 'hlsQuality': hls_quality,
                       'hlsMaxSessions': LIVE_HLS_MAX_SESSIONS}
            if source == 'm3u' or action == 'test':
                if m3u_use_url:
                    ok, _u, err = validate_live_playlist_url(m3u_url)
                else:
                    ok, _p, err = validate_live_playlist_path(m3u_path)
                if not ok:
                    raise ValueError(err)
            if action == 'test':
                check_cfg = dict(new_cfg)
                check_cfg['source'] = 'm3u'
                old = load_live_config()
                try:
                    save_live_config(check_cfg)
                    channels, _key = read_m3u_source(refresh=True)
                finally:
                    save_live_config(old)
                if not channels:
                    raise ValueError('清单解析成功但没有可用频道，请检查 m3u 内容')
                self._json({'ok': True, 'count': len(channels),
                            'sample': [c['name'] for c in channels[:5]]})
                access_log(self._cli_ip(), 'POST', '/api/live/config', 200, 'action=test count=%d' % len(channels))
                return
            if action == 'refresh':
                if source == 'm3u':
                    save_live_config(new_cfg)
                    channels, _key = read_m3u_source(refresh=True)
                else:
                    save_live_config(new_cfg)
                    channels = live_channels(refresh=True)
                self._json({'ok': True, 'refreshed': True, 'count': len(channels),
                            'config': public_live_config()})
                access_log(self._cli_ip(), 'POST', '/api/live/config', 200, 'action=refresh count=%d' % len(channels))
                return
            if action != 'save':
                raise ValueError('不支持的操作：%s' % action)
            save_live_config(new_cfg)
            self._json({'ok': True, 'saved': True, 'config': public_live_config()})
            access_log(self._cli_ip(), 'POST', '/api/live/config', 200,
                       'action=save source=%s useUrl=%s' % (source, m3u_use_url))
        except ValueError as e:
            self._json({'ok': False, 'error': str(e)}, 400)
        except VoiceCastError as e:
            self._json({'ok': False, 'error': str(e), 'code': e.code}, e.status)
        except Exception as e:
            sys.stderr.write('save live config failed: %s\n' % e)
            self._json({'ok': False, 'error': '保存失败：%s' % str(e)[:160]}, 500)

    def _live_channels_get(self, q):
        """返回当前直播源频道列表（可按 server / refresh 指定）。"""
        server = (q.get('server') or [''])[0] or (self.headers.get('X-Upstream-Code') or '').strip()
        refresh = str((q.get('refresh') or [''])[0]).strip().lower() in ('1', 'true', 'yes')
        try:
            channels = live_channels(server, refresh=refresh)
        except Exception as e:
            self._json({'ok': False, 'error': str(e)}, 502)
            return
        self._json({'ok': True, 'channels': channels, 'count': len(channels),
                    'source': load_live_config()['source'],
                    'server': server or DEFAULT_UPSTREAM_CODE})

    def _live_hls_playlist(self, channel_id, q, raw_query):
        """网页直播 HLS 播放列表：按需启动 ffmpeg 会话，并为每个分片生成签名 URL。"""
        sid = str((q.get('hls') or [''])[0]).strip()
        if not re.match(r'^[A-Za-z0-9_-]{4,64}$', sid):
            self._json({'ok': False, 'error': '缺少播放会话 ID (hls)', 'code': 'bad_request'}, 400)
            return
        mode = str((q.get('mode') or ['copy'])[0]).strip().lower()
        quality = str((q.get('quality') or ['high'])[0]).strip().lower()
        server = str((q.get('server') or [''])[0]).strip()
        try:
            src = live_channel_source(channel_id, server=server)
            sess = start_live_hls_session(channel_id, sid, mode, quality,
                                          src['path'], self._cli_ip())
            with open(sess['playlist'], encoding='utf-8', errors='replace') as f:
                txt = f.read()
        except VoiceCastError as e:
            self._json({'ok': False, 'error': str(e), 'code': e.code}, e.status)
            return
        except Exception as e:
            sys.stderr.write('live hls playlist failed: %s\n' % e)
            self._json({'ok': False, 'error': '直播播放列表生成失败: %s' % e,
                        'code': 'hls_failed'}, 502)
            return
        canon_query = strip_stream_auth_query(raw_query or '')
        cid_enc = urllib.parse.quote(str(channel_id), safe='')
        sid_enc = urllib.parse.quote(sid, safe='')
        lines = []
        for line in txt.splitlines():
            s = line.strip()
            if not s or s.startswith('#'):
                lines.append(line)
                continue
            seg_path = '/live/%s/segment/%s/%s' % (cid_enc, sid_enc, urllib.parse.quote(s, safe=''))
            sig = sign_stream_query(seg_path, canon_query)
            qs = (canon_query + ('&' if canon_query else '') + sig) if sig else canon_query
            lines.append(seg_path + ('?' + qs if qs else ''))
        body = ('\n'.join(lines) + '\n').encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/vnd.apple.mpegurl; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _live_hls_segment(self, sid, seg):
        """提供已签名访问的直播 HLS TS 分片。"""
        sid = str(sid or '')
        seg = str(seg or '')
        if not re.match(r'^[A-Za-z0-9_-]{4,64}$', sid) or not re.match(r'^seg\d+\.ts$', seg):
            self._json({'ok': False, 'error': '无效的分片地址'}, 400)
            return
        with LIVE_HLS_LOCK:
            sess = LIVE_HLS_SESSIONS.get(sid)
        fpath = os.path.join(sess['dir'], seg) if sess else ''
        try:
            with open(fpath, 'rb') as f:
                body = f.read()
        except OSError:
            self._json({'ok': False, 'error': '分片已过期'}, 404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp2t')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _live_cast(self, req):
        """直播投屏：频道 ID/名称 → Jellyfin PlaybackInfo → 电视直连 NAS 拉 TS 流。"""
        cid = str(req.get('channelId') or req.get('id') or '').strip()
        name = str(req.get('channelName') or req.get('name') or '').strip()
        server = str(req.get('server') or '').strip()
        if not cid and name:
            pool = live_channels(server)
            hit = next((c for c in pool if c['name'] == name), None)
            if not hit:
                hit = next((c for c in pool if name.lower() in c['name'].lower()), None)
            if not hit:
                self._json({'ok': False, 'error': '未找到频道: %s' % name,
                            'code': 'channel_not_found'}, 404)
                return
            cid, server, name = hit['id'], hit['server'], hit['name']
        if not cid:
            self._json({'ok': False, 'error': '缺少 channelId 或频道名',
                        'code': 'bad_request'}, 400)
            return
        # 直播 quality 仅在转码档位生效；transcode=False 时不传 quality，
        # 避免 normalize_cast_options 的 quality 优先级把 direct 覆盖成转码档。
        opts = normalize_cast_options({
            'transcode': _as_bool(req.get('transcode'), True),
            'subtitleMode': 'off',
        })
        if opts['transcode']:
            q = str(req.get('quality') or 'high').strip().lower()
            if q in ('high', 'mid', 'low'):
                opts['quality'] = q
                opts['mode'] = q
        want_dev = str(req.get('device') or '').strip()
        speaker = str(req.get('speaker') or '').strip()
        room = str(req.get('room') or '').strip()
        ctrl = str(req.get('controlURL') or '').strip()
        svc = str(req.get('avTransportService') or _DLNA_AVT_SVC)
        try:
            src = live_channel_source(cid, server=server)
            if not name:
                name = next((c['name'] for c in live_channels(src['server'])
                             if c['id'] == cid), cid)
            if not room and speaker:
                room = _speaker_room(_cast_store_snapshot(), speaker)
            if ctrl:
                host = urllib.parse.urlparse(ctrl).hostname or ''
                if not re.match(r'^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)', host):
                    raise VoiceCastError(400, '仅允许局域网设备', 'bad_device')
                dev = {'name': str(req.get('deviceName') or ''), 'host': host,
                       'controlURL': ctrl, 'avTransportService': svc}
            else:
                dev = pick_cast_device_for_room(want_dev, room)
            base = DLNA_STREAM_BASE
            stream = live_stream_url(base, cid, opts['transcode'], opts['quality'], src['server'])
            out = dlna_send_live_play(dev.get('controlURL'),
                                      dev.get('avTransportService') or _DLNA_AVT_SVC,
                                      {'name': name}, stream)
            dev_info = {'name': dev.get('name') or '', 'host': dev.get('host') or ''}
            remember_cast_context('live-' + cid, {
                'uid': int(_default_uid()),
                'speaker': speaker,
                'device': dev_info['host'],
                'deviceName': dev_info['name'],
                'room': room,
                'controlURL': dev.get('controlURL') or '',
                'avService': dev.get('avTransportService') or _DLNA_AVT_SVC,
                'title': name,
                'display': '直播 · ' + name,
                'position': 0.0,
                'duration': 0.0,
                'live': True,
                'channelId': cid,
                'channelName': name,
                'server': src['server'],
                'source': 'live_cast',
                'streamBase': base,
                'transcode': opts['transcode'],
                'mode': opts['mode'],
                'quality': opts['quality'],
            })
            self._json({'ok': True, 'live': True, 'channelId': cid, 'channelName': name,
                        'display': '直播 · ' + name, 'device': dev_info,
                        'url': out['url'], 'transcode': opts['transcode'], 'options': opts})
            access_log(self.client_address[0], 'POST', '/api/live/cast', 200,
                       'channel=%s dev=%s %s room=%s speaker=%s' % (
                           name, dev_info['name'],
                           'transcode' if opts['transcode'] else 'direct',
                           room or '-', speaker or '-'))
        except VoiceCastError as e:
            self._json({'ok': False, 'error': str(e), 'code': e.code}, e.status)
            access_log(self.client_address[0], 'POST', '/api/live/cast', e.status, str(e)[:120])
        except Exception as e:
            sys.stderr.write('live cast failed: %s\n' % e)
            self._json({'ok': False, 'error': '直播投屏失败: %s' % e, 'code': 'cast_failed'}, 502)
            access_log(self.client_address[0], 'POST', '/api/live/cast', 502, str(e)[:120])

    def _live_stream(self, channel_id, q, transcode=False):
        """直播 TS 流：直推上游单播源或 ffmpeg 转 H264/AAC；电视断开即释放 udpxy 连接。"""
        cli = self.client_address[0]
        server = (q.get('server') or [''])[0] or (self.headers.get('X-Upstream-Code') or '').strip()
        try:
            src = live_channel_source(channel_id, server=server)
        except VoiceCastError as e:
            self._json({'ok': False, 'error': str(e), 'code': e.code}, e.status)
            return
        opts = normalize_cast_options({'transcode': transcode,
                                       'quality': (q.get('quality') or ['high'])[0]})
        do_transcode = bool(transcode and opts['transcode'])
        sess = {'channelId': channel_id, 'cli': cli, 'start_ts': time.time(),
                'path': src['path'], 'transcode': do_transcode, 'stopped': False, 'proc': None}
        with LIVE_LOCK:
            LIVE_SESSIONS[(cli, channel_id)] = sess
        self.send_response(200)
        self.send_header('Content-Type', 'video/mpeg')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('transferMode.dlna.org', 'Streaming')
        self.send_header('Connection', 'close')
        self.close_connection = True
        self._cors()
        self.end_headers()
        proc = None
        t_err = None
        try:
            if do_transcode:
                proc = subprocess.Popen(build_live_ffmpeg_cmd(src['path'], opts),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                sess['proc'] = proc

                def _drain_err():
                    try:
                        for _ in proc.stderr:
                            pass
                    except Exception:
                        pass

                t_err = threading.Thread(target=_drain_err, daemon=True)
                t_err.start()
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                req = urllib.request.Request(src['path'], headers={'User-Agent': 'home-cast-gateway'})
                with urllib.request.urlopen(req, context=SSL_CTX, timeout=30) as r:
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError,
                urllib.error.URLError, socket.timeout):
            pass
        finally:
            with LIVE_LOCK:
                if LIVE_SESSIONS.get((cli, channel_id)) is sess:
                    LIVE_SESSIONS.pop((cli, channel_id), None)
            if proc is not None:
                try:
                    if not sess['stopped']:
                        proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                if t_err is not None:
                    t_err.join(timeout=2)
            live_close_stream(src)
            access_log(cli, 'GET', '/live/' + channel_id, 200,
                       'LIVE mode=%s q=%s src=%s' % (
                           'transcode' if do_transcode else 'direct',
                           opts['quality'], src['path'][:60]))

    def _dlna_stream(self, item, q):
        """给电视的标准 TS 流：按 Web 端设置的档位/音轨/字幕生成，边转边推。

        无参数（语音/音响推送的默认链路）等价于 quality=high + atrack=0 + sub=auto。
        quality=audio 时视频流原样拷贝、只把所选音轨转 AAC，不烧字幕。
        """
        cli = self.client_address[0]
        now = time.time()
        opts = normalize_cast_options({
            'quality': (q.get('quality') or ['high'])[0],
            'audioTrack': (q.get('atrack') or ['0'])[0],
            'subtitle': (q.get('sub') or ['auto'])[0],
        })
        req_start = q.get('start', ['0'])[0]
        try:
            start = max(0.0, float(req_start))
        except Exception:
            start = 0.0
        # DLNA 时间跳转：电视遥控器拖动进度条时通常重发 GET 并带
        # TimeSeekRange.dlna.org: npt=<秒/时:分:秒>-，按该起点重启 ffmpeg。
        header_seek = parse_dlna_time_seek(self.headers.get('TimeSeekRange.dlna.org'))
        if header_seek is not None:
            start = max(0.0, header_seek)
        # 老电视 DLNA 会对无时长流周期性断开重连且总带 start=0；
        # 同一 IP 短时间内重连同一条目，自动从上一次进度续播，避免从头开始。
        resumed = False
        with DLNA_RESUME_LOCK:
            prev = DLNA_RESUME.get((cli, item))
        if header_seek is None and start == 0 and prev and prev.get('end_ts') and 0 < now - prev['end_ts'] < 30:
            played = (prev['end_ts'] - prev['start_ts']
                      - float(prev.get('paused_total') or 0))
            if played > 15:
                start = prev['offset'] + played
                resumed = True
        # 取投屏上下文（语音绑定账号/说话音箱/剧集信息/时长），用于本地进度与回写绿联
        ctx = get_cast_context(item)
        if not ctx or (time.time() - float(ctx.get('ts') or 0) > 6 * 3600):
            b0 = match_binding('')
            ctx = {'uid': int(b0['uid']), 'speaker': '', 'device': cli, 'source': 'dlna_stream'}
        uid = int(ctx.get('uid') or _default_uid())
        meta = {
            'title': ctx.get('title') or '',
            'seriesName': ctx.get('seriesName') or '',
            'season': ctx.get('season') or 0,
            'episode': ctx.get('episode') or 0,
            'speaker': ctx.get('speaker') or '',
            'device': ctx.get('device') or cli,
            'source': ctx.get('source') or 'dlna_stream',
        }
        dur = float(ctx.get('duration') or 0)
        if dur <= 0:
            dur = float(item_duration_seconds(item) or 0)
        sess = {
            'offset': start, 'start_ts': now, 'end_ts': None,
            'uid': uid, 'item': item, 'meta': meta, 'duration': dur,
            'paused_at': None, 'paused_total': 0.0, 'last_ug_ts': 0.0,
            'last_tick': now, 'position': start,
        }
        with DLNA_RESUME_LOCK:
            old_sess = DLNA_RESUME.get((cli, item))
            if (header_seek is not None and isinstance(old_sess, dict)
                    and not old_sess.get('end_ts')):
                old_sess['superseded'] = True
                old_sess['stopped'] = True
            DLNA_RESUME[(cli, item)] = sess

        path, name = item_file_path(item)
        if not path or not os.path.isfile(path):
            self._json({'error': '片源路径不可达'}, 404)
            return
        # 音轨：Web 端选定第 N 条音轨（-map 0:a:N），超出文件实际轨数时回退第 0 条
        atrack = int(opts['audioTrack'] or 0)
        auds = probe_audio_tracks(path)
        if auds and atrack >= len(auds):
            atrack = 0
        # 字幕：仅视频转码档位按 Web 端设置烧录；原画+AAC 与语音默认之外的 off 均不烧
        ass = None
        burn = False
        sub_key = subtitle_track_key(opts)
        if cast_subtitle_required(opts):
            ass = subtitle_cache_path(item, sub_key)
            if subtitle_state(item, sub_key) == 'idle':
                # 后台预抽（同一 item + 轨只跑一条）；投屏弹窗已提前触发，这里兜底并最多等 20s
                start_subtitle_job(item, path, sub_key)
            for _ in range(40):
                if subtitle_state(item, sub_key) != 'pending':
                    break
                time.sleep(0.5)
            burn = os.path.isfile(ass) and os.path.getsize(ass) > 0
        cmd = build_dlna_ffmpeg_cmd(path, opts, start=start, atrack=atrack, ass=ass, burn=burn)
        self.send_response(200)
        self.send_header('Content-Type', 'video/mpeg')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('transferMode.dlna.org', 'Streaming')
        if dur > 0:
            # 告知电视本流支持 DLNA 时间跳转（不是字节 Range），拖动进度条时按 npt 重连
            self.send_header('X-AvailableSeekRange', '1 npt=0-%d' % int(dur))
        if header_seek is not None:
            if dur > 0:
                self.send_header('TimeSeekRange.dlna.org',
                                 'npt=%.3f-%.3f/%.3f' % (start, dur, dur))
            else:
                self.send_header('TimeSeekRange.dlna.org', 'npt=%.3f-' % start)
        self.send_header('Connection', 'close')
        self.close_connection = True
        self._cors()
        self.end_headers()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err_chunks = []

        def _read_ff_progress():
            """实时读取 ffmpeg -progress：拿到编码器实际输出时间戳，避免管道堵塞。"""
            try:
                for raw in proc.stderr:
                    line = raw.decode('utf-8', 'ignore').strip()
                    if line.startswith(('out_time_us=', 'out_time_ms=')):
                        try:
                            val = float(line.split('=', 1)[1])
                            if val > 0:
                                sess['media_pos'] = val / 1000000.0
                                sess['media_pos_ts'] = time.time()
                        except Exception:
                            pass
                    elif line:
                        err_chunks.append(line)
                        if len(err_chunks) > 40:
                            del err_chunks[:-40]
            except Exception:
                pass

        t_err = threading.Thread(target=_read_ff_progress, daemon=True)
        t_err.start()
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                # 播放中每 10s 记一次本地进度（ffmpeg 输出时间戳优先，墙钟兜底）
                tnow = time.time()
                if tnow - float(sess.get('last_tick') or now) >= 10.0:
                    sess['last_tick'] = tnow
                    if not sess.get('paused_at') and not sess.get('stopped'):
                        pos = session_position(sess, tnow)
                        sess['position'] = pos
                        progress_tick(sess, pos, paused=False, force_report=False, now=tnow)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            ended = time.time()
            # ffmpeg 正常退出（rc=0）说明整集已全部输出完；用户停止/提前断线时进程仍在或非 0
            ff_rc = proc.poll()
            if ff_rc is None and not sess.get('stopped'):
                try:
                    ff_rc = proc.wait(timeout=0.3)
                except Exception:
                    ff_rc = proc.poll()
            ff_finished = (ff_rc == 0) and not sess.get('stopped')
            with DLNA_RESUME_LOCK:
                cur = DLNA_RESUME.get((cli, item))
                if cur and cur.get('start_ts') == now:
                    cur['end_ts'] = ended
            # 收尾进度：流自然播完或电视断开/停止时记录并回写；
            # 被新的跳转/重投取代的旧流不再回写，避免覆盖跳转后的进度。
            if not sess.get('superseded'):
                pos = float(start or 0)
                try:
                    pos = session_position(sess, ended)
                    sess['position'] = pos
                    progress_tick(sess, pos, paused=bool(sess.get('stopped')),
                                  force_report=True, now=ended)
                except Exception as e:
                    sys.stderr.write('final progress %s failed: %s\n' % (item, e))
                # 整集自然播完：按剩余缓冲时长延迟后自动把下一集推到同一电视
                try:
                    if maybe_auto_next(item, sess, ff_finished, pos):
                        access_log(cli, 'AUTO-NEXT', '/dlna/' + item, 200,
                                   'queued ff_rc=%s pos=%.1f dur=%.1f' % (
                                       ff_rc, pos, float(sess.get('duration') or 0)))
                except Exception as e:
                    sys.stderr.write('auto-next schedule %s failed: %s\n' % (item, e))
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            t_err.join(timeout=3)
            err = '\n'.join(err_chunks)
            if err:
                sys.stderr.write('dlna ffmpeg[%s]: %s\n' % (item, err[:600]))
        access_log(cli, 'GET', '/dlna/' + item, 200,
                   'DLNA mode=%s atrack=%s sub=%s:%s burn=%s start=%.1f%s uid=%s%s' % (
                       opts['mode'], atrack, opts['subtitleMode'], opts['subtitleTrack'],
                       int(burn), start, ' RESUMED' if resumed else '', uid,
                       ' TIME_SEEK' if header_seek is not None else ''))


def xml_escape(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;').replace("'", '&apos;'))


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == '__main__':
    try:
        login()
    except Exception as e:
        sys.stderr.write('startup login failed (will retry on demand): %s\n' % e)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stderr.write('[%s] ugreen-server listening on %s:%d -> %s\n' %
                     (time.strftime('%H:%M:%S'), HOST, PORT, UPSTREAM))
    srv.serve_forever()
