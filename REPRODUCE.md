# DocTrace Spike · 复现说明

一份带倾斜、带印章、没有文字层的 60 页扫描件，能不能被解析出可核验的文字和坐标；
一本书切成块之后，30 条问题的正确段落能不能进前五。这是两天 Spike 要回答的两件事。

按本文从零跑到尾约 40 分钟（首次下载模型另加 10 分钟）。每一步都给了预期数字，
跑完对一遍，对得上就说明复现成功。

---

## 0. 目录结构

```
D:\Code\doctrace-spike
├─ docs\            原始文档：docA-text.pdf、docB-scan.pdf、test-cn.pdf
├─ gold\            标准问答 qa.csv（35 条）
├─ scripts\         全部脚本
├─ out\             切块、向量、解析产物（可重生成，不必入库）
├─ results\         实验记录与命中明细
├─ env.ps1          环境变量
├─ requirements.txt 依赖版本清单
└─ REPRODUCE.md     本文
```

---

## 1. 前置条件

- Windows 10/11，PowerShell 7
- Python 3.12.7（用 Anaconda 的 base 建 venv，路径示例 `D:\anaconda\python.exe`）
- 磁盘约 6 GB：venv 1.83 GB + 模型缓存 2.19 GB + 中间产物若干
- 网络：下载模型走 ModelScope，**不要用 hf-mirror**（实测 0.45 MB/s，下 2.27 GB 要三小时）

---

## 2. 建环境（约 15 分钟）

```powershell
cd D:\Code\doctrace-spike
D:\anaconda\python.exe -m venv .venv-doctrace
& .\.venv-doctrace\Scripts\python.exe -m pip install -U pip
& .\.venv-doctrace\Scripts\python.exe -m pip install "mineru==2.7.6"
& .\.venv-doctrace\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv-doctrace\Scripts\python.exe -m pip check
```

预期最后一行是 `No broken requirements found`。

**这一步踩过三个坑，复现时按顺序避开：**

1. **不要装 MinerU 4.x。** 4.3.0 在 Windows 上是“客户端 + 本地服务”架构，启动本地服务做凭据 ACL 校验时必报 `PermissionError`，换默认目录、挪 D 盘、`icacls` 收紧权限三种办法都失败。退回 2.7.6（2.x 最后一版）。
2. **`sentence-transformers` 必须钉 3.4.1。** 6.x 要 transformers 5.x，而 MinerU 2.7.6 钉死 4.57.6，两者打架。先装 MinerU，再降 sentence-transformers。
3. **卸载重装可能误删 `magika`，** 之后任何解析都会报模块缺失。修法：
   `& .\.venv-doctrace\Scripts\python.exe -m pip install --force-reinstall --no-deps magika==1.0.3`

---

## 3. 环境变量

`env.ps1` 三行，模型缓存放 D 盘，避免 C 盘爆：

```powershell
$env:HF_HOME = "D:\models\hf"
$env:MODELSCOPE_CACHE = "D:\models\modelscope"
$env:HF_ENDPOINT = "https://hf-mirror.com"
```

每次开新终端先加载（点 + 空格 = 在当前窗口执行，变量才生效）：

```powershell
cd D:\Code\doctrace-spike
. .\env.ps1
```

---

## 4. 准备文档（约 3 分钟）

**docA（文字版）**：国家发改委《十四五规划和 2035 年远景目标纲要》

```
https://www.ndrc.gov.cn/xxgk/zcfb/ghwb/202103/P020210323538797779059.pdf
```

下载后存为 `docs\docA-text.pdf`。预期 147 页、83,693 字符、30.3 MB、20 页含“专栏”表格。

**docB（扫描模拟件）**：取 docA 前 60 页，150 DPI、整体倾斜 -0.6 度、第 1/15/30/45/60 页盖红章、不留文字层。

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\make_scan_pdf.py
```

预期 `docs\docB-scan.pdf` 60 页、38.6 MB，文字层只剩 75 个印章字符。

**test-cn.pdf（两页测试件）**：

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\make_test_pdf.py
```

---

## 5. 生成标准问答（约 5 秒）

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\make_gold.py
```

预期 `gold\qa.csv` 35 行、8 个字段、22 single + 8 cross + 5 refuse，UTF-8 带 BOM。

---

## 6. R1：解析扫描件并核对（约 10 分钟）

```powershell
& .\.venv-doctrace\Scripts\mineru.exe -p .\docs\docB-scan.pdf -o .\out\r1-docB -b pipeline -l ch
```

60 页约 9 分半钟，中途别关窗口。产物在 `out\r1-docB\docB-scan\auto\`。

然后核对：

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\bbox_stats.py
& .\.venv-doctrace\Scripts\python.exe .\scripts\r1_text_check.py
```

| 指标 | 预期 |
|---|---|
| 块 / 行 / span 的 bbox 覆盖率 | 全 100%（`preproc_blocks` 与 `para_blocks` 都是） |
| 正文文字准确率 | 99.48%（`preproc_blocks` 口径，40 个正文页都 ≥95%） |
| 单页耗时 | 9.50 秒/页 |
| 表格 | 15 个表格块，第 18、28、37 页 `table_body` 为空（**字被并进前一页**，非丢失）→ **不通过** |

R1 的判定是“正文路径通过，表格路径不通过”。表格兜底方案写在 `results\r1-parse.md` 的“退路”。

**修跨页归属：关掉跨页表合并（2026-12-08 实测）**

MinerU 2.x 的跨页表合并默认开启，会把续页并进起始页、导致本页空账。关掉重跑：

```powershell
$env:MINERU_TABLE_MERGE_ENABLE='0'
& .\.venv-doctrace\Scripts\mineru.exe -p .\docs\docB-scan.pdf -o .\out\r1-docB-nomerge -b pipeline -l ch
```

| 指标 | 合并开启（`out\r1-docB`） | 合并关闭（`out\r1-docB-nomerge`） |
|---|---|---|
| 空表的页 | 第 18、28、37 页 | **无** |
| 表格总字符 | 11,089 | 11,090 |
| 第 17 / 18 页 | 925 / 0 | 517 / 403 |
| 正文文本 | 26,345 字符、289 条目 | 逐字完全一致 |

第 15 页的 `colspan` 错与这个开关无关，关掉后仍在。

**修表格结构：换 hybrid 后端 + 装 CUDA 版 torch（2026-12-08 实测，整份 60 页 17 分 30 秒）**

pipeline 的表格识别在合并单元格上会错配，换视觉模型直出的 hybrid 后端可解：

```powershell
& .\.venv-doctrace\Scripts\mineru.exe -p .\out\p15-only.pdf -o .\out\exp-p15-hybrid -b hybrid-auto-engine -l ch --source modelscope
```

首次运行会从 ModelScope 下载约 2.3 GB 视觉模型（约 7 分钟，之后走缓存）。

**前提：torch 必须是 CUDA 版。** 依赖里默认装的是 `torch 2.15.0+cpu`，`torch.cuda.is_available()` 为 False，只能走 CPU、`batch_size=1`，单页 11 分 40 秒。本机实为 RTX 4060 Laptop GPU / 8,188 MiB，装 CUDA 版后：

```powershell
# 交大镜像（官方 download.pytorch.org 在国内常不通）
curl.exe -L -o ".\out\torch-2.9.1+cu126-cp312-cp312-win_amd64.whl" "https://mirror.sjtu.edu.cn/pytorch-wheels/cu126/torch-2.9.1%2Bcu126-cp312-cp312-win_amd64.whl"
curl.exe -L -o ".\out\torchvision-0.24.1+cu126-cp312-cp312-win_amd64.whl" "https://mirror.sjtu.edu.cn/pytorch-wheels/cu126/torchvision-0.24.1%2Bcu126-cp312-cp312-win_amd64.whl"
& .\.venv-doctrace\Scripts\python.exe -m pip install ".\out\torch-2.9.1+cu126-cp312-cp312-win_amd64.whl" ".\out\torchvision-0.24.1+cu126-cp312-cp312-win_amd64.whl" --no-deps --force-reinstall
```

注意版本约束：MinerU 2.7.6 要求 `torch>=2.6.0`（2.9.1 满足）；但 `torchvision 0.29.2` 要求 `torch>=2.14.0`，所以降 torch 必须同时把 torchvision 降到 0.24.1。装完用 `python -c "import torch; print(torch.cuda.is_available())"` 应得 True。

实测：模型加载 26.19 秒（原 428.77 秒）、单页 predict 约 91 秒、单页总 2.4 分钟。**整份 60 页实测 17 分 30 秒（17.5 秒/页）**，注意别用"单页 × 60"线性外推——那是 1.5–2 小时的错误估算；整份跑时模型只加载一次，图块按 `batch_size=4` 批处理（60 页切出 413 块）。换硬件只改速度、不改结果（表格结构与 CPU 版逐项一致）。

整份命令（关跨页合并）：

```powershell
$env:MINERU_TABLE_MERGE_ENABLE='0'
& .\.venv-doctrace\Scripts\mineru.exe -p .\docs\docB-scan.pdf -o .\out\r1-docB-hybrid -b hybrid-auto-engine -l ch --source modelscope
```

整份产物 `out\r1-docB-hybrid\docB-scan\hybrid_auto\`：15 张表、空表页 0、第 15 页严格 6 格、第 18/28/37 页各有本页 bbox、正文无整段丢字（与 pipeline 版差 185 字，均为目录点线与印章位置差异）。正文准确率按 `para_blocks` 口径 **99.49%**（hybrid 版没有 `preproc_blocks`），单页低于 95% 的 0 页，与 pipeline 的 99.48% 持平。

核对产物用（脚本已支持传参，并兼容 content_list 的 `list_items`）：

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\r1_text_check.py `
    --middle .\out\r1-docB-hybrid\docB-scan\hybrid_auto\docB-scan_middle.json `
    --content .\out\r1-docB-hybrid\docB-scan\hybrid_auto\docB-scan_content_list.json
```

**切块前须适配 `list_items`**——目录子条目存放在该数组而非顶层 `text`（middle.json 里则在 `blocks[].lines[].spans[].content`，递归读得到）。

| | pipeline | hybrid |
|---|---|---|
| 第 15 页表宽 | 11 格，行宽 9/10/11 混 | 严格 6 格，统一 |
| “十三五” | 丢 | 在 |
| `3.2` | 铺进“年均/累计” | 落在 2025 列 |
| 字符数 | 4,104 | 1,949（`rowspan` 替代重复“类别”，非丢字） |

---

## 7. R3：切块（约 10 秒）

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_v1_pagecut.py                                    # → chunks_v1.jsonl
& .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_v2_titlepos.py                                   # → chunks_v2.jsonl
& .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_v2_titlepos.py --max-chars 256  --out .\out\chunks_v2_256.jsonl
& .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_v2_titlepos.py --max-chars 1024 --out .\out\chunks_v2_1024.jsonl
```

| 产物 | 预期块数 | 平均块长 |
|---|---:|---:|
| `chunks_v1.jsonl` | 359 | 344 |
| `chunks_v2.jsonl`（512） | 272 | 271 |
| `chunks_v2_256.jsonl` | 398 | 187 |
| `chunks_v2_1024.jsonl` | 234 | 307 |

v1 与 v2 的差别只在“一节的边界怎么定”：v1 按目录页码，v2 按标题在正文里的实际位置。v2 的覆盖校验要打出来，缺口必须是 0（各段正文 + 标题 = 74,092 字符）。

---

## 8. R3：向量化与首轮检索（首次约 10 分钟，有缓存后几十秒）

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\fetch_bge_m3.py      # 首次：约 2.19 GB，ModelScope，约 7 分钟
& .\.venv-doctrace\Scripts\python.exe .\scripts\p2_speed.py          # 20 块测速
& .\.venv-doctrace\Scripts\python.exe .\scripts\p3_embed_retrieve.py # 两版编码 + 30 条题检索
& .\.venv-doctrace\Scripts\python.exe .\scripts\rejudge_hits.py      # 修正版判定
```

| 指标 | 预期 |
|---|---|
| 编码速度 | 0.759 秒/块 |
| 向量维度 | 1024 |
| v1 Recall@5 | 24/30 = 0.800 |
| v2（512）Recall@5 | 25/30 = 0.833 |

**模型这块有个坑**：`BAAI/bge-m3` 仓库只有 `pytorch_model.bin`，没有 `model.safetensors`。用 HF 默认下载会一直卡在 safetensors 的 404 上，看起来像死机。`fetch_bge_m3.py` 走 ModelScope 并排除 `onnx/`（那是另一套推理权重，白下要多花一倍时间）。

---

## 9. R3：调优（约 10 分钟）

**第一档，块大小：**

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\p3_embed_retrieve.py `
  --chunks "v2_512=out\chunks_v2.jsonl" `
  --chunks "v2_256=out\chunks_v2_256.jsonl" `
  --chunks "v2_1024=out\chunks_v2_1024.jsonl"
```

| 块大小 | Recall@5 |
|---|---:|
| 256 | 27/30 = 0.900 |
| 512 | 25/30 = 0.833 |
| 1024 | 21/30 = 0.700 |

**第二档，BM25（脚本里已写死读 256 那版）：**

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\p5_bm25.py
```

| 配置 | Recall@5 | single | cross | 表格页 |
|---|---:|---:|---:|---:|
| 256 纯向量 | 27/30 = 0.900 | 21/22 | 6/8 | 13/15 |
| 256 + BM25（0.5 : 0.5） | 29/30 = 0.967 | 22/22 | 7/8 | 14/15 |
| **256 + BM25 + 精排** | **30/30 = 1.000** | **22/22** | **8/8** | **15/15** |
| **表格结构化 256 + BM25 + 精排（现行默认）** | **30/30 = 1.000** | **22/22** | **8/8** | **15/15** |

**Recall@5 通过线 0.85，实测 0.967（不加精排）/ 1.000（加精排）。**

> **表格结构化这一行为什么是空的“+1”**：它和上一行的 Recall 一样是 30/30，但 **Top1 更高**——27/30 = 90.0%，平铺版是 26/30 = 86.7%。代价是单独开结构化会掉 1 条召回（29 → 28，c04 出前五），**必须配精排才补得回来**，所以 `chain.py` 里 `TABLE_STRUCT` 与 `COARSE_K` 是一套。详见进展记录 15.23。
>
> 只想复现结构化这一档：
> ```powershell
> & .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_text.py --pdf .\docs\docA-text.pdf --doc docA --max-chars 256 --no-merge-short --table-struct --out .\out\data\chunks\chunks_v2new_256.jsonl
> & .\.venv-doctrace\Scripts\python.exe .\scripts\embed_chunks.py --chunks .\out\data\chunks\chunks_v2new_256.jsonl --tag v2new
> & .\.venv-doctrace\Scripts\python.exe .\scripts\p6_rerank.py --chunks .\out\data\chunks\chunks_v2new_256.jsonl --emb .\out\data\emb\emb_v2new.npy --out .\results\data\hits_v2new_rerank.csv
> ```
>
> **别用 SHA256 比对重算的向量**：2026-12-10 实跑验证过同一条命令，重算的 `emb` 与历史那份哈希不同，但最大绝对差只有 **7e-7**、逐行余弦相似度 **1.0000000**——纯粹是浮点累加顺序（批次大小）带来的尾数差异。验向量要对数值（余弦/最大差），对哈希只会得出“不一致”的假结论。块数和 `*_ids.json` 的顺序倒是可以逐字节比。

**再加一档精排（可选，多约 3 分钟，含首次下载 2.27 GB 模型）**：

```powershell
# 只需下载一次；模型落在 D:\models\modelscope\models\BAAI--bge-reranker-v2-m3\snapshots\master
& .\.venv-doctrace\Scripts\python.exe -c "from modelscope import snapshot_download; snapshot_download('BAAI/bge-reranker-v2-m3')"

& .\.venv-doctrace\Scripts\python.exe .\scripts\p6_rerank.py
```

**docB（60 页扫描件）这一路的三档**，用来证明“精排不是万灵药”：

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\p5_bm25.py `
    --chunks .\out\data\chunks\chunks_docB.jsonl `
    --emb    .\out\data\emb\emb_docB.npy `
    --table-qids none `
    --out    .\results\data\hits_docB_bm25.csv
& .\.venv-doctrace\Scripts\python.exe .\scripts\p6_rerank.py `
    --chunks .\out\data\chunks\chunks_docB.jsonl `
    --emb    .\out\data\emb\emb_docB.npy `
    --table-qids none `
    --out    .\results\data\hits_docB_rerank.csv
```

| docB 配置 | Recall@5 | single | cross |
|---|---:|---:|---:|
| 212 块 + BM25 | 23/30 = 0.767 | 17/22 | 6/8 |
| 212 块 + BM25 + 精排 | 22/30 = 0.733 → **掉 1 题** | 17/22 | 5/8 |

**docB 的上限就是 23/30，不是 30/30**：docB 是 docA 前 60 页的扫描模拟件，但题集里有 7 道题的答案页落在 67–110 页（s07、s08、s09、s15、s21、c02、c06），这些页在 docB 里根本不存在。30 − 7 = 23。所以 +BM25 的 23/30 对“可答题”而言是 23/23 全中，而精排掉的那 1 题（c05）是真的掉。

c05 是跨页题（答案在 45、29 两页），精排把第 29 页那块挤出前五，只剩第 45 页 → 跨页判定不成立。原因是精排逐条给“候选与问题的相关性”打分，看不见“这道题要两页”这件事。docA 那边靠精排从 29/30 升到 30/30，docB 这边掉 1 题，所以**默认仍开精排，但这个代价记在案**。

**这一题已于 2026-12-10 用「拆子问题」补回**（见 9.4 之后新加的一节），docB 回到 23/30 = 上限。

预期：`Recall@5：30/30 = 1.000`，`single 22/22｜cross 8/8｜表格 15/15`，明细写进 `results\data\hits_v2_rerank.csv`。

**精排在 `chain.py` 里已经默认开着**，所以第 10 节的端到端 demo 直接就是精排后的结果；不想用精排时，把 `chain.py` 的 `COARSE_K` 设成 `TOP_K`（即 5）就退化成“混合取前五”。

**多目标问句拆子问题**（`SPLIT_SUBQ = True`，默认开）：`A 与 B 分别是多少` 这类问句按「分别/各是/各为」拆成子问题各检一遍，基线前 3 条不动、子问题轮流补 2 条。要复现四档对照（约 4 分钟一趟，docA 与 docB 各一趟）：

```powershell
& .\.venv-doctrace\Scripts\python.exe .\scripts\split_question.py          # 先看哪几题会被拆
& .\.venv-doctrace\Scripts\python.exe .\scripts\p7_subq.py `
    --chunks .\out\data\chunks\chunks_v2new_256.jsonl `
    --emb    .\out\data\emb\emb_v2new.npy `
    --tag docA_struct
& .\.venv-doctrace\Scripts\python.exe .\scripts\p7_subq.py `
    --chunks .\out\data\chunks\chunks_docB.jsonl `
    --emb    .\out\data\emb\emb_docB.npy `
    --table-qids none `
    --tag docB
```

| 档 | docA 结构化 | docB |
|---|---|---|
| base（整句，现行精排） | 30/30，Top1 27/30 | 22/30，Top1 20/30 |
| base3（基线前 3 + 子问题补 2）**← 采用** | 30/30，Top1 27/30 | **23/30**，Top1 20/30 |
| base4（基线前 4 + 子问题补 1） | 30/30，Top1 27/30 | 23/30，Top1 20/30 |
| rr（纯拆句，不看基线） | 30/30，**Top1 25/30** | 23/30，Top1 20/30 |

差别只在 c05：docB 的 `45|29` 两页，基线前五 `45,45,45,44,49` → base3 `45,45,45,29,28`。纯拆句会把 docA 的 c03、c07 从第 1 挤到第 2，所以**合并策略必须基线优先**，不要图省事用 rr。

---

## 9.5 R2：引用校验（约 2 分钟）

依赖前面已经算好的 `results\data\hits_v2_bm25.csv` 和 `out\chunks_v2_256.jsonl`，另外需要环境变量 `LLM_API_KEY` 已设置（DeepSeek 的 key，用户级环境变量里已有）。

```powershell
# 现行检索档（表格结构化 405 块 + 精排）：要配结构化那份 hits
# cite.py 会自动给「半行开头」的块补上行首（表行被重叠区切开时），verify 会认跨块引用
& .\.venv-doctrace\Scripts\python.exe .\scripts\cite.py `
    --chunks .\out\data\chunks\chunks_v2new_256.jsonl `
    --hits   .\results\data\hits_v2new_rerank.csv `
    --out    .\out\checks\cite_raw_struct_prefix.jsonl
& .\.venv-doctrace\Scripts\python.exe .\scripts\verify_cite.py `
    --raw    .\out\checks\cite_raw_struct_prefix.jsonl `
    --chunks .\out\data\chunks\chunks_v2new_256.jsonl `
    --out    .\results\cite_struct_prefix.csv `
    --stats  .\results\data\cite-struct-prefix-stats.txt

# 平铺切块（历史基线，12-08 的 20/20）：不带参数即可
& .\.venv-doctrace\Scripts\python.exe .\scripts\cite.py
& .\.venv-doctrace\Scripts\python.exe .\scripts\verify_cite.py
```

第一条调模型，20 条约 40–55 秒；第二条纯本地算分，几秒。

**`--chunks` 和 `--hits` 必须出自同一次切块**。原因不显然：`chunk_id` 只是顺序编号（c0001、c0002…），不是内容指纹——平铺切 398 块、结构化切 405 块，编号都从 c0001 排起，所以拿平铺的 hits 去配结构化块，每个 id 都「存在」，却能取到完全不相干的段落，模型只会回一句「未提及」，而脚本不会报错。2026-12-10 就踩过这个坑，成绩是 9/20。现在 `cite.py` 会用页码做交叉校验，错配直接拒跑（真要跨套跑加 `--skip-align-check`）。

预期数字（三档都列出来，别混着比）：

| 项目 | 平铺 398 块（历史基线） | 结构化 405 块 + 精排（不开补丁） | 结构化 + 精排 + **行首补丁**（现行默认） |
|---|---|---|---|
| JSON 解析成功率 | 20/20 | 20/20 | 20/20 |
| citation 总条数 | 34 | 28 | 28 |
| 逐字匹配率 | 20/20 = 1.000 | 19/20 = 0.950 | **20/20 = 1.000** |
| 严格子串命中 | 34/34 | — | — |
| 编造 chunk_id / 序号越界 | 0 / 0 | 0 / 0 | 0 / 0 |
| `〔n〕` 被当数值 | 1 次（c08「提高到〔1〕岁」） | **0 次** | **0 次**（c08「五年累计提高1岁」） |
| 跨块引用 | 0 条 | 1 条（c08 #2，62.5 分判不过） | **1 条（c08 #2，100 分，标 `cross_chunk=1`）** |

**行首补丁是什么**：切块时相邻两块留了约 50 字重叠，而表格行之间没有换行（渲染时被压平），重叠窗口经常从一行**中间**开始，下一块开头就只剩 `2.9｜2025年=3.2`，指标名留在上一块。`scripts\chunk_window.py` 用「上一块后缀 == 本块前缀」量出重叠长度，回到上一块取该行的行首（`10.每千人口…（人）｜2020年=`），拼回去再给模型；校验时也把这段行首算进比对窗口，并把这类引用标成 `cross_chunk=1`，不冒充单块原文。

**影响面很小但有价值**：405 块里只有 **c0031 一个块**需要补；另外 12 个「看着像半行开头」的块是「专栏」小标题的渲染特征，不是断行，脚本不会补（有 `｜` 与汉字判断兜底）。补丁只在内存里拼，不改块文件、不改向量，所以检索指标一分不动。

**这一步的结论有前提**：上下文给的是 R3 的 top-5，正确块已经在里面，模型等于做复制粘贴。它证明"料对时会老实抄"，不证明"料不对时不会编"。要测后者得故意给错块。

剩下的已知瑕疵写在 `results\r2-citation.md` 与 `ACCEPTANCE.md`：s12 拆出 5 字短引用（判定满分但撑不起句级高亮）；表行被重叠区切开这一条**已用行首补丁 + 跨块标记收口**（2026-12-10），但只解决「同一页表行」——真要彻底干净，还得改切块边界（留到有第二类表格文档时做）。判定若要加"quote ≥8 字"门槛，平铺档重算后是 19/20 = 0.950。

---

## 9.6 R4：高亮验证（约 3 分钟）

pdf.js 已放在 `scripts\lib\`，不用联网。**必须起一个本地 HTTP 服务**，`file://` 打开会被 CORS 拦。

```powershell
# 终端 1：起服务，别关
& .\.venv-doctrace\Scripts\python.exe -m http.server 8765 --bind 127.0.0.1

# 终端 2：截图（首次先装 puppeteer-core）
npm i puppeteer-core --no-save --omit=dev
node .\scripts\r4-shot.mjs
```

输出 `results\r4-highlight.png`，状态行会打印 5 个框的位置与墨迹数据。

预期数字：

| 项目 | 预期 |
|---|---|
| `viewport(scale=1)` | 595.30 × 841.90（与 MinerU 的 595×841 基本一致） |
| 画布 | 833 × 1178（SCALE=1.4） |
| 5 框墨迹占比 | 3.86% – 18.28% |
| 纵向重心偏移 | 0.6 – 2.2 px，最大占框高 2.3% |
| 判定 | 5/5 全对 |

**坐标要注意的一点**：MinerU 的 bbox 已经是 PDF 点坐标、原点左上，canvas 也是左上原点，所以只需 `sx = canvas.width/595`、`sy = canvas.height/841` 乘一下。**别用 `viewport.convertToViewportRectangle`**——它期望左下原点的 PDF 坐标，直接喂 MinerU 的值会上下颠倒。

---

## 9.7 二期：答案生成、评测表与答案卡（约 5 分钟）

```powershell
# 30 题答案 + 逐字引文闸门（约 2 分钟）
& .\.venv-doctrace\Scripts\python.exe .\scripts\p8_answer.py

# 汇总成评测表（秒级）
& .\.venv-doctrace\Scripts\python.exe .\scripts\eval_phase2.py

# 带答案卡的结果页（命令内部约 7–9 秒；从敲命令算冷启动约 30 秒，导入和模型加载占大头）
& .\.venv-doctrace\Scripts\python.exe .\scripts\chain.py --pdf .\docs\docA-text.pdf `
    --q "数字经济重点产业包括哪几类？" --answer
```

预期：可答 20/20、不可答拒答 10/10、引文闸门 20/20、平均约 2.9 秒/题。结果页顶部是答案卡，答案句的〔n〕可跳到对应候选；引文没过线只显示「只指位置」。

---

## 10. 一次跑完的验收对照表

| 环节 | 预期数字 | 在哪看 |
|---|---|---|
| docA | 147 页、83,693 字符 | `pymupdf` 打开自查 |
| docB | 60 页、文字层 75 字符 | `r1_text_check.py` |
| qa.csv | 35 行、22/8/5 | `make_gold.py` |
| R1 文字准确率 | 99.48% | `r1_text_check.py` |
| R1 bbox 覆盖 | 100% | `bbox_stats.py` |
| R1 速度 | 9.50 秒/页 | 解析日志 |
| 切块四档 | 359 / 272 / 398 / 234 | 四个 chunks 文件 |
| v1 召回 | 0.800 | `hits_v1.csv` |
| v2 512 召回 | 0.833 | `hits_v2_512.csv` |
| v2 256 召回 | 0.900 | `hits_v2_256.csv` |
| 256 + BM25 | 0.967 | `hits_v2_bm25.csv` |
| **256 + BM25 + 精排** | **1.000（30/30）** | `hits_v2_rerank.csv` |
| **表格结构化 + BM25 + 精排（现行默认）** | **1.000（30/30），Top1 27/30 = 90.0%** | `hits_v2new_rerank.csv` |
| docB + BM25 | 0.767（23/30，可答题 23/23） | `hits_docB_bm25.csv` |
| docB + BM25 + 精排 | 0.733（22/30，跨页题 c05 掉出前五） | `hits_docB_rerank.csv` |
| R2 JSON 解析率 | 20/20 | `cite_raw.jsonl` 的 `parse_ok` |
| R2 逐字匹配（平铺基线） | 20/20 = 1.000 | `cite-stats.txt` |
| R2 逐字匹配（结构化 + 精排，不开补丁） | 19/20 = 0.950，1 条跨块引用判不过 | `cite-struct-stats.txt` |
| R2 逐字匹配（结构化 + 精排 + 行首补丁，现行档） | 20/20 = 1.000，跨块 1 条已标 `cross_chunk=1` | `cite-struct-prefix-stats.txt` |
| R4 高亮 | 5/5 全对，重心偏移 ≤2.3% | `r4-highlight.png` + 状态行 |

数字对得上，说明环境、数据、脚本三者一致。对不上，先查 Python 包版本（`pip check`），再查模型是不是下成了 onnx 那套。

---

## 11. 脚本清单

| 脚本 | 干什么 |
|---|---|
| `make_test_pdf.py` | 造两页中文测试 PDF |
| `make_scan_pdf.py` | 把 docA 前 60 页做成扫描模拟件 docB |
| `make_gold.py` | 生成 35 条标准问答 |
| `bbox_stats.py` | 统计 `para_blocks` 的块/行/span bbox 覆盖率 |
| `r1_text_check.py` | 对照 docA 文字层算准确率、列空表格页 |
| `chunk_core.py` | 切块核心：页索引、标题定位、长短块合并（v1/v2 已并入这里） |
| `chunk_text.py` | 文字版切块入口，`--max-chars`、`--table-struct`（表格按列名铺开，默认关） |
| `chunk_content.py` | 扫描件切块入口：读 MinerU 的 `content_list.json`，按版面块切 |
| `fetch_bge_m3.py` | 从 ModelScope 下 bge-m3 到 `D:\models\bge-m3` |
| `embed_chunks.py` | 批量编码块，产物 `emb_*.npy` + `emb_*_ids.json` |
| `p2_speed.py` | 20 块测编码速度 |
| `p3_embed_retrieve.py` | 纯向量检索 + 输出 hits，支持 `--chunks tag=路径` |
| `rejudge_hits.py` | 修正版命中判定（按页为主，hint 只做辅助） |
| `bm25.py` | BM25 实现：jieba 分词、自建索引、归一化 |
| `p5_bm25.py` | 向量 + BM25 混合，支持 `--chunks` / `--emb` / `--out` / `--gold` / `--table-qids` 做变体对比 |
| `p6_rerank.py` | 混合取 top-20 再精排取 top-5，参数同上，产出 `hits_v2_rerank.csv` |
| `split_question.py` | 把「A 与 B 分别是多少」拆成子问题；拆不干净返回 None（整题退回）。`--gold` 可打印覆盖情况 |
| `p7_subq.py` | 拆子问题四档对照实验：`base` / `base3` / `base4` / `rr` 同跑一遍，产出 `hits_<tag>_<档>.csv` |
| `chain.py` | 端到端入口：一份 PDF 一个命令跑完整链，检索已接精排 + 多目标拆句（`SPLIT_SUBQ`）；加 `--answer` 出答案卡 |
| `answer_core.py` | 二期答案核心：拼上下文、调模型、逐条验引文、失败回喂一次；`p8` 与 `chain` 共用 |
| `p8_answer.py` | 二期 30 题答案 + 闸门评测；支持 `--limit` / `--qid` / `--out` / `--raw` |
| `eval_phase2.py` | 把金标、逐题结果、原始引用块并成评测表，顺带打印六条验收线 |
| `make_gold_phase2.py` | 生成二期答案金标并自检（引文逐字命中、页码落在答案页内） |
| `chain-answer-shot.mjs` | 截带答案卡的结果页；先量 `.wrap` 高度再设视口 |
| `demo.py` | 早期 demo（已被 `chain.py` 取代，留作对照） |
| `llm_client.py` | 最小模型客户端：只发请求、收结果，`LLM_API_KEY` 从环境变量读，`LLM_API_URL` 可换端点 |
| `chunk_window.py` | 块窗口：量相邻块的重叠长度、给「半行开头」的块补行首，供拼上下文与跨块校验共用 |
| `prompt.txt` | R2 的 prompt：JSON 结构 + 三条硬约束 + 虚构示例 |
| `cite.py` | R2 调用：取 top-5 拼上下文、调 DeepSeek 要 JSON、落盘；支持 `--chunks` / `--hits` / `--out`，并做页码交叉校验防块错配 |
| `verify_cite.py` | R2 校验：归一化 + `rapidfuzz`，输出 `cite.csv` 与 `cite-stats.txt`；参数 `--raw` / `--chunks` / `--out` / `--stats`，并标出 `cross_chunk` |
| `r4.html` | R4 最小页面：pdf.js 渲染 + bbox 画框 + 墨迹量化 |
| `r4-shot.mjs` | R4 截图：puppeteer-core 驱动本机 Edge，等 `window.__done` 后截 |

> 目录里还有一批 `r1-*-shot.mjs` / `shot-terms.mjs`，是画说明图时用的截图脚本，不属于复现链路。`chunk_v1_pagecut.py`、`chunk_v2_titlepos.py` 已在 2026-12-09 并入 `chunk_core.py` 后删除，本表不再列它们。

---

## 12. 已知坑汇总

| 现象 | 原因 | 处理 |
|---|---|---|
| MinerU 启动报 `PermissionError` | 4.x 的本地服务凭据校验在 Windows 上过不去 | 退回 2.7.6 |
| `pip check` 报 transformers 冲突 | sentence-transformers 6.x 要 transformers 5.x | 钉 3.4.1 |
| 解析报 `magika` 模块缺失 | 卸载重装误删 | `pip install --force-reinstall --no-deps magika==1.0.3` |
| 模型下载卡在 0 字节 | bge-m3 没有 safetensors，加载器一直等 404 | 用 `fetch_bge_m3.py`，别用 HF 默认下载 |
| 下载只有 0.45 MB/s | hf-mirror 对 2 GB 级文件限速 | 换 ModelScope（5.5 MB/s） |
| 同一页内容重复 | v1 把同页两节各切一遍 | 用 v2 |
| cross 题全判 0/8 | 判定脚本把 `A|B` 式 hint 整串匹配 | 按页判定，hint 只做辅助 |
| R2 报 `LLM_API_KEY 未设置` | 用的是旧终端，环境变量是后设的 | 重开终端，或先 `$env:LLM_API_KEY=[Environment]::GetEnvironmentVariable('LLM_API_KEY','User')` |
| R2 引用满分但答案错 | 表格脚注 `〔n〕` 被当数值（c08） | **已解（2026-12-10）**：开表格结构化切块后 `〔n〕` 不再出现在答案里；旧路可照旧用 prompt 声明注号不是数值 |
| 换了切块就大面积「未提及」 | `chunk_id` 只是顺序号，不是内容指纹；hits 与 chunks 跨套用，块全错位 | `cite.py` 已加页码交叉校验，错配直接拒跑；换切块就重算 hits |
| 表行跨块 | 切块留了约 50 字重叠，表格行没有换行，重叠区常从一行中间开始；下一块开头只剩 `2.9｜2025年=3.2` | **已收口（2026-12-10）**：`chunk_window.py` 补行首、`verify_cite.py` 认跨块并标 `cross_chunk=1`。彻底干净仍需改切块边界 |
| `--chunks` 传了但 `docA` 还是老块 | `chain.py` 的 `KNOWN["docA"]` 命中缓存，参数被绕过 | 缓存名带 `_struct` 后缀区分，别只改切块参数 |
| 重算向量哈希对不上 | 浮点累加顺序（批次）导致尾数差 | 比余弦/最大差，别比 SHA256；`*_ids.json` 可以逐字节比 |
| 浏览器打开页面一片空白 | `file://` 打开，pdf.js 取 PDF 被 CORS 拦 | 必须起 `http.server` |
| pdf.js 停在下 `getDocument` 不返回 | 用了 `--virtual-time-budget`，fetch 在虚拟时间下死锁 | 改用 puppeteer-core 等 `window.__done` |
| 截图里没有画框 | `--dump-dom`/`--screenshot` 只在 load 后抓一次 | 用 `waitForFunction` 等异步渲染完成 |
| 框整体上下颠倒 | 用了 `convertToViewportRectangle` 喂 MinerU 坐标 | 直接按 `canvas.width/595` 比例乘 |
