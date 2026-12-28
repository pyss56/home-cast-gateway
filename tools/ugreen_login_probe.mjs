// 探测绿联 Emby 兼容层登录：对给定用户名依次尝试 NAS_PASS / 后端 UGREEN_PASS
// 用法（需 NAS_SUDO=1 在 NAS 上读后端 .env）：node tools/ugreen_login_probe.mjs <用户名1> <用户名2> [...]
// 只输出 OK/FAIL 状态与 uid，不打印密码与 token。
import { readFileSync } from 'fs';
import { runOnNas } from './nas.mjs';

const ENV_PATH = process.env.NAS_ENV_FILE || './deploy/nas.env';
const REMOTE_ENV = process.env.HCG_REMOTE_ENV || '/path/to/web-player/.env';
const cfg = {};
for (const line of readFileSync(ENV_PATH, 'utf8').split('\n')) {
  const m = line.match(/^\s*([A-Z_]+)\s*=\s*(.*?)\s*$/);
  if (m && !m[2].startsWith('#')) cfg[m[1]] = m[2];
}
const names = process.argv.slice(2);
const py = `
import json, ssl, re, urllib.request
env = {}
for line in open('${REMOTE_ENV}', encoding='utf-8', errors='ignore'):
    m = re.match(r'^\\s*([A-Z_]+)\\s*=\\s*(.*?)\\s*$', line)
    if m: env[m.group(1)] = m.group(2)
ug_user = env.get('UGREEN_USER', '')
ug_pass = env.get('UGREEN_PASS', '')
inp = json.load(open('/tmp/ug_login.json'))
pwds = [('nas_pass', inp['nas_pass']), ('ug_pass', ug_pass)]
names = list(inp['names'])
if ug_user and ug_user not in names: names.append(ug_user)
ctx = ssl._create_unverified_context()
for name in names:
    for label, pw in pwds:
        if not pw: continue
        body = json.dumps({'Username': name, 'Pw': pw, 'Password': pw}).encode()
        req = urllib.request.Request('https://127.0.0.1:9443/emby/Users/AuthenticateByName', data=body, headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
                a = json.loads(r.read().decode('utf-8', 'ignore'))
            u = a.get('User') or {}
            print('OK   %-6s + %-8s -> uid=%s IsAdmin=%s' % (name, label, u.get('Id'), u.get('IsAdministrator') if 'IsAdministrator' in u else (u.get('Policy') or {}).get('IsAdministrator')))
        except urllib.error.HTTPError as e:
            print('FAIL %-6s + %-8s -> %s' % (name, label, e.code))
        except Exception as e:
            print('ERR  %-6s + %-8s -> %s %s' % (name, label, type(e).__name__, str(e)[:80]))
`;
const inp = { names, nas_pass: cfg.NAS_PASS };
const b64 = (s) => Buffer.from(s, 'utf8').toString('base64');
const cmd = [
  `echo '${b64(JSON.stringify(inp))}' > /tmp/ug_c.b64`,
  `echo '${b64(py)}' > /tmp/ug_p.b64`,
  `base64 -d /tmp/ug_c.b64 > /tmp/ug_login.json`,
  `base64 -d /tmp/ug_p.b64 > /tmp/ug_probe.py`,
  `python3 /tmp/ug_probe.py`,
  `rm -f /tmp/ug_login.json /tmp/ug_c.b64 /tmp/ug_probe.py /tmp/ug_p.b64`,
].join('; ');
const out = await runOnNas(cmd, { sudo: true, timeout: 60000 });
console.log(out);
