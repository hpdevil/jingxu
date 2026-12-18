"""角色卡提示词唯一拼装入口（角色合同 §5，v0.14）。

正文唯一存放处：templates/角色卡/。本脚本只决定“取哪些段、按什么顺序”，不改写任何一段文字。
人物外观是项目数据，放在项目里的人物文件中（字段之间空一行，每段以“字段名：”开头）。

质感永远在第一位，且只在第一位：
- 文生图（三格、胸像）只读取固定写实段，后面紧跟固定“皮肤质感”段；
- 图生图三格放参考图句（规定质感与参考图一致，不叠加）；
- 质感加工（v0.11 起即“美型精修”，主角写实卡＋即梦 5.0Pro 图生图）：输出 references/美型精修系统提示词.md，
  交给能看图的模型，连同原卡和人物文件，按 v2 固定模板只填五个空，得到这个角色的精修词。

用法：
  python 角色卡拼装.py 三格       --人物 人物文件.md [--灯光 L0|L1|L2] [--目标 img-2.5|即梦] [--输出 文件]
  python 角色卡拼装.py 胸像       --人物 人物文件.md [--灯光 L0|L1|L2] [--目标 ...] [--输出 文件]
  python 角色卡拼装.py 三格图生图 --人物 人物文件.md [--目标 ...] [--输出 文件]
  python 角色卡拼装.py 质感加工   [--输出 文件]   # 输出精修系统提示词

灯光默认 L0 侧前柔光（身份底图用中性光）；细纹被勾重换 L1；要有真实光影的定妆照换 L2（2026-11-05 定）。
每次运行先按 templates/角色卡/正本锁.json 核对固定段哈希：正本被改而锁未经用户授权更新，直接拒绝拼装。
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

T = Path(__file__).resolve().parent.parent / "templates" / "角色卡"
即梦上限 = 1600  # 即梦 5.0／5.0Pro 服务端上限（2026-10-26 实测报错原文 limited len: 1600）

外观字段 = ["人物身份与当前状态", "审美设计", "身材与体态", "面部设计", "眼睛设计", "皮肤（本人特征）",
          "妆容与修容", "发型设计", "穿搭与配饰", "人物记忆点"]
胸像字段 = ["人物身份与当前状态", "审美设计", "面部设计", "眼睛设计", "皮肤（本人特征）", "妆容与修容", "发型设计"]
图生图字段 = ["人物身份与当前状态", "审美设计", "身材与体态", "穿搭与配饰", "人物记忆点"]
质感词 = re.compile(r"毛孔|纹理|肌理|绒毛|颗粒|光泽|高光|哑光|质感|8K|4K|超写实|超清")


LOCK = T / "正本锁.json"


def 核对正本锁():
    if not LOCK.exists():
        sys.exit("fixed_segment_lock_missing：缺 templates/角色卡/正本锁.json，不拼装。")
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    bad = []
    for rel, sha in lock["files"].items():
        path = T.parent.parent / rel
        if not path.exists() or hashlib.sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest() != sha:
            bad.append(rel)
    if bad:
        sys.exit(f"fixed_segment_unlocked_edit：固定段与正本锁不一致 {bad}；正本只能经用户授权后改，并用 tools/核对人物资产消费.py --relock 重锁。")


def 读(name):
    return (T / f"{name}.md").read_text(encoding="utf-8").strip()


def 校验排版():
    layout, execution = 读("排版"), 读("排版执行")
    retired = ("左格和中格不能出现第二张脸、头部", "后脑、头发、帽子和头饰完全不出现", "78%", "12%")
    if not layout or "中格有完整背面头部" not in execution or any(x in layout + execution for x in retired):
        sys.exit("character_sheet_layout_drift：固定段缺失或混入已撤销的禁头/高度规则；回流现行排版正本，不自动修词。")
    return layout, execution


def 读人物(path):
    fields = {}
    for blk in Path(path).read_text(encoding="utf-8").strip().split("\n\n"):
        blk = blk.strip()
        if blk:
            fields[blk.split("：", 1)[0]] = blk
    缺 = [k for k in 外观字段 + ["限制条件（本人）"] if k not in fields]
    if 缺:
        sys.exit(f"人物文件缺字段：{缺}")
    skin = fields["皮肤（本人特征）"].split("：", 1)[1]
    if 质感词.search(skin):
        sys.exit(f"皮肤（本人特征）只写肤色底调和本人特征，质感词只能出现在质感段：{质感词.findall(skin)}")
    return fields


def 限制(fields, 三格):
    s = fields["限制条件（本人）"].split("：", 1)[1] + 读("限制-通用") + (读("限制-三格") if 三格 else "")
    return "限制条件：" + s


def 拼(mode, 质感=None, 人物=None, 灯光="L0"):
    核对正本锁()
    if 质感 not in (None, "写实档"):
        sys.exit("skin_texture_words_in_card：旧质感分支已停用；出图统一用固定写实段，需要精修时使用“质感加工”。")
    灯 = 读({"L0": "灯光-L0侧前柔光", "L1": "灯光-L1正面柔光", "L2": "灯光-L2光影质感"}[灯光])
    if mode == "质感加工":
        return (T.parent.parent / "references" / "美型精修系统提示词.md").read_text(encoding="utf-8").strip()
    f = 读人物(人物)
    if mode in ("三格", "三格图生图"):
        校验排版()
    皮 = [读("皮肤质感")] if mode in ("三格", "胸像") else []
    if mode == "三格":
        parts = [读("质感-写实档")] + 皮 + ["排版：" + 读("排版"), 读("排版执行")] + [f[k] for k in 外观字段] + \
                [读("表情"), 灯, 读("景深-三格"), 读("拍摄与背景"), 限制(f, True)]
    elif mode == "胸像":
        parts = [读("质感-写实档")] + 皮 + [读("构图-胸像")] + [f[k] for k in 胸像字段] + \
                [读("表情"), 灯, 读("景深-胸像"), 限制(f, False)]
    elif mode == "三格图生图":
        parts = [读("参考图句-图生图"), "排版：" + 读("排版"), 读("排版执行")] + [f[k] for k in 图生图字段] + \
                [读("拍摄与背景"), 限制(f, True)]
    else:
        sys.exit(f"未知模式：{mode}")
    return "\n\n".join(parts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("模式", choices=["三格", "胸像", "三格图生图", "质感加工"])
    ap.add_argument("--质感", choices=["写实档"], help="兼容已有调用；省略时同样使用唯一写实质感。")
    ap.add_argument("--人物")
    ap.add_argument("--灯光", choices=["L0", "L1", "L2"], default="L0", help="默认 L0 柔光；L1 正面柔光；L2 光影定妆照")
    ap.add_argument("--目标", choices=["img-2.5", "即梦"], default="img-2.5")
    ap.add_argument("--输出")
    a = ap.parse_args()
    text = 拼(a.模式, a.质感, a.人物, a.灯光)
    if a.目标 == "即梦" and a.模式 != "质感加工":
        if len(text) > 即梦上限:
            sys.exit(f"即梦提示词 {len(text)} 字，超过上限 {即梦上限} 字")
    if a.输出:
        Path(a.输出).write_text(text + "\n", encoding="utf-8")
    print(text if not a.输出 else f"{a.输出}  {len(text)} 字")
