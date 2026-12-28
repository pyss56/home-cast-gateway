// 通过 sudo base64 从 NAS 拉取文件到本地。
// 用法: MSYS_NO_PATHCONV=1 node nas_get.mjs <remote_abs_path> <local_file>
import { runOnNas } from './nas.mjs';
import fs from 'fs';

const [remote, local] = process.argv.slice(2);
if (!remote || !local) {
  console.error('usage: node nas_get.mjs <remote> <local>');
  process.exit(2);
}
const out = await runOnNas(`base64 -w0 '${remote}'`, { sudo: true, timeout: 60000 });
const clean = out
  .replace(/Could not chdir to home directory [^\n]*/g, '')
  .replace(/(?:\/bin\/)?bash: [^\n]*\.bashrc[^\n]*/g, '')
  .replace(/\[sudo\] password for [^:]+:\s*/g, '')
  .replace(/\s+/g, '');
const buf = Buffer.from(clean, 'base64');
fs.writeFileSync(local, buf);
console.log('pulled', remote, buf.length, 'bytes ->', local);
