# DocTrace P1 一页方案：网页上传 + 进度条

> 2026-12-10　状态：草案，等老板过目后拍板；未提交、未改代码。
> 前置：二期 tag `v0.2-phase2`，CLI 入口 `scripts\chain.py` 已稳定；`--progress` 旁路接口已预留。
> 原则：先做能跑通的最小闭环，不做视觉设计；CLI 旧入口必须一个字节都不受影响。

## 0. 一页速览

| 项 | 结论 |
|---|---|
| 做什么 | 本地网页：上传 PDF → 填问题 → 看进度 → 出答案卡 + 五个候选（无 key 自动降级） |
| 不做什么 | 登录、多用户、云端、多文件、数据库、视觉设计、手机/局域网访问、全文摘要模式、改检索算法 |
| 架构 | FastAPI + 原生 HTML/fetch 轮询 + `subprocess` 调现有 `chain.py` |
| 必须补的 | `--slug`、`--result-dir`、无标题 PDF 按页兜底、进度原子写、进度封顶 95% |
| 关键发现 | 现有进度到“备料完成”就 100%；`test-cn.pdf` 无标题会直接失败 |
| 验收 | 文字版小样本、扫描件 2 页、`test-cn.pdf` 兜底、旧 CLI 回归 |
| 估时 | 约 2 天，先闭环后 UI |

## 1. 目标与不做

### 目标

把现有这条命令包成本地网页：

```powershell
python scripts\chain.py --pdf 某份.pdf --q "问题"
```

用户在浏览器里完成四件事：

1. 上传一份 PDF；
2. 输入一个问题；
3. 看着进度条走到完成；
4. 在当前页打开结果页，看到答案卡和五个候选；没有模型 key 时自动降级成只指位置。

### 不做（V1 明确不做）

- 不做登录、多用户、权限。
- 不做云端部署，只绑定 `127.0.0.1`。
- 不做手机/局域网访问：V1 只本机；演示模式记入 Obsidian 的 OPT-02，P1 之后再做。
- 不做多文件、多问题、批量任务。
- 不做数据库。
- 不做视觉设计：不画 Figma、不定配色/字体/动效、不引前端框架。
- 不改检索、切块、精排、答案生成的算法。
- 不做全文摘要模式：宽泛问题只给相关段落，摘要模式记在 Obsidian backlog（OPT-01），P1 之后评估。
- 网页固定生成答案卡，不做复选框；CLI 的 `--answer` 仍默认关，保留离线和回归口径。

## 2. 已经有的，不重造

| 已有 | 位置 | 用途 |
|---|---|---|
| `--progress` 参数 | `scripts\chain.py` 的 `main()` | 每次进度刷新时写一份 JSON，给网页轮询 |
| `Bar._emit()` | `scripts\chain.py` 的 `Bar` | 写 `{"pct", "text", "finished"}`，默认每 0.8 秒最多一次 |
| 自包含结果页 | `build_free_html()` | CSS 内联；`--img` 默认关，页面不依赖外部图片，适合直接 `FileResponse` |
| FastAPI / uvicorn / python-multipart | 当前 `.venv-doctrace` | 已安装：fastapi 0.163.2、uvicorn 0.55.0、python-multipart 0.0.34 |
| `env.ps1` | 项目根 | 设置 `HF_HOME`、`MODELSCOPE_CACHE`；网页启动脚本必须先 dot-source 它 |
| `LLM_API_KEY` | 环境变量 | 网页默认尝试生成答案卡；缺 key 时自动降级，`start.ps1` 检查并提示，不阻止服务启动 |

### 四个必须提前知道的现状

1. **`requirements.txt` 里没有 FastAPI 三件套**。它们目前是 MinerU 依赖链带进来的；重建 venv 时可能缺。P1 要显式补上版本。
2. **现有进度条在“备料完成”就到 100%**。`ensure_material()` 结束时调用 `bar.done(100.0, ...)`，但后面还有检索、精排、答案生成、写结果页。网页不能把原始 `pct` 直接当最终进度，否则会出现“100% 了但页面还没出来”。
3. **答案卡依赖 `LLM_API_KEY`**。没有 key 时 `answer_core` 会失败，`chain.py` 会降级成“只指位置”；网页层要把这个降级原因显示出来，不能让用户以为整个任务失败。
4. **无书签、无标题的 PDF 现在会直接失败**。`chunk_text.build_chunks()` 在书签和版式推断都找不到标题时抛 `SystemExit`，提示“用 `--body-start` 或按页切块”，但 `chain.py` 没有暴露 `--body-start`，按页切块也还没实现。`docs/test-cn.pdf` 就是这种两页小样本，刚才实测跑到 `[2/4] 备料` 就停了。P1 必须先补一条“按页切块”兜底，否则网页上传任意 PDF 会经常失败。

## 3. 用户流程与最小页面结构

### 流程

```text
打开 http://127.0.0.1:8000
  → 选 PDF、填问题（答案卡默认生成，缺 key 自动降级）
  → 点“开始”
  → 页面显示进度条、当前阶段、已用时间、取消按钮
  → 成功后显示结果页（iframe）
  → 失败显示错误原因和“重新试一次”
```

### 最小页面结构（只定功能，不做视觉）

1. **顶部**：标题 `DocTrace`，一句说明“上传 PDF，问一句，五个候选都指给你看”。
2. **表单区**：
   - PDF 文件选择；
   - 问题输入框；
   - 不放“生成答案卡”复选框；服务端按 `LLM_API_KEY` 自动决定生成或降级；
   - “开始”按钮。
3. **进度区**：
   - 横向进度条；
   - 当前阶段文字（来自 `progress.json` 的 `text`）；
   - 已用时间；
   - “取消任务”按钮。
4. **结果区**：
   - 成功后用 `iframe` 嵌入结果页；
   - 失败时显示错误摘要和日志末尾；
   - 不额外做结果页样式，直接复用现有 HTML。

V1 不做：拖拽上传、暗色模式、手机适配、动画、历史任务列表、任务详情页。

## 4. 最小架构

```text
浏览器（原生 HTML + fetch 轮询）
        │
        ▼
FastAPI（web/server.py，127.0.0.1:8000）
        │  subprocess
        ▼
python scripts/chain.py --pdf ... --q ... --slug <job_id>
        --progress out/web/jobs/<job_id>/progress.json
        --result-dir out/web/jobs/<job_id>
        --page-fallback
        │
        ├── 写 progress.json（Bar 的 sink）
        ├── 写 job.log（stdout/stderr）
        └── 写 result.html
```

选择 FastAPI 的理由：

- 当前 venv 已有，不新增重型依赖；
- 原生支持 `UploadFile`、`Form`、`FileResponse`；
- 前端只用一个静态 HTML + `fetch`，不引 React/Vue；
- 本地单用户场景不需要更复杂的队列或数据库。

### 运行方式（V1）

```powershell
cd D:\Code\doctrace-spike
.\web\start.ps1
# 浏览器打开 http://127.0.0.1:8000
```

等价的底层命令：

```powershell
. .\env.ps1
& .\.venv-doctrace\Scripts\python.exe -m uvicorn web.server:app `
  --host 127.0.0.1 --port 8000 --workers 1
```

- `--workers 1` 是故意的：模型常驻内存，多个 worker 会重复加载，低显存机器扛不住。
- 不开 `--reload`：改代码时手动重启，避免模型被反复加载。
- `start.ps1` 支持 `-Port`，8000 被占用时换 8001。

### README 要补的内容

```markdown
## 网页入口（本地）

.\web\start.ps1
# 打开 http://127.0.0.1:8000

限制：单任务、单 PDF、单问题；只监听本机；上传上限 200 MB。
```

不放截图，等页面稳定后再补；P1 先把启动命令、地址和限制写清楚。

## 5. API 草案

### `POST /api/jobs`

`multipart/form-data`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `file` | 文件 | 只接受 PDF，最大 200 MB |
| `question` | 字符串 | 去首尾空格后 1–500 字 |

> 不传 `answer` 开关：服务端检查 `LLM_API_KEY`，有就加 `--answer`，没有就不加并让结果页显示降级提示。前端不需要理解这个开关。

返回 `202`：

```json
{"job_id": "a1b2c3d4", "state": "running"}
```

忙时返回 `409`：

```json
{"detail": "已有任务在跑，等它结束再提交"}
```

### `GET /api/jobs/{job_id}`

返回：

```json
{
  "job_id": "a1b2c3d4",
  "state": "running",
  "pct": 62.4,
  "stage": "逐块生成 第 88/124 块",
  "elapsed_sec": 183.2,
  "error": null,
  "result_url": null
}
```

`state` 只有四种：`running`、`succeeded`、`failed`、`cancelled`。

### `GET /api/jobs/{job_id}/result`

- 成功：`200`，`FileResponse` 返回 `result.html`；
- 未完成：`409`；
- 不存在：`404`。

### `POST /api/jobs/{job_id}/cancel`

- 运行中：终止子进程，状态改 `cancelled`；
- 已结束：返回当前状态，不报错。

### `GET /api/health`

返回：

```json
{"ok": true, "answer_available": true}
```

`answer_available` 由服务端检查 `LLM_API_KEY` 得出；前端只用它决定是否显示“本次未生成答案卡”的提示，不拿它当按钮开关。

### 错误码约定

| HTTP | 场景 | 前端怎么显示 |
|---:|---|---|
| `400` | 不是 PDF、文件头不对、问题为空或超 500 字 | 表单下方红字，指出具体字段 |
| `404` | job_id 不存在（含服务重启后） | “任务不在了，重新提交” |
| `409` | 已有任务在跑，或结果还没生成 | “当前有任务在跑，稍后再试” / “还在生成” |
| `413` | 文件超过 200 MB | “文件太大，换小一点的 PDF” |
| `422` | FastAPI 参数校验失败（缺字段等） | 显示 `detail`，不吞掉 |
| `500` | 服务内部异常 | “服务出错了”，附日志末尾 |

V1 不设“任务超时”状态：扫描件可能跑很久，硬超时会误杀正常任务；只提供手动取消。

### 安全边界

- 只绑定 `127.0.0.1`，不做局域网访问；需要手机看时再单独评估。
- 上传文件名只保留 basename，去掉路径分隔符；不允许 `..\` 之类跳出 job 目录。
- 子进程参数用列表传，`shell=False`，不把用户问题拼进命令行字符串。
- 上传上限 200 MB；超过直接拒绝，不落盘。
- 不提供下载任意路径的接口；`/result` 只返回当前 job 目录下的 `result.html`。
- 不做 CORS；前端和 API 同源，减少暴露面。

## 6. 任务状态与进度口径

### 状态机

```text
running ──成功──▶ succeeded
   │
   ├──失败──▶ failed
   └──取消──▶ cancelled
```

V1 不排队：同一时间只允许一个任务；第二个请求直接 `409`。原因是两个任务同时加载 bge-m3 / reranker 会抢内存，低显存机器容易崩。

### 进度映射（关键）

`chain.py` 的原始 `pct` 只覆盖“判型 + 解析/切块/编码”，到 100% 时检索还没开始。网页层这样映射：

| 阶段 | 显示进度 | 说明 |
|---|---:|---|
| 已接收，启动中 | 2% | 进程刚拉起，Python/torch 导入约 30 秒 |
| 判型 / 备料 | `min(90, raw_pct * 0.90)` | 直接读 `progress.json` 的 `pct` |
| 备料完成、检索中 | 92% | 原始 `pct >= 99` 但进程还在跑 |
| 答案生成 / 写页面 | 95% | 网页默认尝试；没配 key 时直接降级，不进入这一段 |
| 进程退出 0 | 100% | 以进程退出为准，不看 `finished` 字段 |
| 进程退出非 0 | 保持最后值 | 状态 `failed`，显示错误 |

这样不会出现“进度 100% 但结果还没出来”。`finished` 字段只作为参考，不作为成功判据。

### `progress.json` 的读取

- 服务端每 500 ms 读一次；
- `Bar._emit()` 当前是直接 `write_text`，可能被读到半截 JSON；
- 服务端捕获 `JSONDecodeError`，沿用上一次成功值；
- 更稳的做法：P1.1 把 `Bar._emit()` 改成“写临时文件 + `os.replace`”，保证原子替换。

## 7. 目录与清理

```text
out/web/jobs/<job_id>/
  upload-<safe_name>.pdf   # 上传原文件，文件名只做安全清洗，保留中文
  progress.json            # Bar 写的进度
  job.log                  # 子进程 stdout/stderr
  result.html              # 最终结果页
```

- 保存时用 `Path(filename).name` 去掉目录部分，只替换 Windows 非法字符 `<>:"/\|?*`，中文和空格保留；这样结果页标题仍显示用户原始文件名。清洗后为空就用 `upload.pdf`。
- 缓存名不跟文件名走：子进程统一传 `--slug <job_id>`，避免两份同名 PDF 复用同一份块/向量。
- `out/` 已在 `.gitignore` 里，网页运行产物不会进仓库。
- 已定：成功/取消任务保留 24 小时，失败任务保留 72 小时（方便看 `job.log`）。
- 服务启动时和每小时清理一次过期 job 目录；按任务结束时间判断，不按上传时间。
- 同时清理这个 job 对应的切块/向量缓存：`out/data/chunks/*<job_id>*`、`out/data/emb/*<job_id>*`；扫描件还要清 `out/parse/r1-<job_id>-hybrid/`。
- 上传文件校验：扩展名 `.pdf` + 文件头 `%PDF-`；不通过返回 `400`；超过 200 MB 返回 `413`。

## 8. 需要改的代码（最小改动）

| 文件 | 改动 | 是否影响旧 CLI |
|---|---|---|
| `scripts/chain.py` | 增加可选 `--slug`（默认仍用 `slug_of(pdf)`）和 `--result-dir`（默认仍是 `RESULTS`）；`--result-dir` 要自动建目录 | 不传时行为完全不变 |
| `scripts/chain.py` | 增加 `--page-fallback`，传给 `build_chunks()`；网页默认带上 | 不传时仍按旧行为报错 |
| `scripts/chunk_text.py` | `build_chunks()` 在无书签/无标题时，按页切块（一页一块，超长再拆）；由 `page_fallback` 控制 | 默认关，旧 CLI 行为不变 |
| `scripts/chain.py` | `Bar._emit()` 改成临时文件 + `os.replace` | 只影响 `--progress` 的写法，不影响屏幕输出 |
| `web/server.py` | 新增 FastAPI 应用、任务管理、子进程、轮询、取消 | 新增文件 |
| `web/static/index.html` | 最小功能页面 | 新增文件 |
| `web/start.ps1` | 先 `. .\env.ps1`，检查 `LLM_API_KEY`（缺了只警告，不退出），再 `uvicorn web.server:app --host 127.0.0.1 --port 8000` | 新增文件 |
| `requirements.txt` | 显式加入 `fastapi==0.163.2`、`uvicorn==0.55.0`、`python-multipart==0.0.34` | 不影响已有依赖 |
| `.gitignore` | 无需改，`out/` 已覆盖 | 无 |

> V1 固定不传 `--img`：现有 `crop_img()` 把裁切图写到全局 `RESULTS`，如果网页结果页从 job 目录提供，相对路径会断。以后要出裁切图，得让 `crop_img()` 的输出目录也跟 `--result-dir` 走；P1 先不做。

### 改动点定位（按当前代码）

| 位置 | 现状 | P1 怎么改 |
|---|---|---|
| `scripts\chain.py` 的 `Bar._emit()` | 直接 `sink.write_text(...)` | 改成写 `*.tmp` 再 `os.replace()`，避免网页读到半截 JSON |
| `scripts\chain.py` 的 `main()` 参数区 | 只有 `--progress`，没有 `--slug` / `--result-dir` | 增加两个可选参数，默认值保持旧行为 |
| `scripts\chain.py` 的 `main()` 末尾 | `html = RESULTS / f"chain-{slug}.html"` | 改成 `result_dir / f"chain-{slug}.html"`，目录不存在就 `mkdir` |
| `scripts\chain.py` 的 `ensure_material()` | 结束时常把 `bar` 推到 100% | 不改算法；网页层把原始 `pct` 乘 0.90 封顶，进程退出才给 100% |
| `scripts\chunk_text.py` 的 `build_chunks()` | 书签和版式推断都无标题时直接 `SystemExit` | 加 `page_fallback`：按页切块，一页一块、超长再拆；默认关，网页显式打开 |
| `scripts\demo.py` 的 `RESULTS` | 全局结果目录 | 只作为默认值保留，网页不依赖它 |
| `scripts\chain.py` 的 `crop_img()` | 图片固定写 `RESULTS` | V1 不传 `--img`；以后要出图再让它接 `result_dir` |

### 按页兜底的最小实现

- `build_chunks(..., page_fallback=False)` 增加一个开关；默认关，旧 CLI 行为不变。
- 当书签和版式推断都没有标题，且 `page_fallback=True`：
  1. 用 `build_page_index(doc)` 拿全文和每页起止位置（`starts` / `ends` 都是全书下标）；
  2. 从 `start_page` 起逐页取 `full[starts[p]:ends[p]]`，用现有 `split_with_offsets()` 按 `max_chars` 拆；
  3. 每块写 `page_start = page_end = 当前页`，`section_path = "第 N 页"`，`text = "第 N 页\n" + piece`；
  4. `merge_short=False`，避免跨页合并后页码失真；
  5. 打印一行“无标题，按页切块 N 块”，让日志能看出走了兜底。
- `chain.py` 增加 `--page-fallback` 并传给 `build_chunks()`；网页层固定带上。
- 调用链要一起改：`main()` 把 `args.page_fallback` 传给 `ensure_material(..., page_fallback=...)`，`ensure_material()` 再传给 `build_chunks(..., page_fallback=...)`；只改 `build_chunks` 不接线是跑不到的。
- 代价：按页切会把跨页句子切断，但这是兜底路径；有标题的文档仍走原切法，不影响现有 30/30。

伪代码（只表达形状，不是最终实现）：

```python
def build_page_chunks(doc, doc_name, max_chars, overlap_chars, start_page):
    full, starts, ends = build_page_index(doc)
    records = []
    for p in range(start_page, len(starts)):
        page_text = full[starts[p]:ends[p]]
        for piece, off, end in split_with_offsets(page_text, max_chars, overlap_chars):
            records.append({
                "chunk_id": f"c{len(records) + 1:04d}",
                "doc": doc_name,
                "page_start": p + 1,
                "page_end": p + 1,
                "section_path": f"第 {p + 1} 页",
                "text": f"第 {p + 1} 页\n{piece}",
                "raw_text": piece,
            })
    return records
```

### 子进程细节

- 用 `sys.executable` 调 `scripts\chain.py`，不要依赖 PATH 里的 `python`。
- 参数用列表传，`shell=False`，避免路径空格和中文名被拆开。
- `stdout` / `stderr` 重定向到 `job.log`，不要在内存里攒。
- Windows 下加 `CREATE_NO_WINDOW`，避免弹黑框。
- 取消：先 `terminate()`，3 秒不退再 `kill()`；Windows 下用 `taskkill /PID <pid> /T /F` 杀整棵进程树，避免 `chain.py` 退了、它拉起的 `mineru.exe` 还在跑。
- 任务完成后把状态写回内存；V1 不做重启恢复，服务重启后旧任务查不到（`404`），job 目录保留，重新提交即可。

### 兼容矩阵

| 调用方 | 传参 | 行为 |
|---|---|---|
| 旧 CLI | 只传 `--pdf` / `--q` | 与现在完全一致；无标题 PDF 仍报“切不了节” |
| 旧 CLI 手动救急 | 加 `--page-fallback` | 无标题 PDF 按页切块，其他逻辑不变 |
| 网页 | 加 `--slug <job_id>`、`--result-dir <job_dir>`、`--progress <job_dir>/progress.json`、`--page-fallback` | 产物落 job 目录，进度可轮询，无标题 PDF 可跑 |

## 9. 验收标准

### 功能

1. 上传 `docs/test-cn.pdf`（2 页、无书签/无标题）：必须走“按页切块”兜底，进度条能从 0 走到 100，结果页能打开，五个候选都在。
   - 另用旧 CLI 跑一次 `docs/docA-text.pdf`（147 页、274 条书签，已有缓存，跑得快），确认正常“按节切块”路径没被兜底分支碰坏。
2. 上传一份**扫描件小样本**（从 docB 取 2 页即可，不要拿 54 页 docC 做日常验收），进度条能走完，结果页能打开。
3. 网页默认生成答案卡：有 `LLM_API_KEY` 时结果页顶部出现答案卡；无 key 或答案层失败时，五个候选仍然正常显示，并在顶部说明“本次未生成答案卡，只指位置”。
4. 非 PDF 文件返回 `400`；超过 200 MB 返回 `413`。
5. 一个任务在跑时再提交，返回 `409`；前一个结束后可以正常提交。
6. 点“取消任务”后，子进程停止，状态变 `cancelled`。
7. 进度不会在进程结束前显示 100%；进程失败时显示错误，不显示“成功”。

### 回归

8. `python scripts\chain.py --help` 参数列表正常。
9. 不传 `--slug` / `--result-dir` 时，旧命令产物仍是 `results\chain-<slug>.html`，内容与现在一致。
10. `--progress` 不传时，屏幕输出与现在一致；传了时，`progress.json` 能被网页读到。

### 非功能

11. 只监听 `127.0.0.1`，局域网其他机器访问不到。
12. 上传文件不会一次性读进内存；大文件也不会把服务撑爆。
13. 结果页不依赖外部图片/CDN；断网时已生成的结果页仍能打开。

### 烟雾测试命令（拍板后执行）

```powershell
# 1. 健康检查
curl.exe -sS http://127.0.0.1:8000/api/health

# 2. 提交任务（docs\test-cn.pdf 是 2 页、无书签/无标题样本，专门测“按页兜底”；
#    正常切节路径用旧 CLI 跑 docs\docA-text.pdf 验证，不要拿 147 页 docA 做网页日常 smoke）
curl.exe -sS -X POST http://127.0.0.1:8000/api/jobs `
  -F "file=@docs/test-cn.pdf" `
  -F "question=这份文档主要讲了什么？"

# 3. 用返回的 job_id 轮询
curl.exe -sS http://127.0.0.1:8000/api/jobs/<job_id>

# 4. 成功后打开结果页
curl.exe -sS -o NUL -w "%{http_code}" http://127.0.0.1:8000/api/jobs/<job_id>/result
```

## 10. 风险与预设处理

| 风险 | 表现 | 预设处理 |
|---|---|---|
| 冷启动慢 | 点开始后约 30 秒没动静 | 初始 stage 写“启动中（导入与模型加载）”，进度先给 2%，不要显示 0% 卡死 |
| 扫描件很久 | 54 页可能 1.5 小时 | 显示已用时间 + 当前阶段 + 取消按钮；不承诺剩余时间 |
| 进度提前 100% | 备料完成但检索还没开始 | 网页映射封顶 95%，进程退出才给 100% |
| `progress.json` 半截 | 轮询时 JSON 解析失败 | 捕获异常沿用上次值；P1.1 改原子写 |
| 同名文件冲突 | 两次上传都叫 `报告.pdf` | 用 `job_id` 作 `--slug`，不复用旧缓存 |
| 上传内置样本 | `docA` / `docB` 同名文件不会命中 `KNOWN`，会重新切块/编码 | V1 接受，保证任务隔离；要提速可在 web 端识别 `KNOWN_STEM` 后复用原 slug |
| 两个任务并发 | 内存被抢爆 | 全局锁，忙时 `409` |
| 取消留下子进程 | `chain.py` 退了，MinerU 还在跑 | Windows 用 `taskkill /PID <pid> /T /F` 杀进程树；任务状态先置 `cancelled` |
| 子进程报错 | 页面只显示“失败” | `job.log` 保留最后 20 行，页面显示摘要 |
| 没配 `LLM_API_KEY` | 网页默认尝试答案卡但只出五候选 | `start.ps1` 提示“未配置 LLM_API_KEY，答案卡会自动降级”；结果页带一条说明，不把整个任务判失败 |
| 浏览器刷新 | 进度页丢了 job_id | job_id 写进 URL query，刷新后用 `GET /api/jobs/{id}` 续看 |
| 端口被占用 | 启动失败 | `start.ps1` 支持 `-Port` 参数；默认 8000，冲突时换 8001 |
| 浏览器打不开 `127.0.0.1` | 系统代理把 localhost 也代理了 | 在代理设置里给 `127.0.0.1` / `localhost` 加例外，或临时关代理 |
| 服务重启 | 运行中的任务丢失 | V1 不保证重启后的状态查询；job 目录保留，重新提交即可；后续再加 `job.json` 持久化 |

## 11. 里程碑与估时

| 阶段 | 内容 | 估时 |
|---|---|---|
| P1.1 | 依赖补齐、`--slug` / `--result-dir`、原子进度、按页切块兜底 | 0.5 天 |
| P1.2 | 服务骨架、上传、job 目录、`start.ps1` | 0.5 天 |
| P1.3 | 子进程、进度轮询、状态机、取消 | 0.5 天 |
| P1.4 | 最小页面、结果 iframe、错误展示、smoke、CLI 回归、清理、文档 | 0.5 天 |

合计约 **2 天**，先交付“能上传、能看进度、能出结果”的闭环，不做视觉打磨。

### P1 完成定义（DoD）

- `.\web\start.ps1` 能在本机启动，首页能打开。
- `docs/test-cn.pdf` 能走按页兜底出结果；`docB` 2 页扫描件能出结果。
- 旧 CLI 跑 `docs/docA-text.pdf` 仍正常，产物路径不变。
- 进度条不会提前 100%，失败有可读错误。
- README 有“网页入口”一节，写清启动命令、端口、限制。
- 以上都通过后再提交；提交前老板过目。

### 拍板后的执行顺序

1. 补 `requirements.txt` 的 FastAPI 三件套，确认重建 venv 不缺。
2. 给 `chain.py` 加 `--slug` / `--result-dir`，跑一遍旧命令确认产物没变。
3. 把 `Bar._emit()` 改成原子写，跑 `--progress` 探针确认 JSON 可读。
4. 在 `chunk_text.py` 加 `page_fallback`，在 `chain.py` 加 `--page-fallback`；先用 `docs/test-cn.pdf` 确认不再报“切不了节”。
5. 建 `web/server.py`，先只做 `/api/health` 和静态首页。
6. 加 `POST /api/jobs`：上传校验、job 目录、写内存状态。
7. 接子进程：`--pdf`、`--q`、`--slug`、`--progress`、`--result-dir`、`--page-fallback`，日志落 `job.log`。
8. 加 `GET /api/jobs/{id}`：读 `progress.json`，做 0–95% 映射。
9. 加 `GET /api/jobs/{id}/result` 和 `POST /api/jobs/{id}/cancel`。
10. 写最小 `index.html`：表单、进度、错误、iframe，不做视觉。
11. 写 `start.ps1`：dot-source `env.ps1`、检查 `LLM_API_KEY`、启动 uvicorn。
12. 用 `docs/test-cn.pdf` 跑无标题按页兜底 smoke。
13. 从 `docB` 抽 2 页跑扫描件 smoke；用旧 CLI 跑 `docs/docA-text.pdf` 验证正常切节；再跑一遍旧 CLI 回归。
14. 加清理逻辑和 README 的“网页入口”一节；最后再提交。

## 12. 拍板项与已定口径

1. **上传范围（已定）**：允许任意 PDF，单文件上限 200 MB；只做扩展名和 `%PDF-` 文件头校验，不承诺所有 PDF 都能解析成功。
2. **答案卡（已定）**：网页固定生成、不做复选框；有 `LLM_API_KEY` 就加 `--answer`，没有就自动降级成只指位置。CLI 的 `--answer` 仍默认关。
3. **产物保留（已定）**：成功/取消任务保留 24 小时，失败任务保留 72 小时；服务启动时和每小时自动清理过期 job 目录，以及该任务的临时切块/向量/解析产物。
4. **访问范围（已定）**：V1 只绑 `127.0.0.1`，手机/局域网演示不在 P1 默认开放；以后要做，单独加“演示模式”（临时 `0.0.0.0` + 一次性 token + 防火墙放行），并记入 Obsidian 的 OPT-02。
5. **按页兜底开关（已定）**：CLI 默认关，网页显式开。`chain.py` 不传 `--page-fallback` 时保持旧行为，传了才按页兜底；网页服务端固定传。等网页验证稳定后，再评估是否改 CLI 默认。

## 13. 一句话结论

P1 不重写 DocTrace，只在现有 `chain.py` 外面加一层“上传 + 子进程 + 轮询 + iframe”的薄壳；`--progress` 已经预留好，真正要补的是 `--slug`、`--result-dir`、按页切块兜底、进度封顶和任务管理。先把这条闭环跑通，再谈 UI 和部署。

## 附：本轮验证记录（2026-12-10 晚）

- `chain.py --help`：当前只有 `--pdf`、`--q`、`--max-chars`、`--img`、`--answer`、`--progress`，没有 `--slug` / `--result-dir` / `--page-fallback`。
- `Bar` 探针：实际写出的 JSON 是 `{"pct": 100, "text": "完成", "finished": true}`，字段与网页轮询契约一致。
- `docs/test-cn.pdf`：2 页、页均 312 字、0 图，判为文字版；`chain.py` 跑到 `[2/4] 备料` 时因“既没有可用的书签，版式也认不出标题，切不了节”退出。这条实测直接证明了按页兜底是 P1 的必做项，不是可选优化。
- 按页兜底可行性：`build_page_index(doc)` 在 `test-cn.pdf` 上拿到 553 字、页偏移 `[(0,304),(304,553)]`；按 256 字模拟切块得到 3 块（第 1 页 2 块、第 2 页 1 块），页码字段能落在正确页。把 3 块临时落成 JSONL 后，`ChunkWindow.context_text("c0001")` 能正常读出“第 1 页 | 劳动合同（测试样本）…”，说明块结构兼容答案层。兜底路径不需要改 `chunk_core.py`，只需在 `chunk_text.py` 里加分支。
- 正常切节回归样本：`docs/docA-text.pdf` 147 页、274 条书签，`slug_of()` 会映射到 `KNOWN["docA"]`，跑起来直接复用现成块和向量，适合验证“兜底分支没有碰坏原路径”。
- 结果页自包含：现有 `results/chain-docA.html` 里没有 `http://` / `https://` 外链，适合直接 `FileResponse` 给 iframe。
- 当前 venv：fastapi 0.163.2、uvicorn 0.55.0、python-multipart 0.0.34 均已安装；`requirements.txt` 当时未列，2026-12-11 已补。

## 14. 本轮进度（2026-12-11）

- [x] `requirements.txt` 补 FastAPI / uvicorn / python-multipart。
- [x] `chain.py` 增加 `--slug`、`--result-dir`、`--page-fallback`；进度 JSON 改为原子写。
- [x] `chunk_text.py` 增加按页兜底，默认关；网页固定开。
- [x] `web/server.py`：health、首页、创建任务、查询进度、结果页、取消、清理。
- [x] `web/static/index.html` + `web/start.ps1`；README 补网页入口。
- [x] smoke：`test-cn.pdf` 按页兜底 3 块，网页任务成功；docA 旧切节路径 5 候选；非 PDF / 伪造 PDF / 超长问题均被拒绝；取消与 409 已验证。
- [x] 无 key smoke：health 返回 `answer_available=false`，任务照常成功，结果页无答案卡，只出五个候选。
- [x] docB 两页扫描件 smoke 通过；期间发现网页 `slug=job_id` 时 MinerU 的 `content_list` 文件名不含 job_id，已加 `find_content_list()` 按解析目录查找。
- [x] 提交前整体验收（见 `ACCEPTANCE.md` 的「P1 本地网页验收」）。
- [x] 老板确认并提交（2026-12-11）。
