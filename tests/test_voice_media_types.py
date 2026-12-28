#!/usr/bin/env python3
"""语音投屏：电视剧/综艺/纪录片类型偏好、近音片名兜底、分集号回退的离线测试。

不访问 NAS/Jellyfin：导入真实 media_server.py 后替换 upstream_json 与状态读取。
"""
from __future__ import annotations

import copy
import importlib.util
import os
import pathlib
import sys
import tempfile
import urllib.parse

HERE = pathlib.Path(__file__).resolve().parent
SERVER = HERE.parent / "src" / "media_server.py"
PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (("  " + extra) if extra and not cond else ""))


def load_server():
    tmp = tempfile.mkdtemp(prefix="hcg_voice_types_")
    envp = os.path.join(tmp, ".env")
    with open(envp, "w", encoding="utf-8") as f:
        f.write("UPSTREAM_MODE=jellyfin\nJELLYFIN_BASE=http://127.0.0.1:9\n"
                "HOST=127.0.0.1\nPORT=0\n")
    os.environ["ENV_FILE"] = envp
    os.environ["STATE_DIR"] = tmp
    spec = importlib.util.spec_from_file_location("media_server_voicetest", SERVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


m = load_server()
m.USER_ID = "uid-test"
m.ensure_token = lambda: "tok"
m._default_uid = lambda: 91000
m.match_binding = lambda speaker="": {
    "uid": 91000, "source": "default", "matched": "", "label": "", "binding": None}
m.load_account_history = lambda uid: []
m._local_progress_map = lambda uid: {}

FILM = {"Id": "m-ll", "Type": "Movie", "Name": "罗小黑战记", "Genres": ["动画", "奇幻"],
        "ProductionYear": 2011, "RunTimeTicks": 10**10}
SERIES_LL = {"Id": "s-ll", "Type": "Series", "Name": "罗小黑战记", "Genres": ["动画"],
             "ProductionYear": 2011}
SERIES_SW = {"Id": "s-sw", "Type": "Series", "Name": "天赐的声音", "Genres": ["真人秀"]}
FILM_SW = {"Id": "m-sw", "Type": "Movie", "Name": "天赐的声音", "Genres": ["剧情"]}
SERIES_SJ = {"Id": "s-sj", "Type": "Series", "Name": "书简阅中国", "Genres": ["纪录"]}
FILM_SJ = {"Id": "m-sj", "Type": "Movie", "Name": "书简阅中国", "Genres": ["剧情"]}
SERIES_LJ = {"Id": "s-lj", "Type": "Series", "Name": "两京十五日", "Genres": ["剧情"]}
FILM_HY = {"Id": "m-hy", "Type": "Movie", "Name": "欢迎来龙餐馆", "Genres": ["喜剧"]}
SERIES_XZ = {"Id": "s-xz", "Type": "Series", "Name": "现在就出发", "Genres": ["真人秀"]}

EPISODES = {
    "s-ll": [
        {"Id": "s-ll-e1", "Type": "Episode", "SeriesId": "s-ll", "SeriesName": "罗小黑战记",
         "Name": "第1集", "ParentIndexNumber": 1, "IndexNumber": 1, "RunTimeTicks": 10**9},
    ],
    "s-sw": [
        {"Id": "s-sw-e5", "Type": "Episode", "SeriesId": "s-sw", "SeriesName": "天赐的声音",
         "Name": "天赐的声音 - S07E05-part1 - 第 5 集 -", "ParentIndexNumber": 7,
         "IndexNumber": 5, "RunTimeTicks": 10**9},
    ],
    "s-sj": [
        {"Id": "s-sj-e1", "Type": "Episode", "SeriesId": "s-sj", "SeriesName": "书简阅中国",
         "Name": "小人物 大历史", "ParentIndexNumber": 1, "IndexNumber": 1,
         "RunTimeTicks": 10**9},
    ],
    "s-lj": [
        {"Id": "s-lj-e1", "Type": "Episode", "SeriesId": "s-lj", "SeriesName": "两京十五日",
         "Name": "虎硫药", "ParentIndexNumber": 1, "IndexNumber": 1, "RunTimeTicks": 10**9},
    ],
    "s-xz": [
        # 缺 IndexNumber/ParentIndexNumber 的机器命名分集（综艺常见）
        {"Id": "s-xz-e19", "Type": "Episode", "SeriesId": "s-xz", "SeriesName": "现在就出发",
         "Name": "现在就出发 - S04E19 - 第 19 集 -", "RunTimeTicks": 10**9},
    ],
}
ALL = [FILM, SERIES_LL, SERIES_SW, FILM_SW, SERIES_SJ, FILM_SJ, SERIES_LJ, FILM_HY, SERIES_XZ]


def fake_upstream(path, timeout=0.0):
    parsed = urllib.parse.urlparse(path)
    qs = urllib.parse.parse_qs(parsed.query)
    if parsed.path.startswith("/Shows/") and parsed.path.endswith("/Episodes"):
        sid = parsed.path.split("/")[2]
        return {"Items": copy.deepcopy(EPISODES.get(sid, []))}
    term = (qs.get("SearchTerm") or [""])[0]
    key = m._title_key(term)
    hits = []
    for it in ALL:
        if not key:
            continue
        nm = m._title_key(it["SeriesName"] if it["Type"] == "Episode" else it["Name"])
        if key in nm:
            hits.append(copy.deepcopy(it))
    return {"Items": hits}


m.upstream_json = fake_upstream

# ---- 0. 纯辅助函数 -----------------------------------------------------------
check("_episode_numbers 从 S04E19 恢复季/集", m._episode_numbers(EPISODES["s-xz"][0]) == (4, 19))
check("_clean_ep_display_name 压缩机器名",
      m._clean_ep_display_name("天赐的声音 - S07E05-part1 - 第 5 集 -") == "第 5 集")
check("_clean_ep_display_name 保留正常集名",
      m._clean_ep_display_name("虎硫药") == "虎硫药")

# ---- 1. 类型提示：同名电影/剧集 -------------------------------------------------
r = m.resolve_voice_query("罗小黑战记", kind="movie")
check("电影提示优先 Movie", r["type"] == "Movie" and r["itemId"] == "m-ll", str(r))
r = m.resolve_voice_query("罗小黑战记", kind="series")
check("电视剧提示优先 Series", r["type"] == "Episode" and r["itemId"] == "s-ll-e1", str(r))

# ---- 2. 综艺 / 纪录片按题材收窄 ------------------------------------------------
r = m.resolve_voice_query("天赐的声音", kind="variety")
check("综艺提示优先真人秀 Series", r["seriesName"] == "天赐的声音" and r["itemId"] == "s-sw-e5", str(r))
r = m.resolve_voice_query("书简阅中国", kind="documentary")
check("纪录片提示优先纪录 Series", r["seriesName"] == "书简阅中国" and r["itemId"] == "s-sj-e1", str(r))
r = m.resolve_voice_query("欢迎来龙餐馆", kind="movie")
check("电影仍可正常解析", r["type"] == "Movie" and r["itemId"] == "m-hy", str(r))

# ---- 3. 近音片名兜底「两清十五日」→《两京十五日》 -------------------------------
r = m.resolve_voice_query("两清十五日 第1集")
check("近音片名兜底命中两京十五日",
      r["seriesName"] == "两京十五日" and r["episode"] == 1, str(r))
try:
    m.resolve_voice_query("完全不存在的片子X")
    ok = False
except m.VoiceCastError as e:
    ok = e.code == "not_found"
check("无相近候选时仍返回 not_found", ok)

# ---- 4. 分集号回退：缺 IndexNumber 的综艺分集可被「第19集」选中且显示正常 -------
r = m.resolve_voice_query("现在就出发 第19集", kind="variety")
check("缺 IndexNumber 的分集按名称 E19 命中", r["episode"] == 19 and r["season"] == 4, str(r))
check("显示文案无「第 0 集」且季号补齐",
      "第 0 集" not in r["display"] and "第 4 季" in r["display"] and "第 19 集" in r["display"],
      r["display"])

print("\n合计 %d 项：PASS %d，FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
