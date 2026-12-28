// 快速 NAS 命令封装：读取部署侧 NAS 凭据 env 文件，写完 stdin 后立即 end()，
// 避免 sudo -S bash -s 等 EOF 卡到 timeout。
// 环境变量：NAS_ENV_FILE（默认 ./deploy/nas.env，含 NAS_HOST/NAS_PORT/NAS_USER/NAS_PASS），
// PLINK_PATH（默认 plink，可指向 PuTTY plink 绝对路径）。
import { readFileSync } from 'fs';
import { spawn } from 'child_process';

const ENV_PATH = process.env.NAS_ENV_FILE || './deploy/nas.env';
const PLINK = process.env.PLINK_PATH || 'plink';

function loadNasEnv() {
  const cfg = {};
  for (const line of readFileSync(ENV_PATH, 'utf8').split('\n')) {
    const m = line.match(/^\s*([A-Z_]+)\s*=\s*(.*?)\s*$/);
    if (m && !m[2].startsWith('#')) cfg[m[1]] = m[2];
  }
  return cfg;
}

export function runOnNas(cmd, { sudo = false, timeout = 30000 } = {}) {
  const { NAS_HOST, NAS_PORT, NAS_USER, NAS_PASS } = loadNasEnv();
  return new Promise((resolve, reject) => {
    const args = ['-batch', '-pw', NAS_PASS, '-P', NAS_PORT];
    args.push(`${NAS_USER}@${NAS_HOST}`);
    if (sudo) args.push('sudo -S bash -s');
    else args.push(cmd);
    const p = spawn(PLINK, args, { stdio: ['pipe', 'pipe', 'pipe'] });
    let out = '';
    p.stdout.on('data', d => { out += d.toString(); });
    p.stderr.on('data', d => { out += d.toString(); });
    if (sudo) {
      p.stdin.write(NAS_PASS + '\n');
      p.stdin.write(cmd + '\n');
    }
    p.stdin.end();
    const t = setTimeout(() => { try { p.kill(); } catch {} }, timeout);
    p.on('close', () => { clearTimeout(t); resolve(out.trim()); });
    p.on('error', reject);
  });
}

if (process.argv[1]?.replace(/\\/g, '/').endsWith('/nas.mjs')) {
  const cmd = process.argv.slice(2).join(' ');
  const sudo = process.env.NAS_SUDO === '1';
  const timeout = parseInt(process.env.NAS_TIMEOUT || '30000', 10) || 30000;
  console.log(await runOnNas(cmd || 'echo NAS_OK', { sudo, timeout }));
}
