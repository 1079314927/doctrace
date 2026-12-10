# 二期 M4：一期四环节回归

> 2026-12-10　状态：完成（全过）
> 目的：M1 抽 `answer_core`、M3 改 `chain.py` 加答案卡之后，确认一期 R1/R2/R3/R4 四条线没有退。
> 口径：能重跑的全部重跑；R1 速度沿用 2026-12-07 的解析日志，理由是这轮 `git diff v0.1-phase1..HEAD -- scripts` 没碰解析、切块、检索脚本。

## 结论

四条线全部对上历史值，没有回退。答案卡是叠加层，不加 `--answer` 时一期页面与指标不动。

| 环节 | 历史值 | 本轮 | 判定 |
|---|---|---|---|
| R1 文字准确率 | 99.48% | 99.48%（112 字编辑 / 21,378 字） | 过 |
| R1 bbox 覆盖 | 100% | 块 307/307、行 1038/1038、span 1156/1156 | 过 |
| R1 速度 | 9.50 秒/页 | 未重跑整份解析；解析链路零改动，沿用日志 | 口径内 |
| R2 逐字匹配 | 20/20 = 1.000 | 20/20 = 1.000，28 条 citation | 过 |
| R2 跨块引用 | 1 条（c08 #2） | 1 条（c08 #2，`cross_chunk=1`，100 分） | 过 |
| R3 docA | 30/30，Top1 27/30 | base3 30/30，Top1 27/30 | 过 |
| R3 docB | 23/30，Top1 20/30 | base3 23/30，Top1 20/30 | 过 |
| R4 高亮 | 5/5 | 5/5 | 过 |

## R1：解析与 bbox

`r1_text_check.py` 读 `out\parse\r1-docB\docB-scan\auto`，正文 40 页：

- OCR 21,291 字 / 原稿 21,378 字，编辑距离 112，字符准确率 **99.48%**，相似度 99.70%；
- 单页低于 95% 的 **0 页**；最低第 60 页 98.19%。

`bbox_stats.py` 同一份 middle：

- 60 页、307 块，带 bbox **307/307 = 100%**；行 1038/1038、span 1156/1156；
- 块类型：text 150、title 120、list 1、index 18、table 15、image 3。

速度：`results\r1-parse.md` 记录 60 页 570.1 秒，**9.50 秒/页**（冷启动，含模型加载）。本轮未重跑，原因见文头口径说明；不是“跑不动”，是解析器代码没动，重跑只会重复 10 分钟。

## R2：引用逐字校验

现行档（结构化 405 块 + 精排 + 行首补丁）重跑：

| 项目 | 结果 |
|---|---|
| JSON 解析 | 20/20 |
| citation 总数 | 28 |
| 逐字匹配（题级） | **20/20 = 1.000** |
| 单条分数 | 28 条全部 90–100，无 70–89、无 70 以下 |
| 编造 chunk_id / 序号越界 | 0 / 0 |
| 跨块引用 | 1 条：c08 #2 c0031，补行首后 100 分，标 `cross_chunk=1` |

命令见文末。耗时 42.5 秒。

## R3：召回与拆子问题

`p7_subq.py` 四档对照重跑，产物 `results\data\hits_m4_docA_*.csv`、`hits_m4_docB_*.csv`。

docA（405 块，30 题）：

| 档 | Recall@5 | Top1 | single | cross | 表格 |
|---|---|---|---|---|---|
| base（整句） | 30/30 = 1.000 | 27/30 | 22/22 | 8/8 | 15/15 |
| **base3（现行）** | **30/30 = 1.000** | **27/30** | 22/22 | 8/8 | 15/15 |
| base4 | 30/30 = 1.000 | 27/30 | 22/22 | 8/8 | 15/15 |
| rr（纯拆句） | 30/30 = 1.000 | 25/30 | 22/22 | 8/8 | 15/15 |

docB（212 块，30 题；7 题答案页不在 60 页内，上限 23/30）：

| 档 | Recall@5 | Top1 | single | cross |
|---|---|---|---|---|
| base（整句） | 22/30 = 0.733 | 20/30 | 17/22 | 5/8 |
| **base3（现行）** | **23/30 = 0.767** | **20/30** | 17/22 | 6/8 |
| base4 | 23/30 = 0.767 | 20/30 | 17/22 | 6/8 |
| rr（纯拆句） | 23/30 = 0.767 | 20/30 | 17/22 | 6/8 |

差异只在 c05：base 的前五 `45,45,45,44,49`，base3 补进第 29 页，变 `45,45,45,29,28`，跨页判定恢复。docA 的 rr 仍把 c03、c07 从第 1 挤到第 2，所以合并策略继续保持基线优先。

## R4：高亮回框

`node scripts\r4-shot.mjs` 重跑，`results\r4-highlight.png` 刷新：

- viewport(scale=1) 595.30 × 841.90，MinerU page_size 595 × 841，坐标系一致；
- 画布 833 × 1178（SCALE=1.4）；
- 5 框墨迹占比 3.86%–18.28%，全部 >1%；
- 纵向重心偏移最大 2.2 px；第 1 框是 22 px 高的目录标题，1.7 px 占框高 5.7%，绝对偏移仍在 2.2 px 内，判定线是 30%，**5/5 全对**。

## 端到端与默认开关

同一道 s12（“数字经济重点产业包括哪几类？”）：

| 形态 | 命令内部计时 | 从敲命令到出页面 |
|---|---:|---:|
| 不带答案卡 | — | **30.0 秒** |
| 带答案卡（第一次） | — | **33.1 秒** |
| 带答案卡（第二次） | 7 秒 | **33.3 秒** |

差额的 26 秒是 Python / torch 导入与模型冷加载，不在 `chain.py` 的 `t_all` 里；答案层本身只多约 3 秒。M3 记录里的“端到端 9 秒”是命令内部计时口径，不是从敲命令算起，这里补正。

页面标记核对：`class="ans"` 1 个、`class="sup"` 7 个、`id="cand-N"` 5 个、`id="extra-c0124"` 1 个，锚点无落空。

**默认开关决定：暂不默认开，保留 `--answer` 显式开启。** 理由三条：

1. 一期“一条命令出五候选”不依赖 key、离线可跑，默认开会把 LLM 变成硬前置；
2. 答案层多约 3 秒、且多一个失败面（key、超时、限流），显式 flag 让边界清楚；
3. README / REPRODUCE 已经把 `--answer` 作为二期入口写清楚，演示不受影响。

等网页上传那层落地、默认入口变成“网页提问”时，再考虑把答案卡设成默认。

## 复现命令

```powershell
cd D:\Code\doctrace-spike
. .\env.ps1

# R1
& .\.venv-doctrace\Scripts\python.exe .\scripts\r1_text_check.py
& .\.venv-doctrace\Scripts\python.exe .\scripts\bbox_stats.py .\out\parse\r1-docB\docB-scan\auto\docB-scan_middle.json

# R2
& .\.venv-doctrace\Scripts\python.exe .\scripts\cite.py `
    --chunks .\out\data\chunks\chunks_v2new_256.jsonl `
    --hits   .\results\data\hits_v2new_rerank.csv `
    --out    .\out\checks\cite_raw_struct_prefix.jsonl
& .\.venv-doctrace\Scripts\python.exe .\scripts\verify_cite.py `
    --raw    .\out\checks\cite_raw_struct_prefix.jsonl `
    --chunks .\out\data\chunks\chunks_v2new_256.jsonl `
    --out    .\results\cite_struct_prefix.csv `
    --stats  .\results\data\cite-struct-prefix-stats.txt

# R3
& .\.venv-doctrace\Scripts\python.exe .\scripts\p7_subq.py `
    --chunks .\out\data\chunks\chunks_v2new_256.jsonl --emb .\out\data\emb\emb_v2new.npy --tag m4_docA
& .\.venv-doctrace\Scripts\python.exe .\scripts\p7_subq.py `
    --chunks .\out\data\chunks\chunks_docB.jsonl --emb .\out\data\emb\emb_docB.npy --table-qids none --tag m4_docB

# R4（两个终端）
& .\.venv-doctrace\Scripts\python.exe -m http.server 8765 --bind 127.0.0.1
node .\scripts\r4-shot.mjs

# 端到端
& .\.venv-doctrace\Scripts\python.exe .\scripts\chain.py --pdf .\docs\docA-text.pdf `
    --q "数字经济重点产业包括哪几类？" --answer
```
