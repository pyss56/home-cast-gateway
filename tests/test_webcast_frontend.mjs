/* 前端行为测试：投屏后 Web 停播 + HEVC 默认原画直连（仅在真实解码失败时回退转码）。
   使用拦截 API 的本地静态页；页面来源可用 WEB_PLAYER_URL 指定，默认本机 18098。 */
import http from 'node:http';
import { chromium } from 'playwright';

const EXE = process.env.CHROME_EXECUTABLE || undefined;
const WEB_PLAYER_URL = process.env.WEB_PLAYER_URL || 'http://127.0.0.1:18098';
const html = await (await fetch(WEB_PLAYER_URL + '/index.html')).text();
const srv = http.createServer((req, res) => {
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end(html);
});
await new Promise(r => srv.listen(0, '127.0.0.1', r));
const port = srv.address().port;

const browser = await chromium.launch(EXE ? { executablePath: EXE } : {});
const page = await browser.newPage({ viewport: { width: 1200, height: 800 } });
let castSeq = 0;
let transcodeCalls = 0;
const failures = [];
const chk = (name, cond, extra = '') => {
  console.log((cond ? 'PASS ' : 'FAIL ') + name + (extra ? ' | ' + JSON.stringify(extra) : ''));
  if (!cond) failures.push(name);
};

await page.route('**/*', async route => {
  const url = route.request().url();
  const p = new URL(url).pathname;
  if (p === '/' || p === '/index.html') return route.continue();
  let body = {};
  if (p.includes('/api/cast/state')) body = { ok: true, seq: castSeq, item: '2223-episode-17545', source: 'dlna_play' };
  else if (p.includes('/api/config')) body = { ok: true, serverName: 'TEST', userId: '91000', username: 'test-user' };
  else if (p.includes('/PlaybackInfo')) body = {
    MediaSources: [{
      Container: 'mp4', SupportsTranscoding: false,
      MediaStreams: [
        { Type: 'Video', Codec: 'hevc', Profile: 'Main' },
        { Type: 'Audio', Codec: 'aac' },
      ],
    }],
  };
  else if (p.includes('/Users/') && p.includes('/Views')) body = { Items: [] };
  else if (p.includes('/Sessions/Playing/Progress')) body = {};
  else body = { Items: [] };
  return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
});

await page.goto('http://127.0.0.1:' + port + '/', { waitUntil: 'load' });
await page.waitForTimeout(400);

const base = await page.evaluate(() => ({ seq: webCastSeq, timer: !!webCastTimer }));
chk('轮询初始化并建立 seq 基线', base.seq === 0 && base.timer, base);

// 场景 1：HEVC/AAC 默认走原画直连（不自动转码）
await page.evaluate(async () => {
  const v = document.querySelector('#video');
  v.load = () => {}; v.play = () => Promise.resolve();
  cfg.demo = false; cfg.userId = '91000'; cfg.token = 'TEST';
  await openPlayerEntry({ Id: '2223-episode-17545', Name: '第1期上', Type: 'Episode', SeriesName: '现在就出发' });
});
const direct = await page.evaluate(() => ({
  src: document.querySelector('#video').src,
  mode: document.querySelector('#pMode').textContent,
  sel: document.querySelector('#pModeSelect').value,
  open: document.querySelector('#player').classList.contains('open'),
}));
chk('HEVC/AAC 默认原画直连', direct.src.includes('/videos/2223-episode-17545/stream.mp4')
  && direct.mode.includes('直连') && direct.open, direct);

// 场景 2：真实解码失败后才回退 NAS 转码
await page.evaluate(() => {
  window.__tcCalls = 0;
  const orig = window.playWithTranscode;
  window.playWithTranscode = function (...a) { window.__tcCalls++; return orig.apply(this, a); };
  document.querySelector('#video').dispatchEvent(new Event('error'));
});
await page.waitForTimeout(300);
const fb = await page.evaluate(() => ({
  src: document.querySelector('#video').src,
  calls: window.__tcCalls,
  toast: document.querySelector('#toast').textContent,
}));
chk('真实解码失败自动回退转码', fb.src.includes('/transcode/') && fb.toast.includes('已自动切 NAS 转码'), fb);

// 场景 3：投屏 seq 递增 → Web 端自动停止播放
await page.evaluate(() => {
  document.querySelector('#player').classList.add('open');
});
castSeq = 1;
await page.evaluate(() => syncWebCastPause());
await page.waitForTimeout(200);
const stopped = await page.evaluate(() => ({
  open: document.querySelector('#player').classList.contains('open'),
  src: document.querySelector('#video').getAttribute('src'),
  toast: document.querySelector('#toast').textContent,
  seq: webCastSeq,
}));
chk('投屏后 Web 端停止播放并释放视频源', !stopped.open && !stopped.src
  && stopped.toast.includes('Web 端已停止播放') && stopped.seq === 1, stopped);

// 场景 4：seq 未变时不误停播
await page.evaluate(() => {
  document.querySelector('#player').classList.add('open');
  document.querySelector('#video').src = '/videos/2223-episode-17545/stream.mp4';
});
await page.evaluate(() => syncWebCastPause());
await page.waitForTimeout(150);
const same = await page.evaluate(() => document.querySelector('#player').classList.contains('open'));
chk('seq 未变化不误停播', same);

await browser.close();
srv.close();
console.log('RESULT: failures=' + failures.length + ' ' + JSON.stringify(failures));
process.exit(failures.length ? 1 : 0);
