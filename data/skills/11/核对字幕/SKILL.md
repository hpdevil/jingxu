---
name: 核对字幕
description: 核对/校对 SRT 字幕（Proofread SRT subtitles）——以 srts/source.md 为术语基准，只改字幕文本、不改序号与时间轴，git 留痕、大文件自动分段与合并。当用户要求"核对字幕/校对字幕/检查 srt 字幕/字幕校对"时使用。Use when users ask to proofread or correct srts/*.srt files and require git-tracked edits, optional large-file section splitting, and merge-back.
---

> 云端技能包不执行脚本，也不包含 scripts 目录。文中如果提到 Python、Node 或脚本文件，改为在对话里按同一条规则逐项检查，不要尝试运行它们。

# SRT Proofreader

Execute the workflow in order. Keep edits minimal and deterministic.

## 1. Enter `srts/`

1. Change directory to the task's `srts/` folder.
2. Stop and report if `srts/` does not exist.

## 2. Ensure Git Baseline

1. Check whether `srts/` is already inside a git repository.
2. If not inside a git repository:
   - run `git init`
   - run `git add .`
   - run `git commit -m "init srt"`
3. Do not rewrite existing history.

## 3. Require and Read `source.md`

1. Check whether `srts/source.md` exists.
2. If missing, stop immediately and tell the user: `还没有创建 source.md`.
3. Read `source.md` before editing subtitles.
4. Extract terminology and proper nouns from `source.md`, then use them as authoritative wording.

## 4. Select the Main `.srt` File

1. List candidates in `srts/` with:
   - extension `.srt`
   - filename not starting with `.` or `_`
2. Require exactly one candidate.
3. If zero candidates, stop and report.
4. If multiple candidates, stop and ask the user which file is the main subtitle file.

## 5. Handle Large Files (`>400` lines)

1. Count lines in the main `.srt`.
2. If line count is `<=400`, edit directly.
3. If line count is `>400`, do not run a script. In chat, split the subtitle cues into batches of 400 cues, proofread one batch at a time, then write the corrected text back into the original `.srt` in the same order.
4. Keep sequence numbers and timestamps byte-for-byte. Only subtitle text lines may change. After the last batch, read the whole file once and confirm the cue count matches the original.

## 6. Subtitle Editing Rules

1. Edit only typo-level text issues and term consistency.
2. Never modify subtitle sequence numbers.
3. Never modify timestamp lines (`-->`).
4. Preserve original line structure and blank-line boundaries.
5. Use `source.md` terminology as first priority.
6. Do not introduce new trailing punctuation on the final subtitle text line.

## 7. Final Verification

1. Review `git diff` and confirm index/timestamp lines are unchanged.
2. Confirm only subtitle text lines were modified.
3. Report completion with a short summary of corrected term categories.

---

# 模式 B：外部文本源全量对齐（实战主场景，2026-09-23 沉淀）

当用户提供「**文本正确的外部源**（剧本 MD / 小说稿 / 台词表）」+「**时间轴正确的 SRT**」，要求"核对 / 对齐 / 输出 SRT"时，用本模式：
**时间轴以 SRT 为准（一行不动）；文字以外部源为准（逐条对齐修正）。**

## B1. 准备

1. 建工作目录：`<工作区>/核对字幕_<名称>/`，把 SRT 复制为 `srts/<名称>.srt`、外部源复制为 `srts/source.md`。
2. `git init` + 提交基线（留痕）。
3. **不覆盖原 SRT**，输出 `<名称>_核对版.srt`（放原目录 + 工作区各一份）。

## B2. 解析（关键预处理）

- 源文件提取「台词流」：只取台词行的引号串（注意剧本常混用直引号 `"` 与弯引号 `“”`，先探测实际字符）；**先去掉 `（OS）`/`(OS)` 标记**对（否则 "OS" 两个字母会漏进结果）；去标点/空白后按顺序拼接成 `md_stream`。
- 同时记录：每个引号串的起止位置 → **片段边界集合 `boundaries`**（供评分加分用）。
- 先读少量样本确认格式（台词行式、OS 写法、Q版/画面行是否含引号需排除）。

## B3. 逐条独立模糊匹配（核心算法，防漂移）

对每条 SRT（按时间顺序），在 `md_stream` 的窗口 `[cursor-200, cursor+600]` 内找最佳对应片段：

- 候选：起点偏移 ±6 字符 × 长度 `len(T)±4`；
- 评分：`score = matches - 0.15*replace - 0.5*delete - 1.0*insert + 0.8*(起点在boundary) + 0.8*(终点在boundary)`；
- 接受：`ratio = matches/max(len(T),len(seg)) >= 0.72`（宽松 0.58，标记人工抽查）；
- **游标只在高置信（ratio>=0.85 且 最长块覆盖>=0.6）时前进**——低置信不动游标，否则会级联漂移；
- 新文本 = 匹配到的源片段（保持字幕无标点风格）。

> 已验证的坑：① 评分必须重罚"多出的字符"（insert 1.0 > delete 0.5 > replace 0.15），否则会出现"截断式伪匹配"（如把"你别想着欺负他"匹配成"你别想着欺负"）；② 用全局 SequenceMatcher 会因 SRT/成片的**局部乱序、重复句**而崩坏，逐条独立匹配天然免疫；③ 片段边界奖励能显著压制"跨句污染"（候选带着上一句尾巴）。

## B4. 文本处理规则

| 情况 | 处理 |
|---|---|
| 错字/人名/同音字（宋景耀→宋瑾焱 等） | 按源文件改 |
| 纯语气音独立条（嗯/啊/切/哼/呵/哦/哎/嘘…） | **删除条目并重新编号**（1..N） |
| 语气音但源文件有对应（如"喂"接电话） | 保留原文本 |
| 数字写法差异（100万 ↔ 一百万、1,288 ↔ 一千两百八十八） | **保留 SRT 阿拉伯数字形式**，报告列出 |
| 源文件疑似笔误（成语/惯用语写错，如"总言而之""弄的假的"） | **保留 SRT 正确写法**，报告中单一列 |
| SRT 独有内容（源文件没有的短句/残片） | 保留原文，报告列出 |
| 源文件有、SRT 无（漏句/删减） | **不强行补入**（无时间轴承载），报告列出；注意末段大块内容可能是**范围外**（后续集数），先核对边界 |

## B5. 校验与交付

1. 时间轴校验（必做）：`新时间轴序列 == 原序列去掉被删条`，逐条 assert。
2. 格式校验：块结构（序号/时间轴/文本）、序号 1..N 连续、无 BOM、换行符与原文件一致、末尾空行保留。
3. 残留扫描：把已修正的错误词逐个 `count()` 复查（必须为 0）。
4. 交付：`_核对版.srt`（原目录 + 工作区）+ 核对报告 md（统计 / 分类明细 / 删除清单 / 保留项 / 存疑项 / 复核建议）。
5. 报告须明确"如需回滚 X 项，一句话即可"的开关项（语气音、数字写法、笔误项）。

---

# 模式 B+：多形态文本源 · DP 全局对齐（2026-09-29 实战升级）

《老妹儿叫爸》第一集实测（SRT 1276 条 / 分镜合订本 3.4 万字）沉淀。长文件（>1000 条）优先执行。

## B2+ 解析升级：文本源不止台词行
分镜/剧本常有多种「会出现在成片里的文本载体」，必须全部纳入 stream：
1. `"..."` 台词行（主体）
2. `字幕：【...】` 卡片行（纸条/信件/成绩单等，成片常直接做成字幕条）——只取【】内文本
3. `**...**` 加粗卡行（户口本、公示等镜头文字）
4. 其他前缀行（如「里头：」）逐行人工确认后决定
先跑「行首模式统计」（正则归纳每种前缀 × 计数）逐类确认；【角色】行、[画面]/[音效]/背景/看点/资产 一律排除；注意「看点：」行含引号但不是台词，务必排除。

## B3+ 对齐升级：候选池 + DP 全局单调路径（替代纯游标贪婪）
1. 每条的候选 = 多探针种子（T 前3字/后3字/前2字/后2字在窗口内全部出现位置 ±6 起点偏移）× 长度 len(T)±4；末位兜底用最长公共块
2. 打分：`matches - 0.15*replace - 0.5*delete - 1.0*insert + 0.3*起点边界 + 0.3*终点边界 - 0.25*|len(seg)-len(T)|`
   - 边界奖励别用 0.8（会把「半句字幕」扩成整行），0.3 配长度罚效果最佳
3. DP：`best[i][c] = score + max{best[i-1][c'] | e(c') <= s(c) + 24}`，回溯全局最优
   - 彻底免疫「短文本巧合精确匹配把游标带跑」（纯贪婪在高密度短句「嗯/好/来/他」上必漂移）
4. 二轮：对 DP 后仍无位置的条，用前后条夹逼区间 `[prev.e-30, next.s+30]` 局部枚举补配（`e_prev` 与 `s_next` 从已定位的相邻条取）

## B4+ 文本处理升级
- 数字写法差异（SRT 阿拉伯 ↔ 分镜汉字）：用 **mask 判定** —— 把两串的数字段（`[0-9][0-9,\.]*` 或 `[零一二两三四五六七八九十百千万亿]+`）整体替换为 `#`、去空格后比较；相等 → 保留 SRT 原写法；不等（混合条）→ 人工定稿最终文本
- 纯语气独立条删除判定：**夹逼区间法** —— 该字出现在 `[prev.e, next.s]` 分镜流内 → 保留（源有对应）；不在 → 删除并重编号。注意「咳咳」类拟声建议保留并列入报告
- 分镜句首为「……」语气停顿时，SRT 语气前缀（嗯/哎）**保留原样**
- 人名统一示例：周兴/周姓/周信→周杏、拴住/山柱→栓柱、彩飞/彩花/彩慧/彩菲→彩凤、石大友→石大有、石家傲/石家样/石家澳→石家坳、孙秀和→孙秀荷、赵满仓→周满仓

## B5+ 质检清单（交付前必跑）
1. 时间轴 assert：新序列 == 原序列去掉被删条（逐条比对，非抽查）
2. 序号 1..N 连续
3. 匹配区间质检：①本条 e > 下一条 s（越界=截断/跨句嫌疑）②s 序列非单调点
4. **低置信清单全量人工过目**：fix 条中 ratio<0.9 的打印出来逐条核（实测救了 7 处错配/遗漏）
5. 残留扫描：修正前错误词逐个 count（注意保留条内的合法残留，如「他妈」指男性母亲属正确用法）
6. 字节格式：UTF-8 无 BOM、CRLF、末尾空行 与原文件一致（校验读取时 `newline=''` 防换行转换）
7. 交付：`<名称>_核对版.srt` 放回原目录（**绝不覆盖原文件**）+ 核对报告 md，明确「回滚开关」

## B6 实战补充（2026-10-09《祖龙降临》2500 条 × 30S分镜 100 万字）
- **30S按画面分镜格式**：台词行=整行 `"..."`（直引号）；`字幕：【...】` 也入流；`背景：/看点：` 行含引号但必须排除。
- **边界按子句切**（，。！？…—、等），比按整句切的 boundary 更贴 SRT 断句。
- **自动采纳门槛用拼音相似**（pypinyin，装在 managed venv）：diff 中 replace 段若同音/近音（平翘舌、n/l、前后鼻音归一）→ 采纳源文字；非同音的替换（如 他妈↔特么、禀告↔禀报、硬抗↔硬刚）多为成片口播改写 → 保留 SRT 进报告。称呼类（郑爷/郑爹/政帝→政哥）单独白名单。
- **源文件也有笔误**（是的/不必/成单率/化身期/以过），自动结果须人工过一遍再 REJECT。
- **ASR 会把[画面]描述误识别成字幕**（如"屋顶没有起伏""脚步未动"），未定位条要列为"疑似画面误识别"请用户确认是否删除。
- **git 坑**：Windows 下 `git show HEAD:x.srt` 受 autocrlf 影响换行变 LF，时间轴校验一律对比 **原始 SRT 文件**（`newline=''` 读取），不要用 git show。
- 沙箱下 `sed -i` 改含中文的脚本会被拦，改用 Edit 工具。
- **称呼不能一刀切统一（用户纠正过）**：ASR 写成「郑哥/正哥/朕哥」是同音错字，改成源里的「政哥」；但「郑爷/郑爹/政帝」里的「爷/爹/帝」和「哥」读音不同，说明配音演员实际就是这么叫的。这种只改姓氏的错字（郑→政），称呼后缀保留 SRT 原样，不要套用源文件的称呼。判断标准：只改同音字，不改读音不同的字。
