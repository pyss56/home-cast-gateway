# home-cast-gateway

绿联 NAS 上的 **DLNA 投屏网关 + 绿联/Jellyfin 上游适配器 + 语音桥后端**，附单页 Web 播放器。独立子项目，与 `../xiaomi_voice_bridge` 平级。

> 项目原名 `ugreen-web-player`，2026-12-28 更名为 `home-cast-gateway` 以匹配实际职责。**不是另一套媒体服务器**：媒体库、元数据、搜索选片来自上游 Jellyfin（或绿联）；本项目只补播放服务器不做的投屏控制层。
>
> 更名只涉及项目名与仓库目录；Cookie 名 `ugw_auth`、`UPSTREAM_MODE=ugreen` 等协议标识保持兼容未改。

- 线上部署：NAS（内网地址见部署侧 `.env`，仓库不记录）→ Docker Compose 容器 `home-cast-gateway`，宿主机构建目录 `/path/to/home-cast-gateway/`、数据目录 `/path/to/home-cast-gateway/data/`（挂载为容器 `/data`），端口 `18098`。历史 systemd 方式已移除。
- **上游底座（2026-12-28 起）**：`UPSTREAM_MODE=jellyfin` 指向本机 Jellyfin `http://127.0.0.1:8096`（单账号，静态 API Key 只存 NAS `.env`）；绿联 Emby 兼容层 `UPSTREAM_MODE=ugreen` 保留为可回退配置，两种上游共用同一套独立鉴权与本地进度。
- **鉴权与进度（2026-12-28 起）**：18098 自己实现访问口令、Home Assistant 令牌鉴权与程序密钥（与绿联/Jellyfin 账号体系完全解耦）；播放进度只记在本项目 `.play_progress.json`，**不回写播放服务器**。
- **嵌入 HA（2027-01-02 起）**：以 HA 侧栏「媒体中心」面板嵌入 18098 页面，复用 HA 登录态免密进入，详见「嵌入 Home Assistant」一节。

## 职责边界：为什么还需要这层网关

| 能力 | Jellyfin / 绿联自带 | 18098 网关 |
|---|---|---|
| 片库扫描、元数据、搜索选集、账号登录 | ✅ | 复用上游，不自建 |
| 投屏前统一设档位/第 N 音轨转 AAC/烧中文内封字幕 | ❌（DLNA 靠 XML Profile 自动选流） | ✅ Web `castPref` 统一控制 |
| 哑渲染器自动下一集（继承投屏设置） | ❌ | ✅ 流结束由服务端推下一集 |
| 投屏后 Web 停播、进度不侵入播放服务器 | ❌ | ✅ 本地 `.play_progress.json` |
| 中文口语选集、音箱→档案映射、电视插座联动 | ❌ | 与 `xiaomi_voice_bridge` 契约衔接 |
| 电视直播频道扫描、单播源与 EPG | ✅（Jellyfin Live TV + m3u tuner） | 双源可切换：Jellyfin LiveTV 或直接解析 `jsitv.m3u` |
| 直播频道 TS 直通/转码、网页 HLS 播放、语音换台、停播释放流 | ❌ | ✅ `/api/live/*`（不做进度与 seek） |

语音桥像配 Subsonic 一样只需 `tv_cast_base` + `tv_cast_api_key` 两项；上游是 Jellyfin 还是绿联由 NAS `.env` 的 `UPSTREAM_MODE` 决定，语音桥零感知。**什么时候可以退掉 18098**：电视侧换成可安装客户端（Jellyfin App / 盒子 / Chromecast 等），或上游 DLNA 插件成熟到能稳定指定档位与自动续集。

**媒体文件处理分工（Jellyfin 模式）**：
- 媒体库扫描、元数据、搜索、分集与媒体条目路径来自 Jellyfin API；Jellyfin 与网关挂载同一批媒体目录（Jellyfin 可写、网关只读映射到 `/media/*`，用 `JELLYFIN_PATH_MAP` 对齐路径）。
- Web「原画直连」与 Web 转码：媒体字节经 Jellyfin 的 `/videos/{id}/stream.mp4` 提供（网关代理 Range，转码 ffmpeg 输入也是 Jellyfin HTTP 流）；网关负责鉴权/签名、档位音轨字幕选择、QSV 转码与本地进度。
- 电视 DLNA 投屏 `/dlna/{id}`：本项目 ffmpeg **直接读取挂载的 `/media/*` 文件**做 QSV 转码和字幕烧录，只向 Jellyfin 查条目路径/元数据；`/api/tracks` 与字幕抽取同样直接探测本地挂载文件。因此 Jellyfin 仍然必需（列表、元数据、Web 播放与条目路径都依赖它），但电视投屏的转码不占用 Jellyfin 转码能力。

## Web 浏览、多服务器筛选与剧集折叠

- **多服务器（按编码）**：`.env` 中的 `UPSTREAM_SERVERS`（JSON 数组）可配置任意多台上游，每台有唯一 `code`、`protocol`（`jellyfin` / `ugreen`）、`url`、`username`、`password` 或 `apiKey`、`userId`；`UPSTREAM_DEFAULT_CODE` 指定默认服务器（语音桥与 DLNA 投屏走默认服务器）。未配置 `UPSTREAM_SERVERS` 时自动兼容旧 `UPSTREAM_MODE` + `JELLYFIN_*` / `UGREEN_*` 单服务器字段，默认编码为协议名 `Jellyfin` / `Ugreen`。同协议只有一台时可用协议名（如 `jellyfin`）作为 `server` 寻址；多台时必须用唯一编码。
- **服务器筛选**：内容区顶部筛选条第一组为「服务器」，以「全部」下拉框提供选择，具体服务器编码收在「全部」下拉列表中（选中编码后按钮高亮显示该编码）；选中后首页/继续观看/最近添加/媒体库/搜索只查该服务器，选「全部」时并发查询所有已配置服务器，首页按服务器分段展示。第二组为「媒体库」筛选（带 `ParentId` 只展示该库），两组可叠加。筛选状态不落盘，刷新回到「全部」。
- **来源服务器标签**：海报卡片右下角（避开左上角类型标签，移动端窄海报也能完整显示编码）、继续观看条与详情弹窗均显示该条目所属服务器编码，按编码分配不同色条；点击条目播放、查看详情、海报/背景图与播放流地址自动携带该服务器编码（请求头 `X-Upstream-Code` 或查询参数 `server`），多服务器之间不串台。前端统一用默认服务器 userId 拼 `/Users/{uid}/...`，后端路由到其它服务器时自动改写为该服务器自己的 userId（避免绿联等上游返回 Forbidden）；绿联 Emby 兼容层没有 `/System/Info/Public`，仅使用登录与业务接口。
- **重复资源合并去重（服务器=全部）**：多台服务器时「全部」视图按 `ProviderIds` 的 TMDB/IMDb ID（缺失时用「类型 + 规范化片名 + 年份」）合并同一条目，一条只显示一张卡片；主源固定为默认服务器（切换默认服务器后主源随之变化），其它来源按配置顺序追加。角标显示 `主源编码 +N`（N 为其它来源数），左侧色条按来源数量分段（两个来源即双色竖条），文字过长只截编码、不截 `+N`。详情弹窗「来源」行可切换服务器，切换后海报、分季/分集与播放均走所选来源。只选单台服务器时不合并，各服务器条目独立显示。
- **页面管理服务器**：设置弹窗「多服务器管理」可按编码新增、编辑、删除、设为默认；保存前校验连通性与凭据，密钥只写 `.env` 不下发浏览器，保存后后端自重启生效。旧「默认媒体服务器」表单仍兼容。
- **剧集折叠**：首页「最近添加」、侧栏「最近添加」、媒体库页与搜索均只查询 `Movie,Series`，不把 `Episode` 平铺到海报墙/搜索结果里：电视剧按**剧**折叠为一张卡片，点进详情页再按分季查看分集并播放。「继续观看」仍按分集显示「剧名 · 分集名」，便于精确到集续播。

## 电视直播（m3u / Jellyfin 双源 → 网页 HLS + DLNA）

江苏电信 IPTV 组播源经路由器 udpxy 转单播（118 个频道，清单 `jsitv.m3u` 可通过 `https://<DDNS 域名>/iptv/jsitv.m3u` 提供）。网关支持**双直播源并可在 Web 设置页切换**：`jellyfin`（Jellyfin LiveTV/Channels + PlaybackInfo）或 `m3u`（直接解析本地 `jsitv.m3u` 或 HTTP(S) m3u 地址，频道 ID 以 `m3u-` 前缀与 Jellyfin 隔离）。网页播放与投屏都**不经手机中转**。

- **直播源配置**（设置弹窗「电视直播源与网页播放」）：选择源类型（`jellyfin` / `m3u`）、本地文件路径或 HTTP URL、网页播放默认模式（直推复制 / QSV 转码 H.264+AAC）与转码档位；支持「测试清单」「立即刷新频道」，保存后立即生效无需重启。本地路径限制在白名单目录（容器挂载 `/iptv`、状态目录 `/data` 及其 `iptv/` 子目录；直跑 NAS 进程时另含 `/volume1/docker/network/www/default/iptv`、`/volume1/docker/nginx/html/default/iptv`，可用 `LIVE_PLAYLIST_DIRS` 追加）；URL 仅允许 http/https 并拒绝元数据地址。配置保存在状态目录 `.live_config.json`（不入库）。
- **Web 频道页**：侧栏「电视直播」按分组（4K / 央视 / CGTN / 江苏本地 / 江苏 / 卫视 / 特色 / 特色频道 / 教育 / 其他）展示频道卡片与台标，支持搜索、切换直播源、刷新频道；每张卡片提供「网页看」（浏览器内 HLS）与「投屏」（DLNA 到电视）两个入口。投屏弹窗可选「原画直推 TS（零转码）」或「NAS 转码 1080p/720p/480p + AAC（默认，兼容性最好，可解 MP2 音频）」。
- **网页 HLS 播放**：后端 `GET /live/{channelId}/index.m3u8?hls=<sid>&mode=copy|transcode|mid|low&quality=` 按需启动一路 ffmpeg 输出 2 秒 TS 分片（`-c copy` 低 CPU 或 QSV 转码 + AAC），播放列表与分片 URL 均带 `exp/sig` 签名鉴权（或 `st` 媒体令牌）；前端用项目内置离线 `src/hls.min.js`（`/hls.min.js`）播放，隐藏进度条，支持切换档位、重试、全屏、停止。会话并发上限 `LIVE_HLS_MAX_SESSIONS`（默认 4），超过 60 秒无播放列表刷新即自动回收，停止播放/开始投屏时立即调 `POST /api/live/hls/stop` 释放上游连接；网页播放时若收到电视投屏信号会自动停播，避免双端抢带宽。网页播放约 2~6 秒延迟，不支持进度拖动；若画面正常但无声音（部分浏览器不支持 TS 里的 MP2 音频），切换到转码档位即可。
- **接口**：
  - `GET /api/live/channels?server=&refresh=`：按当前直播源返回规范化频道列表（缓存 5 分钟，响应含 `source`）。
  - `GET /api/live/config` / `POST /api/live/config`：`action=save|test|refresh` 读写与校验直播源配置（需登录态、拒绝跨站）。
  - `POST /api/live/cast`：入参 `channelId` 或 `channelName`、`transcode`（默认 true）、`quality`、`device`/`speaker`/`room`；后端从当前直播源取单播地址（m3u 直接取清单 URL，Jellyfin 走 `/Items/{id}/PlaybackInfo`），按设备/房间定位电视，下发 `SetAVTransportURI` + `Play`，并把记录写入 `.last_cast.json`（`live: true`）。
  - `GET /live/{channelId}/stream.ts`：直推上游单播 TS；`GET /live/{channelId}/transcode.ts?quality=`：QSV 转 H.264/AAC TS（低延迟、无字幕/无 seek）。两条流均带签名鉴权，电视直连 NAS 拉流。
  - `POST /api/dlna/control`：`pause`/`resume`/`stop` 对直播记录生效；`seek` 返回 400 `live_no_seek`；`stop` 终止本机直播流与 HLS 会话、释放路由器 udpxy 连接，若上游打开了 Jellyfin live stream 则调 `POST /LiveStreams/Close`。
- **直播语义**：不写本地进度、不做自动续集、不做 seek；换台即向同一电视重新下发新频道流。语音口令「播放 CCTV-5」「换台到湖南卫视」「看江苏卫视直播」由语音桥按强频道名特征识别为 `action=live`，调用 `/api/live/cast` 并播报确认，自动匹配当前激活直播源的频道池。

## 嵌入 Home Assistant（HA 登录态鉴权）

Home Assistant Container 版无 Supervisor Ingress，采用 HA 原生 `panel_custom` + iframe，与 HA 已有的 3D 户型 / AI 助手面板同一套模式：

1. **HA 侧栏面板**：`deploy/ha/media-cast-panel.js` 复制到 HA 数据目录 `www/media-cast-panel.js`；在 `configuration.yaml` 的 `panel_custom` 追加 `deploy/ha/panel_custom.yaml` 条目（`url_path: media-cast`、`sidebar_title: 媒体中心`、`require_admin: false`），重载 HA 前端即可。面板从 `hass.auth.data.access_token` 取当前 HA 令牌，用 `postMessage`（`targetOrigin` 精确限定媒体服务源）发给 iframe；HA 令牌刷新时再次推送。iframe 地址为 `http://<HA 同机 IP>:18098/?ha=1&haOrigin=<HA origin>`（跨主机/反代可在面板 JS 顶部改 `MEDIA_CAST_ORIGIN`）。
2. **媒体页握手**：`src/index.html` 在 `?ha=1` 模式下校验 `event.origin === haOrigin`，收到 `ha-auth` 后向同源 `POST /api/ha-login` 提交令牌；`/api/auth` 返回 `haAuth`/`passwordAuth` 供页面决定展示 HA 等待提示还是口令框。**令牌不经 URL、不写日志、不入库**。
3. **后端核验**：`POST /api/ha-login` 调 `verify_ha_token()` 向 `HA_AUTH_URL + '/api/'` 发送 `Authorization: Bearer <HA 令牌>` 校验（4s 超时、120s 短缓存、10 次/10 分钟限流）；通过后签发本服务 `ugw_auth` httpOnly Cookie（默认 12h，到期由 HA 面板续期），继续复用既有 Cookie / `exp/sig` 流签名 / `st` 媒体令牌 / `X-API-Key` 门禁。HA 侧栏面板本身由 HA 的用户权限与 `require_admin` 控制；HA REST API 不提供通用用户查询端点，故不做额外用户白名单。
4. **独立配置**：`.env` 增加 `HA_AUTH_URL=http://127.0.0.1:8123`（留空或 `0` 关闭）、`HA_AUTH_TOKEN_TTL=43200`；`WEB_PASSWORD` 可留空（仅 HA 鉴权）或保留作为直连 18098 的兜底口令。`AUTH_SECRET` 未显式配置时从 `WEB_PASSWORD` → `VOICE_API_KEY` → `STATE_DIR/.auth_secret`（随机生成、0600）依次派生，确保无口令时也能签发会话与流签名。

> 边界说明：HA 不是标准 OIDC/LDAP 身份提供者，这里使用的是「HA 令牌核验」而非 AD 式 SSO；如果需要跨多应用的统一身份与组权限，应在 HA 与媒体服务前部署 Authelia/Authentik/Keycloak 等 OIDC 反代。

## 目录

| 路径 | 说明 |
|---|---|
| `src/media_server.py` | 后端工作副本（HTTP 服务、Jellyfin/绿联上游切换、独立鉴权、QSV 转码、字幕抽取/烧录、DLNA 投屏、自动下一集、语音投屏、投屏停播、m3u/Jellyfin 双源直播 TS 直通/转码与网页 HLS、`/api/tracks`、本地进度） |
| `src/index.html` | 前端工作副本（单页 Web 播放器，登录弹窗、401 拦截、公网播放链接、Web 进度同步、直播双源配置、网页 HLS 播放与电视直播频道页） |
| `src/hls.min.js` | 离线打包的 hls.js（v1.6.15，供网页直播播放，无外网依赖） |
| `Dockerfile` | 容器镜像：从 `jellyfin/jellyfin:12.4` 取 QSV 版 ffmpeg，基于 `debian:trixie-slim` 运行（当前生产部署方式） |
| `docker-compose.yml` | Compose 部署：host 网络、`/dev/dri` 透传、`/data` 配置状态卷与媒体只读挂载 |
| `.dockerignore` | 构建上下文排除 `.env`、`snapshots/`、`TODO.md`、测试与工具等非镜像内容 |
| `.github/workflows/docker.yml` | GitHub Actions：推送/PR 时构建镜像，非 PR 自动推送 GHCR（`ghcr.io/<owner>/<repo>`，标签含分支、tag、sha、latest） |
| `docs/api-contract.json` | 与 `../xiaomi_voice_bridge` 之间的版本化投屏接口契约（v1.2，本服务为所有者） |
| `tests/` | 后端端到端测试（跑在 NAS 独立实例 18099 + 假 SOAP 上，不碰线上）、前端 Playwright 测试与跨项目联合契约测试 |
| `tools/` | NAS 文件读写与远程执行封装（`nas.mjs` / `nas_get.mjs` / `nas_put.mjs`）、HA WebSocket 调用、绿联登录/上报探测脚本 |
| `deploy/ha/` | HA 侧栏面板 `media-cast-panel.js` 与 `panel_custom.yaml` 配置样例（无隐私数据，可入库） |
| `snapshots/` | 本地冻结的线上版本快照（已忽略，不入库），仅用于本地对比/回滚参考 |
| `TODO.md` | 待办主清单（仅本地保留，已加入 `.gitignore` 不随仓库发布） |

## 版本状态（2027-01-02）

| 位置 | media_server.py | index.html | hls.min.js | HA 面板 JS |
|---|---|---|---|---|
| 线上 NAS（Docker 容器 `home-cast-gateway` + HA `panel_custom`） | `690680c2683f3a1a54bf988417f9de80`（已上线，HA 令牌鉴权 + m3u 双源 + 网页 HLS，契约 v1.2） | `db766ec792dbfb19b99bfe91f7d38d67`（已上线，HA 嵌入握手 + 直播源配置 + 网页播放器） | `69991b6ecc5d57cf73bad5b3a1296058`（hls.js 1.6.15） | `9c1558720553f9d3dda75915dc24cd0a`（HA `www/media-cast-panel.js`） |
| `src/` / `deploy/ha/` 工作副本 | `690680c2683f3a1a54bf988417f9de80`（与线上一致） | `db766ec792dbfb19b99bfe91f7d38d67`（与线上一致） | `69991b6ecc5d57cf73bad5b3a1296058`（与线上一致） | `9c1558720553f9d3dda75915dc24cd0a`（与线上一致） |
| `snapshots/` | `_live_media_server.py`（切 Jellyfin 前的线上备份）、`_media_server_current.py` | `_live_index.html`、`_index_current.html` | — | — |

## 部署

当前生产仅通过 **Docker Compose** 运行（本地构建或 GHCR 镜像），不再使用 systemd 单元。镜像为两阶段构建：
- 构建阶段从本机已有的 `jellyfin/jellyfin:12.4` 复制 `/usr/lib/jellyfin-ffmpeg`（ffmpeg 8.1.3-Jellyfin，自带 iHD QSV 驱动与 libvpl）；
- 运行阶段用 `debian:trixie-slim` + `python3` + CJK 字体（`fonts-noto-cjk`）+ ffmpeg 运行库，并把 `ffmpeg`/`ffprobe` 链接到 `/usr/bin`，兼容 `.env` 里已有的 `FFMPEG=/usr/bin/ffmpeg`。

配置与运行状态通过 `/data` 卷持久化（`ENV_FILE=/data/.env`、`STATE_DIR=/data`）：`.env`、`.play_progress.json`、`.last_cast.json`（按设备分档的投屏记录 + 音箱/房间映射）、`.voice_bindings.json`、`.subcache/`、`access.log` 存于宿主机数据目录 `/path/to/home-cast-gateway/data/`（compose 的 `HCG_DATA_DIR`）。代码与字体在镜像内，媒体目录按 `.env` 的映射路径只读挂载；`network_mode: host` 保持访问 `127.0.0.1:8096` 上游、DLNA SSDP 多播和局域网 IP 探测。

**部署步骤（Docker Compose）**

前置条件：Docker / Compose；`/dev/dri/renderD128` 可透传；上游 Jellyfin 容器监听 `127.0.0.1:8096`；媒体目录已挂载。首次构建需要能拉取 `jellyfin/jellyfin:12.4` 与 `debian:trixie-slim` 基础镜像并访问 Debian 软件源。

```bash
# 1) 把构建上下文放到 NAS（示例目录 /path/to/home-cast-gateway/）
#    需要：Dockerfile、docker-compose.yml、.dockerignore、src/media_server.py、src/index.html、src/hls.min.js
# 2) 在构建目录写 compose 变量文件 .env（不入库），把宿主机路径映射到容器：
#    HCG_DATA_DIR=/path/to/home-cast-gateway/data   # 应用配置与状态（容器 /data）
#    HCG_PT_DIR=/mnt/media/pt        # -> 容器 /media/pt
#    HCG_VIDEO_DIR=/mnt/media/video  # -> 容器 /media/video
#    HCG_MUSIC_DIR=/mnt/media/music  # -> 容器 /media/music
#    HCG_STUDY_DIR=/mnt/media/study  # -> 容器 /media/study
#    HCG_IPTV_DIR=/path/to/iptv      # -> 容器 /iptv（直播 m3u 清单，只读）
# 3) 构建镜像
cd /path/to/home-cast-gateway && docker compose build
# 4) 在数据目录 data/.env 写好应用配置（chmod 600，示例见下；含 JELLYFIN_PATH_MAP）
# 5) 启动容器（healthcheck 约 10–30 秒后变 healthy）
docker compose up -d
# 6) 验证
docker compose ps
curl -s http://127.0.0.1:18098/health
docker compose exec home-cast-gateway vainfo | head -n 12   # 应显示 iHD 驱动
```

- **升级发布**：更新构建目录里的 `src/media_server.py` / `src/index.html` / `src/hls.min.js`，执行 `docker compose build && docker compose up -d`（配置和状态在 `/data` 卷中不受影响）；或推送后拉取 GHCR 镜像并 `docker compose up -d`。
- **回退**：切回上一版镜像/代码后执行 `docker compose up -d --force-recreate`；数据与配置在 `/data` 卷中不受影响。若 18098 被遗留进程占用，先停掉该进程（例如历史 systemd 残留）。
- **路径覆盖**：compose 支持 `HCG_DATA_DIR`、`HCG_PT_DIR`、`HCG_VIDEO_DIR`、`HCG_MUSIC_DIR`、`HCG_STUDY_DIR`、`HCG_IPTV_DIR` 环境变量覆盖宿主机挂载路径（写在构建目录 `.env`），默认值见 `docker-compose.yml`；容器内挂载点固定为 `/media/{pt,video,music,study}`，与应用配置的 `JELLYFIN_PATH_MAP` 对应。
- **字体与字幕**：镜像内置 `fonts-noto-cjk`，`fc-match :lang=zh-cn` 应为 Noto Sans CJK SC；如替换字体，重建镜像即可。

**配置示例**（数据目录 `data/.env`，`chmod 600`，尖括号为占位符）：

```env
UPSTREAM_MODE=jellyfin
JELLYFIN_BASE=http://127.0.0.1:8096
JELLYFIN_API_KEY=<Jellyfin API Key>
# 可选：不用 API Key 时改用账号密码登录 Jellyfin
# JELLYFIN_PASSWORD=<Jellyfin 密码>
JELLYFIN_USER_ID=<Jellyfin 用户 ID>
JELLYFIN_USERNAME=<Jellyfin 用户名>
# Jellyfin 容器内路径 => 网关可读路径（容器部署对应 /media/* 挂载点）
JELLYFIN_PATH_MAP=/pt/=>/media/pt/,/video/=>/media/video/,/music/=>/media/music/,/study/=>/media/study/
HOST=0.0.0.0
PORT=18098
FFMPEG=/usr/bin/ffmpeg
FFPROBE=/usr/bin/ffprobe
WEB_PASSWORD=<Web 访问口令>
VOICE_API_KEY=<语音桥 X-API-Key>
UPSTREAM_PROGRESS_REPORT=0
# 可选：STREAM_SIGN_TTL=43200
# 可选：CAST_LINK_SIGN_TTL=7200
# 可选：直播源默认 jellyfin；改 m3u 可直接在 Web 设置页切换
# LIVE_SOURCE=m3u
# LIVE_M3U_PATH=/iptv/jsitv.m3u   # 容器内路径（compose 的 HCG_IPTV_DIR 挂载点）
# LIVE_PLAYLIST_DIRS=/iptv
# LIVE_HLS_MODE=copy   # copy（低 CPU）或 transcode（H264/AAC）
# LIVE_HLS_MAX_SESSIONS=4
```

绿联回退：`UPSTREAM_MODE=ugreen` + `UGREEN_BASE` / `UGREEN_USER` / `UGREEN_PASS`。
语音桥对接（可选）：在 HA 配置根 `xiaomi_voice_bridge_site.json` 写入 `{"tv_cast_base": "http://<NAS_IP>:18098", "tv_cast_api_key": "<VOICE_API_KEY>"}`，重启 HA。

配置只在 NAS 的数据目录 `/path/to/home-cast-gateway/data/.env`（`chmod 600`）：
- **本项目独立鉴权**：`HA_AUTH_URL`（可选，如 `http://127.0.0.1:8123`，启用 HA 令牌鉴权 → `/api/ha-login`）、`HA_AUTH_TOKEN_TTL`（默认 12h）、`HA_AUTH_ALLOWED_USERS`（可选 HA user id 白名单）、`WEB_PASSWORD`（访问口令，空 = 仅 HA 鉴权或不启用；设置后全路由门禁 + HttpOnly Cookie + 流签名）、`VOICE_API_KEY`（语音桥/HA 程序调用 `/api/voice/cast`、`/api/live/cast`、`/api/dlna/control` 的 `X-API-Key`）、`PUBLIC_STREAM_BASE`（可选，公网流地址前缀）、`PUBLIC_HOSTS`（可选，额外公网主机名）、`STREAM_SIGN_TTL`（默认 12h，媒体流/电视投屏链接）、`CAST_LINK_SIGN_TTL`（默认 2h，公网分享链接，自动收敛不超过 `STREAM_SIGN_TTL`）、`AUTH_SECRET`（可选，留空由口令/VOICE_API_KEY/持久化随机文件派生）
- **页面配置上游**：设置弹窗「媒体服务器配置」可选择 `Jellyfin` / `绿联影音中心`，填写 URL、账号、密码或 Jellyfin API Key；保存前先校验连通与凭据，成功后原子更新 `.env` 并原地重启后端生效。密钥只写不回显（GET `/api/upstream` 只返回地址、账号和是否已配置密钥，留空表示沿用已保存值）；启用 `WEB_PASSWORD` 时仅网页登录态可保存，并拒绝跨站请求。
- **上游 Jellyfin**：`UPSTREAM_MODE=jellyfin`、`JELLYFIN_BASE`、`JELLYFIN_API_KEY`（或 `JELLYFIN_PASSWORD` + `JELLYFIN_USERNAME` 账号密码登录）、`JELLYFIN_USER_ID`、`JELLYFIN_USERNAME`、`JELLYFIN_PATH_MAP`（媒体路径映射，见下）
- **上游绿联回退**：`UPSTREAM_MODE=ugreen`、`UGREEN_BASE`、`UGREEN_USER`、`UGREEN_PASS`
- **进度**：`UPSTREAM_PROGRESS_REPORT`（默认 `0`，只记本地 `.play_progress.json`；设为 `1` 才回写上游，一般不要开）
- **直播源与网页 HLS**：`LIVE_SOURCE`（`jellyfin` / `m3u`，默认 `jellyfin`；实际以状态目录 `.live_config.json` 为准）、`LIVE_M3U_PATH` / `LIVE_M3U_URL` / `LIVE_M3U_USE_URL`、`LIVE_PLAYLIST_DIRS`（本地 m3u 白名单目录，逗号分隔）、`LIVE_HLS_MODE`（`copy` / `transcode`）、`LIVE_HLS_QUALITY`、`LIVE_HLS_MAX_SESSIONS`（默认 4）
- **通用**：`HOST`、`PORT`、`FFMPEG`、`FFPROBE`、可选 `DLNA_STREAM_HOST`、`UGREEN_HTTPS_HOSTS`；容器部署通过环境变量 `ENV_FILE`（默认 `/data/.env`）与 `STATE_DIR`（默认 `/data`）定位配置和状态目录

Jellyfin 容器内媒体路径到运行环境可读路径的映射由部署侧 `.env` 的 `JELLYFIN_PATH_MAP` 配置（用 `,` 分隔多组 `容器路径=>宿主机/容器可读路径`），供 ffmpeg 直读与字幕抽取；容器部署下与 `docker-compose.yml` 的 `/media/*` 挂载点对应，例如 `JELLYFIN_PATH_MAP=/pt/=>/media/pt/,/video/=>/media/video/,/music/=>/media/music/,/study/=>/media/study/`。`tools/nas.mjs` 通过 `NAS_ENV_FILE` 环境变量读取部署侧 NAS SSH 凭据（默认 `./deploy/nas.env`），仓库内不含任何地址、密码或密钥。

## GitHub Actions 镜像构建

`.github/workflows/docker.yml` 在 push 到 `main` / 推送 tag / 手动触发时构建并推送镜像到 GitHub Container Registry：
- 镜像名：`ghcr.io/<owner>/home-cast-gateway`
- 标签：分支名、tag、`sha-<短哈希>`，默认分支额外带 `latest`
- PR 仅执行构建校验，不推送；使用仓库自带 `GITHUB_TOKEN`，不需要额外配置密钥
- 在 NAS 上拉取公开镜像可用 `docker pull ghcr.io/<owner>/home-cast-gateway:latest`；若 GHCR 包为私有，先 `docker login ghcr.io` 或把包可见性设为 public

## 鉴权与进度设计

- **身份主体独立于媒体服务器**：`WEB_PASSWORD`、`HA_AUTH_URL` 与 `VOICE_API_KEY` 只属于 18098，不复用 Jellyfin 登录，也不与绿联账号绑定。浏览器可从 HA 侧栏以 HA 令牌经 `/api/ha-login` 换 HttpOnly Cookie，或用 `WEB_PASSWORD` 登录；`<video>` 与 DLNA 电视无法带头，改用短时效 `exp/sig` 签名 URL（`st` 媒体令牌）；语音桥走 `X-API-Key`。
- **签名范围与失效**：`exp/sig` 的 HMAC 覆盖「路径 + 规范化业务查询参数（`start`/`quality`/`atrack`/`sub` 等，排序后）+ 过期时间」，改片号或改档位都会失效；`AUTH_SECRET` 由 `WEB_PASSWORD` 派生，改口令即全部旧链接作废。电视/语音投屏链接用 `STREAM_SIGN_TTL`（默认 12h，覆盖长片与自动下一集），`/api/cast/link` 复制的公网分享链接用更短的 `CAST_LINK_SIGN_TTL`（默认 2h，可在 `.env` 调小，且会带上本地续播起点）。签名链接无法单条即时撤销；`st` 媒体令牌是会话级 12h bearer，仅用于同源页面的前端直链与整季 M3U。
- **进度只记在本项目**：`.play_progress.json` 是唯一进度源（Web 播放经 `POST /api/play/progress` 写入、DLNA/语音投屏经 `progress_tick` 写入），`GET /api/play/progress` 供 Web 启动时合并，手机与电视共享同一份续播位置。默认 `UPSTREAM_PROGRESS_REPORT=0`，不调用绿联 `/Sessions/Playing/Progress`，也不写 Jellyfin `UserData`；Jellyfin 侧已有历史只读展示。
- **NAS 流输出进度信号**（无需播放服务器回传，也无需 DLNA 渲染器返回进度）：
  1. 原画直推 `/videos/{id}/stream.mp4`：从 HTTP `Range` 起点偏移与已发送字节数反推播放秒数，`delivered_end_byte` 衔接连续分段；
  2. DLNA 转码 TS 流 `/dlna/{id}`：ffmpeg `-progress pipe:2` 输出 `out_time_us`（微秒），后台线程实时解析，墙钟估算兜底；`session_position()` 优先使用编码器实际输出时间戳；
  3. ffmpeg 自然退出（`rc=0`）判定整集输出完毕，触发自动下一集。
- **DLNA 不返回进度属预期**：暂停/继续只发 AVTransport `Pause`/`Play` 并同步流会话状态，不调用 `GetPositionInfo`；进度以 NAS 实际输出流为准，因此老电视/哑渲染器不上报位置也不影响续播与自动下一集。

## 酒店 / 外网投屏方案（手机连酒店 Wi-Fi、电视连酒店网，NAS 在家）

**链路分工**：手机/外部 App 只走**控制面**（在酒店局域网发现电视，用 DLNA SOAP 下发带签名的 URL）；**媒体字节走数据面**：酒店电视 ↔ 公网 DDNS ↔ 家庭 NAS 直连，**不经过手机中转**。URL 交给电视后手机可退出或关屏，播放继续。

1. **网络前置**：18098 经 DDNS 暴露，建议 443 HTTPS 反代（`PUBLIC_STREAM_BASE=https://<ddns域名>`、`PUBLIC_HOSTS`、`UGREEN_HTTPS_HOSTS`），酒店 Wi-Fi 常拦截非标准端口。若酒店电视 DLNA 只支持 `http://` 流，可另开一个 HTTP 入口供电视拉流，靠 2h + HMAC 签名链接兜底。
2. **手机选片**：手机连酒店 Wi-Fi 打开 18098 页面登录 → 选片、设档位/音轨/字幕 → 点「复制公网播放链接」，得到带 `exp/sig` 的 `/dlna/{id}?start=...&quality=...&atrack=...&sub=...` 或 `/videos/{id}/stream.mp4?exp/sig`，默认 2h 有效，且带上本地续播起点。
3. **手机端投送壳选型**（页面自身不能直接投，原因见第 4 条）：
   - **开源 Android**：**CastLab**（GPLv3，F-Droid，`app.fedilab.castlab`）或 **YAACC**（GPLv3，F-Droid，`de.yaacc`）。把签名链接通过系统分享发给 App，选中酒店电视即可；两者版本均持续维护（2026-12）。使用时确认关闭 App 的代理/中转选项、URL 原样下发（签名覆盖查询参数，任何改写都会 401）。
   - **闭源 Android / iOS**：**Web Video Caster**（Android/iOS，支持 `wvc-x-callback://open?url=<编码后的流地址>` scheme 一键拉起）、BubbleUPnP（Android，播放列表「添加流 URL」）、LocalCast 等。
   - **带笔记本**：桌面版 VLC「播放 → 渲染器」可发现 DLNA 电视并推送网络串流。注意 **VLC for Android 只有 Chromecast 投送入口，不能当 DLNA 发送端**；电视端装 VLC/Kodi 只是直接输入 URL 的播放器。
   - **电视端能装 App**：Android TV 盒子 / Fire TV Stick 上装 Kodi 或 VLC，直接「打开网络串流」输入签名链接，手机只负责复制链接。
4. **为什么 Web 页面不能替代发送 App**：浏览器无法发 SSDP UDP 多播发现电视；向电视内网 IP 发 SOAP 会受 CORS、HTTPS→HTTP 混合内容和 `SOAPACTION` 自定义头预检拦截；GENA 事件订阅需要自定义 `SUBSCRIBE` 方法；Chrome 的 Private Network Access 也限制公网页访问私网地址。PWA 不会多出这些权限，NAS 也不在酒店局域网、无法代发现电视。因此手机端只需要一个「有局域网组播 + 自定义 HTTP 头能力」的壳，UI 仍可由 18098 页面承担（后续可选：页面加 Web Share 按钮，把签名链接经系统分享面板交给上述 App）。
5. **进度与控制**：进度照常由 NAS 输出流自记（`.play_progress.json`），下次手机打开页面可见续播点；暂停/继续/停播在手机 DLNA App 或电视端操作。服务端自动下一集依赖 NAS 向电视下发 SOAP，酒店链路下不可用，连续剧可把整季 M3U 链接交给 App 逐集推送。
6. **限制**：酒店 Wi-Fi 若开启客户端隔离（AP isolation），手机与电视互相不可达，任何发送 App 都发现不了电视，需用随身路由器自建小局域网或改 HDMI 盒子；酒店电视常接入无互联网的 IPTV 专网，即使拿到公网链接也拉不到 NAS，同样需外接投屏器/盒子；家庭上行带宽与酒店 Wi-Fi 决定实际码率，建议选 720p/1080p 档位而非原画；签名链接 2h 过期后需重新复制。

## 测试

- 后端（在 NAS 独立端口 18099 + 假 SOAP，不碰线上 18098）：把 `src/media_server.py` 与测试文件传到 `/tmp/<name>/`，并放一份 `.env` 把 `HOST=127.0.0.1`、`PORT=18099`，再在 NAS 上 `NAS_SUDO=1 python3 /tmp/<name>/test_xxx.py`。脚本对应：`test_cast_pref_backend.py`、`test_webcast_stop.py`、`test_autonext_nas.py`、`test_autonext_direct_nas.py`。
- 前端：`node tests/test_cast_pref_frontend.mjs`（本地 `src/index.html` + 拦截 API，无需 NAS）；`node tests/test_webcast_frontend.mjs`（默认取本机 `http://127.0.0.1:18098/index.html`，要测线上时用 `WEB_PLAYER_URL=http://<NAS_IP>:18098 node tests/test_webcast_frontend.mjs`）。
- 跨项目契约：`python3 tests/test_voice_bridge_contract.py`（加载真实 `tv_player.py`，含进度跳转口令与接口字段核对）。
- 按设备投屏记录与房间控制/跳转：`python3 tests/test_dlna_last_cast.py`（离线验证 `.last_cast.json` 按设备分档持久化、旧格式迁移、按音箱房间/显式 room/显式设备定位、两个房间互不串台、无记录房间 404、无片名 seek 绝对/相对跳转、活跃会话进度优先、越界钳制、原画直推回退、无记录错误码）。
- 签名与鉴权专项：`python3 tests/test_stream_sign.py`（自动在临时目录生成假 `.env`，纯离线验证 HMAC 覆盖路径/查询参数/过期时间、`CAST_LINK_SIGN_TTL`、401 门禁、登录 Cookie；设 `UGW_SIGN_HTTP=1` 可加跑本地 HTTP 端到端用例）；`python3 tests/test_ha_auth.py`（假 HA 服务离线验证 `/api/ha-login`、Cookie 门禁、关闭 HA 鉴权与口令兜底、X-API-Key 兼容、令牌短缓存）。
- 页面配置上游：`python3 tests/test_upstream_config.py`（离线假上游验证 `.env` 原子更新/备份、Jellyfin API Key 与账号密码、绿联账号密码校验、`/api/upstream` GET 不泄露密钥、错误凭据不落盘）。
- 多服务器按编码：`python3 tests/test_multi_upstream.py`（离线假上游验证 `UPSTREAM_SERVERS` 多服务器解析与旧单服务器兼容、协议名唯一性规则、`X-Upstream-Code` 与 `?server=` 路由、`/api/upstream` 增删改默认与密钥不回显）。
- 电视直播（Jellyfin 链路）：`python3 tests/test_live_tv.py`（离线假上游 + 假渲染器验证频道规范化与分组、PlaybackInfo 单播源提取、TS 直推、QSV 转码命令、直播投屏与按房间记录、seek 拒绝、stop 释放会话、不写本地进度）。
- 双源直播与网页 HLS：`python3 tests/test_live_m3u_hls.py`（离线验证 m3u 解析/去重/分组/白名单校验、`/api/live/config` save/test/refresh、双源切换与频道名投屏、HLS 播放列表与分片签名鉴权、停止释放会话、copy/transcode 命令）；`node tests/test_live_frontend.mjs`（离线校验双源配置表单、网页播放器元素与函数、hls.js 引用及脚本语法）。

## 与语音桥的衔接契约

`xiaomi_voice_bridge` 只做口令解析、HTTP 调用和 HA 事件，本服务负责搜索选片、DLNA 发现/控制、转码/字幕与进度。唯一衔接面是 `docs/api-contract.json`（v1.2：`/api/voice/cast`、`/api/live/cast`、`/api/dlna/control`、`xiaomi_voice_bridge_tv_result`、可选 `X-API-Key`；DLNA 控制不返回进度，进度由 NAS 流输出自记，直播不做进度与 seek）。`/api/voice/cast` 支持可选 `kind`（movie/series/variety/documentary/anime）用于同名条目类型偏好；片名被听错（如「两清十五日」→《两京十五日》）时按局部片段回查 + 相似度兜底；剧集/综艺按季集解析，缺失 `IndexNumber` 的分集用名称 `SxxExx` 恢复。`/api/dlna/control` 支持 `action=seek`（`position` 绝对秒 / `delta` 相对秒），投屏记录按**设备维度**分档持久化在状态目录 `.last_cast.json`（`devices` 每台电视保留自己的条目/档位/进度，`speakers`/`rooms` 记录音箱→房间→设备映射）；未指定 `device` 时按触发音箱所在房间定位该房间电视（语音桥按 HA 区域解析后随请求传 `room`，缺省用历史音箱映射），暂停/继续/停止/跳转都只作用于该房间设备，房间无投屏记录时返回 404 `no_cast` 而不串台；仅当请求完全没有设备/音箱/房间信息时才回退全局最近一条。若记录是原画直推（direct），非零跳转会改用「仅转音频」档（视频流 copy、不重编码）以便按起点裁剪，跳回 0 秒仍保持 direct。`/api/voice/cast` 也接受可选 `room`，首次投屏即学习该房间的设备映射。直播口令按强频道名特征识别（如「播放 CCTV-5」「换台到湖南卫视」「看江苏卫视直播」），经 `/api/live/cast` 投屏并播报「好的，正在电视上播放直播频道 XXX」，不进入片库搜索。后端地址 `tv_cast_base` 与密钥 `tv_cast_api_key` 通过 HA 配置根私有文件 `xiaomi_voice_bridge_site.json` 注入，两边不共享代码或私有配置；上游从绿联换 Jellyfin 属本服务内部变更，契约不变则语音桥零改动。联合冒烟测试：`python3 tests/test_voice_bridge_contract.py`。

## 隐私与配置约定

- **仓库只放代码、测试与文档**：不含真实内网地址、DDNS 域名、媒体库账号/口令、API Key、Token、设备 ID 或私有配置文件；示例统一用 `<NAS_IP>`、`<媒体库账号>`、`<媒体库口令>`、`<用户A>` 等占位符，测试夹具使用回环地址 `127.0.0.1` 与 RFC 5737 文档保留地址 `192.0.2.x`。
- **配置只在部署侧**：媒体服务的账号/口令/密钥存于 NAS `/path/to/home-cast-gateway/data/.env`（`chmod 600`），语音桥站点配置存于 HA 配置根 `xiaomi_voice_bridge_site.json`。这些路径及 `snapshots/`、`.voice_bindings.json`、`.play_progress.json`、`.live_config.json`、`.livehls/`、`*.bak*` 均已加入 `.gitignore`，不入库、不推送。
- **后端无默认凭据**：`UGREEN_USER`、`UGREEN_PASS`、`UGREEN_HTTPS_HOSTS` 默认均为空，缺少配置时明确失败，不回退到任何真实账号或域名；`DLNA_STREAM_HOST` 未设时按默认路由自动探测本机 LAN IP，不硬编码站点网段。
- **同步与推送边界**：从线上回写只同步代码与服务声明，不反向同步线上配置、快照或运行产物；提交与推送前先自检内网 IP、域名、账号、口令、Key，确认无真实部署信息。

## 注意事项

- 投屏设置（是否转码/档位/音轨/字幕）统一由 Web 端 `castPref` 决定；语音/音响推送没有设置入口，走服务端默认（1080p 转码 + 第 1 音轨 AAC + 自动烧录中文文本字幕）。
- 电视遥控器拖动进度条依赖 DLNA 时间跳转：`/dlna/{id}` 响应 `X-AvailableSeekRange`，收到 `TimeSeekRange.dlna.org: npt=<时间>-` 时按目标时间重启 ffmpeg 并回 `TimeSeekRange.dlna.org`。若某台电视播放器只支持按字节 `Range` 拖动（转码 TS 流无固定字节长度），则只能在电视端拖动时回退到「原画直推」档位，或改用语音「快进到十分钟 / 跳转到…」由网关重投。
- 局域网投屏为 DLNA 拉流模式：电视直连 NAS 拉流，不经过手机中转；要求 NAS 与电视在同一可互通局域网。外网场景见上节「酒店 / 外网投屏方案」。
- `tools/ugreen_admin_write_probe.mjs` 会向绿联写入测试播放记录并在结束时清理，属于一次性调研脚本，日常勿跑。
- 公网通过 DDNS 暴露时，建议套 HTTPS 反代让 Cookie 带 `Secure`；不要以明文 HTTP 长期暴露。
