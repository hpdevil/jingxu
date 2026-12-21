"""生图、生视频。文本模型不动，这两路各自一条兼容接口。

生图：POST {base}/images/generations
生视频：POST {base}/video/generations（不通再换 /videos/generations、/videos）
异步任务用 GET 同一路径加任务号查询。文件落在 data/media/。
"""
from __future__ import annotations

import base64
import re
import sqlite3
import time
import uuid
from pathlib import Path

import httpx

from app.db import MEDIA, save_setting, setting

IMAGE_BATCH = 6
VIDEO_BATCH = 2
_DONE = {"succeeded", "success", "successful", "completed", "complete", "done", "finished"}
_FAIL = {"failed", "failure", "error", "cancelled", "canceled"}
_WAIT = {"queued", "queue", "pending", "processing", "running", "in_progress", "submitted", "starting"}


def _clean_base(value: str) -> str:
    return value.strip().rstrip("/")


def image_profile(conn: sqlite3.Connection) -> dict:
    return {
        "base_url": _clean_base(setting(conn, "image_base_url", "")),
        "api_key": setting(conn, "image_api_key", ""),
        "model": setting(conn, "image_model", ""),
        "size": setting(conn, "image_size", "1024x1024") or "1024x1024",
    }


def video_profile(conn: sqlite3.Connection) -> dict:
    return {
        "base_url": _clean_base(setting(conn, "video_base_url", "")),
        "api_key": setting(conn, "video_api_key", ""),
        "model": setting(conn, "video_model", ""),
        "duration": setting(conn, "video_duration", "5") or "5",
        "ratio": setting(conn, "video_ratio", "16:9") or "16:9",
    }


def public_media(conn: sqlite3.Connection) -> dict:
    image = image_profile(conn)
    video = video_profile(conn)
    return {
        "image": {
            "base_url": image["base_url"],
            "model": image["model"],
            "size": image["size"],
            "has_key": bool(image["api_key"]),
        },
        "video": {
            "base_url": video["base_url"],
            "model": video["model"],
            "duration": video["duration"],
            "ratio": video["ratio"],
            "has_key": bool(video["api_key"]),
        },
    }


def save_image_profile(conn: sqlite3.Connection, base_url: str, api_key: str, model: str, size: str) -> None:
    save_setting(conn, "image_base_url", _clean_base(base_url))
    if api_key.strip():
        save_setting(conn, "image_api_key", api_key.strip())
    save_setting(conn, "image_model", model.strip())
    save_setting(conn, "image_size", (size or "1024x1024").strip())
    conn.commit()


def save_video_profile(conn: sqlite3.Connection, base_url: str, api_key: str, model: str, duration: str, ratio: str) -> None:
    save_setting(conn, "video_base_url", _clean_base(base_url))
    if api_key.strip():
        save_setting(conn, "video_api_key", api_key.strip())
    save_setting(conn, "video_model", model.strip())
    save_setting(conn, "video_duration", (duration or "5").strip())
    save_setting(conn, "video_ratio", (ratio or "16:9").strip())
    conn.commit()


def test_channel(conn: sqlite3.Connection, channel: str) -> str:
    cfg = image_profile(conn) if channel == "image" else video_profile(conn)
    label = "生图" if channel == "image" else "生视频"
    if not cfg["base_url"] or not cfg["api_key"]:
        raise RuntimeError(f"先填写{label}的接口地址和密钥")
    url = cfg["base_url"] + "/models"
    try:
        response = httpx.get(url, headers={"Authorization": f"Bearer {cfg['api_key']}"}, timeout=20)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"接口连不上：{exc}") from exc
    if response.status_code >= 400:
        raise RuntimeError(f"接口返回 {response.status_code}：{response.text[:240]}")
    names = []
    for item in (response.json() or {}).get("data") or []:
        name = item.get("id") or item.get("name")
        if name:
            names.append(name)
    if not names:
        return "连通，但没有模型列表"
    return "连通，可用模型：" + "、".join(names[:8])


def split_units(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    parts = [part.strip() for part in re.split(r"\n\s*\n+", text) if part.strip()]
    if len(parts) <= 1:
        parts = [part.strip() for part in re.split(r"\n(?=(?:镜头|第\s*\d+|名称\s*[:：]|\d+[\.、]))", text) if part.strip()]
    return parts or [text]


def list_renders(conn: sqlite3.Connection, project_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, step, kind, created_at, substr(prompt, 1, 180) AS excerpt FROM renders WHERE project_id = ? ORDER BY id DESC",
        (project_id,),
    ).fetchall()
    return [{**dict(row), "url": f"/api/media/{row['id']}"} for row in rows]


def render_file(conn: sqlite3.Connection, render_id: int) -> Path:
    row = conn.execute("SELECT path FROM renders WHERE id = ?", (render_id,)).fetchone()
    if row is None:
        raise RuntimeError("文件不存在")
    path = (MEDIA / row["path"]).resolve()
    if not path.is_relative_to(MEDIA.resolve()) or not path.is_file():
        raise RuntimeError("文件不存在")
    return path


def discard_render(conn: sqlite3.Connection, render_id: int) -> None:
    """用户已把画面保存到自己的电脑后，删掉服务器上的副本。"""
    row = conn.execute("SELECT path FROM renders WHERE id = ?", (render_id,)).fetchone()
    if row is None:
        raise RuntimeError("文件不存在")
    path = (MEDIA / row["path"]).resolve()
    if path.is_relative_to(MEDIA.resolve()) and path.is_file():
        path.unlink()
    conn.execute("DELETE FROM renders WHERE id = ?", (render_id,))
    conn.commit()


def render_batch(conn: sqlite3.Connection, project_id: int, step: str, kind: str, text: str, tweak: dict | None = None) -> dict:
    units = split_units(text)
    if not units:
        raise RuntimeError("没有可生成的内容")
    limit = IMAGE_BATCH if kind == "image" else VIDEO_BATCH
    chosen = units[:limit]
    tweak = tweak or {}
    note = str(tweak.get("note") or "").strip()
    options = tweak.get("options") or {}
    made = []
    stopped = ""
    for index, prompt in enumerate(chosen, start=1):
        try:
            tuned = prompt + ("\n不要出现：" + note if note else "")
            if kind == "image":
                rel = _generate_image(conn, project_id, tuned, str(options.get("size") or ""))
            else:
                rel = _generate_video(
                    conn, project_id, tuned,
                    str(options.get("duration") or ""),
                    str(options.get("ratio") or ""),
                )
        except RuntimeError as exc:
            stopped = f"第 {index} 条失败：{exc}"
            break
        cur = conn.execute(
            "INSERT INTO renders(project_id, step, kind, prompt, path) VALUES(?, ?, ?, ?, ?)",
            (project_id, step, kind, prompt[:2000], rel),
        )
        conn.commit()
        made.append({"id": cur.lastrowid, "kind": kind, "url": f"/api/media/{cur.lastrowid}"})
    if not made and stopped:
        raise RuntimeError(stopped)
    return {
        "made": made,
        "count": len(made),
        "total": len(units),
        "limit": limit,
        "stopped": stopped,
    }


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def _post_json(url: str, api_key: str, payload: dict, timeout: float) -> httpx.Response:
    try:
        return httpx.post(url, headers=_headers(api_key), json=payload, timeout=timeout)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"接口连不上：{exc}") from exc


def _raise_http(response: httpx.Response) -> None:
    if response.status_code >= 400:
        raise RuntimeError(f"接口返回 {response.status_code}：{response.text[:300]}")


def _generate_image(conn: sqlite3.Connection, project_id: int, prompt: str, size: str = "") -> str:
    cfg = image_profile(conn)
    if size.strip():
        cfg["size"] = size.strip()
    if not cfg["base_url"] or not cfg["api_key"] or not cfg["model"]:
        raise RuntimeError("先在「设置」里填写生图的接口地址、密钥和模型名")
    base = cfg["base_url"]
    if "bigmodel.cn" in base:
        payload = {"model": cfg["model"], "prompt": prompt[:1000], "size": cfg["size"]}
        if cfg["model"] in {"cogview-4", "cogview-4-250304", "glm-image"}:
            payload["watermark_enabled"] = False
    elif "siliconflow" in base:
        payload = {"model": cfg["model"], "prompt": prompt[:2000], "image_size": cfg["size"], "batch_size": 1}
    elif "volces.com" in base or "volcengine.com" in base:
        payload = {
            "model": cfg["model"],
            "prompt": prompt[:2000],
            "size": cfg["size"] or "2K",
            "response_format": "url",
            "watermark": False,
        }
    else:
        payload = {
            "model": cfg["model"],
            "prompt": prompt[:2000],
            "n": 1,
            "size": cfg["size"],
            "response_format": "url",
        }
    response = _post_json(cfg["base_url"] + "/images/generations", cfg["api_key"], payload, 120)
    _raise_http(response)
    body = response.json()
    blob, ext = _take_image(cfg, body)
    return _write(project_id, blob, ext)


def _generate_video(conn: sqlite3.Connection, project_id: int, prompt: str, duration: str = "", ratio: str = "") -> str:
    cfg = video_profile(conn)
    if duration.strip():
        cfg["duration"] = duration.strip()
    if ratio.strip():
        cfg["ratio"] = ratio.strip()
    if not cfg["base_url"] or not cfg["api_key"] or not cfg["model"]:
        raise RuntimeError("先在「设置」里填写生视频的接口地址、密钥和模型名")
    base = cfg["base_url"]
    if "bigmodel.cn" in base:
        wide = cfg["ratio"] not in ("9:16", "3:4")
        payload = {
            "model": cfg["model"],
            "prompt": prompt[:512],
            "quality": "speed",
            "with_audio": False,
            "size": "1280x720" if wide else "720x1280",
            "fps": 30,
            "duration": int(cfg["duration"]) if str(cfg["duration"]).isdigit() else 5,
        }
        paths = ("/videos/generations",)
    else:
        payload = {
            "model": cfg["model"],
            "prompt": prompt[:4000],
            "seconds": str(cfg["duration"]),
            "duration": str(cfg["duration"]),
            "ratio": cfg["ratio"],
            "resolution": "720P",
            "n": 1,
        }
        paths = ("/video/generations", "/videos/generations", "/videos")
    response = None
    last = ""
    for path in paths:
        response = _post_json(cfg["base_url"] + path, cfg["api_key"], payload, 60)
        if response.status_code == 404:
            last = response.text[:200]
            continue
        break
    if response is None or response.status_code == 404:
        raise RuntimeError("生视频接口没有找到任务地址" + (f"：{last}" if last else ""))
    _raise_http(response)
    body = response.json()
    blob = _take_video(cfg, body)
    return _write(project_id, blob, ".mp4")


def _take_image(cfg: dict, body: dict) -> tuple[bytes, str]:
    found = _find_bytes_or_url(body, image=True)
    if found:
        return found
    task_id = _task_id(body)
    status = _status(body)
    if task_id and status not in _FAIL:
        body = _poll(cfg, task_id, ("/images/generations/{id}", "/async-result/{id}", "/tasks/{id}", "/images/{id}"), 3, 120)
        found = _find_bytes_or_url(body, image=True)
        if found:
            return found
    reason = _fail_reason(body)
    raise RuntimeError(reason or "生图没有返回图片")


def _take_video(cfg: dict, body: dict) -> bytes:
    found = _find_bytes_or_url(body, image=False)
    if found:
        return found[0]
    task_id = _task_id(body)
    if not task_id:
        raise RuntimeError(_fail_reason(body) or "生视频没有返回任务")
    body = _poll(cfg, task_id, ("/async-result/{id}", "/video/generations/{id}", "/tasks/{id}", "/videos/{id}"), 5, 240)
    found = _find_bytes_or_url(body, image=False)
    if found:
        return found[0]
    raise RuntimeError(_fail_reason(body) or "生视频没有返回成片")


def _poll(cfg: dict, task_id: str, paths: tuple[str, ...], interval: float, budget: float) -> dict:
    deadline = time.time() + budget
    last: dict = {}
    while time.time() < deadline:
        time.sleep(interval)
        response = None
        for path in paths:
            url = cfg["base_url"] + path.format(id=task_id)
            try:
                response = httpx.get(url, headers=_headers(cfg["api_key"]), timeout=30)
            except httpx.HTTPError:
                continue
            if response.status_code == 404:
                continue
            break
        if response is None or response.status_code == 404:
            continue
        if response.status_code >= 400:
            raise RuntimeError(f"查询任务失败 {response.status_code}：{response.text[:240]}")
        last = response.json()
        status = _status(last)
        if status in _FAIL:
            raise RuntimeError(_fail_reason(last) or "任务失败")
        if _has_ref(last) or status in _DONE:
            return last
    raise RuntimeError(f"任务还在排队，任务号 {task_id}")


def _task_id(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    containers = [data]
    for key in ("data", "result", "task"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("task_id", "taskId", "id", "job_id"):
            value = container.get(key)
            if isinstance(value, str) and value.strip() and not value.startswith("http"):
                return value.strip()
            if isinstance(value, int) and not isinstance(value, bool):
                return str(value)
    return ""


def _status(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    containers = [data]
    for key in ("data", "result", "task"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("status", "state", "task_status"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return ""


def _fail_reason(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    containers = [data]
    for key in ("data", "result", "task"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("error", "error_message", "fail_reason", "message"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
            if isinstance(value, dict):
                inner = value.get("message") or value.get("msg")
                if inner:
                    return str(inner)[:300]
    return ""


def _find_bytes_or_url(node, image: bool, depth: int = 0):
    if depth > 6 or node is None:
        return None
    if isinstance(node, str):
        return _decode_ref(node) if _looks_media(node) else None
    if isinstance(node, list):
        for item in node:
            found = _find_bytes_or_url(item, image, depth + 1)
            if found:
                return found
        return None
    if isinstance(node, dict):
        for key in ("b64_json", "base64"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                decoded = _decode_ref(value if value.startswith("data:") else "data:image/png;base64," + value)
                if decoded:
                    return decoded
        for key in ("url", "image_url", "video_url", "output_url", "download_url", "data", "images", "video_result", "result", "output"):
            found = _find_bytes_or_url(node.get(key), image, depth + 1)
            if found:
                return found
    return None


def _has_ref(node, depth: int = 0) -> bool:
    if depth > 6 or node is None:
        return False
    if isinstance(node, str):
        return _looks_media(node)
    if isinstance(node, list):
        return any(_has_ref(item, depth + 1) for item in node)
    if isinstance(node, dict):
        for key in ("b64_json", "base64"):
            value = node.get(key)
            if isinstance(value, str) and len(value) > 80:
                return True
        for key in ("url", "image_url", "video_url", "output_url", "download_url", "video_result"):
            if _has_ref(node.get(key), depth + 1):
                return True
    return False


def _looks_media(value: str) -> bool:
    text = value.strip()
    return text.startswith("http://") or text.startswith("https://") or text.startswith("data:")


def _decode_ref(value: str) -> tuple[bytes, str] | None:
    text = value.strip()
    if text.startswith("data:"):
        header, _, encoded = text.partition(",")
        try:
            blob = base64.b64decode(encoded)
        except ValueError:
            return None
        ext = ".mp4" if "video" in header else _sniff(blob)
        return blob, ext
    if text.startswith("http://") or text.startswith("https://"):
        try:
            response = httpx.get(text, timeout=60, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"结果下载失败：{exc}") from exc
        if response.status_code >= 400:
            raise RuntimeError(f"结果下载失败 {response.status_code}")
        blob = response.content
        kind = response.headers.get("content-type", "")
        if "video" in kind or text.lower().split("?")[0].endswith(".mp4"):
            return blob, ".mp4"
        return blob, _sniff(blob)
    try:
        blob = base64.b64decode(text)
    except ValueError:
        return None
    if len(blob) < 32:
        return None
    return blob, _sniff(blob)


def _sniff(blob: bytes) -> str:
    if blob.startswith(b"\x89PNG"):
        return ".png"
    if blob.startswith(b"\xff\xd8"):
        return ".jpg"
    if blob.startswith(b"RIFF") and b"WEBP" in blob[:16]:
        return ".webp"
    if b"ftyp" in blob[:16]:
        return ".mp4"
    return ".png"


def _write(project_id: int, blob: bytes, ext: str) -> str:
    folder = MEDIA / str(project_id)
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    (folder / name).write_bytes(blob)
    return f"{project_id}/{name}"
