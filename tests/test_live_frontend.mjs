// 直播双源配置与网页 HLS 播放器前端静态检查（无浏览器依赖）
import fs from 'node:fs';
import path from 'node:path';

const root = path.dirname(path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1')));
const html = fs.readFileSync(path.join(root, 'src', 'index.html'), 'utf8');
const failures = [];
function chk(name, cond, extra = '') {
  console.log((cond ? 'PASS ' : 'FAIL ') + name + (cond ? '' : ' | ' + extra));
  if (!cond) failures.push(name);
}

chk('引入本地离线 hls.js', /<script\s+src="\/hls\.min\.js"><\/script>/.test(html));
chk('存在本地 hls.min.js 资源', fs.existsSync(path.join(root, 'src', 'hls.min.js')));
for (const id of ['liveCfgSection', 'liveSrcSelect', 'liveLocSelect', 'liveM3uPath', 'liveM3uUrl',
  'liveHlsMode', 'liveHlsQuality', 'btnLiveCfgSave', 'btnLiveCfgTest', 'btnLiveCfgRefresh',
  'livePlayerOverlay', 'liveVideo', 'liveWebMode', 'btnLiveWebCast', 'btnLiveWebStop', 'btnLiveWebRetry']) {
  chk('页面元素 #' + id, html.includes('id="' + id + '"'));
}
for (const fn of ['openLiveCfg', 'saveLiveCfg', 'syncLiveCfgForm', 'liveCfgPayload', 'openLiveWebPlay',
  'startLiveWebStream', 'stopLiveWebPlay', 'liveWebPlayUrl', 'liveLogoUrl']) {
  chk('实现函数 ' + fn + '()', new RegExp('function\\s+' + fn + '\\s*\\(').test(html));
}
chk('频道卡片含网页看与投屏双入口', html.includes('data-liveplay=') && html.includes('data-livecast='));
chk('直播页显示当前直播源类型', html.includes('live-source-tag') && html.includes('btnLiveCfg'));
chk('网页播放用 Hls 与 withMediaToken', html.includes('new Hls(') && html.includes('withMediaToken(mediaUrl('));
chk('投屏时停止网页直播', /stopLiveWebPlay\(true\);[\s\S]{0,400}\/api\/live\/cast/.test(html));
chk('投屏后轮询停止网页直播', /function stopWebPlayback[\s\S]{0,300}stopLiveWebPlay\(true\)/.test(html));
chk('停止时释放 HLS 会话', html.includes("'/api/live/hls/stop'"));
chk('网页播放隐藏进度条（独立播放器无 seek）', !/id="livePlayerOverlay"[\s\S]{0,1600}class="seek"/.test(html));
chk('m3u 分组顺序覆盖', html.includes("'特色频道'") && html.includes("'江苏'"));

const blocks = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)].map(m => m[1]).filter(s => s.trim());
chk('内联脚本语法正确', blocks.length > 0 && blocks.every(b => { try { new Function(b); return true; } catch { return false; } }));

console.log('\n合计 ' + (failures.length ? 'FAIL ' + failures.length : 'ALL PASS'));
process.exit(failures.length ? 1 : 0);
