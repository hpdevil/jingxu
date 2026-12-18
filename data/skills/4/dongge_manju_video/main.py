# -*- coding: utf-8 -*-
"""东哥漫剧专用 —— 字字动画视频插件（dgmanju.cc / 东哥漫剧 API）

结构照字字动画视频插件规范来：
    info.json / plugin.json / main.py / ui/index.html / ui/live_log.html / ui/task_log.html

对外接口（默认 https://dgmanju.cc/v1）：
    创建任务  POST {base}/video/generations       （JSON 或 multipart；路径不通会自动换变体）
    查询任务  GET  {base}/video/generations/{id}  （自动换 /tasks/{id}、/videos/{id}）
    下载成片  GET  {base}/videos/{id}/content     （失败回退用 result 里的 url 直下）
    素材上传  POST {base}/assets/uploads          （拿公网 URL；站点没有就内嵌 Base64）
    模型列表  GET  {base}/models

设计要点（和参考插件一致的几条硬规矩）：
1. 产物必须落在 context['project_path']，文件名
   {viewer_index:04d}_{unique_name}_{generation_round}_{position}.mp4
2. 出错抛 Exception("PLUGIN_ERROR:::<中文原因>")，宿主会把冒号后文字显示在分镜上。
3. 等待出片**不设上限**：只有上游给成功/失败才结束；中途关软件也不判失败，
   任务号写进 .task.json + SQLite，重开插件时「自愈」会把已经出好的片子找回来。
4. 关键参数（模型/时长/分辨率/比例）以插件自己保存的本地配置为准，
   不被宿主回传的旧值覆盖（参考插件 1.6.58 修的就是这个坑）。
"""

import base64
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_PLUGIN_FILE = __file__
_PLUGIN_DIR = Path(__file__).parent

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VERSION = "1.1.9"
PLUGIN_ID = "dongge_manju_video"
PLUGIN_TITLE = "东哥漫剧专用"
ERROR_PREFIX = "PLUGIN_ERROR:::"

# 在线更新：版本清单和更新包都放在官网 /dl/plugins/ 下（Nginx 静态文件）。
_UPDATE_MANIFEST_URL = "https://www.dgmanju.cc/dl/plugins/manifest.json"

# 注释：官网有两个等价域名，都指向同一套 new-api；www 是官方给客户的写法。
_DEFAULT_BASE_URL = "https://www.dgmanju.cc/v1"
_SITE_HOME = "https://www.dgmanju.cc"
# 下载/轮询时若客户的接口地址是本地中转（localhost/内网），自动回落到这个官网地址。
# 原因：Key 是官网发的、任务在官网跑、成片也在官网，本地中转没开就会「连接被拒」，
# 但网站那边其实已经成功并扣费，绝不能因此判失败。
_PUBLIC_FALLBACK_BASE = "https://www.dgmanju.cc/v1"
_PRICING_URL = "https://www.dgmanju.cc/api/pricing"

_API_MODELS_PATH = "/models"
_API_CREATE_PATHS = ("/video/generations", "/videos/generations", "/videos")
_API_POLL_PATHS = ("/video/generations/{task_id}", "/tasks/{task_id}", "/videos/{task_id}")
_API_CONTENT_PATHS = ("/videos/{task_id}/content", "/video/generations/{task_id}/content")
_API_UPLOAD_PATHS = ("/assets/uploads", "/files", "/uploads")

_HTTP_REQUEST_TIMEOUT = 180
_HTTP_MULTIPART_TIMEOUT = 600
_UPLOAD_IMAGE_MAX_SIDE = 1280
_UPLOAD_IMAGE_QUALITY = 85
_UPLOAD_RETRY_STATUSES = frozenset((429, 500, 502, 503, 504))
_UPLOAD_RETRY_BACKOFF = (1.5, 3.0, 5.0, 8.0)
_POLL_BASE_INTERVAL = 20
_POLL_MAX_INTERVAL = 60
_DOWNLOAD_CONNECT_TIMEOUT = 60
_DOWNLOAD_MAX_ATTEMPTS = 3
_DOWNLOAD_RETRY_SLEEP = 5
_RESUME_TASK_MAX_AGE = 86400
_MAX_REFERENCE_IMAGES = 30
_MAX_VIDEO_REFERENCES = 10
_MAX_AUDIO_REFERENCES = 10

_TASK_LOG_DB_PATH = _PLUGIN_DIR / "task_logs.db"
_LOG_DIR = _PLUGIN_DIR / "logs"
_LOG_PREFIX = "dongge_plugin_"
_LOG_RETENTION_DAYS = 7
_RECOVERY_DIR_NAME = "东哥漫剧恢复视频"

_PROGRESS_SUBMITTING = "提交中"
_PROGRESS_GENERATING = "生成中"
_PROGRESS_DOWNLOADING = "下载中"
_PROGRESS_IDLE = "生成视频"

_COMPLETED_STATUSES = frozenset({"1", "completed", "complete", "complate", "succeeded", "success", "done", "finished"})
_FAILED_STATUSES = frozenset({"2", "3", "failed", "failure", "error", "cancelled", "canceled", "expired", "rejected"})
_PROCESSING_STATUSES = frozenset({"", "0", "pending", "queued", "submitted", "running", "processing", "in_progress",
                                 "generating", "waiting", "created", "started"})

_STATUS_MAP = {
    "success": ("成功", "#2EA043"),
    "failed": ("失败", "#D14343"),
    "generating": ("生成中", "#D29922"),
    "download_failed": ("下载失败", "#D14343"),
}

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
_MIME_BY_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".bmp": "image/bmp"}
_VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv")
_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")

_DB_LOCK = threading.Lock()
_ROUTE_CACHE = {}
_MODELS_CACHE = {"ts": 0.0, "key": "", "data": []}
_PRICING_CACHE = {"ts": 0.0, "base": "", "data": {}}

_DEFAULT_PARAMS = {
    "api_key": "",
    "base_url": _DEFAULT_BASE_URL,
    "api_base": _DEFAULT_BASE_URL,
    "model": "sd2.5-福利",
    "generation_mode": "自动",
    "audio_mode": "with_audio",
    "resolution": "720P",
    "ratio": "16:9",
    "duration": 5,
    "seconds": 5,
    "count": 1,
    "n": 1,
    "retry_count": 0,
    "favorite_models": [],
    "timeout": 3600,
}

RATIOS = ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9")
RESOLUTIONS = ("480P", "720P", "1080P", "4K")
GENERATION_MODES = ("自动", "参考图生视频", "首尾帧生视频", "首帧生视频", "尾帧生视频", "文生视频")

# ---------------------------------------------------------------------------
# 模型目录：id -> 规格
#   res        显示用的分辨率（模型名里定死的优先）
#   dur        (最短, 最长)；固定时长两个值相等
#   step       可选时长档位（None=按整数连续）
#   images/videos/audios  参考素材上限
#   ratios     支持的比例（None=全支持）
#   require_image  必须带图（纯文生会被上游拒绝）
#   audio      auto=默认带声；silent=上游不支持声音
#   note       显示在面板上的中文说明
# 价格不由插件写死：dgmanju 的计费口径以网站账单为准，面板只提示"以网站结算为准"。
# ---------------------------------------------------------------------------

_MODEL_SPECS = {}


def _spec(images=9, videos=3, audios=3, dur=(4, 15), res="", ratios=None,
          require_image=False, audio="auto", note="", step=None):
    return {"images": images, "videos": videos, "audios": audios, "dur": dur,
            "res": res, "ratios": ratios, "require_image": require_image,
            "audio": audio, "note": note, "step": step}


# 特殊模型（和网站公开说明对齐的经验值）
_MODEL_SPECS.update({
    "sd2-福利": _spec(9, 0, 0, (15, 15), "720P", audio="auto",
                      note="固定 15 秒，一口价；只吃参考图，不支持参考视频/音频"),
    "sd2-fast福利": _spec(9, 0, 0, (5, 15), "720P", note="5/10/15 秒同价；只吃参考图"),
    "sd2-vip720p": _spec(9, 0, 0, (15, 15), "720P", note="固定 15 秒一口价"),
    "sd2-vip720p-fast": _spec(9, 0, 0, (15, 15), "720P", note="固定 15 秒一口价"),
    "sdvip720p": _spec(9, 0, 3, (4, 15), "720P", note="按秒计费"),
    "sdvip1080p": _spec(9, 0, 3, (5, 30), "1080P", note="按条计费，长时长更划算"),
    "sdvip4k": _spec(9, 3, 3, (4, 15), "4K", note="带参考视频按 2 倍计费"),
    "sp2.5-720p": _spec(30, 10, 10, (4, 30), "720P", ratios=["9:16", "16:9"],
                        note="按条计费与时长无关；比例只支持 9:16 / 16:9"),
    "sp2.5-720p-15s": _spec(30, 10, 10, (15, 15), "720P", ratios=["9:16", "16:9"], note="固定 15 秒"),
    "sp2.5-720p-30s": _spec(30, 10, 10, (30, 30), "720P", ratios=["9:16", "16:9"], note="固定 30 秒"),
    "tj-sp2.5": _spec(30, 0, 10, (30, 30), "720P", note="固定 30 秒；最多 30 图 + 10 音频（音频≤30 秒）"),
    "muse-video": _spec(7, 3, 0, (5, 30), "720P", ratios=["16:9", "9:16"], step=(5, 10, 15, 20, 25, 30),
                        note="可选 5/10/15/20/25/30 秒；最多 7 图 + 3 视频，不支持参考音频"),
    "hailuo-h3-2k": _spec(9, 3, 3, (5, 15), "2K", note="按条计费与时长无关；5-15 秒"),
    "kling-omni-4.0": _spec(10, 0, 3, (4, 30), "", note="可灵 Omni 4.0；不支持参考视频"),
    "rd2.0-480p": _spec(9, 0, 3, (4, 15), "480P", require_image=True,
                        note="图生视频：必须带 ≥1 张参考图，纯文生会报错"),
    "rd2.0-720p": _spec(9, 0, 3, (4, 15), "720P", note="按条计费"),
    "rd2.5-480p": _spec(30, 0, 10, (4, 30), "480P", note="按秒计费；不支持参考视频"),
    "rd2.5-720p": _spec(30, 0, 10, (4, 29), "720P", note="按秒计费；不支持参考视频"),
    "quanneng2.0": _spec(9, 0, 3, (15, 15), "", note="固定 15 秒，按条计费"),
    "quanneng2.0-9tu": _spec(9, 0, 3, (15, 15), "", note="固定 15 秒，最多 9 图"),
    "wanneng1.1": _spec(9, 0, 0, (5, 15), "", note="只吃参考图，不支持参考视频/音频"),
    "B-quannengship2.0": _spec(9, 0, 3, (4, 15), "", note="4-15 秒同价；最多 9 图 + 3 音频"),
    "sdquan-2-miao": _spec(9, 0, 0, (5, 15), "", note="只吃参考图"),
    "grok-imagine-video": _spec(9, 0, 0, (4, 15), "", note="文生 / 图生；不支持参考视频与音频"),
    "grok-imagine-video-1.5-preview": _spec(9, 0, 0, (4, 15), "", note="文生 / 图生；不支持参考视频与音频"),
    "veo-omni-flash": _spec(9, 0, 0, (4, 15), "", note="文生 / 图生"),
    "sora-2-z": _spec(9, 0, 0, (4, 15), "", note="文生 / 图生"),
    "keling-3": _spec(9, 3, 3, (5, 15), "", note=""),
    "xb-sora2": _spec(9, 3, 3, (4, 15), "", note=""),
})


def _base_spec_for(model_id):
    """按系列名推断默认规格（网站没给逐模型参数表，规律是 2.5 比 2.0 宽）。"""
    low = str(model_id or "").lower()
    spec = _spec(9, 3, 3, (4, 15))
    if "2.5" in low:
        spec.update(images=30, videos=10, audios=10, dur=(4, 30))
    elif "mx-ultra" in low:
        spec.update(images=9, videos=0, audios=3, dur=(4, 15))
    elif "mx-" in low:
        spec.update(images=30 if "2.5" in low else 9, videos=10 if "2.5" in low else 3,
                    audios=10 if "2.5" in low else 3, dur=(4, 30) if "2.5" in low else (4, 15))
    for tag, res in (("4k", "4K"), ("1080p", "1080P"), ("768p", "768P"),
                     ("720p", "720P"), ("480p", "480P"), ("2k", "2K")):
        if tag in low:
            spec["res"] = res
            break
    if "sp2.5" in low or "muse-video" in low:
        spec["ratios"] = ["9:16", "16:9"]
    return spec


def _model_spec(model_id):
    mid = str(model_id or "").strip()
    if mid in _MODEL_SPECS:
        spec = dict(_base_spec_for(mid))
        spec.update({k: v for k, v in _MODEL_SPECS[mid].items() if v not in (None, "", [])})
        if _MODEL_SPECS[mid].get("res") == "720P" and not spec.get("res"):
            spec["res"] = "720P"
        return spec
    return _base_spec_for(mid)


def _duration_options(model_id):
    spec = _model_spec(model_id)
    low, high = spec["dur"]
    if spec.get("step"):
        return [v for v in spec["step"] if low <= v <= high]
    if low == high:
        return [low]
    values = [v for v in range(low, high + 1)]
    return values


def _duration_max(model_id):
    return _model_spec(model_id)["dur"][1]


def _clean_duration(model_id, value, default=None):
    spec = _model_spec(model_id)
    low, high = spec["dur"]
    options = _duration_options(model_id)
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = default if default is not None else (options[0] if options else low)
    if spec.get("step"):
        number = min(options, key=lambda v: abs(v - number)) if options else low
    return max(low, min(high, number))


def _model_display_name(model_id):
    spec = _model_spec(model_id)
    return model_id


def _model_info_text(model_id):
    """面板上「模型说明」那一行字。"""
    spec = _model_spec(model_id)
    low, high = spec["dur"]
    dur_text = "固定 %d 秒" % low if low == high else "%d-%d 秒" % (low, high)
    parts = ["价格以网站结算为准", dur_text]
    if spec.get("res"):
        parts.append(spec["res"])
    limits = []
    if spec["images"]:
        limits.append("%d 图" % spec["images"])
    if spec["videos"]:
        limits.append("%d 视频" % spec["videos"])
    if spec["audios"]:
        limits.append("%d 音频" % spec["audios"])
    if limits:
        parts.append("最多 " + " + ".join(limits) + " 参考")
    else:
        parts.append("仅参考图")
    if spec.get("ratios"):
        parts.append("比例 " + " / ".join(spec["ratios"]))
    if spec.get("require_image"):
        parts.append("必须带参考图")
    if spec.get("note"):
        parts.append(spec["note"])
    return " · ".join(parts)


# 内置模型清单（网站公开目录里的视频模型；有 Key 时以账号真实可用清单为准）
_BUILTIN_MODELS = """
ad-0701-mini2.0 ad-0701-pro2.0 ad-fast2.0 ad-mini2.0 ad-pro2.0 ad-pro2.5
B-quannengship2.0 bh2.0-mini-720p bh2.5-480p bh2.5-720p bh2.5-720p-r1080
ch-1080p ch-720p ch2.5-1080 ch2.5-4k ch2.5-720p ch2.5-720
db-sd2.5-720p grok-imagine-video grok-imagine-video-1.5-preview
gz-sd1080p gz-sd2.5-1080p gz-sd2.5-480p gz-sd2.5-720p gz-sd480p gz-sd4k gz-sd720p
hailuo-h3-2k hs-lv-sd2.0-1080p hs-lv-sd2.0-480p hs-lv-sd2.0-720p
hs-lv-sd2.0-fast-480p hs-lv-sd2.0-fast-720p hs-lv-sd2.0-mini-480p hs-lv-sd2.0-mini-720p
hs-lv-sd2.5-1080p hs-lv-sd2.5-480p hs-lv-sd2.5-720p
hs-mr-sd2.0-720p hs-mr-sd2.0-fast-720p hs-mr-sd2.0-mini-720p hs-mr-sd2.5-720p
hs-mx-sd2.0-1080p hs-mx-sd2.0-720p hs-mx-sd2.0-720p-official hs-mx-sd2.0-fast-720p
hs-mx-sd2.0-fast-720p-official hs-mx-sd2.0-mini-720p hs-mx-sd2.0-mini-720p-official
hs-mx-sd2.5-720p hs-mx-sd2.5-720p-official hs-mx-ultra-720p hs-mx-ultra-720p-fast
hs-mx-ultra-720p-mini hs-mx-ultra2.5-720p
hs-sd2.0-1080p hs-sd2.0-480p hs-sd2.0-4k hs-sd2.0-720p hs-sd2.0-fast-480p hs-sd2.0-fast-720p
hs-sd2.0-mini-480p hs-sd2.0-mini-720p hs-sd2.5-1080p hs-sd2.5-480p hs-sd2.5-720p
hw2.0-1080p hw2.0-480p hw2.0-4k hw2.0-720p hw2.0-fast-480p hw2.0-fast-720p
hw2.5-1080p hw2.5-480p hw2.5-720p kling-omni-4.0 me-kuaile1.0 minimax-h3-pro-768p
muse-video muse-video-s quanneng2.0 rd2.0-480p rd2.0-720p rd2.5-480p rd2.5-720p
sd2-vip720p sd2-福利 SD2.0-720P SD2.0-720p-drama SD2.0-720p-fast
SD2.5-1080p SD2.5-480p sd2.5-480p-ch1 SD2.5-720p sd2.5-720p-ch2 sd2.5-720p-ch3
sd2.5-backup sd2.5-cf-1080p sd2.5-福利 sdquan-2-miao sdvip1080p sdvip4k sdvip720p
seedance-2.0-720p seedance-2.0-720p-fast sora-2-z sora-v4-pro
sp2.5-720p sp2.5-720p-15s sp2.5-720p-30s th2.5-480 th2.5-720 tj-sp2.5
tj-wan3-720p tj-wan3.0-1080p veo-omni-flash vidu-q4-720p
w3-1080 w3-720 wan3.0-1080p wan3.0-480p wan3.0-720p wanneng1.1 xb-sora2
zs2.5-1080p zs2.5-4k zs2.5-720p
"""

_NON_VIDEO_HINTS = ("image", "seedream", "banana", "tts", "whisper", "upscale", "重绘",
                    "字幕", "by-image", "img2.5", "gemini", "claude", "kimi", "deepseek",
                    "gpt-image", "grok-imagine-image", "minimax-m2")


def _builtin_model_ids():
    ids = []
    seen = set()
    for token in _BUILTIN_MODELS.split():
        token = token.strip()
        if token and token not in seen:
            seen.add(token)
            ids.append(token)
    return ids


def _looks_like_video_model(model_id):
    low = str(model_id or "").lower()
    return bool(low) and not any(hint in low for hint in _NON_VIDEO_HINTS)


# ---------------------------------------------------------------------------
# 基础工具：配置 / 路径 / 日志
# ---------------------------------------------------------------------------

def _ensure_dir(path):
    path = Path(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return True


def _mask_secret(value, keep=4):
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return "*" * len(text)
    return text[:keep] + "*" * (len(text) - keep * 2) + text[-keep:]


def _preview_text(value, limit=300):
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _normalize_base_url(url):
    text = str(url or _DEFAULT_BASE_URL).strip().rstrip("/")
    if not re.match(r"^https?://", text, re.IGNORECASE):
        text = "https://" + text
    return text


def _get_valid_base_url(url=None):
    """把用户填的各种写法都收到 .../v1。"""
    text = _normalize_base_url(url)
    text = re.sub(r"/api/(open/)?v1$", "/v1", text, flags=re.IGNORECASE)
    text = re.sub(r"/v1/(chat|images|video|videos)/.*$", "/v1", text, flags=re.IGNORECASE)
    if not re.search(r"/v\d+$", text, flags=re.IGNORECASE):
        text += "/v1"
    return text


def _ensure_plugin_utils():
    """按官方文档：插件根目录（video_plugins/）下的 plugin_utils.py 负责参数读写。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(_PLUGIN_FILE)))
    if root not in sys.path:
        sys.path.append(root)
    try:
        import plugin_utils  # noqa: WPS433
        return plugin_utils
    except Exception:
        return None


_PLUGIN_UTILS = _ensure_plugin_utils()


def _local_config_path():
    return _PLUGIN_DIR / "config.json"


def _load_local_config():
    """参数由宿主统一管理（user_resources/plugins/video_plugins/<插件>/config.json）。"""
    if _PLUGIN_UTILS is not None:
        try:
            data = _PLUGIN_UTILS.load_plugin_config(_PLUGIN_FILE)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            print("[东哥漫剧] 读宿主配置失败，退回插件目录 config.json：%s" % exc)
    try:
        with open(_local_config_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_local_config(params):
    """写回宿主配置；宿主工具不可用时退回插件目录 config.json（只兜底，不改主流程）。"""
    if _PLUGIN_UTILS is not None:
        try:
            _PLUGIN_UTILS.save_plugin_config(_PLUGIN_FILE, params)
            return "plugin_utils"
        except Exception as exc:
            print("[东哥漫剧] 写宿主配置失败，退回插件目录：%s" % exc)
    path = _local_config_path()
    payload = json.dumps(params, ensure_ascii=False, indent=2)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
    except OSError:
        tmp = path.with_suffix(".json.new")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    return str(path)


def _load_runtime_config():
    params = dict(_DEFAULT_PARAMS)
    params.update(_load_local_config())
    try:
        params["duration"] = _clean_duration(params.get("model"), params.get("duration"))
    except Exception:
        params["duration"] = _DEFAULT_PARAMS["duration"]
    params["seconds"] = params["duration"]
    return params


def _merge_task_params(context):
    """官方 3.1③：一次任务用发布时的参数快照，别在排队期间被用户改设置影响。

    快照里缺的键（例如宿主没回传 Key）用磁盘配置补齐，避免莫名其妙报"没填 Key"。
    """
    params = dict(_DEFAULT_PARAMS)
    saved = _load_local_config()
    snapshot = context.get("plugin_params")
    if not isinstance(snapshot, dict) or not snapshot:
        params.update(saved)
        return params
    params.update(saved)
    for key, value in snapshot.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        params[key] = value
    return params


def _resolve_api_key(source):
    """Key 一律以插件界面保存的为准（修参考插件 1.6.125 的旧 Key 覆盖问题）。"""
    local = _load_local_config()
    local_key = str(local.get("api_key") or "").strip()
    if local_key:
        return local_key
    candidate = str((source or {}).get("api_key") or "").strip()
    if candidate.lower().startswith("bearer "):
        candidate = candidate[7:].strip()
    return candidate


def _new_run_id():
    return uuid.uuid4().hex[:12]


_RUN_LOCAL = threading.local()


def _set_run_context(run_id):
    _RUN_LOCAL.run_id = run_id


def _get_run_id():
    return getattr(_RUN_LOCAL, "run_id", "-")


def _log_path_for_day(dt=None):
    dt = dt or datetime.now()
    return _LOG_DIR / ("%s%s.log" % (_LOG_PREFIX, dt.strftime("%Y%m%d")))


_LOG_LOCK = threading.Lock()


def _cleanup_old_logs():
    cutoff = datetime.now() - timedelta(days=_LOG_RETENTION_DAYS)
    try:
        for path in _LOG_DIR.glob("%s*.log" % _LOG_PREFIX):
            try:
                stamp = datetime.strptime(path.stem[len(_LOG_PREFIX):], "%Y%m%d")
            except ValueError:
                continue
            if stamp < cutoff:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def _log_debug(message):
    line = "%s [%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), _get_run_id(), message)
    try:
        print("[东哥漫剧] " + str(message))
    except Exception:
        pass
    try:
        _ensure_dir(_LOG_DIR)
        with _LOG_LOCK:
            with open(_log_path_for_day(), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        pass


def _iter_readable_log_paths():
    paths = []
    try:
        paths = sorted(_LOG_DIR.glob("%s*.log" % _LOG_PREFIX))
    except OSError:
        pass
    return paths


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------

def _extract_api_error_message(body_text):
    text = str(body_text or "").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        return _preview_text(text, 300)
    if isinstance(data, dict):
        for key in ("error", "message", "detail", "msg", "error_msg"):
            value = data.get(key)
            if isinstance(value, dict):
                inner = value.get("message") or value.get("msg") or value.get("code")
                if inner:
                    return str(inner)
            elif isinstance(value, (str, int, float)) and str(value).strip():
                return str(value)
        for key in ("data", "result"):
            inner = data.get(key)
            if isinstance(inner, dict):
                text2 = _extract_api_error_message(json.dumps(inner, ensure_ascii=False))
                if text2:
                    return text2
    return _preview_text(text, 300)


_HTTP_HINTS = {
    400: "参数不被接受（多半是模型不支持这个比例/分辨率/时长，或参考图超过该模型上限）",    401: "API Key 无效或没填：去网站「API 密钥」页复制，别带 Bearer 前缀",
    402: "余额不足，请先到网站充值",
    403: "请求被拒绝（403）：如果是「模型不可用/无权访问」多半是渠道侧没开放这个模型，不是你 Key 的问题",
    404: "接口地址不对：请在「基础参数」里核对接口地址",
    405: "接口不支持这个请求方式，多半是网站版本变了，把日志发我",
    413: "素材太大被网关拒了：参考图请控制在 1280px 内（插件已自动压缩，视频/音频别超过几十 MB）",
    429: "请求太频繁或并发超限，稍等再试",
    500: "网站服务端出错，稍后再试",
    502: "网站网关异常，稍后再试",
    503: "网站繁忙或维护中，稍后再试",
    504: "网站响应超时，稍后再试",
}


def _user_facing_error(err):
    text = str(err or "")
    if text.startswith(ERROR_PREFIX):
        return text[len(ERROR_PREFIX):]
    match = re.match(r"HTTP\s*(\d{3})", text, re.IGNORECASE)
    if match:
        code = int(match.group(1))
        hint = _HTTP_HINTS.get(code)
        if hint:
            detail = _extract_api_error_message(text)
            return hint + ("：" + detail if detail and detail not in hint else "")
    return text


def _raise_plugin_error(message):
    raise Exception(ERROR_PREFIX + str(message))


def _http_error_text(resp):
    hint = _HTTP_HINTS.get(resp.status_code, "网站返回 HTTP %s" % resp.status_code)
    detail = _extract_api_error_message(getattr(resp, "text", ""))
    # 1.0.6：上游渠道的「This video model is not available for the current user」是
    # 渠道方（fanke）的模型闸门——跟客户 Key 的权限毫无关系，老提示会误导客户去改 Key
    if "not available for the current user" in detail.lower():
        return ("网站上游渠道暂时没开放这个视频模型（这不是你 Key 的权限问题，不用改 Key）。\n"
                "多半是上游渠道欠费/临时关闭了视频权限：换个模型试试；如果这个渠道的模型都报同样内容，"
                "等站方给上游充值后就会恢复。")
    # 1.0.9：fanke 的参考素材两类报错——以前网站没有上传接口，插件只能发 Base64/发不出
    if "没有匹配到实际上传的参考素材" in detail or ("必须" in detail and "公网" in detail):
        return ("参考素材没被上游接受：%s\n"
                "请先把插件【在线更新】到最新版——新版会把参考图自动转成公网地址传给上游，"
                "再重试一次；另外提示词里不要手写「@图片1」这类引用，参考图请放在插件的参考素材栏里。" % detail)
    if detail and detail not in hint:
        return "%s：%s" % (hint, detail)
    return hint


def _classify_error(err_text):
    text = str(err_text or "")
    lowered = text.lower()
    if any(k in lowered for k in ("401", "403", "invalid token", "unauthorized", "密钥", "令牌")):
        return "auth"
    if any(k in lowered for k in ("402", "余额", "quota", "insufficient")):
        return "quota"
    if any(k in lowered for k in ("超时", "timeout", "timed out")):
        return "timeout"
    if any(k in lowered for k in ("审核", "audit", "review", "sensitive", "违规")):
        return "audit"
    if any(k in lowered for k in ("网络", "connection", "network", "ssl")):
        return "network"
    return "unknown"


def _is_route_not_found(status_code, body_text):
    body = str(body_text or "").strip()
    lowered = body.lower()
    if status_code in (405, 501):
        return True
    if status_code == 404:
        # 1.1.7：只有"明确是接口路径不存在"才换路径变体。上游/渠道的业务性 404
        # （如「模型不存在或已下线」、任务拉取失败）不是路径错误——旧版把任何 404
        # 都当路径不对去换变体，还把换错的路径缓存住，之后所有提交都打到错误路径上，
        # 报出「不在这个站的视频接口白名单里」这种误导报错。
        if not body:
            return True
        if any(k in lowered for k in ("page not found", "path not found", "invalid url",
                                      "unknown route", "no route", "invalid path",
                                      "no such path", "not implemented")):
            return True
        return False
    if status_code == 400:
        return any(k in lowered for k in ("not found", "unknown route", "no route", "invalid url"))
    return False


# ---------------------------------------------------------------------------
# 任务库（SQLite）
# ---------------------------------------------------------------------------

def _init_db():
    _ensure_dir(_PLUGIN_DIR)
    with _DB_LOCK:
        conn = sqlite3.connect(str(_TASK_LOG_DB_PATH))
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS video_task_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT,
                    completed_at TEXT,
                    model_name TEXT,
                    prompt TEXT,
                    generation_mode TEXT,
                    base_url TEXT,
                    endpoint TEXT,
                    status TEXT,
                    video_url TEXT,
                    local_path TEXT,
                    error TEXT,
                    error_type TEXT,
                    metadata TEXT,
                    api_task_id TEXT,
                    elapsed_seconds REAL,
                    output_path TEXT
                )
            """)
            conn.commit()
        finally:
            conn.close()


def _insert_task(entry):
    with _DB_LOCK:
        conn = sqlite3.connect(str(_TASK_LOG_DB_PATH))
        try:
            cols = ("created_at", "completed_at", "model_name", "prompt", "generation_mode",
                    "base_url", "endpoint", "status", "video_url", "local_path", "error",
                    "error_type", "metadata", "api_task_id", "elapsed_seconds", "output_path")
            cur = conn.execute(
                "INSERT INTO video_task_logs (%s) VALUES (%s)"
                % (",".join(cols), ",".join("?" for _ in cols)),
                [entry.get(c) for c in cols],
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def _update_task(log_id, updates):
    if not log_id:
        return
    with _DB_LOCK:
        conn = sqlite3.connect(str(_TASK_LOG_DB_PATH))
        try:
            keys = [k for k in updates if k]
            conn.execute(
                "UPDATE video_task_logs SET %s WHERE id = ?" % ",".join("%s = ?" % k for k in keys),
                [updates[k] for k in keys] + [log_id],
            )
            conn.commit()
        finally:
            conn.close()


def _query_tasks(limit=100, offset=0, status=None, model=None, require_url=False):
    with _DB_LOCK:
        conn = sqlite3.connect(str(_TASK_LOG_DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            sql = "SELECT * FROM video_task_logs WHERE 1=1"
            args = []
            if status:
                sql += " AND status = ?"
                args.append(status)
            if model:
                sql += " AND model_name = ?"
                args.append(model)
            if require_url:
                sql += " AND ((video_url IS NOT NULL AND video_url != '') OR (api_task_id IS NOT NULL AND api_task_id != ''))"
            sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
            args.extend([int(limit), int(offset)])
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()
    for row in rows:
        row["status_display"] = _STATUS_MAP.get(row.get("status", ""), (row.get("status", "未知"), "#888"))[0]
        if row.get("error") and not row.get("error_type"):
            row["error_type"] = _classify_error(row["error"])
    return rows


def _count_tasks(status=None, model=None, require_url=False):
    with _DB_LOCK:
        conn = sqlite3.connect(str(_TASK_LOG_DB_PATH))
        try:
            sql = "SELECT COUNT(1) FROM video_task_logs WHERE 1=1"
            args = []
            if status:
                sql += " AND status = ?"
                args.append(status)
            if model:
                sql += " AND model_name = ?"
                args.append(model)
            if require_url:
                sql += " AND ((video_url IS NOT NULL AND video_url != '') OR (api_task_id IS NOT NULL AND api_task_id != ''))"
            return int(conn.execute(sql, args).fetchone()[0])
        finally:
            conn.close()


def _recent_stuck_tasks(limit=40):
    with _DB_LOCK:
        conn = sqlite3.connect(str(_TASK_LOG_DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM video_task_logs WHERE status IN ('generating','download_failed') "
                "AND api_task_id IS NOT NULL AND api_task_id != '' ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 续跑文件（同一分镜重复点生成时，先认领上次还没跑完的任务，避免重复扣费）
# ---------------------------------------------------------------------------

def _resume_task_path(project_dir, viewer_index):
    return Path(project_dir) / (".dongge_task_%04d.json" % int(viewer_index or 0))


def _read_resume_task(path, base_url):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if _get_valid_base_url(data.get("base_url")) != _get_valid_base_url(base_url):
        return None
    if time.time() - float(data.get("ts") or 0) > _RESUME_TASK_MAX_AGE:
        return None
    task_id = str(data.get("api_task_id") or "").strip()
    return task_id or None


def _write_resume_task(path, task_id, base_url, model):
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"api_task_id": task_id, "base_url": _get_valid_base_url(base_url),
                       "model": model, "ts": time.time()}, fh, ensure_ascii=False)
    except OSError as exc:
        _log_debug("写续跑文件失败：%s" % exc)


def _clear_resume_task(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 提示词：官方 6.5① 明确要求插件不要自拼/改写参考声明
# 宿主已按生效模型族把 "@小明 → 图1是角色小明" 拼进 context['prompt']，
# 主流程里 prompt 一律原样透传给上游，插件这边不做任何替换。
#
# 2026-12-08 修复：宿主有时会把「用户没选的图」（典型：角色库基准图）也塞进
# reference_images，并在开头声明成「图片N是XXX」，但正文一个 @ 都没引用它。
# 例：图片1/2/3=角色甲乙丙、图片4=场景、图片5=角色道清山弟子（角色库图，
# 正文 0 次引用）。这张多余图混进画面，且会让上游按声明找图时对不上。
# 这里只做「减去没被引用的图」——不新增、不改写任何正文，符合 6.5①：
# 解析开头「图片N是XXX」声明 → 统计正文实际引用（@图片N 或 @名字）→
# 只保留被引用的图片，并同步删掉开头多余的「图片N是XXX，」声明段。
# 名字匹配要求：更具体（更长）的声明优先，避免笼统角色名抢占具体角色。
# ---------------------------------------------------------------------------


def _norm_ref_name(text):
    """归一化素材名用于模糊匹配：去空白和常见标点（含中点·）。"""
    return re.sub(r"[\s·•・.,，。、:：]", "", str(text or ""))


def _prompt_used_images(prompt, images):
    """返回正文实际引用的图片下标集合（0 基，对应 images）。

    只做减法，不动正文：
      1) 解析开头「图片N是XXX，」声明，拿到 N→名字；
      2) 正文里 @图片N 显式引用 → 标记；
      3) 正文里 @名字 引用 → 按名字命中（更长的声明优先，防止泛名抢占）。
    若一段声明都解析不到，返回 None 表示「无法判断，别裁剪」。
    """
    text = str(prompt or "")
    if not text:
        return None
    nl = text.find("\n")
    head = text[:nl] if nl > 0 else text[:400]
    body = text[nl + 1:] if nl > 0 else ""
    decls = re.findall(r"图片(\d+)\s*是\s*([^，,]+)", head)
    if not decls:
        return None
    used = set()
    # 显式 @图片N（兼容 @图片3 / @图3）
    for n in re.findall(r"@图片(\d+)(?!\d)", body):
        used.add(int(n))
    for n in re.findall(r"@图(\d+)(?!\d)", body):
        used.add(int(n))
    # @名字：按声明里的名字去正文找，长的优先
    body_norm = _norm_ref_name(body)
    named = []
    for num, name in decls:
        n = int(num)
        core = re.sub(r"^(角色|场景|物品|道具|参考图?)", "", str(name or "").strip())
        core = _norm_ref_name(core)
        if core and len(core) >= 2:
            named.append((len(core), n, core))
    for _length, n, core in sorted(named, reverse=True):
        if core in body_norm:
            used.add(n)
    # 声明编号 → images 下标（图片N 对应 images[N-1]）
    keep = set()
    for num, _name in decls:
        n = int(num)
        if n in used and 1 <= n <= len(images):
            keep.add(n - 1)
    return keep


def _trim_unused_images(prompt, images):
    """按正文引用裁剪 images，并同步删掉开头没用到的「图片N是XXX，」声明。

    返回 (新prompt, 新images, 被剔除的下标列表)。任何一步判定不了就原样返回。
    """
    keep = _prompt_used_images(prompt, images)
    if keep is None or len(keep) == len(images):
        return prompt, images, []
    nl = prompt.find("\n")
    head = prompt[:nl] if nl > 0 else prompt[:400]
    body = prompt[nl + 1:] if nl > 0 else ""
    decls = list(re.finditer(r"图片(\d+)\s*是\s*([^，,]+)", head))
    # 删掉「正文没引用」的声明段；保留被引用的原样（含其后的逗号由下一段带）
    removed = []
    kept_parts = []
    last = 0
    for m in decls:
        n = int(m.group(1))
        kept_parts.append(head[last:m.start()])
        if (n - 1) in keep:
            kept_parts.append(m.group(0))
        else:
            removed.append(n)
        last = m.end()
    kept_parts.append(head[last:])
    new_head = "".join(kept_parts)
    # 清掉因删除留下的多余逗号/空格（声明之间是「，」分隔）
    new_head = re.sub(r"[，,]\s*[，,]+", "，", new_head).strip()
    new_body = body
    new_prompt = (new_head + "\n" + new_body) if nl > 0 else new_head
    new_images = [img for i, img in enumerate(images) if i in keep]
    return new_prompt, new_images, removed


# ---------------------------------------------------------------------------
# 素材：收集 / 压缩 / 上传 / 转 Base64
# ---------------------------------------------------------------------------

def _is_http_url(value):
    return bool(re.match(r"^https?://", str(value or "").strip(), re.IGNORECASE))


def _is_local_host_url(value):
    """判断是不是本机/内网地址。

    字字动画某些版本或客户自己的配置，会把「接口地址」写成 localhost:端口
    这类本地中转地址；中转服务没启动时就会报 localhost:12602 拒绝连接。
    识别出来后：下载优先走网站返回的公网直链，并在报错里给出明确指引。
    """
    text = str(value or "").strip().lower()
    m = re.match(r"^https?://([^/:]+)", text)
    if not m:
        return False
    host = m.group(1).strip("[]")
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return True
    if re.match(r"^10\.", host) or re.match(r"^192\.168\.", host):
        return True
    if re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host):
        return True
    return False


def _effective_base(base_url):
    """轮询/下载用的实际地址：本地中转地址一律回落到官网。

    字字动画某些版本会把接口地址写成 localhost:12602 之类的本地中转。
    中转服务没开时，提交可能已成功（网站照样出片、照样扣费），但下载会
    「目标计算机积极拒绝」。Key 和任务其实都在官网，所以本地地址直接用
    官网替代，才能把已经成功的片子取回来，而不是误报失败。
    """
    base = _get_valid_base_url(base_url)
    if _is_local_host_url(base):
        _log_debug("接口地址是本地中转（%s），轮询/下载自动改用官网 %s" % (base, _PUBLIC_FALLBACK_BASE))
        return _get_valid_base_url(_PUBLIC_FALLBACK_BASE)
    return base


def _is_local_path(value):
    text = str(value or "").strip()
    if not text or _is_http_url(text) or text.startswith("data:"):
        return False
    if re.match(r"^[a-zA-Z]:[\\/]", text) or text.startswith("\\\\") or text.startswith("/"):
        return True
    return os.path.sep in text


def _sorted_ref_map(mapping):
    items = []
    if isinstance(mapping, dict):
        for key, value in mapping.items():
            try:
                index = int(str(key).strip())
            except (TypeError, ValueError):
                continue
            if isinstance(value, str) and value.strip():
                items.append((index, value.strip()))
    elif isinstance(mapping, (list, tuple)):
        for index, value in enumerate(mapping):
            if isinstance(value, str) and value.strip():
                items.append((index, value.strip()))
    return [value for _, value in sorted(items)]


def _collect_reference_images(context):
    """从上下文里把参考图捞干净：参考图片MAP + 各字段 + 首尾帧。"""
    refs = []
    seen = set()

    def add(value):
        if isinstance(value, str):
            value = value.strip()
            if not value or value in seen:
                return
            seen.add(value)
            refs.append(value)
        elif isinstance(value, dict):
            for item in _sorted_ref_map(value):
                add(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                add(item)

    reference_images = context.get("reference_images")
    if isinstance(reference_images, dict):
        # 宿主最常用的形态：{0: 路径, 1: 路径} —— 按下标顺序取，必须先处理
        add(_sorted_ref_map(reference_images))
        add(reference_images.get("参考图片MAP"))
        for key, value in reference_images.items():
            if str(key).strip().isdigit():
                continue
            if key in ("参考图片MAP", "首帧", "尾帧", "角色SLUG_MAP"):
                continue
            add(value)
    elif isinstance(reference_images, (list, tuple)):
        add(reference_images)

    # 2026-12-08 修复：只收「用户明确选的参考图」字段。
    # 旧版还收 image_path / image_url，这两个是字字动画宿主给的「当前分镜图/封面」
    # 通用字段，不是用户选的参考素材；混进来会多出一张图，导致上游报
    # 「素材名称没有唯一对应图片或编号超出数量」。
    # 原则：用户参考了哪些图就只提交哪些图，封面/分镜图一律不算参考图。
    for key in ("reference_image", "reference_image_path"):
        value = context.get(key)
        if isinstance(value, (str, list, tuple)):
            add(value)

    return refs


def _frame_path(context, key):
    value = context.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _collect_media_urls(context, keys, limit):
    out = []
    seen = set()

    def _add_item(item):
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)

    def _add_value(value):
        if isinstance(value, dict):
            # 宿主给的是 0 基数字下标（reference_videos / reference_audios）
            for item in _sorted_ref_map(value):
                _add_item(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _add_item(item)
        elif isinstance(value, str):
            _add_item(value)

    for key in keys:
        _add_value(context.get(key))
    return out[: int(limit or 0) or None]


def _compress_image(raw, suffix=".jpg"):
    try:
        from PIL import Image
    except Exception:
        return raw, suffix
    try:
        img = Image.open(io_bytes(raw))
    except Exception:
        return raw, suffix
    try:
        if max(img.width, img.height) <= _UPLOAD_IMAGE_MAX_SIDE and len(raw) < 900 * 1024:
            return raw, suffix
        img = img.convert("RGB")
        ratio = min(1.0, float(_UPLOAD_IMAGE_MAX_SIDE) / max(img.width, img.height))
        if ratio < 1.0:
            img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))), Image.LANCZOS)
        buf = io_bytes(None)
        img.save(buf, format="JPEG", quality=_UPLOAD_IMAGE_QUALITY, optimize=True)
        return buf.getvalue(), ".jpg"
    except Exception as exc:
        _log_debug("参考图压缩失败，按原图发送：%s" % exc)
        return raw, suffix


def io_bytes(raw):
    import io
    return io.BytesIO(raw) if raw is not None else io.BytesIO()


def _read_media(value, media_kind="image"):
    """把路径/URL 读成 (bytes, filename, mime)。"""
    text = str(value or "").strip()
    if not text:
        return None
    if _is_http_url(text):
        try:
            resp = requests.get(text, timeout=60, headers={"User-Agent": "DonggeManju/%s" % VERSION})
        except requests.RequestException as exc:
            _log_debug("下载远端素材失败：%s（%s）" % (text, exc))
            return None
        if resp.status_code != 200:
            _log_debug("下载远端素材失败 HTTP %s：%s" % (resp.status_code, _preview_text(text, 80)))
            return None
        raw = resp.content
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].lower()
        suffix = ".jpg"
        if "png" in ctype:
            suffix = ".png"
        elif "webp" in ctype:
            suffix = ".webp"
        elif media_kind == "video":
            suffix = ".mp4"
        elif media_kind == "audio":
            suffix = ".mp3"
        name = "ref_remote" + suffix
        mime = ctype if "/" in ctype else _MIME_BY_EXT.get(suffix, "application/octet-stream")
    else:
        path = Path(text)
        if not path.is_file():
            _log_debug("素材不存在，跳过：%s" % text)
            return None
        try:
            raw = path.read_bytes()
        except OSError as exc:
            _log_debug("读素材失败：%s（%s）" % (text, exc))
            return None
        suffix = path.suffix.lower()
        mime = _MIME_BY_EXT.get(suffix, "application/octet-stream")
        name = "ref_" + re.sub(r"[^\w.-]", "_", path.stem)[:24] + suffix

    if media_kind == "image" and suffix in _IMAGE_EXTS:
        raw, new_suffix = _compress_image(raw, suffix)
        if new_suffix != suffix:
            suffix = new_suffix
            mime = _MIME_BY_EXT.get(suffix, "image/jpeg")
            name = os.path.splitext(name)[0] + suffix
    return raw, name, mime


def _data_url(raw, mime):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def _upload_asset(raw, filename, mime, api_key, base_url, media_kind="image"):
    """上传到网站换公网 URL；网站没这个接口就返回 None（调用方转 Base64）。"""
    base = _get_valid_base_url(base_url)
    cached = _ROUTE_CACHE.get(base, {}).get("upload", "unknown")
    if cached is False:
        return None
    candidates = (cached,) if isinstance(cached, str) and cached not in ("unknown", "") else _API_UPLOAD_PATHS

    headers = {"Authorization": "Bearer %s" % api_key}
    for path in candidates:
        url = base + path
        for attempt in range(len(_UPLOAD_RETRY_BACKOFF) + 1):
            try:
                resp = requests.post(
                    url, headers=headers, timeout=180, data={"type": media_kind},
                    files={"file": (filename, raw, mime)},
                )
            except requests.RequestException as exc:
                _log_debug("上传素材异常（%s）：%s" % (path, exc))
                break
            body = getattr(resp, "text", "")
            _log_debug("POST %s -> HTTP %s %s" % (url, resp.status_code, _preview_text(body, 200)))
            if _is_route_not_found(resp.status_code, body):
                _log_debug("上传接口 %s 不可用，换下一个 / 或走 Base64" % path)
                break
            if resp.status_code == 200:
                data = {}
                try:
                    data = resp.json() or {}
                except ValueError:
                    pass
                asset_url = ""
                for key in ("url", "asset_url", "public_url", "data"):
                    value = data.get(key) if isinstance(data, dict) else None
                    if isinstance(value, str) and value.startswith("http"):
                        asset_url = value
                        break
                    if isinstance(value, dict):
                        asset_url = value.get("url") or ""
                if asset_url:
                    _ROUTE_CACHE.setdefault(base, {})["upload"] = path
                    return asset_url
                _log_debug("上传成功但没返回地址：%s" % _preview_text(body, 200))
                break
            if resp.status_code in _UPLOAD_RETRY_STATUSES and attempt < len(_UPLOAD_RETRY_BACKOFF):
                time.sleep(_UPLOAD_RETRY_BACKOFF[attempt])
                continue
            break
    _ROUTE_CACHE.setdefault(base, {})["upload"] = False
    return None


def _prepare_media(values, media_kind, api_key, base_url, limit, temp_store):
    """把一批素材转成请求里能放的值：优先公网 URL；图片可退 Base64，视频/音频必须上传。"""
    out = []
    for value in (values or [])[: int(limit or 0) or None]:
        if _is_http_url(value) and media_kind != "image":
            out.append(value)
            continue
        media = _read_media(value, media_kind)
        if not media:
            continue
        raw, filename, mime = media
        url = _upload_asset(raw, filename, mime, api_key, base_url, media_kind)
        if url:
            out.append(url)
            continue
        if media_kind == "image":
            out.append(_data_url(raw, mime))
        else:
            # 视频/音频塞不了 Base64（几十 MB），网站又没上传接口时只能跳过并提示
            _log_debug("网站没有可用的上传接口，%s 参考素材发不出去，已跳过：%s" % (media_kind, filename))
    return out


# ---------------------------------------------------------------------------
# HTTP：创建 / 查询 / 下载
# ---------------------------------------------------------------------------

def _headers(api_key, json_body=False, idempotency_key=""):
    headers = {"Authorization": "Bearer %s" % api_key}
    if json_body:
        headers["Content-Type"] = "application/json"
    # 官方 7.4③：给平台一个稳定的幂等键，插件自身重试不会让平台重复扣费
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
        headers["X-Client-Request-Id"] = idempotency_key
    return headers


def _log_payload(payload):
    shown = {}
    for key, value in (payload or {}).items():
        if isinstance(value, list):
            shown[key] = ["<base64 %d 字节>" % len(v) if isinstance(v, str) and v.startswith("data:")
                          else _preview_text(v, 60) for v in value]
        elif isinstance(value, str) and value.startswith("data:"):
            shown[key] = "<base64 %d 字节>" % len(value)
        else:
            shown[key] = value
    _log_debug("请求参数：%s" % json.dumps(shown, ensure_ascii=False))


def _is_gateway_hiccup(status_code, body_text):
    """Cloudflare/网关抖动（502/503/52x 或返回 HTML 错误页）——值得原样重试。"""
    status = int(status_code or 0)
    body = str(body_text or "")
    head = body.lstrip()[:200].lower()
    if status in (502, 503, 504, 520, 521, 522, 523, 524, 525, 526):
        return True
    if status >= 500 and (head.startswith("<!doctype") or "cloudflare" in body.lower()):
        return True
    return False


def _payload_has_base64(payload):
    """payload 里是否带了 data: 开头的 base64 图片/音视频（判断要不要降级 multipart）。"""
    for value in (payload or {}).values():
        if isinstance(value, str) and value.startswith("data:"):
            return True
        if isinstance(value, (list, tuple)) and any(
                isinstance(i, str) and i.startswith("data:") for i in value):
            return True
    return False


def _create_video_task(payload, api_key, base_url, multipart=None, idempotency_key=""):
    """提交任务。JSON 先试；路径 404 就换变体；网关抖动原样重试（幂等键防重复扣费）。"""
    base = _get_valid_base_url(base_url)
    cached = _ROUTE_CACHE.get(base, {}).get("create")
    candidates = (cached,) if cached else _API_CREATE_PATHS
    last_resp = None

    for path in candidates:
        if not path:
            continue
        url = base + path
        for attempt in range(3):  # 1.0.9：网关抖动/网络中断自动重试 2 次
            try:
                if multipart:
                    resp = requests.post(url, headers=_headers(api_key, idempotency_key=idempotency_key),
                                         timeout=_HTTP_MULTIPART_TIMEOUT,
                                         data=multipart["data"], files=multipart["files"])
                else:
                    resp = requests.post(url, headers=_headers(api_key, True, idempotency_key=idempotency_key),
                                         timeout=_HTTP_REQUEST_TIMEOUT,
                                         data=json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            except requests.RequestException as exc:
                # 1.1.5：JSON 大图上传超时（write operation timed out）→ 自动降级 multipart 直传
                # base64 塞 JSON 体大、客户的 CF/上行链路容易写不完；multipart 分块 + 600s 更稳。
                # 用同一个幂等键，避免降级重试造成重复扣费。
                if attempt == 2 and not multipart and _payload_has_base64(payload):
                    try:
                        _log_debug("JSON 上传超时，自动降级 multipart 直传重试")
                        mp, handles = _multipart_from_payload(payload)
                        try:
                            fallback = requests.post(
                                url, headers=_headers(api_key, idempotency_key=idempotency_key),
                                timeout=_HTTP_MULTIPART_TIMEOUT, data=mp["data"], files=mp["files"])
                            body = getattr(fallback, "text", "")
                            _log_debug("multipart 降级 POST -> HTTP %s %s" % (
                                fallback.status_code, _preview_text(body, 300)))
                            return fallback
                        finally:
                            for handle in handles:
                                try:
                                    handle.close()
                                except Exception:
                                    pass
                    except Exception as mp_exc:
                        _log_debug("multipart 降级也失败：%s" % mp_exc)
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    _log_debug("提交网络异常，第 %d 次重试：%s" % (attempt + 1, exc))
                    continue
                _raise_plugin_error("提交任务时网络中断：%s\n（如果可能已经扣费，别连续重点，先到网站「使用记录」看一下）" % exc)
            body = getattr(resp, "text", "")
            _log_debug("POST %s -> HTTP %s %s" % (url, resp.status_code, _preview_text(body, 500)))
            last_resp = resp
            if _is_route_not_found(resp.status_code, body):
                _log_debug("创建接口 %s 不可用，换下一个变体" % path)
                break  # 换下一个候选路径
            if _is_gateway_hiccup(resp.status_code, body) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                _log_debug("网关抖动 HTTP %s，第 %d 次自动重试" % (resp.status_code, attempt + 1))
                continue
            # 1.1.7：只有提交成功（<400）才记住这条路径。旧版只要不是"路径不存在"
            # 就缓存——哪怕返回的是 400 业务报错，也会把换错的路径当成"可用路径"
            # 缓存住，之后所有提交都直接打到错误路径上。
            if resp.status_code < 400:
                _ROUTE_CACHE.setdefault(base, {})["create"] = path
            return resp
    if last_resp is not None:
        return last_resp
    _raise_plugin_error("创建任务接口都调不通，请核对「接口地址」是不是 %s" % base)


def _extract_task_id(data):
    # 1.0.5：new-api 提交响应是 {"code":"success","data":"task_xxx"} —— data 是纯字符串，
    # 旧写法只认 dict 容器会漏掉，导致拿不到任务号、走错分支
    if isinstance(data, str):
        v = data.strip()
        return v if v and not _is_http_url(v) else ""
    if not isinstance(data, dict):
        return ""
    for container in (data, data.get("data"), data.get("result"), data.get("task")):
        if isinstance(container, str):
            v = container.strip()
            if v and not _is_http_url(v):
                return v
            continue
        if not isinstance(container, dict):
            continue
        for key in ("task_id", "taskId", "id", "job_id", "jobId", "request_id"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value)
    return ""


def _extract_status(data):
    if not isinstance(data, dict):
        return ""
    for container in (data, data.get("data"), data.get("result"), data.get("task")):
        if not isinstance(container, dict):
            continue
        for key in ("status", "state", "task_status"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(int(value))
    return ""


def _extract_progress(data):
    if not isinstance(data, dict):
        return 0
    for container in (data, data.get("data"), data.get("result"), data.get("task")):
        if not isinstance(container, dict):
            continue
        for key in ("progress", "percent", "percentage", "progress_percent"):
            value = container.get(key)
            if isinstance(value, (int, float)) and 0 < value <= 100:
                return int(value)
    return 0


def _extract_fail_reason(data):
    if not isinstance(data, dict):
        return ""
    for container in (data, data.get("data"), data.get("result"), data.get("task")):
        if not isinstance(container, dict):
            continue
        for key in ("error", "error_message", "fail_reason", "message", "reason", "detail"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, dict):
                inner = value.get("message") or value.get("msg") or value.get("code")
                if inner:
                    return str(inner)
    return ""


_URL_KEYS = ("video_url", "url", "output_url", "result_url", "file_url", "content_url",
             "videoUrl", "download_url", "uri")


def _find_media_url(node, depth=0):
    # 1.0.5：本地/内网地址（如字字动画本地中转塞进响应的 https://localhost:12602/...）
    # 绝不是真视频链接，一律忽略，否则会被当成「已出片直链」跳过轮询
    if depth > 6 or node is None:
        return ""
    if isinstance(node, str):
        if not _is_http_url(node) or _is_local_host_url(node):
            return ""
        return node
    if isinstance(node, (list, tuple)):
        for item in node:
            found = _find_media_url(item, depth + 1)
            if found:
                return found
        return ""
    if isinstance(node, dict):
        for key in _URL_KEYS:
            if key in node:
                found = _find_media_url(node.get(key), depth + 1)
                if found:
                    return found
        for value in node.values():
            found = _find_media_url(value, depth + 1)
            if found:
                return found
    return ""


def _poll_video_task(api_key, base_url, task_id, progress_callback=None, deadline=None, timeout_seconds=0):
    """查任务，等到出结果或到 deadline（官方 7.3 要求留超时兜底，避免线程被永久挂住）。

    deadline 为 time.time() 时间戳；None 表示不限（面板把 timeout 设成 0 就是不设上限）。
    注意：这里必须是循环而不是递归——一次出片可能查几百次，递归会把栈撑爆。
    """
    # 轮询用实际地址：本地中转自动回落官网，避免本地服务没开时误判任务失败
    base = _effective_base(base_url)
    cached = _ROUTE_CACHE.get(base, {}).get("poll")
    candidates = (cached,) if cached else _API_POLL_PATHS
    wait_seconds = _POLL_BASE_INTERVAL
    last_status = ""
    unknown_rounds = 0

    while True:
        if deadline and time.time() > deadline:
            waited = int(timeout_seconds or 0)
            label = ("%d 秒" % waited) if 0 < waited < 120 else ("%d 分钟" % max(1, waited // 60))
            _raise_plugin_error(
                "等了 %s 还没出片，先不等了（网站那边可能还在排队/跑）。\n"
                "任务号 %s 已记进「任务日志」，等会儿点「补下载选中」就能把片子取回来，不用重新生成、不重复扣费。"
                % (label, task_id))
        data = None
        for candidate in candidates:
            url = base + candidate.format(task_id=task_id)
            try:
                resp = requests.get(url, headers=_headers(api_key), timeout=_HTTP_REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                _log_debug("查询任务网络异常：%s（继续等）" % exc)
                data = None
                break
            body = getattr(resp, "text", "")
            _log_debug("GET %s -> HTTP %s %s" % (url, resp.status_code, _preview_text(body, 300)))
            if _is_route_not_found(resp.status_code, body):
                continue
            _ROUTE_CACHE.setdefault(base, {})["poll"] = candidate
            candidates = (candidate,)
            if resp.status_code in (401, 403):
                _raise_plugin_error(_http_error_text(resp))
            # 1.0.5：网站明确说「没这个任务号」时别傻等——多半是任务号不对（如拿到的是
            # 上游号 cmwk... 而网站只认 task_xxx），提示客户去网站核对真实状态
            if resp.status_code == 400 and "task_not_exist" in body.lower():
                _raise_plugin_error(
                    "网站查不到这个任务号：%s（task_not_exist）。\n"
                    "到 dgmanju.cc 网站「任务/制品」页核对真实状态：显示成功就直接下载；"
                    "显示失败（如「余额不足」）就是网站上游渠道欠费，本次没扣你的费，等站方充值后再试。" % task_id)
            if resp.status_code < 400:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
            break
        else:
            # 所有查询变体都 404：可能是网站的查询路径不一样
            unknown_rounds += 1
            if unknown_rounds >= 2:
                _raise_plugin_error("查询任务接口都对不上（任务号 %s）。把日志发我，我核一下网站的实际路径。" % task_id)
            data = None

        if data is not None:
            status = _extract_status(data)
            progress = _extract_progress(data)
            media_url = _find_media_url(data)
            # 从查询响应里取网站的权威任务号：id/name 里的 task_xxx 才是 content 接口要的 ID
            site_task_id = ""
            for container in (data, data.get("data") if isinstance(data.get("data"), dict) else None):
                if not isinstance(container, dict):
                    continue
                for key in ("id", "task_id", "taskId"):
                    v = container.get(key)
                    if isinstance(v, str) and v.startswith("task_"):
                        site_task_id = v
                        break
                if site_task_id:
                    break
            done_result = {"ok": True, "status": status, "video_url": media_url,
                           "site_task_id": site_task_id, "raw": data, "confirmed": True}
            if status in _COMPLETED_STATUSES:
                return done_result
            if status in _FAILED_STATUSES:
                return {"ok": False, "status": status,
                        "error": _extract_fail_reason(data) or "网站没给失败原因", "raw": data}
            if media_url and status not in _PROCESSING_STATUSES:
                return done_result
            if status and status != last_status:
                _log_debug("任务 %s 状态：%s %s" % (task_id, status, ("%d%%" % progress) if progress else ""))
                last_status = status
            _notify(progress_callback, _PROGRESS_GENERATING, 40 + int(progress * 0.4) if progress else None)

        time.sleep(wait_seconds)
        wait_seconds = min(_POLL_MAX_INTERVAL, wait_seconds + 10)


def _download_video(api_key, base_url, task_id, video_url, output_path,
                    connect_timeout=_DOWNLOAD_CONNECT_TIMEOUT, confirmed=False):
    """下载视频：公网直链优先，其次 /videos/{id}/content，本地地址最后兜底。

    关键点：字字动画某些版本会把 base_url 指到本机中转端口（如 localhost:12602），
    中转没开就直接「目标计算机积极拒绝」——但网站任务其实已成功且扣费。
    所以下载一律用 _effective_base（本地地址自动回落官网），并从直链里再挖
    一份 task_id / job_id 双候选，确保用对 ID 命中官网 content 接口（实测：
    用 new-api 的 task_xxx 能下载，用上游 cmwk... job_id 会 404）。
    """
    base = _effective_base(base_url)
    candidates = []
    seen = set()

    def _add(url, with_auth, label):
        u = str(url or "").strip()
        if not u or u in seen:
            return
        seen.add(u)
        # 本地地址排到最后，避免它抢占重试机会导致一直连一个没开的服务
        rank = 2 if _is_local_host_url(u) else 0
        candidates.append((rank, u, with_auth, label))

    # 0) 官网 content 接口同时试两种 ID：new-api 任务号 + 上游 job_id。
    #    提交响应里 _extract_task_id 拿到的是哪个不一定，两个都试才稳。
    task_ids = [t for t in (task_id,) if t]
    if task_id and task_id.startswith("mainapi:"):
        task_ids.append(task_id.split(":", 1)[1])
    if video_url:
        # 直链里的 cmwk... / 之类 ID 作为 job_id 候选
        for m in re.finditer(r"/([a-z0-9]{12,40})(?:\?|/|$)", str(video_url), re.IGNORECASE):
            if m.group(1) not in task_ids:
                task_ids.append(m.group(1))
    for tid in task_ids:
        for path in _API_CONTENT_PATHS:
            _add(base + path.format(task_id=tid), True, "content接口(%s)" % tid[:12])

    # 1) 网站返回的公网直链（最可靠，能绕过任何本地中转故障）
    if video_url:
        if _is_http_url(video_url):
            _add(video_url, _is_local_host_url(video_url) or video_url.startswith(base), "直链")
        else:
            # 相对路径按站点根 / base 补全，而不是盲拼到 base 后面
            root = _site_root(base)
            if _is_http_url(root):
                _add(root + ("" if video_url.startswith("/") else "/") + video_url, True, "相对直链")
    # 2) 查询接口路径兜底（有些网关把下载直接做在 /videos/{id}）
    for tid in task_ids:
        for path in _API_POLL_PATHS:
            _add(base + path.format(task_id=tid), True, "查询接口兜底")

    candidates.sort(key=lambda x: x[0])  # 公网优先，本地最后
    ordered = [(u, auth) for _, u, auth, _ in candidates]

    last_error = None
    for url, with_auth in ordered:
        for attempt in range(1, _DOWNLOAD_MAX_ATTEMPTS + 1):
            tmp = str(output_path) + ".part"
            try:
                headers = {"User-Agent": "DonggeManju/%s" % VERSION}
                if with_auth:
                    headers["Authorization"] = "Bearer %s" % api_key
                with requests.get(url, headers=headers, timeout=(connect_timeout, 1800), stream=True) as resp:
                    if resp.status_code in (401, 403, 404):
                        last_error = "HTTP %s" % resp.status_code
                        break
                    if resp.status_code >= 400:
                        last_error = "HTTP %s" % resp.status_code
                        time.sleep(_DOWNLOAD_RETRY_SLEEP)
                        continue
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "json" in ctype or "html" in ctype:
                        last_error = "返回的是网页而不是视频"
                        break
                    _ensure_dir(Path(output_path).parent)
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_content(chunk_size=1 << 20):
                            if chunk:
                                fh.write(chunk)
                        fh.flush()
                        os.fsync(fh.fileno())
                os.replace(tmp, output_path)
                if _looks_like_video(output_path):
                    return str(output_path), os.path.getsize(output_path)
                last_error = "下载到的文件不是视频"
                break
            except requests.RequestException as exc:
                last_error = str(exc)
                time.sleep(_DOWNLOAD_RETRY_SLEEP)
            finally:
                try:
                    Path(str(output_path) + ".part").unlink(missing_ok=True)
                except OSError:
                    pass

    # 报错里附带可执行的排查指引
    hint = ""
    if _is_local_host_url(base_url):
        hint = ("\n\n【重要】你填的接口地址是本机中转：%s，这个服务没开就会连不上。\n"
                "本次已自动改用官网下载，但仍失败；请把「接口地址」改回官网 "
                "https://www.dgmanju.cc/v1 后保存。" % base_url)
    if confirmed:
        # 轮询确认过网站 SUCCESS 才允许说「已生成、已扣费」
        _raise_plugin_error("网站已生成成功，但把片子取回本地时失败：%s\n"
                            "网站那边已经扣费、成片也在，不用重新生成（重新生成会重复扣费）。\n"
                            "① 先到 dgmanju.cc 网站「任务/制品」页直接下载；\n"
                            "② 或到面板「任务日志 → 补下载」再取一次%s"
                            % (last_error or "未知原因", hint))
    # 1.0.5：任务状态没确认过时，不许乱说「已生成成功」——实际可能根本没出片（如渠道欠费）
    _raise_plugin_error("把片子取回本地时失败：%s\n"
                        "任务状态还没跟网站核对过——可能仍在生成、也可能已失败，先别急着重新生成。\n"
                        "① 到 dgmanju.cc 网站「任务/制品」页看这个任务的真实状态"
                        "（显示成功就直接下载；显示「余额不足」是网站上游渠道欠费，本次没扣你的费，等站方充值后再试）；\n"
                        "② 或到面板「任务日志 → 补下载」再取一次%s"
                        % (last_error or "未知原因", hint))


def _looks_like_video(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if len(head) < 8:
        return False
    return head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free") or head[:4] == b"\x1a\x45\xdf\xa3"


# ---------------------------------------------------------------------------
# 模型列表（有 Key 就用账号真实清单）
# ---------------------------------------------------------------------------

_NON_VIDEO_HINTS = ("image", "tts", "upscale", "seedream", "nano-banana", "gpt-", "claude",
                    "kimi", "gemini", "deepseek", "自研重绘", "抠图", "反转", "老照片", "dg-i-")
_VIDEO_HINTS = ("sd", "hs-", "bh2", "rd2", "zs2", "sp2.5", "hw2", "wan3", "w3-", "kling",
                "hailuo", "sora", "veo", "vidu", "muse-video", "grok-imagine-video", "seedance",
                "quanneng", "tj-", "ad-", "gz-sd", "db-sd", "xb-sora", "dg-v-", "video")


def _looks_video_by_name(name):
    low = str(name or "").lower()
    if not low:
        return False
    if any(h in low for h in _NON_VIDEO_HINTS):
        return False
    return any(h in low for h in _VIDEO_HINTS)


def _site_root(base_url):
    base = _get_valid_base_url(base_url)
    root = base.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root.rstrip("/")


def _probe_account_group(base, api_key):
    """不花钱的诊断：拿一个不存在的模型去请求转发接口，从报错里抠出账号分组。
    模型不存在 → 只会走到选渠道那一步就失败，不会真出片、不会扣费。"""
    probe = {"model": "__dg_group_probe__", "prompt": "probe", "duration": 5, "ratio": "16:9"}
    for path in _API_CREATE_PATHS:
        try:
            resp = requests.post(base + path, headers=_headers(api_key, json_body=True),
                                 json=probe, timeout=25)
        except requests.RequestException:
            continue
        text = (resp.text or "")
        match = re.search(r"under group\s+([A-Za-z0-9_.\-]+)", text)
        if match:
            return match.group(1), text[:200]
        if "No available channel" in text:
            return "", text[:200]
    return "", ""


def _fmt_price(price):
    """只做数字整理，不改单位、不换算。"""
    try:
        value = float(price)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    if value < 1:
        text = ("%.6f" % value).rstrip("0").rstrip(".")
        return text
    return ("%.2f" % value).rstrip("0").rstrip(".")


def _load_billing_units():
    """按秒/按次的标注表（随包带的 billing_units.json，对齐站上同池模型的标注口径）。"""
    try:
        with open(str(Path(__file__).with_name("billing_units.json")), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in raw.items() if v in ("秒", "次", "张", "量")}


_BILLING_UNITS = _load_billing_units()


def _billing_unit(model, price):
    unit = _BILLING_UNITS.get(str(model or ""))
    if unit:
        return unit
    try:
        value = float(price)
    except (TypeError, ValueError):
        return "次"
    return "秒" if 0 < value < 1 else "次"


def _fixed_seconds_hint(model):
    """固定时长的模型（如 sp2.5-...-30s、tj-sp2.5 按次 30 秒），在价格后面标一下。"""
    try:
        options = _duration_options(model)
    except Exception:
        return ""
    if len(options) == 1:
        return "（%d秒）" % options[0]
    return ""


def _price_meta(price, quota_type, model=""):
    """照着站上/参考插件的写法：¥数字/秒 或 ¥数字/次（网站价目表原值，不换算）。"""
    display = _fmt_price(price)
    if not display:
        return {"price": price, "price_display": "", "price_text": "网站未标价"}
    unit = _billing_unit(model, price)
    short = "¥%s/%s" % (display, unit)
    if unit == "次":
        short += _fixed_seconds_hint(model)
    return {"price": price, "price_display": short,
            "price_text": "%s（网站价目表原价，按%s计价，最终以网站账单为准）" % (short, unit)}


def _pricing_index(base_url, force_refresh=False):
    """网站公开价目表 → {模型名: 价格信息}，用于给每个模型贴价格（5 分钟缓存）。"""
    root = _site_root(base_url)
    if (not force_refresh and _PRICING_CACHE.get("data")
            and _PRICING_CACHE.get("base") == root
            and time.time() - _PRICING_CACHE.get("ts", 0) < 300):
        return _PRICING_CACHE["data"]
    index = {}
    try:
        resp = requests.get(root + "/api/pricing", timeout=30)
    except requests.RequestException:
        return index
    if resp.status_code != 200:
        return index
    try:
        payload = resp.json() or {}
    except ValueError:
        return index
    for item in (payload.get("data") if isinstance(payload, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("model_name") or "").strip()
        if not name:
            continue
        meta = _price_meta(item.get("model_price"), item.get("quota_type"), name)
        meta["groups"] = item.get("enable_groups") or []
        index[name] = meta
    _PRICING_CACHE.update({"ts": time.time(), "base": root, "data": index})
    return index


def _pricing_models(base_url, api_key, group=""):
    """网站公开价目表里的视频模型（/api/pricing），用作账号清单为空时的兜底来源。"""
    index = _pricing_index(base_url)
    models, groups = [], set()
    for name, meta in index.items():
        if not _looks_video_by_name(name):
            continue
        for g in (meta.get("groups") or []):
            groups.add(str(g))
        models.append({"id": name, "name": name, "info": _model_info_text(name),
                       "groups": meta.get("groups") or [],
                       "price": meta.get("price"), "price_display": meta.get("price_display", ""),
                       "price_text": meta.get("price_text", "")})
    return models, "/".join(sorted(groups))


def _fetch_models(api_key, base_url, force_refresh=False):
    base = _get_valid_base_url(base_url)
    signature = "%s|%s" % (base, (api_key or "")[-8:])
    if not force_refresh and _MODELS_CACHE["data"] and _MODELS_CACHE["key"] == signature \
            and time.time() - _MODELS_CACHE["ts"] < 300:
        return _MODELS_CACHE["data"], _MODELS_CACHE.get("note", "")

    models, error = [], ""
    if api_key:
        try:
            resp = requests.get(base + _API_MODELS_PATH, headers=_headers(api_key), timeout=30)
            if resp.status_code == 401:
                error = "API Key 未被接受（401），请重新复制"
            elif resp.status_code != 200:
                error = "模型列表返回 HTTP %s" % resp.status_code
            else:
                data = resp.json() or {}
                items = data.get("data") if isinstance(data, dict) else None
                if isinstance(items, dict):
                    items = items.get("data") or items.get("models") or []
                for item in items or []:
                    model_id = item if isinstance(item, str) else (
                        item.get("id") or item.get("model") or item.get("name") if isinstance(item, dict) else None)
                    model_id = str(model_id or "").strip()
                    # 1.1.5：改用严格白名单——只认视频特征模型，挡住 glm/qwen/gpt 等文字模型
                    # （旧的黑名单只排 image/tts 等，qwen4-max / glm-5.2 / gpt-5.6 全漏进了视频下拉）
                    if model_id and _looks_video_by_name(model_id):
                        models.append({"id": model_id, "name": model_id,
                                       "info": _model_info_text(model_id)})
        except requests.RequestException as exc:
            error = "连不上网站：%s" % exc

    if not models and api_key and not error:
        # 账号清单是空的（或这个部署没按分组返回）：退到网站公开价目表，并把原因说清楚
        group, raw = _probe_account_group(base, api_key)
        models, pricing_groups = _pricing_models(base_url, api_key, group)
        if models:
            hint = "Key 可用，但账号清单是空的。"
            if group:
                hint += "你的令牌在「%s」分组" % group
                if pricing_groups and group not in pricing_groups.split("/"):
                    hint += "，而站上模型只开在「%s」分组，所以取不到渠道（会报 No available channel）" % pricing_groups
                else:
                    hint += "，该分组下暂时没有可用渠道"
                hint += "。到 dgmanju.cc 后台把令牌分组改成「default」，或联系站方开通对应分组权限。"
            hint += "下面的模型来自网站公开价目表，仅供参考。"
            error = hint
        elif raw:
            error = "账号下取不到模型：%s" % raw
        else:
            error = "网站没有返回可用的视频模型，请确认账号权限或稍后重试"

    if not models:
        # 取不到就老老实实报错，不塞内置清单冒充“已加载”，免得用户选了模型提交才发现不对
        if not error:
            error = "网站没有返回可用的视频模型，请确认账号权限或稍后重试"
        _MODELS_CACHE.update({"ts": time.time(), "key": signature, "data": [], "note": error})
        return [], error
    _MODELS_CACHE.update({"key": signature, "note": error})

    seen = set()
    unique = []
    for item in models:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        unique.append(item)

    # 给每个模型贴上网站价目表的原价数字（账号清单本来不带价，这里统一补）
    price_index = _pricing_index(base_url, force_refresh=bool(force_refresh)) or {}
    for item in unique:
        meta = price_index.get(item["id"]) or {}
        if not item.get("price_text") and meta:
            item["price"] = meta.get("price")
            item["price_display"] = meta.get("price_display", "")
            item["price_text"] = meta.get("price_text", "")
        elif not item.get("price_text"):
            item["price_display"] = ""
            item["price_text"] = "网站未标价"
    _MODELS_CACHE.update({"ts": time.time(), "key": signature, "data": unique})
    return unique, error


def _resolve_selected_model(api_key, base_url, model, force_refresh=False):
    model = str(model or "").strip()
    models, _ = _fetch_models(api_key, base_url, force_refresh)
    ids = [m["id"] for m in models]
    if model in ids:
        return model
    for mid in ids:
        if mid.lower() == model.lower():
            return mid
    local = str(_load_local_config().get("model") or "").strip()
    if local in ids:
        return local
    return ids[0] if ids else model


# ---------------------------------------------------------------------------
# 生成主流程
# ---------------------------------------------------------------------------

def _fetch_models_cached():
    """给 get_params 用：只回上次联网拿到的真实列表（没拿过就空着，让面板提示先填 Key）。"""
    return _MODELS_CACHE.get("data") or []


def get_params():
    """官方 6.3：默认值 + config.json，别在这里联网/改用户选的模型（宿主取参数很频繁）。"""
    params = _load_runtime_config()
    params["base_url"] = _get_valid_base_url(params.get("base_url"))
    params["api_base"] = params["base_url"]
    params["version"] = VERSION
    params["models"] = _fetch_models_cached()
    return params


def get_info():
    return {"name": PLUGIN_ID, "description": "东哥漫剧专用 · dgmanju.cc 视频生成",
            "version": VERSION, "author": "东哥",
            # 官方 2.2：一次 generate 只产一个文件就保持 1
            "images_per_batch": 1}


def _notify(progress_callback, label, progress=None):
    if not callable(progress_callback):
        return
    try:
        if progress is None:
            progress_callback(label)
        else:
            progress_callback(label, int(progress))
    except Exception:
        pass


def _decide_mode(context, chosen):
    first = _frame_path(context, "first_frame_path")
    end = _frame_path(context, "end_frame_path")
    refs = _collect_reference_images(context)

    if chosen == "首尾帧生视频":
        if not (first and end):
            _raise_plugin_error("你选了「首尾帧生视频」，但这分镜没有首帧 / 尾帧图")
        return "first-last", first, end, []
    if chosen == "首帧生视频":
        if not first:
            _raise_plugin_error("你选了「首帧生视频」，但这分镜没有首帧图")
        return "first-frame", first, "", []
    if chosen == "尾帧生视频":
        if not end:
            _raise_plugin_error("你选了「尾帧生视频」，但这分镜没有尾帧图")
        return "end-frame", "", end, []
    if chosen == "文生视频":
        return "text", "", "", []
    if chosen == "参考图生视频":
        if not (refs or first):
            _raise_plugin_error("你选了「参考图生视频」，但这分镜没有参考图")
        return "reference", "", "", ([first] if first else []) + refs

    # 自动
    if first and end:
        return "first-last", first, end, []
    if refs or first:
        return "reference", "", "", ([first] if first else []) + refs
    return "text", "", "", []


def _mode_enum_for(mode, image_count=0):
    """站上 Go 网关要一个插件用量/模式枚举（它不是中文，是 t2v / i2v / r2v / fl2v 这类短码）。"""
    if mode == "text":
        return "t2v"
    if mode == "first-frame":
        return "i2v"
    if mode in ("first-last", "end-frame"):
        return "fl2v"
    return "r2v" if (image_count or 0) > 1 else "i2v"


# 报 plugin_usage_invalid 时按顺序试这些值（先按模式给语义对的那几个，再兜底通用值）
_MODE_ENUM_CANDIDATES = {
    "text": ("t2v", "i2v", "r2v", "fl2v", "text2video"),
    "first-frame": ("i2v", "r2v", "fl2v", "t2v", "image2video"),
    "end-frame": ("fl2v", "i2v", "r2v", "t2v"),
    "first-last": ("fl2v", "i2v", "r2v", "t2v"),
    "reference": ("r2v", "i2v", "fl2v", "t2v", "ref2v"),
}
_MODE_ENUM_FALLBACK = ("video", "plugin", "api", "default")


def _is_plugin_usage_error(text):
    low = str(text or "").lower()
    return "plugin_usage_invalid" in low or "plugin usage enum" in low


def _looks_like_json_reject(text):
    """网关不认内嵌 Base64 / JSON 本体时才会出现的报错，只有这几种才值得改 multipart。"""
    low = str(text or "").lower()
    return any(k in low for k in ("cannot unmarshal", "invalid character", "base64",
                                  "json: ", "unexpected end of json", "invalid_request", "too large"))


def _retry_submit_mode_enum(payload, api_key, base_url, mode, image_count, idempotency_key):
    """被 plugin_usage_invalid 挡住时自动换枚举值重提一次，找到能过校验的就记住它。

    只改两个候选字段：mode（多数网关用它）和 plugin_usage（报错里点名的那个）。
    """
    saved_field = str(_load_local_config().get("mode_enum_field") or "").strip()
    saved_value = str(_load_local_config().get("mode_enum_value") or "").strip()
    values = list(_MODE_ENUM_CANDIDATES.get(mode, ("i2v", "r2v", "t2v", "fl2v")))
    if saved_value and saved_value not in values:
        values.insert(0, saved_value)
    values += [v for v in _MODE_ENUM_FALLBACK if v not in values]
    fields = ("plugin_usage", "mode")
    if saved_field in fields:
        fields = (saved_field,) + tuple(f for f in fields if f != saved_field)

    last_text = ""
    for field in fields:
        for value in values:
            trial = dict(payload)
            trial[field] = value
            if field == "plugin_usage":
                trial["mode"] = value
            _log_debug("plugin_usage 校验没过，换 %s=%s 再试" % (field, value))
            resp = _create_video_task(trial, api_key, base_url, idempotency_key=idempotency_key)
            body = getattr(resp, "text", "")
            if not _is_plugin_usage_error(body):
                _log_debug("这次过了：%s=%s（HTTP %s）" % (field, value, resp.status_code))
                params = dict(_load_local_config())
                params["mode_enum_field"] = field
                params["mode_enum_value"] = value
                _save_local_config(params)
                return resp, body, trial
            last_text = body
    return None, last_text, payload


# 站上的视频任务插件把 size 当「用量枚举」校验：只有像素尺寸（1280x720）能过，
# 写比例（16:9）会被 400 plugin_usage_invalid 挡回。所以默认干脆不发 size，
# 只用 ratio + resolution 表达画幅；真被挡了再按 像素尺寸 / 比例字符串 两种写法轮流试。
_SIZE_MODES = ("none", "pixel", "ratio")
# 站点任务插件 size 用量枚举实测只放行这 4 个像素值（比例字符串一律 400）
_SITE_SIZE_ENUM = frozenset(("720x1280", "1280x720", "1792x1024", "1024x1792"))
# 1.1.1：KOKO 画幅强制映射——比例 → 站点枚举像素值（实测文生/图生都认 size）
_KOKO_ENUM_SIZES = {"16:9": "1280x720", "9:16": "720x1280"}
_PIXEL_SIZES = {
    "480P": {"16:9": "854x480", "9:16": "480x854", "1:1": "480x480", "4:3": "640x480", "3:4": "480x640"},
    "720P": {"16:9": "1280x720", "9:16": "720x1280", "1:1": "720x720", "4:3": "960x720", "3:4": "720x960",
             "21:9": "1680x720", "2:1": "1440x720", "3:2": "1080x720", "2:3": "720x1080"},
    "1080P": {"16:9": "1920x1080", "9:16": "1080x1920", "1:1": "1080x1080", "4:3": "1440x1080", "3:4": "1080x1440",
              "21:9": "2520x1080", "2:1": "2160x1080", "3:2": "1620x1080", "2:3": "1080x1620"},
    "2K": {"16:9": "2560x1440", "9:16": "1440x2560", "1:1": "1440x1440", "4:3": "1920x1440", "3:4": "1440x1920"},
    "4K": {"16:9": "3840x2160", "9:16": "2160x3840", "1:1": "2160x2160", "4:3": "2880x2160", "3:4": "2160x2880"},
}


def _pixel_size_for(ratio, resolution):
    """按 比例 + 分辨率 换一个像素尺寸（1280x720 这种），站上不认比例写法时用。"""
    res = str(resolution or "").strip().upper().replace(" ", "")
    alias = {"1080": "1080P", "720": "720P", "480": "480P", "2.5K": "2K", "2160P": "4K", "UHD": "4K", "FHD": "1080P"}
    res = alias.get(res, res)
    table = _PIXEL_SIZES.get(res)
    if not table:
        return ""
    return table.get(str(ratio or "").strip(), "")


def _size_modes_for_model(model):
    """这个模型试过哪种 size 写法能用；没记录过就从默认（不发 size）开始。
    1.1.1：KOKO 模型像素写法永远排第一（none/ratio 会导致 16:9 出 9:16）。"""
    saved = str((_load_local_config().get("model_size_modes") or {}).get(model) or "").strip()
    if str(model or "").lower().startswith("koko"):
        order = ["pixel"]
        if saved in _SIZE_MODES and saved not in order:
            order.append(saved)
        for mode in _SIZE_MODES:
            if mode not in order:
                order.append(mode)
        return order
    order = [saved] if saved in _SIZE_MODES else []
    for mode in _SIZE_MODES:
        if mode not in order:
            order.append(mode)
    return order


def _remember_size_mode(model, size_mode):
    # 1.1.1：KOKO 模型只允许记住 pixel——none/ratio 写法上游会默认出 9:16，
    # 一旦记住就会永久退化画幅，所以这里直接拦掉。
    if str(model or "").lower().startswith("koko") and size_mode != "pixel":
        _log_debug("KOKO 模型不记住 size 写法 %s（只认像素尺寸）" % size_mode)
        return
    try:
        params = dict(_load_local_config())
        modes = dict(params.get("model_size_modes") or {})
        if modes.get(model) == size_mode:
            return
        modes[model] = size_mode
        params["model_size_modes"] = modes
        _save_local_config(params)
    except Exception as exc:
        _log_debug("记住 size 写法失败（不影响出片）：%s" % exc)


def _apply_size_mode(payload, size_mode, ratio, resolution):
    trial = dict(payload)
    trial.pop("size", None)
    if size_mode == "pixel":
        px = _pixel_size_for(ratio, resolution)
        if not px:
            return None
        trial["size"] = px
    elif size_mode == "ratio":
        trial["size"] = ratio
    return trial


def _retry_submit_size(payload, api_key, base_url, model, ratio, resolution, idempotency_key):
    """plugin_usage_invalid 时换 size 写法重提：不发 → 像素尺寸 → 比例字符串，试通就记住。"""
    last_text = ""
    for size_mode in _size_modes_for_model(model):
        trial = _apply_size_mode(payload, size_mode, ratio, resolution)
        if trial is None:
            continue
        _log_debug("plugin_usage 报错，换 size 写法重试：%s" % size_mode)
        resp = _create_video_task(trial, api_key, base_url, idempotency_key=idempotency_key)
        body = getattr(resp, "text", "")
        if not _is_plugin_usage_error(body):
            _log_debug("size 写法 %s 通过了（HTTP %s）" % (size_mode, resp.status_code))
            _remember_size_mode(model, size_mode)
            return resp, body, trial
        last_text = body
    return None, last_text, payload


def _build_payload(model, prompt, mode, images, start_frame, end_frame, options):
    saved = _load_local_config()
    payload = {
        "model": model,
        "prompt": prompt,
        # 站上 Go 网关的 seconds / duration 都声明成 string，发数字会直接 400
        "seconds": str(options["duration"]),
        "duration": str(options["duration"]),
        # 注意：不发 size。站点任务插件把 size 当用量枚举校验，比例写法（16:9）会被 400 挡回，
        # 画幅统一用 ratio + resolution 表达；真被挡了再由 _retry_submit_size 换成像素尺寸试试。
        # KOKO 系例外见 1.1.1 分支（强制像素 size）。
        "ratio": options["ratio"],
        "resolution": options["resolution"],
        "audio_mode": options["audio_mode"],
        "count": 1,
        "n": 1,
    }
    # 插件用量枚举：记忆里真有试通过的值才发，没试通过就别乱塞字段（站点会 400）
    saved_value = str(saved.get("mode_enum_value") or "").strip()
    if saved_value:
        payload["mode"] = saved_value
        if str(saved.get("mode_enum_field") or "") == "plugin_usage":
            payload["plugin_usage"] = saved_value
    if options.get("negative_prompt"):
        payload["negative_prompt"] = options["negative_prompt"]
    if images:
        payload["reference_images"] = images
        payload["images"] = images
        payload["reference_image"] = images[0]
    if start_frame:
        payload["start_frame"] = start_frame
        payload["first_frame"] = start_frame
    if end_frame:
        payload["end_frame"] = end_frame
        payload["last_frame"] = end_frame
    if options.get("video_refs"):
        payload["reference_videos"] = options["video_refs"]
        payload["videos"] = options["video_refs"]
    if options.get("audio_refs"):
        payload["reference_audios"] = options["audio_refs"]
        payload["audios"] = options["audio_refs"]
    # 1.1.1 实测（文生 09:30 / 图生 09:52 两单都出了 1280x720 横屏）：
    # KOKO 上游文生、图生都认像素 size，缺 size 一律默认 9:16。
    # 所以 KOKO 模型只要比例是 16:9 / 9:16，就直接强制发对应像素 size——
    # 不再看本地记住的写法（旧配置记住 none/ratio 会让 16:9 退化成 9:16），
    # 也不受分辨率影响（1080P/4K 的像素值不在站点枚举里，同样按 16:9→1280x720 发，
    # 上游实际按比例出图，分辨率档位对 KOKO 无意义）。
    # 1.1.3：其余模型（fanke dg-*、7tai BB-* 等）一律不发 size——fanke 对 size 直接 400，
    # 画幅靠 metadata 夹带（见下方），由站点侧 fanke 代理还原成 ratio/resolution。
    if str(model or "").lower().startswith("koko"):
        forced = _KOKO_ENUM_SIZES.get(str(options.get("ratio") or "").strip())
        if forced:
            payload["size"] = forced
        else:
            # 其他比例（1:1、4:3、21:9…）站点枚举表达不了，维持默认不发 size
            default_size_mode = "none"
            px = _pixel_size_for(options.get("ratio"), options.get("resolution"))
            if px in _SITE_SIZE_ENUM:
                payload["size"] = px
            else:
                saved_size_mode = str((saved.get("model_size_modes") or {}).get(model) or default_size_mode)
                applied = _apply_size_mode(payload, saved_size_mode if saved_size_mode in _SIZE_MODES else default_size_mode,
                                           options["ratio"], options["resolution"])
                if applied is not None:
                    payload = applied
    else:
        default_size_mode = "none"
        saved_size_mode = str((saved.get("model_size_modes") or {}).get(model) or default_size_mode)
        applied = _apply_size_mode(payload, saved_size_mode if saved_size_mode in _SIZE_MODES else default_size_mode,
                                   options["ratio"], options["resolution"])
        if applied is not None:
            payload = applied
        # 1.1.3 真凶修正：实测（11-20 晚 6 单对照实验）站点网关在任务转发链路上有字段白名单，
        # ratio / resolution 这类非 Sora 标准字段一律剥掉（/v1/video/generations 和 /v1/videos
        # 两条入口都剥，插件里补回去也会被二次剥掉），上游 fanke 收不到 ratio 就按默认 9:16
        # 出片——客户选 16:9 也变竖屏。但 metadata 是 Sora 标准字段，网关会原样保留到上游请求里；
        # 站点侧 fanke 改写代理（172.17.0.1:18081）会把 metadata.ratio / metadata.resolution
        # 还原成顶层 ratio / resolution 再发给 fanke。所以这里把画幅塞进 metadata 夹带过去。
        # 注意：不要给 fanke 发像素 size——它对 size 直接报 400「该渠道不支持此分辨率」。
        # KOKO 模型不走这条分支（靠上面的像素 size，已实测修好），不给它夹带，保持原路径不动。
        payload["metadata"] = {
            "ratio": str(options.get("ratio") or "").strip(),
            "aspect_ratio": str(options.get("ratio") or "").strip(),
            "resolution": str(options.get("resolution") or "").strip().lower(),
        }
    return payload


def _multipart_from_payload(payload):
    """把 payload 里内嵌的 Base64 图片换成 multipart 文件字段。

    有些网关不吃 data:image/... 这种写法，改用 multipart 直传文件就通了。
    返回 (multipart, handles)；调用方负责关掉 handles。
    """
    data, files, handles = {}, {}, []
    temp_dir = _LOG_DIR / "upload_tmp"
    _ensure_dir(temp_dir)

    def _add_file(field, data_url):
        header, _, encoded = data_url.partition(",")
        mime = (header[5:].split(";")[0] or "image/jpeg").strip()
        suffix = ".png" if "png" in mime else ".jpg"
        try:
            raw = base64.b64decode(encoded)
        except Exception:
            return False
        temp = temp_dir / ("mp_%d%s" % (len(handles), suffix))
        try:
            temp.write_bytes(raw)
            handle = open(temp, "rb")
        except OSError:
            return False
        handles.append(handle)
        files[field] = (temp.name, handle, mime)
        return True

    for key, value in payload.items():
        if isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                field = "%s[%d]" % (key, index)
                if isinstance(item, str) and item.startswith("data:"):
                    _add_file(field, item)
                else:
                    data[field] = str(item)
        elif isinstance(value, str) and value.startswith("data:"):
            _add_file(key, value)
        elif value is not None:
            data[key] = str(value)
    return {"data": data, "files": files}, handles


def _output_path(context):
    positions = context.get("output_position") or [0]
    position = positions[0] if isinstance(positions, (list, tuple)) and positions else positions
    viewer_index = int(context.get("viewer_index") or 0)
    unique_name = str(context.get("unique_name") or "dongge")
    generation_round = int(context.get("generation_round") or 0)
    out_dir = context.get("project_path") or context.get("output_dir") or str(_PLUGIN_DIR)
    return Path(out_dir) / ("%04d_%s_%s_%s.mp4" % (viewer_index, unique_name, generation_round, position))


def generate(context):
    context = context or {}
    run_id = _new_run_id()
    _set_run_context(run_id)
    started = time.time()

    # 官方 3.1③：优先用任务发布时的参数快照，磁盘配置补齐快照里缺的键
    params = _merge_task_params(context)
    base_url = _get_valid_base_url(params.get("base_url"))
    api_key = _resolve_api_key(params)
    model = str(params.get("model") or "").strip()
    mode_choice = str(params.get("generation_mode") or "自动")
    resolution = str(params.get("resolution") or "720P").strip().upper()
    ratio = str(params.get("ratio") or "16:9").strip()
    duration = _clean_duration(model, params.get("duration"))
    audio_mode = str(params.get("audio_mode") or "with_audio").strip()
    spec = _model_spec(model)

    # 模型写死的参数优先：只支持 720P 的模型不能真的按 1080P 提交；固定时长/比例同理
    if spec.get("res"):
        resolution = str(spec["res"])
    elif resolution not in RESOLUTIONS:
        resolution = "720P"
    if spec.get("ratios") and ratio not in spec["ratios"]:
        ratio = spec["ratios"][0]

    prompt_raw = str(context.get("prompt") or context.get("video_prompt") or "").strip()
    if not prompt_raw:
        _raise_plugin_error("这个分镜的提示词是空的，先写好提示词再生成")
    if not api_key:
        _raise_plugin_error("还没填 API Key：插件面板「基础参数」里粘贴 dgmanju.cc 的令牌，点一下空白处保存")
    if not model:
        _raise_plugin_error("还没选模型：插件面板「视频参数」里选一个视频模型")

    _log_debug("=" * 60)
    _log_debug("开始生成 run=%s model=%s key=%s base=%s mode=%s ratio=%s res=%s dur=%s"
               % (run_id, model, _mask_secret(api_key), base_url, mode_choice, ratio, resolution, duration))

    mode, first, end, refs = _decide_mode(context, mode_choice)
    if spec.get("require_image") and mode == "text":
        _raise_plugin_error("模型 %s 是图生视频模型，必须带参考图：给分镜绑定参考图或换成别的模型" % model)

    # 官方 6.5：素材上限按生效模型族的 limits 走，别按 MAP 长度走；族不限时用模型自身容量
    family = context.get("model_family") if isinstance(context.get("model_family"), dict) else {}
    limits = family.get("limits") if isinstance(family.get("limits"), dict) else {}

    def _capacity(kind, own):
        own = own or 0
        cap = limits.get(kind)
        if isinstance(cap, int) and cap >= 0:
            return min(own, cap)
        return own

    max_images = _capacity("images", spec["images"])
    max_videos = _capacity("videos", spec["videos"])
    max_audios = _capacity("audios", spec["audios"])
    refs = refs[:max_images] if max_images else []
    _log_debug("模式=%s 首帧=%s 尾帧=%s 参考图=%d 张（族上限 %s）"
               % (mode, bool(first), bool(end), len(refs), limits.get("images")))

    temp_dir = _LOG_DIR / "upload_tmp"
    _ensure_dir(temp_dir)
    temp_paths = []

    _notify(context.get("progress_callback"), _PROGRESS_SUBMITTING)
    images = []
    if mode == "reference":
        images = _prepare_media(refs, "image", api_key, base_url, max_images, temp_dir)
        if not images:
            _raise_plugin_error("参考图一张都没读出来：确认分镜里的参考图文件还在")
    start_frame = _prepare_media([first], "image", api_key, base_url, 1, temp_dir)[0] if first else ""
    end_frame = _prepare_media([end], "image", api_key, base_url, 1, temp_dir)[0] if end else ""
    video_refs = _prepare_media(_collect_media_urls(context, ("reference_videos", "video_urls", "video_url"),
                                                    max_videos),
                                "video", api_key, base_url, max_videos, temp_dir) if max_videos else []
    audio_refs = _prepare_media(_collect_media_urls(context, ("reference_audios", "audio_urls", "audio_url"),
                                                    max_audios),
                                "audio", api_key, base_url, max_audios, temp_dir) if max_audios else []
    if spec.get("audio") == "silent":
        audio_mode = "silent"

    # 官方 6.5①：参考声明由宿主按族拼好（"图1是角色张三"），插件不新增/改写声明。
    # 2026-12-08 修复：只允许「减去正文没引用的图」——宿主塞进来的角色库基准图
    # 在开头声明成图片N但正文 0 次引用，会混进画面。裁剪图片同时同步删该声明。
    prompt = prompt_raw
    if mode == "reference" and images:
        trimmed_prompt, trimmed_images, removed = _trim_unused_images(prompt, images)
        if removed:
            _log_debug("裁剪未引用参考图：剔除图片%s（%d张→%d张），同步删除开头声明"
                       % (",".join(str(n) for n in removed), len(images), len(trimmed_images)))
            prompt, images = trimmed_prompt, trimmed_images

    options = {
        "ratio": ratio, "resolution": resolution, "duration": duration,
        "audio_mode": audio_mode, "negative_prompt": str(context.get("negative_prompt") or "").strip(),
        "video_refs": video_refs, "audio_refs": audio_refs,
    }
    payload = _build_payload(model, prompt, mode, images, start_frame, end_frame, options)
    if mode == "text":
        payload.pop("reference_images", None)
        payload.pop("images", None)
        payload.pop("reference_image", None)
        payload.pop("start_frame", None)
        payload.pop("first_frame", None)
        payload.pop("end_frame", None)
        payload.pop("last_frame", None)

    _log_payload(payload)

    output_path = _output_path(context)
    resume_path = _resume_task_path(str(output_path.parent), context.get("viewer_index") or 0)
    # 超时兜底（官方 7.3）：面板里 timeout=0 表示不限，否则到这个点就不等了，任务号留在任务日志里可补下载
    timeout_seconds = int(params.get("timeout") or 0)
    deadline = (time.time() + timeout_seconds) if timeout_seconds > 0 else None
    idempotency_key = "%s:%s:%s" % (context.get("unique_name") or "unknown",
                                    int(context.get("generation_round") or 0),
                                    int((context.get("output_position") or [0])[0]))
    task_context = {
        "model_name": model, "prompt": prompt[:500], "generation_mode": mode_choice,
        "base_url": base_url, "endpoint": base_url + (_ROUTE_CACHE.get(base_url, {}).get("create") or _API_CREATE_PATHS[0]),
        "metadata": json.dumps({"ratio": ratio, "resolution": resolution, "duration": duration,
                                "images": len(images), "videos": len(video_refs), "audios": len(audio_refs)},
                               ensure_ascii=False),
        "output_path": str(output_path),
    }

    # 上次这个分镜的任务还在跑？直接接着等，别重复提交（重复就会重复扣费）
    resume_task_id = _read_resume_task(resume_path, base_url)
    if resume_task_id:
        _log_debug("发现上次未完成的任务 %s，直接接着查（不重复提交）" % resume_task_id)
        api_task_id = resume_task_id
        log_id = _insert_task(dict(task_context, created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                  status="generating", api_task_id=api_task_id))
        result = _poll_video_task(api_key, base_url, api_task_id, context.get("progress_callback"),
                                  deadline, timeout_seconds)
    else:
        def _post(p):
            """提交一次；只有 JSON/内嵌图本身被拒才改 multipart，plugin_usage 校验失败不换格式。"""
            r = _create_video_task(p, api_key, base_url, idempotency_key=idempotency_key)
            b = getattr(r, "text", "")
            has_data = any(
                isinstance(v, str) and v.startswith("data:")
                or isinstance(v, (list, tuple)) and any(isinstance(i, str) and i.startswith("data:") for i in v)
                for v in p.values())
            if (r.status_code in (400, 422) and has_data
                    and not _is_plugin_usage_error(b) and _looks_like_json_reject(b)):
                _log_debug("JSON 本体被网关拒，改用 multipart 直传重试：%s" % _preview_text(b, 120))
                mp, handles = _multipart_from_payload(p)
                try:
                    r = _create_video_task(p, api_key, base_url, multipart=mp,
                                           idempotency_key=idempotency_key)
                    b = getattr(r, "text", "")
                finally:
                    for handle in handles:
                        try:
                            handle.close()
                        except Exception:
                            pass
            return r, b

        resp, body = _post(payload)
        # 站上说「用量枚举不对」时，真正的原因是 size 写法；先换 size 写法重提，试通就记住
        if resp.status_code in (400, 422) and _is_plugin_usage_error(body):
            resp2, body2, payload2 = _retry_submit_size(
                payload, api_key, base_url, model, ratio, resolution, idempotency_key)
            if resp2 is not None:
                payload, resp, body = payload2, resp2, body2
            # 还不行再退回老办法：换 mode / plugin_usage 的值再试
            if resp.status_code in (400, 422) and _is_plugin_usage_error(body):
                resp3, body3, payload3 = _retry_submit_mode_enum(
                    payload, api_key, base_url, mode, len(images), idempotency_key)
                if resp3 is not None:
                    payload = payload3
                    resp, body = _post(payload3)
        if resp.status_code >= 400:
            _prepare_cleanup(temp_paths)
            text = _http_error_text(resp)
            if "No available channel" in text:
                match = re.search(r"under group\s+([A-Za-z0-9_.\-]+)", text)
                group = match.group(1) if match else "当前"
                _raise_plugin_error(
                    "网站返回：模型「%s」在「%s」分组下没有可用渠道。\n"
                    "这不是插件的毛病——你的令牌分组里没开这个模型。\n"
                    "去 dgmanju.cc 后台把令牌分组换成「default」（或找站方开通分组权限）再试。\n"
                    "原始报错：%s" % (payload.get("model"), group, text))
            if "模型不存在" in text or "fail_to_fetch_task" in text or "已下线" in text:
                _raise_plugin_error(
                    "网站返回：模型「%s」在上游已经不存在或已下线（站上可能还没来得及下架）。\n"
                    "点面板模型右侧的刷新图标拉一次最新列表换个模型，或把这个模型名发给站方处理。\n"
                    "原始报错：%s" % (payload.get("model"), _preview_text(text, 300)))
            if "not served by this plugin" in text:
                _raise_plugin_error(
                    "网站返回：模型「%s」不在这个站的视频接口白名单里。\n"
                    "点面板模型右侧的刷新图标拉一次最新列表换个模型，或问站方这个站到底支持哪些视频模型。\n"
                    "原始报错：%s" % (payload.get("model"), text))
            if _is_plugin_usage_error(text):
                _raise_plugin_error(
                    "网站说「这个尺寸/用量写法不被接受」（plugin usage enum is not an allowed value）。\n"
                    "已定位：站点把 size 字段当用量枚举校验，写比例（16:9）会被拒；插件这次已经按"
                    "「不发 size → 像素尺寸 → 比例」三种写法各试过一遍仍然不行。\n"
                    "可以试的办法：① 把分辨率换成 720P 再试（多数模型只开 720P）；"
                    "② 换个模型；③ 把这个模型名和这句原文发给站方：\n%s" % _preview_text(text, 300))
            _raise_plugin_error("提交失败：%s" % text)
        try:
            data = resp.json() or {}
        except ValueError:
            data = {}
        api_task_id = _extract_task_id(data)
        media_now = _find_media_url(data)
        log_id = _insert_task(dict(task_context, created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                  status="generating", api_task_id=api_task_id,
                                  video_url=media_now if media_now else None))
        if not api_task_id and not media_now:
            _prepare_cleanup(temp_paths)
            _raise_plugin_error(
                "提交后网站没返回任务号，也没返回视频地址，插件没法跟踪进度。\n"
                "先到 dgmanju.cc 网站「任务/制品」页确认刚才的任务有没有建成功（确认前不要重复提交，避免重复扣费）。\n"
                "原始响应：%s" % _preview_text(body, 300))
        if api_task_id:
            _write_resume_task(resume_path, api_task_id, base_url, model)
            result = _poll_video_task(api_key, base_url, api_task_id, context.get("progress_callback"),
                                  deadline, timeout_seconds)
        else:
            result = {"ok": True, "video_url": media_now, "status": "completed", "confirmed": False}

    if not result.get("ok"):
        _prepare_cleanup(temp_paths)
        reason = str(result.get("error") or "未知原因")
        _update_task(log_id, {"status": "failed", "error": reason[:2000],
                              "error_type": _classify_error(reason),
                              "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        _clear_resume_task(resume_path)
        # 1.0.5：「余额不足」是网站上游渠道欠费，跟客户无关；讲清楚没扣费、别白白重试
        tip = ""
        if "余额" in reason or "欠费" in reason:
            tip = ("\n\n说明：「余额不足」是网站上游渠道欠费，不是你的操作问题；"
                   "这次任务网站没有扣你的费。等站方给渠道充值恢复后，重新生成就行。")
        _raise_plugin_error("视频生成失败：%s\n任务号 %s%s" % (reason, api_task_id, tip))

    _notify(context.get("progress_callback"), _PROGRESS_DOWNLOADING, 90)
    # 下载优先用轮询响应里网站的权威任务号（task_xxx），content 接口只认它
    download_task_id = result.get("site_task_id") or api_task_id
    _log_debug("开始下载 task=%s（提交号=%s）" % (download_task_id, api_task_id))
    try:
        path, size = _download_video(api_key, base_url, download_task_id, result.get("video_url"),
                                     output_path, confirmed=bool(result.get("confirmed")))
    except Exception as exc:
        _prepare_cleanup(temp_paths)
        message = _user_facing_error(exc)
        _update_task(log_id, {"status": "download_failed", "error": message[:2000],
                              "error_type": "download", "api_task_id": download_task_id or api_task_id,
                              "video_url": result.get("video_url") or ""})
        _raise_plugin_error(message)

    _prepare_cleanup(temp_paths)
    _clear_resume_task(resume_path)
    elapsed = time.time() - started
    _update_task(log_id, {
        "status": "success",
        "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "local_path": path, "video_url": result.get("video_url") or "",
        "elapsed_seconds": round(elapsed, 2),
    })
    _log_debug("完成 %s（%.2f MB，%.0fs）" % (path, (size or 0) / 1024.0 / 1024.0, elapsed))
    _notify(context.get("progress_callback"), "完成", 100)
    return [path]


def _prepare_cleanup(temp_paths):
    for item in temp_paths or []:
        try:
            fh = item
            if hasattr(fh, "close"):
                fh.close()
        except Exception:
            pass
    try:
        for path in (_LOG_DIR / "upload_tmp").glob("*"):
            path.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 补下载 / 自愈
# ---------------------------------------------------------------------------

def download_videos_from_logs(task_ids=None, output_dir=None):
    """把任务库里有结果但还没落盘的片子补下来。"""
    params = _load_runtime_config()
    api_key = _resolve_api_key(params)
    base_url = _get_valid_base_url(params.get("base_url"))
    if not api_key:
        _raise_plugin_error("先填 API Key 再补下载")

    rows = _query_tasks(limit=500, require_url=True)
    if task_ids:
        wanted = {str(t) for t in task_ids}
        rows = [r for r in rows if str(r.get("id")) in wanted]
    else:
        rows = [r for r in rows if not (r.get("local_path") and Path(r["local_path"]).is_file())]
    target_dir = Path(output_dir) if output_dir else Path.home() / _RECOVERY_DIR_NAME
    _ensure_dir(target_dir)

    results = []
    for row in rows:
        name = "%s_%s.mp4" % (row.get("created_at", "").replace(":", "").replace("-", "").replace(" ", "_"),
                              re.sub(r"[^\w.-]", "_", str(row.get("model_name") or "video"))[:40])
        dst = target_dir / name
        try:
            _download_video(api_key, base_url, row.get("api_task_id") or "", row.get("video_url"), dst)
            _update_task(row.get("id"), {"status": "success", "local_path": str(dst),
                                         "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            results.append({"id": row.get("id"), "ok": True, "path": str(dst)})
        except Exception as exc:
            results.append({"id": row.get("id"), "ok": False, "error": _user_facing_error(exc)})
    return results


def _self_heal_stuck_tasks(api_key=None, base_url=None, max_process=40):
    """打开面板时跑一次：把卡在「生成中 / 下载失败」的任务补回来。"""
    params = _load_runtime_config()
    api_key = api_key or _resolve_api_key(params)
    base_url = _get_valid_base_url(base_url or params.get("base_url"))
    if not api_key:
        return {"ok": True, "checked": 0, "recovered": 0, "failed": 0, "message": "还没填 Key，跳过自检"}

    checked = recovered = failed = 0
    target_dir = Path.home() / _RECOVERY_DIR_NAME
    _ensure_dir(target_dir)
    for row in _recent_stuck_tasks(max_process):
        task_id = str(row.get("api_task_id") or "").strip()
        if not task_id:
            continue
        checked += 1
        try:
            result = _poll_video_task(api_key, base_url, task_id)
        except Exception:
            continue
        if result.get("ok"):
            name = "%s_%s.mp4" % (datetime.now().strftime("%Y%m%d_%H%M%S"),
                                  re.sub(r"[^\w.-]", "_", str(row.get("model_name") or "video"))[:40])
            dst = target_dir / name
            try:
                _download_video(api_key, base_url, task_id, result.get("video_url"), dst,
                                confirmed=bool(result.get("confirmed")))
                _update_task(row.get("id"), {"status": "success", "local_path": str(dst),
                                             "video_url": result.get("video_url") or "",
                                             "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
                recovered += 1
            except Exception:
                continue
        elif result.get("status") in _FAILED_STATUSES:
            _update_task(row.get("id"), {"status": "failed", "error": str(result.get("error"))[:2000],
                                         "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            failed += 1
    return {"ok": True, "checked": checked, "recovered": recovered, "failed": failed,
            "message": "自检完成：看了 %d 条，找回 %d 条，判定失败 %d 条（找回的片子放在「%s」）"
                       % (checked, recovered, failed, _RECOVERY_DIR_NAME)}


# ---------------------------------------------------------------------------
# 在线更新
# ---------------------------------------------------------------------------

def _parse_version(value):
    """'1.0.7' -> (1, 0, 7)；解析失败按 0 处理，绝不抛异常。"""
    try:
        nums = re.findall(r"\d+", str(value or ""))[:4]
        return tuple(int(x) for x in nums) if nums else (0,)
    except Exception:
        return (0,)


def _fetch_update_entry():
    """拉官网版本清单，返回本插件那条；网络/格式问题直接抛 Exception。"""
    resp = requests.get(_UPDATE_MANIFEST_URL, timeout=(15, 30),
                        headers={"User-Agent": "DonggeManjuPlugin/" + VERSION})
    resp.raise_for_status()
    data = resp.json()
    entry = (data.get("plugins") or {}).get(PLUGIN_ID) or {}
    latest = str(entry.get("version") or "").strip()
    if not latest:
        raise Exception("版本清单里没有本插件的条目")
    return {"latest": latest, "url": str(entry.get("url") or "").strip(),
            "notes": str(entry.get("notes") or "")}


def _check_update_impl():
    try:
        entry = _fetch_update_entry()
    except Exception as exc:
        _log_debug("CHECK_UPDATE 失败：%s" % str(exc)[:160])
        return {"ok": False, "error": "连不上更新服务器（%s），请稍后再试" % str(exc)[:120]}
    has_update = _parse_version(entry["latest"]) > _parse_version(VERSION)
    _log_debug("CHECK_UPDATE current=%s latest=%s has_update=%s" % (VERSION, entry["latest"], has_update))
    return {"ok": True, "current": VERSION, "latest": entry["latest"],
            "has_update": has_update, "notes": entry["notes"], "url": entry["url"]}


def _apply_update_impl():
    import tempfile
    import zipfile
    info = _check_update_impl()
    if not info.get("ok"):
        return info
    if not info.get("has_update"):
        _log_debug("APPLY_UPDATE 跳过：已是最新 v%s" % VERSION)
        return {"ok": False, "error": "已经是最新版本 v%s，无需更新" % VERSION}
    url = info.get("url")
    if not url:
        _log_debug("APPLY_UPDATE 失败：更新包地址为空")
        return {"ok": False, "error": "更新包地址为空，请到官网 https://www.dgmanju.cc/dl/plugins.html 手动下载"}
    # 1) 下载到临时文件
    tmp_path = _PLUGIN_DIR.parent / ("%s_update_%s.zip" % (PLUGIN_ID, datetime.now().strftime("%Y%m%d%H%M%S")))
    try:
        with requests.get(url, stream=True, timeout=(30, 300),
                          headers={"User-Agent": "DonggeManjuPlugin/" + VERSION}) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    if chunk:
                        fh.write(chunk)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        _log_debug("APPLY_UPDATE 下载失败：%s" % str(exc)[:160])
        return {"ok": False, "error": "下载更新包失败（%s），可到官网手动下载安装" % str(exc)[:120]}
    # 2) 解压覆盖到插件目录（zip 里带一层 dongge_manju_video/ 顶层目录，统一剥掉）
    plugin_root = _PLUGIN_DIR.resolve()
    overwritten, errors = 0, []
    try:
        with zipfile.ZipFile(tmp_path) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if not names:
                raise Exception("更新包是空的")
            tops = set(n.replace("\\", "/").split("/", 1)[0] for n in names)
            prefix = ""
            if len(tops) == 1 and all(n.replace("\\", "/").split("/", 1)[1] for n in names):
                prefix = tops.pop() + "/"
            for name in names:
                rel = name.replace("\\", "/")
                if rel.startswith("/"):
                    raise Exception("更新包里有绝对路径，拒绝安装")
                if prefix and rel.startswith(prefix):
                    rel = rel[len(prefix):]
                if not rel or rel.startswith("..") or ".." in rel.split("/")[:1]:
                    raise Exception("更新包路径异常，拒绝安装")
                target = (plugin_root / rel).resolve()
                if not str(target).startswith(str(plugin_root)):
                    raise Exception("更新包路径越界，拒绝安装")
                if rel in ("info.json",) or rel.startswith("ui/") or rel == "main.py" or rel == "README.md":
                    pass  # 这些直接覆盖
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(name) as src, open(target, "wb") as dst:
                        dst.write(src.read())
                    overwritten += 1
                except PermissionError:
                    errors.append(rel)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        _log_debug("APPLY_UPDATE 安装失败：%s" % str(exc)[:200])
        return {"ok": False, "error": "安装更新失败：%s（文件没有损坏，可到官网手动下载）" % str(exc)[:160]}
    tmp_path.unlink(missing_ok=True)
    _log_debug("APPLY_UPDATE latest=%s files=%d errors=%s" % (info["latest"], overwritten, errors[:5]))
    msg = "已更新到 v%s（覆盖 %d 个文件）。请完全退出并重新打开字字动画，新版本才会生效。" % (info["latest"], overwritten)
    if errors:
        msg = "已更新到 v%s，但有 %d 个文件被占用没写上，重启字字动画后会自动补齐。" % (info["latest"], len(errors))
    return {"ok": True, "latest": info["latest"], "current": VERSION,
            "overwritten": overwritten, "locked": errors[:10], "message": msg}


# ---------------------------------------------------------------------------
# 宿主动作
# ---------------------------------------------------------------------------

def handle_action(action, data=None):
    data = data or {}
    try:
        if action == "save_params":
            current = _load_local_config()
            next_params = dict(current)
            api_key = str(data.get("api_key") or "").strip()
            if api_key.lower().startswith("bearer "):
                api_key = api_key[7:].strip()
            if api_key and not re.fullmatch(r"\*+", api_key):
                next_params["api_key"] = api_key
            base_url = _get_valid_base_url(data.get("base_url") or data.get("api_base")
                                           or next_params.get("base_url"))
            next_params["base_url"] = base_url
            next_params["api_base"] = base_url
            model = str(data.get("model") or "").strip()
            if model:
                next_params["model"] = model
            for field in ("generation_mode", "audio_mode", "resolution", "ratio"):
                value = data.get(field)
                if value is not None and str(value).strip() != "":
                    next_params[field] = str(value).strip()
            duration = data.get("duration", data.get("seconds"))
            if duration is not None and str(duration).strip() != "":
                next_params["duration"] = _clean_duration(model or next_params.get("model"), duration)
            next_params["seconds"] = next_params.get("duration")
            next_params["count"] = 1
            next_params["n"] = 1
            if data.get("retry_count") is not None:
                try:
                    next_params["retry_count"] = max(0, min(3, int(data.get("retry_count"))))
                except (TypeError, ValueError):
                    next_params["retry_count"] = 0
            if data.get("timeout") is not None:
                try:
                    next_params["timeout"] = int(data.get("timeout"))
                except (TypeError, ValueError):
                    next_params["timeout"] = 3600
            favorites = data.get("favorite_models")
            if isinstance(favorites, list):
                cleaned = []
                for item in favorites:
                    name = str(item or "").strip()
                    if name and name not in cleaned:
                        cleaned.append(name)
                next_params["favorite_models"] = cleaned[:200]
            path = _save_local_config(next_params)
            _log_debug("SAVE_PARAMS path=%s key=%s base=%s model=%s dur=%s"
                       % (path, _mask_secret(next_params.get("api_key")),
                          next_params.get("base_url"), next_params.get("model"),
                          next_params.get("duration")))
            return {"ok": True}

        if action == "get_models":
            params = _load_runtime_config()
            api_key = _resolve_api_key(data) or _resolve_api_key(params)
            base_url = _get_valid_base_url(data.get("base_url") or data.get("api_base")
                                           or params.get("base_url"))
            if not api_key:
                return {"ok": False, "error": "请先填写 API Key"}
            models, error = _fetch_models(api_key, base_url, force_refresh=bool(data.get("force_refresh")))
            if not models:
                return {"ok": False, "error": error or "没取到模型列表，请检查 Key 与网络"}
            return {"ok": True, "models": models, "error": error}

        if action == "check_update":
            return _check_update_impl()

        if action == "apply_update":
            return _apply_update_impl()

        if action == "model_info":
            model = str(data.get("model") or "").strip()
            spec = _model_spec(model)
            params = _load_runtime_config()
            base_url = _get_valid_base_url(data.get("base_url") or data.get("api_base")
                                           or params.get("base_url"))
            meta = (_pricing_index(base_url) or {}).get(model) or {}
            return {"ok": True, "model": model, "info": _model_info_text(model),
                    "durations": _duration_options(model), "ratios": spec["ratios"] or list(RATIOS),
                    "resolutions": [spec["res"]] if spec.get("res") else list(RESOLUTIONS),
                    "audio": spec.get("audio") or "auto",
                    "images": spec["images"], "videos": spec["videos"], "audios": spec["audios"],
                    "price": meta.get("price"), "price_display": meta.get("price_display", ""),
                    "price_text": meta.get("price_text") or "网站未标价"}

        if action == "open_live_logs":
            return {"ok": True, "open_page": "live_log.html"}

        if action == "open_task_logs":
            return {"ok": True, "open_page": "task_log.html"}

        if action == "get_task_logs":
            limit = max(1, min(500, int(data.get("limit", 200) or 200)))
            offset = max(0, int(data.get("offset", 0) or 0))
            status = data.get("status") or None
            model = data.get("model") or None
            logs = _query_tasks(limit=limit, offset=offset, status=status, model=model,
                                require_url=bool(data.get("require_url")))
            total = _count_tasks(status=status, model=model, require_url=bool(data.get("require_url")))
            return {"ok": True, "logs": logs, "total": total, "limit": limit, "offset": offset,
                    "has_more": offset + len(logs) < total}

        if action == "download_videos":
            results = download_videos_from_logs(task_ids=data.get("task_ids"), output_dir=data.get("output_dir"))
            return {"ok": True, "results": results}

        if action == "self_heal":
            return _self_heal_stuck_tasks(api_key=_resolve_api_key(data), base_url=data.get("base_url"))

        if action == "get_logs":
            since = int(data.get("since_index", 0) or 0)
            lines = []
            for path in _iter_readable_log_paths():
                try:
                    lines.extend(path.read_text(encoding="utf-8", errors="ignore").splitlines())
                except OSError:
                    continue
            entries = [{"index": idx, "time": "", "level": "INFO", "msg": line}
                       for idx, line in enumerate(lines, 1) if idx > since]
            return {"ok": True, "entries": entries}

        if action == "describe":
            return {"ok": True, "title": PLUGIN_TITLE, "version": VERSION,
                    "default_base_url": _DEFAULT_BASE_URL, "site": _SITE_HOME}

        return {"ok": False, "error": "未知动作：%s" % action}
    except Exception as exc:
        err = _user_facing_error(exc)
        _log_debug("ACTION %s 失败：%s" % (action, err))
        return {"ok": False, "error": err}


_ensure_dir(_LOG_DIR)
_cleanup_old_logs()
_init_db()
