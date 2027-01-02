/* 媒体中心面板（home-cast-gateway）：把 18098 的 Web 播放器嵌入 HA 侧栏，
 * 使用 HA 当前登录令牌鉴权，不再单独输入媒体服务口令。
 *
 * 走 panel_custom（Container 版 HA 可用，不依赖 Supervisor/ingress）。
 * 配置见 README「嵌入 Home Assistant」一节。
 *
 * 鉴权流程：
 *   1) HA 面板 iframe 加载 http://<同机IP>:18098/?ha=1&haOrigin=<HA origin>
 *   2) 面板从 hass.auth.data.access_token 取当前 HA 令牌，以 postMessage
 *      （targetOrigin 精确限定为媒体服务源）发给 iframe
 *   3) 媒体页向同源 /api/ha-login 提交令牌，后端向 HA /api/ 校验后签发
 *      httpOnly Cookie；令牌只经 postMessage，不进 URL 或日志
 *   4) HA 令牌刷新（约 30 分钟）时 hass setter 再次推送新令牌
 */
const MEDIA_CAST_PORT = 18098;
const MEDIA_CAST_ORIGIN = ''; // 如需跨主机/反代，可填完整 origin，如 'https://media.example.com'

class MediaCastPanel extends HTMLElement {
  /* HA 会把 hass 赋给自定义元素，hass.auth.data.access_token 为当前登录令牌 */
  set hass(h) {
    this._hass = h;
    const t = MediaCastPanel.tokenOf(h);
    if (t && t !== this._tok) {
      this._tok = t;
      this._sendToken(t);
    }
  }
  get hass() { return this._hass; }

  static tokenOf(h) {
    try {
      const a = h && h.auth;
      return (a && a.data && a.data.access_token) || (a && a.accessToken) || '';
    } catch (e) { return ''; }
  }

  static mediaOrigin() {
    if (MEDIA_CAST_ORIGIN) return MEDIA_CAST_ORIGIN.replace(/\/+$/, '');
    return location.protocol + '//' + location.hostname + ':' + MEDIA_CAST_PORT;
  }

  _sendToken(tok) {
    const frame = this._frame;
    if (!frame || !frame.contentWindow || !tok) return;
    try {
      frame.contentWindow.postMessage({ type: 'ha-auth', token: tok }, MediaCastPanel.mediaOrigin());
    } catch (e) { /* iframe 未就绪，下一次 hass 更新或 ha-ready 会重试 */ }
  }

  connectedCallback() {
    if (this._ready) return;
    this._ready = true;
    this.style.cssText = 'display:block;width:100%;overflow:hidden';
    const mediaOrigin = MediaCastPanel.mediaOrigin();

    const frame = document.createElement('iframe');
    frame.setAttribute('title', '媒体中心');
    frame.setAttribute('allow', 'fullscreen');
    frame.style.cssText = 'display:block;width:100%;height:100%;border:0;background:var(--primary-background-color,#f3efe9)';
    this._frame = frame;
    this.appendChild(frame);

    frame.addEventListener('load', () => this._sendToken(this._tok || MediaCastPanel.tokenOf(this._hass)));
    this._onMessage = (ev) => {
      if (ev.origin !== mediaOrigin) return;
      if (ev.data && ev.data.type === 'ha-ready') {
        this._sendToken(this._tok || MediaCastPanel.tokenOf(this._hass));
      }
    };
    window.addEventListener('message', this._onMessage);

    frame.src = mediaOrigin + '/?ha=1&haOrigin=' + encodeURIComponent(location.origin);

    /* 与 home3d-panel.js 同一套高度适配（partial-panel-resolver 优先 + visualViewport 上限） */
    const fit = () => {
      const vh = Math.round(window.innerHeight || document.documentElement.clientHeight || 0);
      let h = 0;
      try {
        const res = this.closest && this.closest('partial-panel-resolver');
        if (res && res.clientHeight > 120) h = res.clientHeight;
      } catch (e) { /* ignore */ }
      if (!h) {
        let n = this.parentElement, first = 0, best = 0;
        while (n && n !== document.body && n !== document.documentElement) {
          const v = n.clientHeight;
          if (!first && v > 200) first = v;
          if (v > best && (!vh || v <= vh + 2)) best = v;
          n = n.parentElement;
        }
        h = first || best || vh;
      }
      let cap = (window.visualViewport && window.visualViewport.height > 120)
        ? Math.round(window.visualViewport.height)
        : (window.innerHeight > 120 ? Math.round(window.innerHeight) : 0);
      try {
        const rect = this.getBoundingClientRect();
        if (rect && rect.top > 0 && cap > 0) cap = Math.round(cap - rect.top);
      } catch (e) { /* ignore */ }
      if (cap > 120 && h > cap) h = cap;
      if (h > 0 && Math.abs(h - (this._h || 0)) > 1) {
        this._h = h;
        this.style.height = Math.round(h) + 'px';
      }
    };
    this._fit = fit;
    fit();
    window.addEventListener('resize', fit);
    window.addEventListener('orientationchange', fit);
    document.addEventListener('visibilitychange', fit);
    if (window.visualViewport) window.visualViewport.addEventListener('resize', fit);
    this._fitTimers = [120, 600, 1600, 3000].map((ms) => setTimeout(fit, ms));
  }

  disconnectedCallback() {
    if (this._onMessage) window.removeEventListener('message', this._onMessage);
    if (this._fit) {
      window.removeEventListener('resize', this._fit);
      window.removeEventListener('orientationchange', this._fit);
      document.removeEventListener('visibilitychange', this._fit);
      if (window.visualViewport) window.visualViewport.removeEventListener('resize', this._fit);
    }
    if (this._fitTimers) this._fitTimers.forEach(clearTimeout);
  }
}

customElements.define('media-cast-panel', MediaCastPanel);
