# -*- coding: utf-8 -*-
"""东哥漫剧专用（图片） —— 字字动画图片插件（dgmanju.cc / 东哥漫剧 API）

对外接口（默认 https://dgmanju.cc/v1）：
    文生图 / 图生图  POST {base}/images/generations     （JSON；参考图内嵌 data URL）
    参考图编辑      POST {base}/images/edits            （generations 不吃参考图时换这条）
    异步任务查询    GET  {base}/images/generations/{id}  （有的模型走异步，自动换变体）
    模型列表        GET  {base}/models
    网站价目表      GET  https://dgmanju.cc/api/pricing   （公开可读，用来给每个模型贴价）

设计要点：
1. 产物必须落在 context['project_path']，文件名
   {viewer_index:04d}_{unique_name}_{generation_round}_{position}.png（按真实图片格式定扩展名）
2. 出错抛 Exception("PLUGIN_ERROR:::<中文原因>")，宿主把冒号后的文字显示在分镜上。
3. 模型清单不写死：填好 API Key 自动从网站拉真实清单；每个模型后面贴网站价目表原价 ¥x/张。
4. dgmanju 没有素材上传接口（实测 /v1/assets/uploads 返回 404），参考图一律压到 1280px 内、
   转成 data URL 内嵌；网关不吃 data URL 时改 multipart 文件字段再试一次。
5. 关键参数（模型/分辨率/比例/张数）以插件自己保存的本地配置为准，不被宿主回传的旧值覆盖。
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

VERSION = "1.0.5"
PLUGIN_ID = "dongge_manju_image"
PLUGIN_TITLE = "东哥漫剧专用（图片）"
ERROR_PREFIX = "PLUGIN_ERROR:::"

# 在线更新：版本清单和更新包都放官网 /dl/plugins/（Nginx 静态文件）
_UPDATE_MANIFEST_URL = "https://www.dgmanju.cc/dl/plugins/manifest.json"

_DEFAULT_BASE_URL = "https://dgmanju.cc/v1"
_SITE_HOME = "https://dgmanju.cc"
_PRICING_URL = "https://dgmanju.cc/api/pricing"

_API_MODELS_PATH = "/models"
_API_CREATE_PATHS = ("/images/generations",)
_API_EDIT_PATHS = ("/images/edits", "/images/generations")
_API_POLL_PATHS = ("/images/generations/{task_id}", "/tasks/{task_id}", "/images/{task_id}")

_HTTP_REQUEST_TIMEOUT = 90
_HTTP_MULTIPART_TIMEOUT = 600
_REF_IMAGE_MAX_SIDE = 1280
_REF_IMAGE_QUALITY = 85
# 参考图压缩参数（_compress_image 用这两个名字，等价于上面的 REF_*）
_UPLOAD_IMAGE_MAX_SIDE = _REF_IMAGE_MAX_SIDE
_UPLOAD_IMAGE_QUALITY = _REF_IMAGE_QUALITY
# 站上没有上传接口时这些路径会 404，插件随后自动退成 Base64 内嵌
_API_UPLOAD_PATHS = ("/assets/uploads", "/files/upload", "/uploads")
_UPLOAD_RETRY_STATUSES = (429, 500, 502, 503, 504)
_UPLOAD_RETRY_BACKOFF = (2, 5, 10)
_DOWNLOAD_CONNECT_TIMEOUT = 60
_DOWNLOAD_MAX_ATTEMPTS = 3
_DOWNLOAD_RETRY_SLEEP = 5

# 网站网关/防护层临时故障（Cloudflare 502/521 这种直接吐 HTML 错误页）时自动重试
_GATEWAY_RETRY_STATUSES = (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)
_GATEWAY_RETRY_SLEEP = (4, 10, 20)
_POLL_BASE_INTERVAL = 8
_POLL_MAX_INTERVAL = 30
_RESUME_TASK_MAX_AGE = 86400
_MAX_REFERENCE_IMAGES = 30

_TASK_LOG_DB_PATH = _PLUGIN_DIR / "task_logs.db"
_LOG_DIR = _PLUGIN_DIR / "logs"
_LOG_PREFIX = "dongge_image_plugin_"
_LOG_RETENTION_DAYS = 7
_RECOVERY_DIR_NAME = "东哥漫剧恢复图片"

_PROGRESS_SUBMITTING = "提交中"
_PROGRESS_GENERATING = "生成中"
_PROGRESS_DOWNLOADING = "下载中"
_PROGRESS_IDLE = "生成图片"

_COMPLETED_STATUSES = frozenset({"1", "completed", "complete", "complate", "succeeded", "success", "done", "finished"})
_FAILED_STATUSES = frozenset({"2", "3", "failed", "failure", "error", "cancelled", "canceled", "expired", "rejected"})
_PROCESSING_STATUSES = frozenset({"", "0", "pending", "queued", "submitted", "running", "processing", "in_progress",
                                 "generating", "waiting", "created", "started", "unknown"})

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
    "model": "gpt-image-2",
    "generation_mode": "自动",
    "resolution": "1K",
    "ratio": "16:9",
    "count": 1,
    "n": 1,
    "retry_count": 0,
    "favorite_models": [],
    "timeout": 900,
}

IMAGE_RESOLUTIONS = ("1K", "2K", "4K")
IMAGE_RATIOS = ("1:1", "4:3", "3:4", "16:9", "9:16", "3:2", "2:3", "5:4", "4:5", "21:9")
IMAGE_MODES = ("自动", "文生图", "图生图")

# ---------------------------------------------------------------------------
# 模型目录：id -> 图片规格
#   res      可选分辨率（1K / 2K / 4K），只有一个值时界面标「固定」
#   ratios   支持的比例（None = 全部）
#   refs     参考图上限（0 = 纯文生图模型）
#   n_max    一次最多几张
#   size_mode  size 字段怎么发：pixels=发 WxH 像素；ratio=发 "16:9" 这种比例串
#   note     面板灰字里的中文说明
# ---------------------------------------------------------------------------

_IMAGE_SPECS = {}


def _image_spec(refs=9, res=("1K",), ratios=None, n_max=1, note="", size_mode="pixels"):
    return {"refs": refs, "res": tuple(res), "ratios": ratios,
            "n_max": n_max, "note": note, "size_mode": size_mode}


_IMAGE_SPECS.update({
    "gpt-image-2": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                               "文生图 / 图生图（最多 9 张参考图）"),
    # 站上的 dg-gpt-image 系：1K / 2K / 4K 同一个接口，靠 size 像素区分（已实测 4K 可出）
    "dg-gpt-image-2": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                  "文生图 / 图生图（最多 9 张参考图）"),
    "dg-gpt-image-2.5": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                    "1K/2K/4K 都能出，按站上价目表扣费"),
    "dg-gpt-image-2.5-4f68": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                         "1K/2K/4K 都能出，按站上价目表扣费"),
    "dg-gpt-image-2.5-flare": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                          "1K/2K/4K 都能出，按站上价目表扣费"),
    "dg-gpt-image-2.5-flare-485e": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                               "1K/2K/4K 都能出，按站上价目表扣费"),
    "dg-gpt-image-2.5-sunburst": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                             "1K/2K/4K 都能出，按站上价目表扣费"),
    "dg-gpt-image-2.5-sunburst-a6a8": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                                  "1K/2K/4K 都能出，按站上价目表扣费"),
    "dg-gpt-image-2-98f2": _image_spec(9, ("1K", "2K", "4K"), ("1:1", "4:3", "3:4", "16:9", "9:16"), 1,
                                       "1K/2K/4K 都能出，按站上价目表扣费"),
    "gpt-image-2.6-flare": _image_spec(9, ("1K", "2K", "4K"), None, 1, "gpt-image 2.6 系，1K/2K/4K 同价"),
    "gpt-image-2.6-sunburst": _image_spec(9, ("1K", "2K", "4K"), None, 1, "gpt-image 2.6 系，1K/2K/4K 同价"),
    "image2.5": _image_spec(9, ("1K",), None, 1, "1K，文生图 / 图生图（最多 9 张）"),
    "image2.5-flare": _image_spec(9, ("1K",), None, 1, "1K，文生图 / 图生图（最多 9 张）"),
    "image2.5-sunburst": _image_spec(9, ("1K",), None, 1, "1K，文生图 / 图生图（最多 9 张）"),
    "image2-high": _image_spec(9, ("1K", "2K", "4K"), None, 1, "服务端强制 high 画质"),
    "image2k4k": _image_spec(9, ("2K", "4K"), None, 1, "只出 2K / 4K"),
    "image4k": _image_spec(9, ("4K",), None, 1, "固定 4K"),
    "img2.5-124K": _image_spec(9, ("1K", "2K", "4K"), None, 1, "1K/2K/4K 同价"),
    "gemini-3-pro-image-preview": _image_spec(9, ("1K", "2K"), None, 1, "Gemini 3 Pro 生图"),
    "3-pro-image-preview": _image_spec(9, ("1K", "2K"), None, 1, "Gemini 3 Pro 生图"),
    "gemini-3.1-flash-image-preview": _image_spec(9, ("1K", "2K"), None, 1, "Gemini 3.1 Flash 生图"),
    "3.1-flash-image-preview": _image_spec(9, ("1K", "2K"), None, 1, "Gemini 3.1 Flash 生图"),
    "seedream-4.0": _image_spec(10, ("1K", "2K", "4K"), None, 1, "即梦（Seedream）4.0 生图"),
    "seedream-5.0": _image_spec(10, ("1K", "2K", "4K"), None, 1, "即梦（Seedream）5.0 生图"),
    "seedream-4.5": _image_spec(10, ("1K", "2K", "4K"), None, 1, "即梦（Seedream）4.5 生图"),
})


def _base_image_spec(model_id):
    """名字推断：带 4k/2k/1k 字样的模型只有那一档分辨率；其余默认给 1K/2K。"""
    low = str(model_id or "").lower()
    spec = _image_spec(9, ("1K", "2K"), None, 1, "", "pixels")
    if "2k4k" in low:
        spec["res"] = ("2K", "4K")
    elif "4k" in low:
        spec["res"] = ("4K",)
    elif "2k" in low:
        spec["res"] = ("2K",)
    elif "1k" in low:
        spec["res"] = ("1K",)
    elif "image2.5" in low or "img2.5" in low:
        spec["res"] = ("1K",)
    if "gpt-image" in low and "2.5" in low:
        # 站上 dg-gpt-image-2.5 系明确支持 1K/2K/4K（实测 3840x2160、2880x2880 都能出）
        spec["res"] = ("1K", "2K", "4K")
    if "gemini" in low or "seedream" in low:
        spec["size_mode"] = "ratio"
    return spec


def _model_spec(model_id):
    mid = str(model_id or "").strip()
    base = _base_image_spec(mid)
    if mid in _IMAGE_SPECS:
        spec = dict(base)
        spec.update({k: v for k, v in _IMAGE_SPECS[mid].items() if v not in (None, "")})
        if _IMAGE_SPECS[mid].get("ratios") is None:
            spec["ratios"] = None
        return spec
    return base


def _resolution_options(model_id):
    return list(_model_spec(model_id)["res"]) or list(IMAGE_RESOLUTIONS)


def _clean_resolution(model_id, value):
    options = _resolution_options(model_id)
    text = str(value or "").strip().upper()
    return text if text in options else options[0]


def _clean_ratio(model_id, value):
    spec = _model_spec(model_id)
    allowed = spec.get("ratios") or IMAGE_RATIOS
    text = str(value or "").strip()
    return text if text in allowed else (allowed[0] if allowed else "16:9")


def _clean_count(model_id, value):
    cap = int(_model_spec(model_id).get("n_max") or 1)
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = 1
    return max(1, min(cap, number))


_SIZE_TABLE = {
    "1K": {"1:1": "1024x1024", "4:3": "1536x1152", "3:4": "1152x1536", "16:9": "1792x1024", "9:16": "1024x1792",
           "3:2": "1536x1024", "2:3": "1024x1536", "5:4": "1280x1024", "4:5": "1024x1280", "21:9": "1792x768"},
    "2K": {"1:1": "2048x2048", "4:3": "2048x1536", "3:4": "1536x2048", "16:9": "2048x1152", "9:16": "1152x2048",
           "3:2": "2048x1360", "2:3": "1360x2048", "5:4": "2048x1640", "4:5": "1640x2048", "21:9": "2048x880"},
    "4K": {"1:1": "2880x2880", "4:3": "3840x2880", "3:4": "2880x3840", "16:9": "3840x2160", "9:16": "2160x3840",
           "3:2": "3840x2560", "2:3": "2560x3840", "5:4": "3840x3072", "4:5": "3072x3840", "21:9": "3840x1648"},
}


def _size_for(model_id, ratio, resolution):
    spec = _model_spec(model_id)
    if spec.get("size_mode") == "ratio":
        return str(ratio)
    table = _SIZE_TABLE.get(str(resolution or "").upper()) or _SIZE_TABLE["1K"]
    return table.get(str(ratio or "").strip()) or table["1:1"]


def _model_display_name(model_id):
    spec = _model_spec(model_id)
    return model_id


def _model_info_text(model_id):
    """面板灰字：分辨率 / 比例 / 参考图上限 / 说明，全部来自模型规格。"""
    spec = _model_spec(model_id)
    parts = ["分辨率 " + "/".join(spec["res"])]
    ratios = spec.get("ratios") or IMAGE_RATIOS
    if len(ratios) < len(IMAGE_RATIOS):
        parts.append("比例 " + "/".join(ratios))
    parts.append("参考图最多 %d 张" % (spec.get("refs") or 0) if spec.get("refs") else "纯文生图")
    if spec.get("note"):
        parts.append(spec["note"])
    return " ｜ ".join(parts)


def _builtin_model_ids():
    return list(_IMAGE_SPECS.keys())


# 注意：不要加 "gemini" 这种宽泛关键字——会把 gemini-3.1-pro / gemini-3.8-flash /
# gemini-4-argon 等文字模型误当图片模型。真正的 gemini 出图模型名字里带 "image"，
# 已被上面的 "image" 命中，无需单独写 gemini。
_IMAGE_HINTS = ("image", "gpt-image", "img2", "seedream", "nano-banana", "banana", "即梦",
                "flux", "sdxl", "stable-diffusion", "dall", "mj", "midjourney", "kolors", "qwen-image",
                "hunyuan-image", "doubao-image", "wan-image", "sd-image", "绘图", "生图")
_NON_IMAGE_HINTS = ("video", "seedance", "sora", "veo", "kling", "hailuo", "vidu", "muse-video",
                    "grok-imagine-video", "tts", "audio", "speech", "chat", "claude", "deepseek",
                    "kimi", "embedding", "rerank")


def _looks_like_image_model(model_id):
    """按名字认图片模型：先排除明显的视频/文本模型，再认图生图关键字。"""
    low = str(model_id or "").lower()
    if not low:
        return False
    if any(h in low for h in _NON_IMAGE_HINTS):
        return False
    if any(h in low for h in _IMAGE_HINTS):
        return True
    # 站上还有一批不带 image 字样的绘图模型（如 dg-i- 开头），保守放行
    return low.startswith("dg-i-")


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
    """按官方文档：插件根目录（plugins/）下的 plugin_utils.py 负责参数读写。

    plugin_utils.py 放在 plugins/ 根目录，而插件自己在 plugins/image_plugins/<插件>/，
    所以往上找两层都试一下；宿主运行时通常已经把 plugins/ 加进 sys.path。
    """
    plugin_dir = os.path.dirname(os.path.abspath(_PLUGIN_FILE))
    for root in (os.path.dirname(plugin_dir), os.path.dirname(os.path.dirname(plugin_dir))):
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
    """参数由宿主统一管理（user_resources/plugins/image_plugins/<插件>/config.json）。"""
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
    model = params.get("model")
    try:
        params["resolution"] = _clean_resolution(model, params.get("resolution"))
        params["ratio"] = _clean_ratio(model, params.get("ratio"))
        params["count"] = _clean_count(model, params.get("count", params.get("n")))
    except Exception:
        params["resolution"] = _DEFAULT_PARAMS["resolution"]
        params["ratio"] = _DEFAULT_PARAMS["ratio"]
        params["count"] = 1
    params["n"] = params["count"]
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
    400: "参数不被接受（多半是模型不支持这个比例/分辨率/张数，或参考图超过该模型上限）",
    401: "API Key 无效或没填：去网站「API 密钥」页复制，别带 Bearer 前缀",
    402: "余额不足，请先到网站充值",
    403: "这把 Key 没有调用生图模型的权限（新建 Key 时选「完全访问」）",
    404: "接口地址不对：请在「基础参数」里核对接口地址",
    405: "接口不支持这个请求方式，多半是网站版本变了，把日志发我",
    413: "素材太大被网关拒了：参考图请控制在 1280px 内（插件已自动压缩）",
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


def _is_gateway_error_body(text):
    """网站被 Cloudflare 之类的防护层挡住时，返回的是一张 HTML 错误页，不是接口 JSON。"""
    head = str(text or "").lstrip()[:400].lower()
    if not head:
        return False
    return (head.startswith("<!doctype") or head.startswith("<html")
            or "<head" in head or "<body" in head)


def _http_error_text(resp):
    hint = _HTTP_HINTS.get(resp.status_code, "网站返回 HTTP %s" % resp.status_code)
    raw = getattr(resp, "text", "")
    if _is_gateway_error_body(raw):
        return ("%s\n网站这次返回的是一张网页错误页（Cloudflare 502/521 这类防护层故障），"
                "不是你的参数问题，建议等 1~2 分钟再提交；插件已自动重试过 3 次。" % hint)
    detail = _extract_api_error_message(raw)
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
    if status_code in (404, 405, 501):
        return True
    if status_code == 400:
        lowered = str(body_text or "").lower()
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
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 素材：收集 / 压缩 / 上传 / 转 Base64
# ---------------------------------------------------------------------------

def _is_http_url(value):
    return bool(re.match(r"^https?://", str(value or "").strip(), re.IGNORECASE))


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

    for key in ("reference_image", "reference_image_path", "image_path", "image_url"):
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


def _create_image(payload, api_key, base_url, paths=None, multipart=None, idempotency_key=""):
    """提交生图。JSON 先试；路径 404 就换变体；网关临时吐 HTML 错误页时自动重试。"""
    base = _get_valid_base_url(base_url)
    candidates = paths or _API_CREATE_PATHS
    last_resp = None

    for path in candidates:
        if not path:
            continue
        url = base + path
        for attempt in range(len(_GATEWAY_RETRY_SLEEP) + 1):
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
                if attempt < len(_GATEWAY_RETRY_SLEEP):
                    wait = _GATEWAY_RETRY_SLEEP[attempt]
                    _log_debug("提交时网络中断（%s），%s 秒后重试（%d/%d）"
                               % (_preview_text(exc, 60), wait, attempt + 1, len(_GATEWAY_RETRY_SLEEP)))
                    time.sleep(wait)
                    last_resp = None
                    continue
                _raise_plugin_error("提交生图时网络中断：%s\n（如果担心已经扣费，先到网站「使用记录」看一下，别连着点）" % exc)
            body = getattr(resp, "text", "")
            _log_debug("POST %s -> HTTP %s %s" % (url, resp.status_code, _preview_text(body, 500)))
            last_resp = resp
            if _is_route_not_found(resp.status_code, body):
                _log_debug("生图接口 %s 不可用，换下一个变体" % path)
                break
            # 网关/防护层抽风（含 Cloudflare 的 HTML 错误页）：同一个请求带同一个幂等键重试
            if (resp.status_code in _GATEWAY_RETRY_STATUSES or _is_gateway_error_body(body)) \
                    and attempt < len(_GATEWAY_RETRY_SLEEP):
                wait = _GATEWAY_RETRY_SLEEP[attempt]
                _log_debug("网站网关临时异常（HTTP %s），%s 秒后自动重试（%d/%d）"
                           % (resp.status_code, wait, attempt + 1, len(_GATEWAY_RETRY_SLEEP)))
                time.sleep(wait)
                continue
            _ROUTE_CACHE.setdefault(base, {})["create"] = path
            return resp
        if _is_route_not_found(getattr(last_resp, "status_code", 0), getattr(last_resp, "text", "")):
            continue
        if last_resp is not None:
            return last_resp
    if last_resp is not None:
        return last_resp
    _raise_plugin_error("生图接口都调不通，请核对「接口地址」是不是 %s" % base)


def _extract_task_id(data):
    if not isinstance(data, dict):
        return ""
    for container in (data, data.get("data"), data.get("result"), data.get("task")):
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
    if depth > 6 or node is None:
        return ""
    if isinstance(node, str):
        return node if _is_http_url(node) else ""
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


def _extract_images(data):
    """从同步响应里取图：data[].url / data[].b64_json，也兼容顶层 images/url。"""
    out = []
    if not isinstance(data, dict):
        return out
    containers = [data.get("data"), data.get("images"), data.get("result"), data]
    for container in containers:
        if isinstance(container, list):
            for item in container:
                if isinstance(item, str):
                    if _is_http_url(item) or item.startswith("data:"):
                        out.append(item)
                elif isinstance(item, dict):
                    for key in ("url", "image_url", "b64_json", "image", "base64", "output"):
                        value = item.get(key)
                        if isinstance(value, str) and value.strip():
                            if key in ("b64_json", "base64"):
                                out.append("data:image/png;base64," + value.strip())
                            elif _is_http_url(value) or value.startswith("data:"):
                                out.append(value.strip())
                            break
        elif isinstance(container, str):
            if _is_http_url(container):
                out.append(container)
    return [u for u in out if u]


def _poll_image_task(api_key, base_url, task_id, progress_callback=None, deadline=None, timeout_seconds=0):
    """异步生图：查任务，等到出图或到 deadline（超时就报任务号，可补下载）。"""
    base = _get_valid_base_url(base_url)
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
                "等了 %s 还没出图，先不等了（网站那边可能还在排队/跑）。\n"
                "任务号 %s 已记进「任务日志」，等会儿点「补下载」就能把图取回来，不用重新生成、不重复扣费。"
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
            if resp.status_code < 400:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
            break
        else:
            unknown_rounds += 1
            if unknown_rounds >= 2:
                _raise_plugin_error("查询任务接口都对不上（任务号 %s）。把日志发我，我核一下网站的实际路径。" % task_id)
            data = None

        if data is not None:
            status = _extract_status(data)
            progress = _extract_progress(data)
            images = _extract_images(data)
            if status in _COMPLETED_STATUSES:
                return {"ok": True, "status": status, "images": images, "raw": data}
            if status in _FAILED_STATUSES:
                return {"ok": False, "status": status,
                        "error": _extract_fail_reason(data) or "网站没给失败原因", "raw": data}
            if images:
                return {"ok": True, "status": status or "completed", "images": images, "raw": data}
            if status and status != last_status:
                _log_debug("任务 %s 状态：%s %s" % (task_id, status, ("%d%%" % progress) if progress else ""))
                last_status = status
            _notify(progress_callback, _PROGRESS_GENERATING, 40 + int(progress * 0.4) if progress else None)

        time.sleep(wait_seconds)
        wait_seconds = min(_POLL_MAX_INTERVAL, wait_seconds + 6)


def _image_ext_from_bytes(raw):
    head = raw[:12]
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:2] == b"\xff\xd8":
        return ".jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:2] == b"BM":
        return ".bmp"
    return ""


def _write_image_bytes(raw, base_path):
    """按真实图片格式定扩展名落盘，返回最终路径。"""
    if len(raw) < 100:
        _raise_plugin_error("网站返回的图片数据不完整（只有 %d 字节）" % len(raw))
    ext = _image_ext_from_bytes(raw)
    if not ext:
        _raise_plugin_error("下载到的不是图片（认不出文件头），可能拿到的是一段网页或报错")
    final = Path(str(base_path)[:-4] + ext) if str(base_path).lower().endswith(".png") else Path(str(base_path) + ext)
    _ensure_dir(final.parent)
    tmp = str(final) + ".part"
    with open(tmp, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, final)
    return str(final), len(raw)


def _download_image(api_key, base_url, task_id, image_url, output_base, connect_timeout=_DOWNLOAD_CONNECT_TIMEOUT):
    """图片直接下：data: 的 Base64 就地解码；http 链接带 3 次重试；下载后校验文件头。"""
    if isinstance(image_url, str) and image_url.startswith("data:"):
        header, _, encoded = image_url.partition(",")
        try:
            raw = base64.b64decode(encoded)
        except Exception:
            _raise_plugin_error("网站返回的 Base64 图片解不开")
        return _write_image_bytes(raw, output_base)

    base = _get_valid_base_url(base_url)
    candidates = []
    if image_url:
        candidates.append((image_url, image_url.startswith(base)))
    if task_id:
        candidates.append((base + "/images/%s/content" % task_id, True))

    last_error = None
    for url, with_auth in candidates:
        for attempt in range(1, _DOWNLOAD_MAX_ATTEMPTS + 1):
            try:
                headers = {"User-Agent": "DonggeManjuImage/%s" % VERSION}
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
                        last_error = "返回的是网页而不是图片"
                        break
                    raw = resp.content
                if not raw:
                    last_error = "下载到的文件是空的"
                    continue
                return _write_image_bytes(raw, output_base)
            except requests.RequestException as exc:
                last_error = str(exc)
                time.sleep(_DOWNLOAD_RETRY_SLEEP)
    _raise_plugin_error("图片已生成但下载失败：%s\n可到面板「任务日志 → 补下载」再取一次" % (last_error or "未知原因"))


# ---------------------------------------------------------------------------
# 模型列表（有 Key 就用账号真实清单）
# ---------------------------------------------------------------------------

_NON_IMAGE_HINTS = ("video", "seedance", "sora", "veo", "kling", "hailuo", "vidu", "muse-video",
                    "grok-imagine-video", "tts", "audio", "speech", "chat", "claude", "deepseek",
                    "kimi", "embedding", "rerank")
# 不要加 "gemini"：会把 gemini-3.1-pro / gemini-3.8-flash / gemini-4-argon 等文字模型
# 误当图片模型。真 gemini 出图模型名字带 "image"，已被 "image" 命中。
_IMAGE_HINTS = ("image", "gpt-image", "img2", "seedream", "nano-banana", "banana", "即梦",
                "flux", "sdxl", "stable-diffusion", "dall", "midjourney", "kolors", "qwen-image",
                "hunyuan-image", "doubao-image", "wan-image", "sd-image", "绘图", "生图")


def _looks_image_by_name(name):
    low = str(name or "").lower()
    if not low:
        return False
    if any(h in low for h in _NON_IMAGE_HINTS):
        return False
    if any(h in low for h in _IMAGE_HINTS):
        return True
    return low.startswith("dg-i-")


def _site_root(base_url):
    base = _get_valid_base_url(base_url)
    root = base.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root.rstrip("/")


def _probe_account_group(base, api_key):
    """不花钱的诊断：拿一个不存在的模型去请求图片接口，从报错里抠出账号分组。
    模型不存在 → 只会走到选渠道那一步就失败，不会真出图、不会扣费。"""
    probe = {"model": "__dg_group_probe__", "prompt": "probe", "n": 1}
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


def _price_meta(price, quota_type=None, model=""):
    """照着站上写法：¥数字/张（网站价目表原值，不换算）。"""
    display = _fmt_price(price)
    if not display:
        # 价目表里写 0 的模型也要有个说法，不能让用户以为插件没取到价
        return {"price": price, "price_display": "¥0（站上未标价）",
                "price_text": "网站价目表写的是 0（多半是免费/预览模型），最终以网站账单为准"}
    short = "¥%s/张" % display
    return {"price": price, "price_display": short,
            "price_text": "%s（网站价目表原价，最终以网站账单为准）" % short}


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
    """网站公开价目表里的图片模型（/api/pricing），作为账号清单为空时的兜底来源。"""
    index = _pricing_index(base_url)
    models, groups = [], set()
    for name, meta in index.items():
        if not _looks_like_image_model(name):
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
                    if model_id and _looks_like_image_model(model_id):
                        models.append({"id": model_id, "name": model_id,
                                       "info": _model_info_text(model_id)})
        except requests.RequestException as exc:
            error = "连不上网站：%s" % exc

    if not models and api_key and not error:
        # 账号清单是空的（这个部署常按分组返回）：退到网站公开价目表，并把原因说清楚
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
            error = "网站没有返回可用的图片模型，请确认账号权限或稍后重试"

    if not models:
        if not error:
            error = "网站没有返回可用的图片模型，请确认账号权限或稍后重试"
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

    price_index = _pricing_index(base_url, force_refresh=bool(force_refresh)) or {}
    for item in unique:
        meta = price_index.get(item["id"]) or {}
        if not item.get("price_text") and meta:
            item["price"] = meta.get("price")
            item["price_display"] = meta.get("price_display", "")
            item["price_text"] = meta.get("price_text", "")
        elif not item.get("price_text"):
            item["price_display"] = "¥0（站上未标价）"
            item["price_text"] = "网站价目表里没有这个模型（多半是免费/预览），最终以网站账单为准"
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
    return {"name": PLUGIN_ID, "description": "东哥漫剧专用（图片） · dgmanju.cc 图片生成",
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
    """图片只有两种：带参考图 = 图生图 / 编辑，不带 = 文生图。"""
    refs = _collect_reference_images(context)
    first = _frame_path(context, "first_frame_path")
    if chosen == "文生图":
        return "text", []
    if chosen == "图生图":
        if not refs and not first:
            _raise_plugin_error("你选了「图生图」，但这分镜没有参考图")
        return "reference", ([first] if first else []) + refs
    if refs or first:
        return "reference", ([first] if first else []) + refs
    return "text", []


def _build_image_payload(model, prompt, mode, images, options):
    payload = {
        "model": model,
        "prompt": prompt,
        "n": options["count"],
        "size": options["size"],
        "resolution": options["resolution"],
        "ratio": options["ratio"],
        "response_format": "url",
    }
    if options.get("quality"):
        payload["quality"] = options["quality"]
    if options.get("negative_prompt"):
        payload["negative_prompt"] = options["negative_prompt"]
    if images and mode == "reference":
        payload["reference_images"] = images
        payload["images"] = images
        payload["image"] = images
    return payload


def _multipart_from_payload(payload):
    """把 payload 里内嵌的 Base64 图片换成 multipart 文件字段（网关不吃 data URL 时用）。"""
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
    return Path(out_dir) / ("%04d_%s_%s_%s.png" % (viewer_index, unique_name, generation_round, position))


def generate(context):
    context = context or {}
    run_id = _new_run_id()
    _set_run_context(run_id)
    started = time.time()

    params = _merge_task_params(context)
    base_url = _get_valid_base_url(params.get("base_url"))
    api_key = _resolve_api_key(params)
    model = str(params.get("model") or "").strip()
    mode_choice = str(params.get("generation_mode") or "自动")
    resolution = _clean_resolution(model, params.get("resolution"))
    ratio = _clean_ratio(model, params.get("ratio"))
    count = _clean_count(model, params.get("count", params.get("n")))
    spec = _model_spec(model)

    prompt_raw = str(context.get("prompt") or "").strip()
    if not prompt_raw:
        _raise_plugin_error("这个分镜的提示词是空的，先写好提示词再生成")
    if not api_key:
        _raise_plugin_error("还没填 API Key：插件面板「基础参数」里粘贴 dgmanju.cc 的令牌，点一下空白处保存")
    if not model:
        _raise_plugin_error("还没选模型：插件面板「图片参数」里选一个生图模型")

    _log_debug("=" * 60)
    _log_debug("开始生成 run=%s model=%s key=%s base=%s mode=%s ratio=%s res=%s n=%d"
               % (run_id, model, _mask_secret(api_key), base_url, mode_choice, ratio, resolution, count))

    mode, refs = _decide_mode(context, mode_choice)
    if spec.get("refs") == 0 and mode == "reference":
        _raise_plugin_error("模型 %s 是纯文生图，不带参考图：把参考图去掉或换个支持图生图的模型" % model)

    family = context.get("model_family") if isinstance(context.get("model_family"), dict) else {}
    limits = family.get("limits") if isinstance(family.get("limits"), dict) else {}
    cap = limits.get("images")
    max_refs = spec.get("refs") or 0
    if isinstance(cap, int) and cap >= 0:
        max_refs = min(max_refs, cap)
    refs = refs[:max_refs] if max_refs else []
    _log_debug("模式=%s 参考图=%d 张（模型上限 %s，族上限 %s）"
               % (mode, len(refs), spec.get("refs"), limits.get("images")))

    temp_dir = _LOG_DIR / "upload_tmp"
    _ensure_dir(temp_dir)
    temp_paths = []

    _notify(context.get("progress_callback"), _PROGRESS_SUBMITTING)
    images = []
    if mode == "reference":
        images = _prepare_media(refs, "image", api_key, base_url, max_refs, temp_dir)
        if not images:
            _raise_plugin_error("参考图一张都没读出来：确认分镜里的参考图文件还在")

    # 提示词原样透传：参考声明由宿主按模型族拼好，插件不再改
    prompt = prompt_raw

    options = {
        "ratio": ratio, "resolution": resolution, "count": count,
        "size": _size_for(model, ratio, resolution),
        "quality": "",
        "negative_prompt": str(context.get("negative_prompt") or "").strip(),
    }
    payload = _build_image_payload(model, prompt, mode, images, options)
    _log_payload(payload)

    output_base = _output_path(context)
    resume_path = _resume_task_path(str(output_base.parent), context.get("viewer_index") or 0)
    timeout_seconds = int(params.get("timeout") or 0)
    deadline = (time.time() + timeout_seconds) if timeout_seconds > 0 else None
    idempotency_key = "%s:%s:%s" % (context.get("unique_name") or "unknown",
                                    int(context.get("generation_round") or 0),
                                    int((context.get("output_position") or [0])[0]))
    task_context = {
        "model_name": model, "prompt": prompt[:500], "generation_mode": mode_choice,
        "base_url": base_url, "endpoint": base_url + (_ROUTE_CACHE.get(base_url, {}).get("create") or _API_CREATE_PATHS[0]),
        "metadata": json.dumps({"ratio": ratio, "resolution": resolution, "count": count,
                                "images": len(images)}, ensure_ascii=False),
        "output_path": str(output_base),
    }

    resume_task_id = _read_resume_task(resume_path, base_url)
    if not resume_task_id:
        paths = _API_CREATE_PATHS
        resp = _create_image(payload, api_key, base_url, paths=paths, idempotency_key=idempotency_key)
        body = getattr(resp, "text", "")
        # 带参考图被 400/422 拒绝：先换 multipart，再换 /images/edits
        if resp.status_code in (400, 422) and images:
            _log_debug("带参考图的请求被拒，先改 multipart 直传重试")
            multipart, handles = _multipart_from_payload(payload)
            try:
                resp = _create_image(payload, api_key, base_url, paths=paths,
                                     multipart=multipart, idempotency_key=idempotency_key)
                body = getattr(resp, "text", "")
            finally:
                for handle in handles:
                    try:
                        handle.close()
                    except Exception:
                        pass
            if resp.status_code in (400, 422):
                _log_debug("multipart 也不认，改 /images/edits 再试一次")
                resp = _create_image(payload, api_key, base_url, paths=_API_EDIT_PATHS,
                                     idempotency_key=idempotency_key)
                body = getattr(resp, "text", "")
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
                    "原始报错：%s" % (model, group, text))
            _raise_plugin_error("提交失败：%s" % text)
        try:
            data = resp.json() or {}
        except ValueError:
            data = {}
        api_task_id = _extract_task_id(data)
        images_now = _extract_images(data)
        log_id = _insert_task(dict(task_context, created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                  status="generating", api_task_id=api_task_id,
                                  video_url=images_now[0] if images_now else None))
        if images_now:
            result = {"ok": True, "status": "completed", "images": images_now}
        elif api_task_id:
            _write_resume_task(resume_path, api_task_id, base_url, model)
            result = _poll_image_task(api_key, base_url, api_task_id, context.get("progress_callback"),
                                      deadline, timeout_seconds)
        else:
            _prepare_cleanup(temp_paths)
            _raise_plugin_error("提交后既没返回图片也没返回任务号：%s" % _preview_text(body, 300))
    else:
        _log_debug("发现上次未完成的任务 %s，直接接着查（不重复提交）" % resume_task_id)
        api_task_id = resume_task_id
        log_id = _insert_task(dict(task_context, created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                  status="generating", api_task_id=api_task_id))
        result = _poll_image_task(api_key, base_url, api_task_id, context.get("progress_callback"),
                                  deadline, timeout_seconds)

    if not result.get("ok"):
        _prepare_cleanup(temp_paths)
        reason = str(result.get("error") or "未知原因")
        _update_task(log_id, {"status": "failed", "error": reason[:2000],
                              "error_type": _classify_error(reason),
                              "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        _clear_resume_task(resume_path)
        _raise_plugin_error("图片生成失败：%s\n任务号 %s" % (reason, api_task_id))

    urls = result.get("images") or []
    if not urls:
        _prepare_cleanup(temp_paths)
        _update_task(log_id, {"status": "failed", "error": "网站说成功但没给图片地址",
                              "error_type": "empty"})
        _raise_plugin_error("网站说生成成功，但没返回图片地址（任务号 %s）" % api_task_id)

    _notify(context.get("progress_callback"), _PROGRESS_DOWNLOADING, 90)
    _log_debug("开始下载 %d 张" % min(len(urls), count))
    saved = []
    try:
        for index, url in enumerate(urls[:count]):
            base_path = output_base if index == 0 else output_base.with_name(
                output_base.stem + "_%d" % (index + 1) + output_base.suffix)
            path, size = _download_image(api_key, base_url, api_task_id, url, base_path)
            saved.append((path, size))
    except Exception as exc:
        _prepare_cleanup(temp_paths)
        message = _user_facing_error(exc)
        _update_task(log_id, {"status": "download_failed", "error": message[:2000],
                              "error_type": "download"})
        _raise_plugin_error(message)

    _prepare_cleanup(temp_paths)
    _clear_resume_task(resume_path)
    elapsed = time.time() - started
    _update_task(log_id, {
        "status": "success",
        "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "local_path": saved[0][0], "video_url": urls[0],
        "elapsed_seconds": round(elapsed, 2),
    })
    _log_debug("完成 %s（%.1f KB，%.0fs）" % (saved[0][0], (saved[0][1] or 0) / 1024.0, elapsed))
    _notify(context.get("progress_callback"), "完成", 100)
    return [item[0] for item in saved]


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

def download_images_from_logs(task_ids=None, output_dir=None):
    """把任务库里有结果但还没落盘的图补下来。"""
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
        name = "%s_%s.png" % (row.get("created_at", "").replace(":", "").replace("-", "").replace(" ", "_"),
                              re.sub(r"[^\w.-]", "_", str(row.get("model_name") or "image"))[:40])
        dst = target_dir / name
        try:
            path, _size = _download_image(api_key, base_url, row.get("api_task_id") or "", row.get("video_url"), dst)
            _update_task(row.get("id"), {"status": "success", "local_path": path,
                                         "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            results.append({"id": row.get("id"), "ok": True, "path": path})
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
            result = _poll_image_task(api_key, base_url, task_id)
        except Exception:
            continue
        if result.get("ok"):
            name = "%s_%s.png" % (datetime.now().strftime("%Y%m%d_%H%M%S"),
                                  re.sub(r"[^\w.-]", "_", str(row.get("model_name") or "image"))[:40])
            dst = target_dir / name
            try:
                _download_image(api_key, base_url, task_id, result.get("video_url"), dst)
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
# 在线更新（与视频插件同款：官网清单 + 更新包，支持检查/一键更新）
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
                        headers={"User-Agent": "DonggeManjuImagePlugin/" + VERSION})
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
                          headers={"User-Agent": "DonggeManjuImagePlugin/" + VERSION}) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    if chunk:
                        fh.write(chunk)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        _log_debug("APPLY_UPDATE 下载失败：%s" % str(exc)[:160])
        return {"ok": False, "error": "下载更新包失败（%s），可到官网手动下载安装" % str(exc)[:120]}
    # 2) 解压覆盖到插件目录（zip 里带一层 dongge_manju_image/ 顶层目录，统一剥掉）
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
            for field in ("generation_mode", "resolution", "ratio"):
                value = data.get(field)
                if value is not None and str(value).strip() != "":
                    next_params[field] = str(value).strip()
            count = data.get("count", data.get("n"))
            if count is not None and str(count).strip() != "":
                next_params["count"] = _clean_count(model or next_params.get("model"), count)
            next_params["n"] = next_params.get("count", 1)
            if data.get("retry_count") is not None:
                try:
                    next_params["retry_count"] = max(0, min(3, int(data.get("retry_count"))))
                except (TypeError, ValueError):
                    next_params["retry_count"] = 0
            if data.get("timeout") is not None:
                try:
                    next_params["timeout"] = int(data.get("timeout"))
                except (TypeError, ValueError):
                    next_params["timeout"] = 900
            favorites = data.get("favorite_models")
            if isinstance(favorites, list):
                cleaned = []
                for item in favorites:
                    name = str(item or "").strip()
                    if name and name not in cleaned:
                        cleaned.append(name)
                next_params["favorite_models"] = cleaned[:200]
            path = _save_local_config(next_params)
            _log_debug("SAVE_PARAMS path=%s key=%s base=%s model=%s count=%s"
                       % (path, _mask_secret(next_params.get("api_key")),
                          next_params.get("base_url"), next_params.get("model"),
                          next_params.get("count")))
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

        if action == "model_info":
            model = str(data.get("model") or "").strip()
            spec = _model_spec(model)
            params = _load_runtime_config()
            base_url = _get_valid_base_url(data.get("base_url") or data.get("api_base")
                                           or params.get("base_url"))
            meta = (_pricing_index(base_url) or {}).get(model) or {}
            return {"ok": True, "model": model, "info": _model_info_text(model),
                    "ratios": spec["ratios"] or list(IMAGE_RATIOS),
                    "resolutions": _resolution_options(model),
                    "refs": spec.get("refs") or 0, "n_max": spec.get("n_max") or 1,
                    "images": spec.get("refs") or 0, "videos": 0, "audios": 0,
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

        if action in ("download_images", "download_videos"):
            results = download_images_from_logs(task_ids=data.get("task_ids"), output_dir=data.get("output_dir"))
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

        if action == "check_update":
            return _check_update_impl()

        if action == "apply_update":
            return _apply_update_impl()

        return {"ok": False, "error": "未知动作：%s" % action}
    except Exception as exc:
        err = _user_facing_error(exc)
        _log_debug("ACTION %s 失败：%s" % (action, err))
        return {"ok": False, "error": err}


_ensure_dir(_LOG_DIR)
_cleanup_old_logs()
_init_db()
