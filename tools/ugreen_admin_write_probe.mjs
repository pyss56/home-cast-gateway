// 调研：绿联 /Sessions/Playing/Progress 是否只能本人 token 上报，管理员能否替其他用户上报/写入
// 测试条目 2202-episode-17236（雀骨 S2E16，测试前无任何 play_history 记录），结束后按 (2202,17236) 删除测试行。
// 用法：node tools/ugreen_admin_write_probe.mjs   （内部 NAS_SUDO=1 的方式走 sudo）
import { runOnNas } from './nas.mjs';

const py = String.raw`
import json, ssl, re, subprocess, urllib.request

ENV = '/path/to/web-player/.env'  # 按部署侧路径设置
env = {}
for line in open(ENV, encoding='utf-8', errors='ignore'):
    m = re.match(r'^\s*([A-Z_]+)\s*=\s*(.*?)\s*$', line)
    if m: env[m.group(1)] = m.group(2)
U, P = env.get('UGREEN_USER', ''), env.get('UGREEN_PASS', '')
BASE = 'https://127.0.0.1:9443/emby'
CTX = ssl._create_unverified_context()
TEST_ITEM = '2202-episode-17236'
TEST_SID, TEST_FID = 2202, 17236

def call(method, path, body=None, headers=None):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    h = {'Content-Type': 'application/json'}
    h.update(headers or {})
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=15) as r:
            raw = r.read().decode('utf-8', 'ignore')
            return r.status, raw[:160]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'ignore')[:120]
    except Exception as e:
        return 0, type(e).__name__ + ' ' + str(e)[:100]

def login():
    data = json.dumps({'Username': U, 'Pw': P, 'Password': P}).encode()
    req = urllib.request.Request(BASE + '/Users/AuthenticateByName', data=data, headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, context=CTX, timeout=15) as r:
        a = json.loads(r.read().decode('utf-8', 'ignore'))
    u = a.get('User') or {}
    return a['AccessToken'], u.get('Id'), u.get('IsAdministrator') if 'IsAdministrator' in u else (u.get('Policy') or {}).get('IsAdministrator')

def psql(sql):
    sh = "psql -p 5433 -d video -At -F '|' -c " + "'" + sql.replace("'", "'\\''") + "'"
    out = subprocess.run(['su', 'postgres', '-s', '/bin/sh', '-c', sh], capture_output=True, text=True)
    return (out.stdout.strip() or out.stderr.strip()).strip()

def rows():
    return psql("select play_history_id,uid,current_play_time,progress,watch_status from play_history where ug_video_info_id=%s and file_id=%s order by play_history_id" % (TEST_SID, TEST_FID))

def hdr(tok, uid):
    return {
        'X-Emby-Token': tok,
        'X-Emby-Authorization': ('MediaBrowser Client="UgreenProbe", Device="Probe", DeviceId="probe", '
                                  'Version="1.0", UserId="%s", Token="%s"' % (uid, tok)),
    }

tok, admin_uid, is_admin = login()
print('LOGIN uid=%s is_admin=%s token_len=%d' % (admin_uid, is_admin, len(tok or '')))
print('BEFORE rows[%s]=%r' % (TEST_ITEM, rows()))

def step(name, method, path, body=None, headers=None, show_rows=True):
    s, raw = call(method, path, body, headers or hdr(tok, admin_uid))
    print('STEP %-26s %s %s -> HTTP %s %s' % (name, method, path, s, raw.replace('\n', ' ')[:90]))
    if show_rows:
        print('     rows=%r' % rows())

# 1) 管理员 token 读其他用户 Resume / 条目
step('GET other user Resume', 'GET', '/Users/1016/Items/Resume?Limit=1', show_rows=False)
step('GET other user item', 'GET', '/Users/1016/Items/%s' % TEST_ITEM, show_rows=False)
step('GET other user Items', 'GET', '/Users/1016/Items?ParentId=1551&Limit=1', show_rows=False)

# 2) 管理员 token 普通上报（应落到管理员自己 uid）
step('POST progress self', 'POST', '/Sessions/Playing/Progress',
     {'ItemId': TEST_ITEM, 'PositionTicks': 120 * 10**7, 'IsPaused': False, 'EventName': 'timeupdate'})

# 3) 试图用 body 的 UserId 指定其他用户
body = {'ItemId': TEST_ITEM, 'PositionTicks': 121 * 10**7, 'IsPaused': False, 'EventName': 'timeupdate', 'UserId': '1016', 'userId': 1016}
step('POST progress body UserId', 'POST', '/Sessions/Playing/Progress', body)

# 4) 试图用 query 的 UserId
step('POST progress query UserId', 'POST', '/Sessions/Playing/Progress?UserId=1016',
     {'ItemId': TEST_ITEM, 'PositionTicks': 122 * 10**7, 'IsPaused': False, 'EventName': 'timeupdate'})

# 5) 试图用 X-Emby-Authorization 头里的 UserId=1016（token 仍是管理员的）
step('POST progress auth-hdr UserId', 'POST', '/Sessions/Playing/Progress',
     {'ItemId': TEST_ITEM, 'PositionTicks': 123 * 10**7, 'IsPaused': False, 'EventName': 'timeupdate'},
     headers={'X-Emby-Token': tok, 'X-Emby-Authorization': ('MediaBrowser Client="UgreenProbe", Device="Probe", DeviceId="probe", Version="1.0", UserId="1016", Token="%s"' % tok)})

# 6) Emby 风格的管理员替用户改 UserData / 标记已播
step('POST other UserData', 'POST', '/Users/1016/Items/%s/UserData' % TEST_ITEM,
     {'PlaybackPositionTicks': 124 * 10**7, 'Played': False})
step('POST other PlayedItems', 'POST', '/Users/1016/Items/%s/PlayedItems' % TEST_ITEM, {})
step('POST other Playing', 'POST', '/Users/1016/Items/%s/Playing' % TEST_ITEM,
     {'PositionTicks': 125 * 10**7, 'CanSeek': True, 'IsPaused': False, 'IsMuted': False})

# 7) 清理并确认
print('CLEANUP deleted=%s' % psql("delete from play_history where ug_video_info_id=%s and file_id=%s" % (TEST_SID, TEST_FID)))
print('AFTER rows[%s]=%r' % (TEST_ITEM, rows()))
print('TOTAL rows=%s' % psql("select count(*) from play_history"))
`;
const b64 = (s) => Buffer.from(s, 'utf8').toString('base64');
const cmd = [
  `echo '${b64(py)}' > /tmp/ug_wp.b64`,
  `base64 -d /tmp/ug_wp.b64 > /tmp/ug_wp.py`,
  `python3 /tmp/ug_wp.py`,
  `rm -f /tmp/ug_wp.py /tmp/ug_wp.b64`,
].join('; ');
const out = await runOnNas(cmd, { sudo: true, timeout: 90000 });
console.log(out);
