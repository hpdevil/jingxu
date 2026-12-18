"""客户发来的技能包：上传后按文件名挂到对应步骤，正文当作系统提示词。"""
from __future__ import annotations

import io
import re
import sqlite3
import zipfile
from pathlib import Path

from app.db import SKILL_DIR

STEPS = [
    {"id": "screenplay", "name": "改成剧本", "input": "source", "group": "from_source", "keys": ("改文", "剧本模式", "改成剧本")},
    {"id": "geek", "name": "素人转剧本", "input": "source", "group": "from_source", "keys": ("素人", "极客")},
    {"id": "pov", "name": "第一人称改编", "input": "script", "group": "from_result", "keys": ("第一人称",)},
    {"id": "expand", "name": "扩稿", "input": "script", "group": "from_result", "keys": ("扩稿",)},
    {"id": "economy", "name": "省钱写作", "input": "script", "group": "from_result", "keys": ("省钱",)},
    {"id": "character", "name": "人物", "input": "script", "group": "from_result", "keys": ("人物", "角色")},
    {"id": "scene", "name": "场景", "input": "script", "group": "from_result", "keys": ("场景",)},
    {"id": "prop", "name": "道具", "input": "script", "group": "from_result", "keys": ("道具",)},
    {"id": "storyboard", "name": "分镜", "input": "script", "group": "from_result", "keys": ("分镜", "15s", "15S")},
    {"id": "music", "name": "配乐", "input": "storyboard", "group": "from_result", "keys": ("配乐",)},
    {"id": "subtitle", "name": "核对字幕", "input": "storyboard", "group": "from_result", "keys": ("字幕", "核对")},
    {"id": "infer", "name": "视频推理", "input": "storyboard", "group": "from_result", "keys": ("天枢", "视频提示词")},
    {"id": "style", "name": "画风", "input": "script", "group": "from_result", "keys": ("3d", "国漫", "画风", "字字")},
]

# 剧本类结果可以互相接着加工，不要求上一步必须叫「改成剧本」。
SCRIPT_STEPS = ("screenplay", "geek", "pov", "expand", "economy")

# 出图、视频、画风先收下来，今天的文本步骤还不会调用它们。
HOLD = [
    ("image", ("dongge_manju_image", "出图")),
    ("video", ("dongge_manju_video", "天枢", "视频提示词")),
    ("style", ("3d", "国漫", "画风", "字字")),
    ("meta", ("省钱", "核对字幕")),
]

BUILTIN = {
    "screenplay": "把用户给的小说或原文改成可拍摄的短剧剧本。保留人物、事件和顺序。用场景标题、动作和对白来写。不要解释你的做法。",
    "geek": "把素人小说改成节奏明确的短剧剧本。对白短，场景少，每场只推进一件事。不要解释你的做法。",
    "pov": "把下面的剧本改成第一人称叙述，事件和人物关系保持不变。不要解释你的做法。",
    "expand": "把下面的稿子扩写得更完整：补动作、环境和必要对白，不改已有情节。不要解释你的做法。",
    "economy": "用更短的篇幅改写下面的稿子。留下情节和关键对白，删掉重复描写。不要解释你的做法。",
    "character": "从剧本里抽出人物。每个人一段：姓名、身份、年龄感、外形、性格、关系。不要写分镜。",
    "scene": "从剧本里抽出场景。每个场景一段：名称、时间、空间结构、光线、质感、固定陈设。",
    "prop": "从剧本里抽出反复出现或有情节作用的道具。每个道具一段：名称、外形、材质、谁在用、作用。",
    "storyboard": "把剧本拆成约 15 秒一段的分镜。每段写：景别、画面、人物动作、对白、运镜。按顺序编号。",
    "music": "按分镜给出配乐建议。每段写：情绪、乐器、节奏、是否有人声。不要写歌词长文。",
    "subtitle": "核对下面文本里的对白，整理成字幕行。每行一句，标出明显的错字和听不清的地方。",
    "shot_prompt": "根据分镜，并参考角色和场景，为每个镜头写可直接出图的提示词。每条包含：镜头号、画面主体、角色外观、场景、光线、构图。不要解释。",
    "infer": "根据分镜提示词、角色和场景，写成可直接交给视频模型的提示词。每条包含时长、画面、动作、对白、运镜。不要解释。",
}

# 作品页上的固定生产线。顺序按漫剧制作习惯，不对着按钮堆功能。
PIPELINE = [
    {"id": "novel_script", "name": "小说转剧本", "skill": "screenplay", "takes": ["source"], "kind": "text", "blurb": "把原文改成可拍的剧本"},
    {"id": "script_board", "name": "剧本转分镜", "skill": "storyboard", "takes": ["novel_script"], "kind": "text", "blurb": "按大约 15 秒一段拆成镜头"},
    {"id": "character", "name": "角色", "skill": "character", "takes": ["novel_script"], "kind": "text", "blurb": "从剧本抽出人物"},
    {"id": "scene", "name": "场景", "skill": "scene", "takes": ["novel_script"], "kind": "text", "blurb": "从剧本抽出场景"},
    {"id": "character_asset", "name": "角色提取资产(生图)", "skill": "character", "takes": ["character", "script_board"], "kind": "asset", "blurb": "收成角色资产，再用生图接口出参考图"},
    {"id": "scene_asset", "name": "场景提取资产(生图)", "skill": "scene", "takes": ["scene", "script_board"], "kind": "asset", "blurb": "收成场景资产，再用生图接口出参考图"},
    {"id": "prop_asset", "name": "道具提取资产(生图)", "skill": "prop", "takes": ["novel_script", "script_board"], "kind": "asset", "blurb": "抽出道具资产，再用生图接口出参考图"},
    {"id": "shot_prompt", "name": "分镜提示词", "skill": "shot_prompt", "takes": ["script_board", "character_asset", "scene_asset", "prop_asset", "character", "scene"], "kind": "text", "blurb": "按资产和分镜写成可出图的提示词"},
    {"id": "image", "name": "生图", "skill": "", "takes": ["shot_prompt", "character_asset", "scene_asset", "prop_asset"], "kind": "image", "blurb": "按提示词出分镜图"},
    {"id": "infer", "name": "推理", "skill": "infer", "takes": ["shot_prompt", "script_board", "character_asset", "scene_asset", "prop_asset"], "kind": "text", "blurb": "写成可生视频的提示词"},
    {"id": "video", "name": "生视频", "skill": "", "takes": ["infer"], "kind": "video", "blurb": "按推理结果出视频"},
]

LEGACY = {
    "novel_script": ("novel_script", "screenplay"),
    "script_board": ("script_board", "storyboard"),
}

_TEXT_EXT = {".md", ".txt", ".html", ".htm"}
_MAX_UNCOMPRESSED = 20_000_000
_MAX_FILES = 400


def guess_step(name: str) -> tuple[str, str]:
    folded = name.lower()
    for step in STEPS:
        if any(key.lower() in folded for key in step["keys"]):
            return step["id"], "prompt"
    for kind, keys in HOLD:
        if any(key.lower() in folded for key in keys):
            if kind == "video":
                return "infer", "prompt"
            if kind == "style":
                return "style", "prompt"
            return "", kind
    return "", "prompt"


def _html_text(raw: str) -> str:
    raw = re.sub(r"(?is)<script[\s\S]*?</script>", " ", raw)
    raw = re.sub(r"(?is)<style[\s\S]*?</style>", " ", raw)
    raw = re.sub(r"(?is)<[^>]+>", " ", raw)
    return re.sub(r"\s+", "\n", raw).strip()


def _score_name(name: str) -> int:
    folded = name.lower()
    if folded.endswith("skill.md"):
        return 0
    if "prompt" in folded or "提示" in name:
        return 1
    if folded.endswith(".md"):
        return 2
    if folded.endswith(".txt"):
        return 3
    return 4


def _texts_from_tree(root: Path) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _TEXT_EXT:
            continue
        if path.stat().st_size > 2_000_000:
            continue
        raw = path.read_text(encoding="utf-8", errors="ignore").strip()
        if path.suffix.lower() in {".html", ".htm"}:
            raw = _html_text(raw)
        if raw:
            found.append((path.relative_to(root).as_posix(), raw[:200000]))
    found.sort(key=lambda item: (_score_name(item[0]), -len(item[1])))
    return found


def assemble_prompt(texts: list[tuple[str, str]]) -> tuple[str, str]:
    """技能包以 SKILL.md 为入口，再带上 references，避免只剩一句目录说明。"""
    if not texts:
        return "", "没有找到可当提示词的文本"
    skill = next((item for item in texts if Path(item[0]).name.upper() == "SKILL.MD"), None)
    refs = [item for item in texts if "/references/" in f"/{item[0]}"]
    parts: list[str] = []
    used: set[str] = set()
    if skill:
        parts.append(skill[1])
        used.add(skill[0])
    for rel, body in refs:
        if rel in used:
            continue
        parts.append(f"\n\n# 参考 {Path(rel).name}\n\n{body}")
        used.add(rel)
    if not parts:
        parts.append(texts[0][1])
        used.add(texts[0][0])
    blob = "".join(parts)[:120000]
    names = "、".join(Path(name).name for name in list(used)[:6])
    return blob, f"采用 {names}，共 {len(blob)} 字"


def _safe_extract_tar(blob: bytes, dest: Path) -> None:
    import tarfile

    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        archive.extractall(dest, filter="data")


def _safe_extract(blob: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    count = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for info in archive.infolist():
            count += 1
            if count > _MAX_FILES:
                raise RuntimeError("压缩包文件太多")
            name = info.filename
            if name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError("压缩包路径不合法")
            total += info.file_size
            if total > _MAX_UNCOMPRESSED:
                raise RuntimeError("压缩包解压后过大")
        archive.extractall(dest)


def import_upload(conn: sqlite3.Connection, filename: str, blob: bytes) -> dict:
    step, kind = guess_step(filename)
    folder = SKILL_DIR / f"{conn.execute('SELECT COALESCE(MAX(id),0)+1 FROM skills').fetchone()[0]}"
    note = ""
    prompt = ""
    suffix = Path(filename).suffix.lower()
    if suffix == ".zip":
        try:
            _safe_extract(blob, folder)
        except zipfile.BadZipFile:
            _safe_extract_tar(blob, folder)
        texts = _texts_from_tree(folder)
        if texts:
            prompt, note = assemble_prompt(texts)
        else:
            files = [p.name for p in folder.rglob("*") if p.is_file()][:12]
            kind = "code" if any(name.endswith((".py", ".js", ".json")) for name in files) else kind
            note = "没有找到可当提示词的文本：" + "、".join(files)
    elif suffix == ".rar":
        folder.mkdir(parents=True, exist_ok=True)
        (folder / Path(filename).name).write_bytes(blob)
        kind = "style" if kind == "prompt" else kind
        note = "rar 先原样收存，当前环境解不开"
    elif suffix in _TEXT_EXT:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / Path(filename).name
        target.write_bytes(blob)
        raw = blob.decode("utf-8", errors="ignore")
        prompt = _html_text(raw) if suffix in {".html", ".htm"} else raw.strip()
        note = f"{len(prompt)} 字"
    else:
        raise RuntimeError("只接收 zip、rar、txt、md、html")

    cur = conn.execute(
        "INSERT INTO skills(filename, step, kind, prompt, note) VALUES(?, ?, ?, ?, ?)",
        (filename, step, kind, prompt, note),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM skills WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _skill_dict(row)


def list_skills(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM skills ORDER BY id DESC").fetchall()
    return [_skill_dict(row) for row in rows]


def bind_skill(conn: sqlite3.Connection, skill_id: int, step: str) -> dict:
    allowed = {item["id"] for item in STEPS} | {""}
    if step not in allowed:
        raise RuntimeError("没有这个步骤")
    conn.execute("UPDATE skills SET step = ? WHERE id = ?", (step, skill_id))
    conn.commit()
    row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
    if row is None:
        raise RuntimeError("技能不存在")
    return _skill_dict(row)


def delete_skill(conn: sqlite3.Connection, skill_id: int) -> None:
    conn.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
    conn.commit()


_DELIVER = """【云识澄弈·交付优先】
上面的技能决定成品的标准和写法。怎么交稿以这里为准，和技能正文冲突时听这里：
1. 这一次回复就是成品。不要写过程，不要提问，不要说“请确认”“无法写入”“复制保存”。
2. 不要出现文件路径、盘符、脚本或命令。技能里的本地目录和脚本在这里不存在，按技能规则把成品直接写出来。
3. 技能要求先问的参数，用技能自己的默认值做完。默认值最多在第一行用一句话写明。"""

_ASSET = """这一步的正文会按空行切开，每一块单独拿去生图。
每个资产单独一块，块与块之间空一行。每块第一行写名称，后面是可直接生图的提示词：主体、外观、材质、构图、背景。
不要写设计过程、核对清单、脚本和路径。不出图的路人或一次性物品不要单独成块。"""


def wrap_run(step: str, skill_prompt: str, material: str, node_name: str) -> tuple[str, str]:
    """技能包按本地助手来写。这里改成一次对话必须交成品。"""
    system = (skill_prompt or "").rstrip() + "\n\n" + _DELIVER
    if step.endswith("_asset"):
        system += "\n" + _ASSET
    user = f"请完成「{node_name}」。下面是这一步的材料，直接交成品。\n\n{material}"
    return system, user


def prompt_for(conn: sqlite3.Connection, step: str, picked: str = "") -> tuple[str, str]:
    chosen = str(picked or "").strip()
    if chosen.isdigit():
        row = conn.execute(
            "SELECT filename, prompt FROM skills WHERE id = ? AND prompt != ''",
            (int(chosen),),
        ).fetchone()
        if row:
            return row["prompt"], row["filename"]
    if step == "infer":
        row = conn.execute(
            "SELECT filename, prompt FROM skills WHERE filename LIKE '%天枢%' AND prompt != '' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            return row["prompt"], row["filename"]
    row = conn.execute(
        "SELECT filename, prompt FROM skills WHERE step = ? AND prompt != '' ORDER BY id DESC LIMIT 1",
        (step,),
    ).fetchone()
    if row:
        return row["prompt"], row["filename"]
    return BUILTIN.get(step) or BUILTIN["screenplay"], "内置"


def _skill_dict(row: sqlite3.Row) -> dict:
    names = {item["id"]: item["name"] for item in STEPS}
    return {
        "id": row["id"],
        "filename": row["filename"],
        "step": row["step"],
        "step_name": names.get(row["step"], ""),
        "kind": row["kind"],
        "chars": len(row["prompt"] or ""),
        "note": row["note"],
    }
