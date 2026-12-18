"""人物文件自查：按 references/人物写法标准.md §五 查能机器查的部分。

用法：python -X utf8 自查.py 人物文件.md [更多文件 ...]
全部通过时打印“通过”，退出码 0；有问题逐条列出，退出码 1。
审美、像不像她、好不好看这些机器查不了，仍要人看图判。
"""
import re
import sys
from pathlib import Path

字段 = ["人物身份与当前状态", "审美设计", "身材与体态", "面部设计", "眼睛设计", "皮肤（本人特征）",
      "妆容与修容", "发型设计", "穿搭与配饰", "人物记忆点", "限制条件（本人）"]

# 换谁都能用的美词和风格名（标准 §4.2、§4.5、§4.6、§4.8）
美词 = ["绝美", "绝色", "绝世", "漂亮", "精致", "完美", "高级感", "骨相高级", "美女", "颜值", "惊艳", "唯美", "仙气", "气质出众"]
风格名 = ["韩系", "日系", "港风", "欧美风", "网红妆", "古风妆", "淡妆", "浓妆", "飘逸", "大波浪", "古风发髻", "时尚", "华丽", "华服",
       "高级感穿搭", "职业装", "lookbook", "电商", "高定"]
脸部套词 = ["大眼睛", "高鼻梁", "尖下巴", "樱桃小嘴", "瓜子脸", "柳叶眉", "五官对称", "五官端正"]
做旧 = ["做旧", "褪色", "破旧", "水洗"]
否定 = re.compile(r"(不要|不|禁止|没有|别|无|避免|不做成|不是)[^，。；]{0,8}$")


def 正面命中(text, words):
    hits = []
    for w in words:
        for m in re.finditer(re.escape(w), text):
            if not 否定.search(text[max(0, m.start() - 10):m.start()]):
                hits.append(w)
    return sorted(set(hits))


def 查(path):
    问题 = []
    blocks = {}
    for blk in Path(path).read_text(encoding="utf-8").strip().split("\n\n"):
        blk = blk.strip()
        if blk and "：" in blk:
            k, v = blk.split("：", 1)
            blocks[k] = v
    缺 = [k for k in 字段 if k not in blocks]
    if 缺:
        问题.append(f"缺字段：{缺}")
    正文 = {k: v for k, v in blocks.items() if k != "限制条件（本人）"}
    for k, v in 正文.items():
        for name, words in (("美词", 美词), ("风格名", 风格名), ("脸部套词", 脸部套词)):
            h = 正面命中(v, words)
            if h:
                问题.append(f"{k}：有{name} {h}（换谁都能用，改成看得见的结果）")
    身份 = blocks.get("人物身份与当前状态", "")
    if not re.search(r"\d+\s*岁", 身份):
        问题.append("人物身份与当前状态：没写年龄")
    if not re.search(r"明天|今夜|今天|刚|马上|就要|正在|第一次|还有|前", 身份):
        问题.append("人物身份与当前状态：没写此刻处境或马上要做的事（故事种子五样）")
    for k in ("面部设计", "眼睛设计"):
        v = blocks.get(k, "")
        if re.search(r"[左右](眼|眉|嘴|脸|颊|鼻|耳)", v) and "画面" not in v:
            问题.append(f"{k}：写了左右但没写画面方向，写成“她自己的左眼下方（画面右侧）”")
    衣 = blocks.get("穿搭与配饰", "")
    if 衣:
        if not re.search(r"因为|为了|要|所以|今天|今夜|明天|每天|这一身|这身", 衣[:80]):
            问题.append("穿搭与配饰：开头没写动机（她为什么这么穿）")
        if "正面" not in 衣 or "背面" not in 衣:
            问题.append("穿搭与配饰：没写三格可见点（正面、背面各看得到什么）")
        h = 正面命中(衣, 做旧)
        if h:
            问题.append(f"穿搭与配饰：有 {h}，会让整张图发灰发脏，写成“穿过一段时间”和具体原因")
    记 = blocks.get("人物记忆点", "")
    for w in ("远景", "中景", "近景"):
        if w not in 记:
            问题.append(f"人物记忆点：缺{w}")
    return 问题


if __name__ == "__main__":
    bad = 0
    for p in sys.argv[1:]:
        q = 查(p)
        print(f"== {Path(p).name}：{'通过' if not q else f'{len(q)} 处问题'}")
        for x in q:
            print("  -", x)
        bad += bool(q)
    sys.exit(1 if bad else 0)
