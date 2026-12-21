"""镜序本地服务：作品、一个文本模型、客户上传的技能包。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.db import connect
from app.llm import chat, public_profile, save_profile, test_connection
from app.prefs import load_prefs, save_pref, tune_hint
from app.media import (
    discard_render, list_renders, public_media, render_batch, render_file,
    save_image_profile, save_video_profile, test_channel,
)
from app.skills import (
    LEGACY, PIPELINE, SCRIPT_STEPS, STEPS,
    bind_skill, delete_skill, import_upload, list_skills, prompt_for, wrap_run,
)

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"

app = FastAPI(title="云识澄弈")
app.mount("/assets", StaticFiles(directory=FRONTEND), name="assets")


def _db() -> sqlite3.Connection:
    return connect()


class ProjectIn(BaseModel):
    name: str
    source: str = ""


class ProjectPatch(BaseModel):
    name: str | None = None
    source: str | None = None


class SettingsIn(BaseModel):
    channel: str = "text"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    size: str = ""
    duration: str = ""
    ratio: str = ""


class TestIn(BaseModel):
    channel: str = "text"


class RenderIn(BaseModel):
    step: str
    prompt: str | None = None


class PrefIn(BaseModel):
    step: str
    note: str = ""
    options: dict = {}


class RunIn(BaseModel):
    step: str
    material: str | None = None


class BindIn(BaseModel):
    step: str = ""


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


@app.get("/api/steps")
def steps():
    return STEPS


@app.get("/api/pipeline")
def pipeline():
    return PIPELINE


@app.get("/api/settings")
def get_settings():
    with _db() as conn:
        data = {"text": public_profile(conn)}
        data.update(public_media(conn))
        return data


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    with _db() as conn:
        if body.channel == "image":
            save_image_profile(conn, body.base_url, body.api_key, body.model, body.size)
        elif body.channel == "video":
            save_video_profile(conn, body.base_url, body.api_key, body.model, body.duration, body.ratio)
        else:
            save_profile(conn, body.base_url, body.api_key, body.model)
        data = {"text": public_profile(conn)}
        data.update(public_media(conn))
        return data


@app.post("/api/settings/test")
def post_test(body: TestIn):
    with _db() as conn:
        try:
            if body.channel in ("image", "video"):
                message = test_channel(conn, body.channel)
            else:
                message = test_connection(conn)
            return {"ok": True, "message": message}
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc


def _project_progress(art_steps: set[str], render_steps: set[str]) -> tuple[int, int]:
    done = 0
    for node in PIPELINE:
        if node["kind"] in ("image", "video"):
            ready = node["id"] in render_steps
        else:
            aliases = set(LEGACY.get(node["id"], (node["id"],)))
            ready = bool(art_steps & aliases)
        if ready:
            done += 1
    return done, len(PIPELINE)


@app.get("/api/projects")
def get_projects():
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, name, updated_at, length(source) AS chars, substr(source, 1, 240) AS excerpt FROM projects ORDER BY updated_at DESC"
        ).fetchall()
        arts = conn.execute("SELECT DISTINCT project_id, step FROM artifacts").fetchall()
        pics = conn.execute("SELECT DISTINCT project_id, step FROM renders").fetchall()
    art_map: dict[int, set[str]] = {}
    render_map: dict[int, set[str]] = {}
    for row in arts:
        art_map.setdefault(row["project_id"], set()).add(row["step"])
    for row in pics:
        render_map.setdefault(row["project_id"], set()).add(row["step"])
    out = []
    for row in rows:
        item = dict(row)
        done, total = _project_progress(art_map.get(item["id"], set()), render_map.get(item["id"], set()))
        item["done"] = done
        item["total"] = total
        out.append(item)
    return out


@app.post("/api/projects")
def post_project(body: ProjectIn):
    name = body.name.strip() or "未命名"
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO projects(name, source) VALUES(?, ?)",
            (name, body.source),
        )
        conn.commit()
        return {"id": cur.lastrowid, "name": name}


@app.get("/api/projects/{project_id}")
def get_project(project_id: int):
    with _db() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "作品不存在")
        arts = conn.execute(
            "SELECT id, step, content, created_at FROM artifacts WHERE project_id = ? ORDER BY id DESC",
            (project_id,),
        ).fetchall()
        return {
            **dict(row),
            "artifacts": [dict(item) for item in arts],
            "renders": list_renders(conn, project_id),
            "prefs": load_prefs(conn, project_id),
        }


@app.patch("/api/projects/{project_id}")
def patch_project(project_id: int, body: ProjectPatch):
    with _db() as conn:
        row = conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "作品不存在")
        if body.name is not None:
            conn.execute("UPDATE projects SET name = ?, updated_at = datetime('now') WHERE id = ?", (body.name.strip() or "未命名", project_id))
        if body.source is not None:
            conn.execute("UPDATE projects SET source = ?, updated_at = datetime('now') WHERE id = ?", (body.source, project_id))
        conn.commit()
        return {"ok": True}


@app.delete("/api/projects/{project_id}")
def remove_project(project_id: int):
    with _db() as conn:
        conn.execute("DELETE FROM renders WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM node_prefs WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.commit()
        return {"ok": True}


def _node_text(conn: sqlite3.Connection, project_id: int, node_id: str) -> str:
    ids = LEGACY.get(node_id, (node_id,))
    marks = ",".join("?" * len(ids))
    row = conn.execute(
        f"SELECT content FROM artifacts WHERE project_id = ? AND step IN ({marks}) ORDER BY id DESC LIMIT 1",
        (project_id, *ids),
    ).fetchone()
    return ((row["content"] if row else "") or "").strip()


def _pipeline_material(conn: sqlite3.Connection, project: sqlite3.Row, node: dict) -> str:
    chunks = []
    labels = {item["id"]: item["name"] for item in PIPELINE}
    for src in node["takes"]:
        if src == "source":
            text = (project["source"] or "").strip()
            label = "原文"
        else:
            text = _node_text(conn, project["id"], src)
            label = labels.get(src, src)
        if text:
            chunks.append(f"【{label}】\n{text}")
    return "\n\n".join(chunks).strip()


def _newest(conn: sqlite3.Connection, project_id: int, steps: tuple[str, ...]) -> str:
    marks = ",".join("?" * len(steps))
    row = conn.execute(
        f"SELECT content FROM artifacts WHERE project_id = ? AND step IN ({marks}) ORDER BY id DESC LIMIT 1",
        (project_id, *steps),
    ).fetchone()
    return (row["content"] if row else "") or ""


class ArtifactPatch(BaseModel):
    content: str


@app.patch("/api/artifacts/{artifact_id}")
def patch_artifact(artifact_id: int, body: ArtifactPatch):
    with _db() as conn:
        row = conn.execute("SELECT id FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "结果不存在")
        conn.execute("UPDATE artifacts SET content = ? WHERE id = ?", (body.content, artifact_id))
        conn.commit()
        return {"ok": True}


@app.post("/api/projects/{project_id}/run")
def run_step(project_id: int, body: RunIn):
    node = next((item for item in PIPELINE if item["id"] == body.step), None)
    spec = next((item for item in STEPS if item["id"] == body.step), None)
    if node is None and spec is None:
        raise HTTPException(400, "没有这个步骤")
    with _db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            raise HTTPException(404, "作品不存在")
        if node is not None:
            if node["kind"] not in ("text", "asset"):
                raise HTTPException(400, f"「{node['name']}」要另接{'图像' if node['kind'] == 'image' else '视频'}模型，这一版先把前面的文字节点做完")
            material = _pipeline_material(conn, project, node)
            missing = "先完成上一个节点" if "source" not in node["takes"] else "先贴上原文"
            skill_id = node["skill"]
        else:
            given = (body.material or "").strip()
            if spec["input"] == "source":
                material = project["source"].strip()
                missing = "先贴上原文"
            elif given:
                material = given
                missing = ""
            elif spec["input"] == "storyboard":
                material = _newest(conn, project_id, ("storyboard", "script_board")).strip() or _newest(conn, project_id, SCRIPT_STEPS).strip()
                missing = "还没有分镜或剧本"
            else:
                material = _newest(conn, project_id, SCRIPT_STEPS + ("novel_script",)).strip()
                missing = "还没有剧本，先从原文改一版"
            skill_id = body.step
        if not material:
            raise HTTPException(400, missing)
        prefs = load_prefs(conn, project_id)
        pref = prefs.get(body.step) or {}
        extra = tune_hint(body.step, pref.get("note", ""), pref.get("options"))
        if extra:
            material = material + "\n\n" + extra
        picked = str((pref.get("options") or {}).get("skill") or "")
        if body.step == "infer" and not picked:
            picked = str(((prefs.get("video") or {}).get("options") or {}).get("skill") or "")
        system, source_name = prompt_for(conn, skill_id, picked)
        node_name = node["name"] if node is not None else spec["name"]
        system, material = wrap_run(body.step, system, material, node_name)
        try:
            text = chat(conn, system, material)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not text:
            raise HTTPException(400, "模型没有返回内容")
        cur = conn.execute(
            "INSERT INTO artifacts(project_id, step, content) VALUES(?, ?, ?)",
            (project_id, body.step, text),
        )
        conn.execute("UPDATE projects SET updated_at = datetime('now') WHERE id = ?", (project_id,))
        conn.commit()
        return {"id": cur.lastrowid, "step": body.step, "content": text, "prompt_from": source_name}


_RENDER_FROM = {
    "image": "shot_prompt",
    "video": "infer",
    "character_asset": "character_asset",
    "scene_asset": "scene_asset",
    "prop_asset": "prop_asset",
}


@app.post("/api/projects/{project_id}/render")
def post_render(project_id: int, body: RenderIn):
    source_step = _RENDER_FROM.get(body.step)
    if source_step is None:
        raise HTTPException(400, "这一步不能出图或出视频")
    kind = "video" if body.step == "video" else "image"
    with _db() as conn:
        project = conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            raise HTTPException(404, "作品不存在")
        text = (body.prompt or "").strip() if body.step.endswith("_asset") else ""
        if not text:
            text = _node_text(conn, project_id, source_step)
        if not text:
            missing = "先提取资产" if body.step.endswith("_asset") else ("先完成推理" if kind == "video" else "先完成分镜提示词")
            raise HTTPException(400, missing)
        pref = load_prefs(conn, project_id).get(body.step) or {}
        try:
            result = render_batch(conn, project_id, body.step, kind, text, pref)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        conn.execute("UPDATE projects SET updated_at = datetime('now') WHERE id = ?", (project_id,))
        conn.commit()
        return result


@app.put("/api/projects/{project_id}/prefs")
def put_prefs(project_id: int, body: PrefIn):
    step = body.step.strip()
    if not step or len(step) > 40:
        raise HTTPException(400, "没有这个节点")
    with _db() as conn:
        row = conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "作品不存在")
        return save_pref(conn, project_id, step, body.note, body.options)


@app.get("/api/media/{render_id}")
def get_media(render_id: int):
    with _db() as conn:
        try:
            path = render_file(conn, render_id)
        except RuntimeError as exc:
            raise HTTPException(404, str(exc)) from exc
    return FileResponse(path)


@app.delete("/api/media/{render_id}")
def remove_media(render_id: int):
    with _db() as conn:
        try:
            discard_render(conn, render_id)
        except RuntimeError as exc:
            raise HTTPException(404, str(exc)) from exc
    return {"ok": True}


@app.get("/api/skills")
def get_skills():
    with _db() as conn:
        return list_skills(conn)


@app.post("/api/skills")
async def post_skill(file: UploadFile = File(...)):
    blob = await file.read()
    if len(blob) > 30_000_000:
        raise HTTPException(400, "文件超过 30MB")
    with _db() as conn:
        try:
            return import_upload(conn, file.filename or "untitled", blob)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except zipfile_error() as exc:
            raise HTTPException(400, f"压缩包打不开：{exc}") from exc


def zipfile_error():
    import zipfile
    return zipfile.BadZipFile


@app.patch("/api/skills/{skill_id}")
def patch_skill(skill_id: int, body: BindIn):
    with _db() as conn:
        try:
            return bind_skill(conn, skill_id, body.step)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc


@app.delete("/api/skills/{skill_id}")
def remove_skill(skill_id: int):
    with _db() as conn:
        delete_skill(conn, skill_id)
        return {"ok": True}
