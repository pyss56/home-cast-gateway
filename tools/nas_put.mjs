// 通过 sudo 分块 base64 上传本地文件到 NAS。
// 用法: MSYS_NO_PATHCONV=1 node nas_put.mjs <local_file> <remote_abs_path> [mode]
import { runOnNas } from './nas.mjs';
import fs from 'fs';
import crypto from 'crypto';

const [local, remote, mode = ''] = process.argv.slice(2);
if (!local || !remote) {
  console.error('usage: node nas_put.mjs <local> <remote> [mode]');
  process.exit(2);
}
const buf = fs.readFileSync(local);
const b64 = buf.toString('base64');
const chunk = 7000;
const chunks = [];
for (let i = 0; i < b64.length; i += chunk) chunks.push(b64.slice(i, i + chunk));
const tmp = '/tmp/.wb_put_' + crypto.randomBytes(5).toString('hex') + '.b64';
for (let i = 0; i < chunks.length; i += 3) {
  const group = chunks.slice(i, i + 3).map(c => `'${c}'`).join('');
  const out = await runOnNas(`printf '%s' ${group} >> '${tmp}'`, { sudo: true, timeout: 30000 });
  if (!/^\s*$/.test(out.replace(/Could not chdir.*|bash: .*\.bashrc.*|\[sudo\].*/g, ''))) {
    console.error('chunk write output:', out);
  }
}
const modeCmd = mode ? ` && chmod ${mode} '${remote}'` : '';
const fin = await runOnNas(`base64 -d '${tmp}' > '${remote}'${modeCmd} && rm -f '${tmp}' && stat -c '%s %a %U:%G' '${remote}' && md5sum '${remote}'`, { sudo: true, timeout: 30000 });
console.log('local ', buf.length, crypto.createHash('md5').update(buf).digest('hex'));
console.log('remote', fin.split(/\r?\n/).slice(-3).join(' | '));
