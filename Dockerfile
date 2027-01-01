# syntax=docker/dockerfile:1
# 构建期从同机已有的 Jellyfin 镜像取一套带 QSV(Intel Media/oneVPL) 的 ffmpeg；
# 运行期用 Debian 13(trixie) slim，与 jellyfin/jellyfin:12.4 的二进制 ABI 一致。
FROM jellyfin/jellyfin:12.4 AS ffmpeg-src

FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    ENV_FILE=/data/.env \
    STATE_DIR=/data \
    LIBVA_DRIVER_NAME=iHD \
    LIBVA_DRIVERS_PATH=/usr/lib/jellyfin-ffmpeg/lib/dri

# jellyfin-ffmpeg8 的运行库依赖（见 dpkg -s jellyfin-ffmpeg8）+ Python + 字幕烧录所需 CJK 字体
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 ca-certificates tzdata fontconfig fonts-noto-cjk \
      libbluray2 libbz2-1.0 libelf1t64 libexpat1 libgmp10 libgnutls30t64 \
      libmp3lame0 libopenmpt0t64 libopus0 libpciaccess0 libudev1 \
      libvorbis0a libvorbisenc2 libvpx9 libwebp7 libwebpmux3 \
      libx264-164 libx265-215 libzstd1 libzvbi0t64 ocl-icd-libopencl1 \
      libgcc-s1 libstdc++6 libmpg123-0t64 libudfread0 libpng16-16t64 \
      libnuma1 libgomp1 \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ffmpeg-src /usr/lib/jellyfin-ffmpeg /usr/lib/jellyfin-ffmpeg
RUN ln -sf /usr/lib/jellyfin-ffmpeg/ffmpeg /usr/bin/ffmpeg \
 && ln -sf /usr/lib/jellyfin-ffmpeg/ffprobe /usr/bin/ffprobe \
 && ln -sf /usr/lib/jellyfin-ffmpeg/vainfo /usr/bin/vainfo \
 && fc-cache -f >/dev/null 2>&1

WORKDIR /app
COPY src/media_server.py src/index.html src/hls.min.js ./

EXPOSE 18098
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18098/health', timeout=3).read()" || exit 1

CMD ["python3", "/app/media_server.py"]
