/* 前端行为测试：Web 端统一设置（转码档位 / 音轨 / 字幕）驱动投屏请求。
   本地静态页 + 拦截 API，不触碰线上服务。 */
import fs from 'node:fs';
import http from 'node:http';
import { chromium } from 'playwright';

const EXE = process.env.CHROME_EXECUTABLE || undefined;
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const HERE = path.dirname(fileURLToPath(import.meta.url));
const html = fs.readFileSync(path.join(HERE, '..', 'src', 'index.html'), 'utf8');
const srv = http.createServer((req, res) => {
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end(html);
});
await new Promise(r => srv.listen(0, '127.0.0.1', r));
const port = srv.address().port;

const browser = await chromium.launch(EXE ? { executablePath: EXE } : {});
const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
const failures = [];
const chk = (name, cond, extra = '') => {
  console.log((cond ? 'PASS ' : 'FAIL ') + name + (extra ? ' | ' + JSON.stringify(extra) : ''));
  if (!cond) failures.push(name);
};
let castBody = null;
let castSeq = 0;

const TRACKS = {
  ok: true,
  audioTracks: [
    { track: 0, codec: 'aac', channels: 2, lang: 'chi', title: '国语', default: true },
    { track: 1, codec: 'eac3', channels: 6, lang: 'eng', title: '英语 5.1', default: false },
  ],
  subtitleTracks: [
    { track: 0, codec: 'ass', lang: 'chi', title: '简体中文', text: true, default: true },
    { track: 1, codec: 'srt', lang: 'eng', title: 'English', text: true, default: false },
    { track: 2, codec: 'hdmv_pgs_subtitle', lang: 'jpn', title: 'PGS', text: false, default: false },
  ],
  subtitleState: 'ready',
};

await page.route('**/*', async route => {
  const url = route.request().url();
  const p = new URL(url).pathname;
  if (p === '/' || p === '/index.html') return route.continue();
  if (p.includes('/api/dlna/play')) {
    castBody = JSON.parse(route.request().postData() || '{}');
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ ok: true, url: 'http://127.0.0.1:18098/dlna/item', transcode: castBody.mode !== 'direct' }) });
  }
  let body = {};
  if (p.includes('/api/cast/state')) body = { ok: true, seq: castSeq, item: '2223-episode-17545', source: 'dlna_play' };
  else if (p.includes('/api/config')) body = { ok: true, serverName: 'TEST', userId: '91000', username: 'test-user' };
  else if (p.includes('/api/tracks')) body = TRACKS;
  else if (p.includes('/api/dlna/devices')) body = { ok: true, devices: [{ name: '客厅电视', host: '192.0.2.10', controlURL: 'http://192.0.2.10:1234/ctrl', avTransportService: 'urn:schemas-upnp-org:service:AVTransport:1' }] };
  else if (p.includes('/api/subtitle/status')) body = { ok: true, state: 'ready', track: 1 };
  else if (p.includes('/api/subtitle/prewarm')) body = { ok: true, state: 'ready', track: 1 };
  else if (p.includes('/PlaybackInfo')) body = {
    MediaSources: [{
      Container: 'mp4', SupportsTranscoding: false,
      MediaStreams: [
        { Type: 'Video', Codec: 'hevc', Profile: 'Main' },
        { Type: 'Audio', Codec: 'aac' },
        { Type: 'Audio', Codec: 'eac3' },
        { Type: 'Subtitle', Codec: 'ass', DisplayTitle: '简体中文' },
      ],
    }],
  };
  else if (p.includes('/Users/') && p.includes('/Views')) body = { Items: [] };
  else if (p.includes('/Sessions/Playing/Progress')) body = {};
  else body = { Items: [] };
  return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
});

await page.goto('http://127.0.0.1:' + port + '/', { waitUntil: 'load' });
await page.waitForTimeout(350);

const init = await page.evaluate(() => ({
  mode: castPref.mode,
  sel: document.querySelector('#pModeSelect').value,
  dlnaSel: document.querySelector('#dlnaModeSelect').value,
  hasOldButtons: !!document.querySelector('[data-dlna-mode]'),
}));
chk('默认 Web 设置为原画直连且投屏弹窗无独立开关',
  init.mode === 'direct' && init.sel === 'direct' && init.dlnaSel === 'direct' && !init.hasOldButtons, init);

await page.evaluate(async () => {
  const v = document.querySelector('#video');
  v.load = () => {}; v.play = () => Promise.resolve();
  cfg.demo = false; cfg.userId = '91000'; cfg.token = 'TEST';
  await openPlayerEntry({ Id: '2223-episode-17545', Name: '第1期上', Type: 'Episode', SeriesName: '现在就出发' });
});
await page.evaluate(() => openDlnaCast());
await page.waitForTimeout(250);

const opts = await page.evaluate(() => ({
  audios: [...document.querySelectorAll('#dlnaAudioSelect option')].map(o => o.value),
  subs: [...document.querySelectorAll('#dlnaSubSelect option')].map(o => o.value),
}));
chk('投屏弹窗列出音轨与字幕轨',
  opts.audios.join(',') === '0,1' && opts.subs.join(',') === 'off,auto,track:0,track:1,track:2', opts);

// 在投屏弹窗中设置 720p + 第 2 条音轨 + 第 2 条文本字幕
await page.selectOption('#dlnaModeSelect', 'mid');
await page.selectOption('#dlnaAudioSelect', '1');
await page.selectOption('#dlnaSubSelect', 'track:1');
await page.waitForTimeout(200);
const synced = await page.evaluate(() => ({
  castPref,
  playerSel: document.querySelector('#pModeSelect').value,
  saved: JSON.parse(localStorage.getItem('ugreen_web_cast_pref_v2') || '{}'),
}));
chk('投屏设置与播放器模式下拉双向同步并持久化',
  synced.playerSel === 'mid' && synced.castPref.mode === 'mid'
  && synced.castPref.audioTrack === 1 && synced.castPref.subtitleMode === 'track'
  && synced.castPref.subtitleTrack === 1 && synced.saved.mode === 'mid', synced);

await page.click('#btnDlnaCast');
await page.waitForTimeout(250);
chk('投屏请求携带 Web 端全部设置',
  castBody && castBody.mode === 'mid' && castBody.audioTrack === 1
  && castBody.subtitleMode === 'track' && castBody.subtitleTrack === 1
  && castBody.itemId === '2223-episode-17545', castBody);

// 播放器「字」弹窗直接选「关闭字幕」，并同步到投屏设置
await page.evaluate(() => {
  document.querySelector('#player').classList.add('open');
  openTrackPop('sub');
});
await page.waitForTimeout(120);
await page.click('#trackPopBody [data-pick="off"]');
await page.waitForTimeout(120);
const subOff = await page.evaluate(() => castPref.subtitleMode);
chk('播放器字幕弹窗可设置关闭并同步', subOff === 'off', subOff);

// 播放器「声」弹窗可直接选音轨
await page.evaluate(() => openTrackPop('audio'));
await page.waitForTimeout(120);
await page.click('#trackPopBody [data-pick="0"]');
await page.waitForTimeout(120);
const a0 = await page.evaluate(() => castPref.audioTrack);
chk('播放器音轨弹窗可点选音轨', a0 === 0, a0);

// 投屏 seq 递增仍会停播 Web 端
await page.evaluate(() => { document.querySelector('#player').classList.add('open'); });
castSeq = 1;
await page.evaluate(() => syncWebCastPause());
await page.waitForTimeout(150);
const stopped = await page.evaluate(() => ({
  open: document.querySelector('#player').classList.contains('open'),
  toast: document.querySelector('#toast').textContent,
}));
chk('投屏后 Web 端仍自动停播', !stopped.open && stopped.toast.includes('Web 端已停止播放'), stopped);

await browser.close();
srv.close();
console.log('RESULT: failures=' + failures.length + ' ' + JSON.stringify(failures));
process.exit(failures.length ? 1 : 0);
