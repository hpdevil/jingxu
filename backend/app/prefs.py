"""每个节点上的补充要求和旋钮。留空时不改原来的提示。"""
from __future__ import annotations

import json
import sqlite3

_SCOPE = {
    "主要": "只保留对情节有用的主要项，路人和空镜可以不写。",
    "全部": "连群演、一次性出场和背景陈设也写上。",
}
_ASSET_STEPS = {"character", "scene", "character_asset", "scene_asset", "prop_asset"}


def load_prefs(conn: sqlite3.Connection, project_id: int) -> dict:
    rows = conn.execute(
        "SELECT step, note, options FROM node_prefs WHERE project_id = ?",
        (project_id,),
    ).fetchall()
    found = {}
    for row in rows:
        try:
            options = json.loads(row["options"] or "{}")
        except json.JSONDecodeError:
            options = {}
        if not isinstance(options, dict):
            options = {}
        found[row["step"]] = {"note": row["note"] or "", "options": options}
    return found


def save_pref(conn: sqlite3.Connection, project_id: int, step: str, note: str, options: dict) -> dict:
    clean = {str(key): str(value) for key, value in (options or {}).items() if value}
    conn.execute(
        "INSERT INTO node_prefs(project_id, step, note, options) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(project_id, step) DO UPDATE SET note = excluded.note, options = excluded.options",
        (project_id, step, (note or "").strip(), json.dumps(clean, ensure_ascii=False)),
    )
    conn.commit()
    return {"note": (note or "").strip(), "options": clean}


def tune_hint(step: str, note: str, options: dict | None) -> str:
    lines = []
    text = (note or "").strip()
    if text:
        lines.append("补充要求：" + text)
    chosen = options or {}
    if step == "novel_script":
        if chosen.get("density") == "疏":
            lines.append("场次疏一些，能合并的场景合并。")
        elif chosen.get("density") == "密":
            lines.append("场次密一些，每场只推进一件事。")
    elif step == "script_board" and chosen.get("seconds") in {"10", "15", "20"}:
        lines.append(f"每段大约 {chosen['seconds']} 秒。")
    elif step in _ASSET_STEPS and chosen.get("scope") in _SCOPE:
        lines.append(_SCOPE[chosen["scope"]])
    elif step == "shot_prompt" and chosen.get("ratio"):
        lines.append(f"画幅用 {chosen['ratio']}。")
    elif step == "infer":
        if chosen.get("ratio"):
            lines.append(f"画幅用 {chosen['ratio']}。")
        if chosen.get("duration") in {"5", "10", "15"}:
            lines.append(f"每段大约 {chosen['duration']} 秒。")
    elif step == "image" and chosen.get("size"):
        lines.append(f"出图尺寸 {chosen['size']}。")
    elif step == "video":
        if chosen.get("duration"):
            lines.append(f"视频时长 {chosen['duration']} 秒。")
        if chosen.get("ratio"):
            lines.append(f"画幅 {chosen['ratio']}。")
    lines.extend(_optional_lines(step, chosen))
    if not lines:
        return ""
    return "【本步微调】\n" + "\n".join(lines)


_OPTIONAL = {
    "novel_script": {
        "mode": {
            "pov": "按第一人称来改。",
            "geek": "按极客短剧来改：只写拍得到的，时长服从剧情。",
            "expand": "在原文剧情上扩写，章末留钩子。",
        },
        "system": {
            "imp": "原文系统收成只有主角看得见的金手指小人。",
            "keep": "保留原文的系统形态。",
        },
        "serial": {"episode": "按集分开写，不要合成一篇连续长篇。"},
    },
    "script_board": {
        "music": {"yes": "分镜后面附一段配乐建议，以纯音乐为主。"},
    },
    "character": {
        "card": {
            "bust": "主要角色出三格，次要角色出胸像。",
            "full": "要出卡的角色一律用三格。",
        },
        "look": {"costume": "有换装的角色连换装版本一起写。"},
    },
    "character_asset": {
        "card": {"bust": "参考图用胸像，不要三格全身。"},
    },
    "scene": {
        "method": {"lock": "先锁空间结构，再写光线。"},
        "grade": {
            "main": "每个场景只出一张主图。",
            "angles": "主图之外，把会用到的机位图也写上。",
        },
    },
    "scene_asset": {
        "method": {"lock": "先锁空间结构，再写光线。"},
    },
    "prop_asset": {
        "medium": {
            "live": "大风格用真人实拍。",
            "anime": "大风格用二维动画。",
            "render": "大风格用三渲二。",
        },
    },
    "shot_prompt": {
        "dialogue": {
            "lock": "对白逐字照抄上游，不要改词。",
            "loose": "对白可以按镜头改写。",
        },
    },
    "infer": {
        "style": {
            "guoman": "视觉风格用顶级 3D 国漫。",
            "live": "视觉风格用真人实拍。",
            "anime": "视觉风格用二维动画。",
        },
        "notes": {"yes": "除了可直接生视频的提示词，再附一份导演笔记。"},
    },
}


def _optional_lines(step: str, chosen: dict) -> list[str]:
    table = _OPTIONAL.get(step) or {}
    lines = []
    for key, wording in table.items():
        line = wording.get(str(chosen.get(key) or ""))
        if line:
            lines.append(line)
    return lines
