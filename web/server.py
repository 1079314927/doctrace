r"""DocTrace P1/P1.5 本地网页层：上传 PDF → 子进程跑 chain.py → 轮询进度 → iframe 看结果。

只做最小闭环：
  - 只监听 127.0.0.1；
  - 单任务，忙时 409；
  - 只接受 PDF，最大 200 MB；
  - 细节问答走五候选；总结文档走全文概览；
  - 不引入数据库、登录、队列。

启动：
    .\web\start.ps1
    # 浏览器打开 http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
JOBS_DIR = ROOT / "out" / "web" / "jobs"
CHUNK_DIR = ROOT / "out" / "data" / "chunks"
EMB_DIR = ROOT / "out" / "data" / "emb"
PARSE_DIR = ROOT / "out" / "parse"

MAX_UPLOAD = 200 * 1024 * 1024
SUCCESS_TTL = 24 * 60 * 60
FAILED_TTL = 72 * 60 * 60

PYTHON = ROOT / ".venv-doctrace" / "Scripts" / "python.exe"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
CHAIN = ROOT / "scripts" / "chain.py"


@dataclass
class Job:
    job_id: str
    pdf_name: str
    question: str
    work_dir: Path
    log_path: Path
    progress_path: Path
    result_path: Path
    created_at: float
    started_at: float = 0.0
    finished_at: float | None = None
    state: str = "running"  # running / succeeded / failed / cancelled
    error: str | None = None
    log_tail: str = ""
    process: subprocess.Popen | None = None
    answer_attempted: bool = False
    mode: str = "detail"
    focus: str = ""


JOBS: dict[str, Job] = {}
LOCK = threading.RLock()
CURRENT_JOB_ID: str | None = None


def answer_available() -> bool:
    return bool(os.getenv("LLM_API_KEY", "").strip())


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict[str, Any]) -> None:
    """原子写，避免网页轮询读到半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _tail(path: Path, lines: int = 20) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])[-4000:]


def _safe_filename(name: str | None) -> str:
    """只留 basename，替换 Windows 非法字符；中文和空格保留。"""
    name = Path(name or "").name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name:
        return "upload.pdf"
    stem, suffix = Path(name).stem, Path(name).suffix
    if len(name) > 120:
        name = stem[:100] + suffix
    return name


def _meta(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "pdf_name": job.pdf_name,
        "question": job.question,
        "state": job.state,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "error": job.error,
        "answer_attempted": job.answer_attempted,
        "mode": job.mode,
        "focus": job.focus,
    }


def _persist(job: Job) -> None:
    try:
        _write_json(job.work_dir / "job.json", _meta(job))
    except OSError:
        pass


def _set_state(job: Job, state: str, error: str | None = None) -> None:
    global CURRENT_JOB_ID
    with LOCK:
        job.state = state
        if state in {"succeeded", "failed", "cancelled"}:
            job.finished_at = job.finished_at or time.time()
            job.log_tail = _tail(job.log_path)
        if error is not None:
            job.error = error
        _persist(job)
        if state in {"succeeded", "failed", "cancelled"} and CURRENT_JOB_ID == job.job_id:
            CURRENT_JOB_ID = None


def _active_job() -> Job | None:
    with LOCK:
        if not CURRENT_JOB_ID:
            return None
        job = JOBS.get(CURRENT_JOB_ID)
        if job and job.state == "running":
            return job
        return None


def _get_job(job_id: str) -> Job:
    with LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在，可能服务重启过；重新提交即可")
    return job


def _spawn(job: Job) -> None:
    """拉起 chain.py，stdout/stderr 全部落 job.log。"""
    progress = {
        "pct": 2.0,
        "text": "任务已接收，启动中",
        "finished": False,
    }
    _write_json(job.progress_path, progress)

    cmd = [
        str(PYTHON),
        str(CHAIN),
        "--pdf", str(job.work_dir / f"upload-{job.pdf_name}"),
        "--mode", job.mode,
        "--slug", job.job_id,
        "--result-dir", str(job.work_dir),
        "--progress", str(job.progress_path),
        "--page-fallback",
    ]
    if job.mode == "detail":
        cmd.extend(["--q", job.question])
        if job.answer_attempted:
            cmd.append("--answer")
    elif job.focus:
        cmd.extend(["--focus", job.focus])

    job.log_path.write_text(
        "[web] job_id={}\n[web] pdf={}\n[web] mode={}\n[web] question={}\n[web] focus={}\n[web] answer={}\n\n".format(
            job.job_id, job.pdf_name, job.mode, job.question, job.focus, job.answer_attempted
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    try:
        with job.log_path.open("a", encoding="utf-8") as log:
            proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=creationflags,
                shell=False,
            )
    except OSError as exc:
        _set_state(job, "failed", f"启动子进程失败：{exc}")
        raise HTTPException(status_code=500, detail=f"启动子进程失败：{exc}") from exc

    job.process = proc
    job.started_at = time.time()
    _persist(job)
    threading.Thread(target=_watch, args=(job.job_id,), daemon=True).start()


def _watch(job_id: str) -> None:
    job = JOBS.get(job_id)
    if not job or not job.process:
        return
    rc = job.process.wait()
    with LOCK:
        if job.state == "cancelled":
            job.finished_at = job.finished_at or time.time()
            job.log_tail = _tail(job.log_path)
            _persist(job)
            return
        if rc == 0 and job.result_path.exists():
            _set_state(job, "succeeded")
            return
        reason = f"子进程退出码 {rc}"
        if not job.result_path.exists():
            reason += "，结果页没有生成"
        _set_state(job, "failed", reason)


def _status_payload(job: Job) -> dict[str, Any]:
    raw = _read_json(job.progress_path) or {}
    now = time.time()
    if job.state == "succeeded":
        pct, stage = 100.0, "完成"
    elif job.state == "cancelled":
        pct, stage = 2.0, "已取消"
    elif job.state == "failed":
        pct, stage = 2.0, "失败"
    else:
        pct, stage = 2.0, "任务已接收，启动中"
        try:
            raw_pct = float(raw.get("pct", 0.0))
        except (TypeError, ValueError):
            raw_pct = 0.0
        if raw_pct >= 99.0:
            pct, stage = 92.0, "检索并定位候选"
        else:
            pct = max(2.0, min(90.0, raw_pct * 0.90))
            stage = str(raw.get("text") or "正在准备文档")

    if job.state in {"cancelled", "failed"}:
        try:
            raw_pct = float(raw.get("pct", 0.0))
        except (TypeError, ValueError):
            raw_pct = 0.0
        pct = max(2.0, min(90.0, raw_pct * 0.90))

    if job.state == "running" and pct >= 92.0:
        if job.mode == "summary":
            stage = "生成全文概览"
        elif job.answer_attempted:
            stage = "检索候选 / 生成答案卡"

    elapsed = 0.0
    if job.started_at:
        elapsed = (job.finished_at or now) - job.started_at

    return {
        "job_id": job.job_id,
        "state": job.state,
        "pct": round(pct, 1),
        "stage": stage,
        "elapsed_sec": round(max(elapsed, 0.0), 1),
        "error": job.error,
        "log_tail": job.log_tail if job.state == "failed" else "",
        "result_url": f"/api/jobs/{job.job_id}/result" if job.state == "succeeded" else None,
        "answer_available": answer_available(),
        "summary_available": answer_available(),
        "answer_attempted": job.answer_attempted,
        "mode": job.mode,
        "focus": job.focus,
        "pdf_name": job.pdf_name,
        "question": job.question,
    }


def _cleanup_expired() -> None:
    """成功/取消 24 小时，失败 72 小时；只删本 job 的产物。"""
    if not JOBS_DIR.exists():
        return
    now = time.time()
    for job_dir in JOBS_DIR.iterdir():
        if not job_dir.is_dir():
            continue
        meta = _read_json(job_dir / "job.json")
        if not meta:
            continue
        state = str(meta.get("state") or "")
        if state == "running":
            continue
        ttl = FAILED_TTL if state == "failed" else SUCCESS_TTL
        finished = meta.get("finished_at")
        if finished is None:
            finished = job_dir.stat().st_mtime
        try:
            finished = float(finished)
        except (TypeError, ValueError):
            finished = job_dir.stat().st_mtime
        if now - finished < ttl:
            continue

        job_id = job_dir.name
        shutil.rmtree(job_dir, ignore_errors=True)
        for folder in (CHUNK_DIR, EMB_DIR):
            if not folder.exists():
                continue
            for path in folder.glob(f"*{job_id}*"):
                # 内容寻址缓存（chunks_sha... / emb_sha...）不属于某个 job，
                # 文件名里可能碰巧包含 job_id 片段，过期清理不能误删。
                if path.name.startswith(("chunks_sha", "emb_sha")):
                    continue
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
        shutil.rmtree(PARSE_DIR / f"r1-{job_id}-hybrid", ignore_errors=True)


def _cleanup_loop() -> None:
    while True:
        time.sleep(60 * 60)
        try:
            _cleanup_expired()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        _cleanup_expired()
    except Exception:
        pass
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    yield


app = FastAPI(title="DocTrace", lifespan=lifespan)


@app.get("/")
def index() -> FileResponse:
    path = STATIC_DIR / "index.html"
    if not path.exists():
        raise HTTPException(status_code=500, detail="静态首页不存在")
    return FileResponse(path, media_type="text/html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "answer_available": answer_available(),
        "summary_available": answer_available(),
    }


@app.post("/api/jobs", status_code=202)
async def create_job(
    file: UploadFile = File(...),
    question: str = Form(""),
    mode: str = Form("detail"),
    focus: str = Form(""),
) -> dict[str, str]:
    global CURRENT_JOB_ID

    mode = (mode or "detail").strip().lower()
    if mode not in {"detail", "summary"}:
        raise HTTPException(status_code=400, detail="mode 只能是 detail 或 summary")

    q = (question or "").strip()
    f = (focus or "").strip()
    if mode == "detail":
        if not q:
            raise HTTPException(status_code=400, detail="问题不能为空")
        if len(q) > 500:
            raise HTTPException(status_code=400, detail="问题最多 500 字")
        f = ""
    else:
        if len(f) > 100:
            raise HTTPException(status_code=400, detail="概览范围最多 100 字")
        if not answer_available():
            raise HTTPException(status_code=400, detail="总结模式需要配置 LLM_API_KEY")
        q = ""

    raw_name = _safe_filename(file.filename)
    if Path(raw_name).suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="只接受 PDF 文件")

    with LOCK:
        if CURRENT_JOB_ID:
            raise HTTPException(status_code=409, detail="已有任务在跑，等它结束再提交")
        job_id = uuid.uuid4().hex[:8]
        while (JOBS_DIR / job_id).exists():
            job_id = uuid.uuid4().hex[:8]
        work_dir = JOBS_DIR / job_id
        work_dir.mkdir(parents=True, exist_ok=False)
        CURRENT_JOB_ID = job_id

    pdf_path = work_dir / f"upload-{raw_name}"
    total = 0
    first = True
    try:
        with pdf_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                if first:
                    if not chunk.startswith(b"%PDF-"):
                        raise HTTPException(status_code=400, detail="文件头不是 %PDF-，不是有效 PDF")
                    first = False
                total += len(chunk)
                if total > MAX_UPLOAD:
                    raise HTTPException(status_code=413, detail="文件超过 200 MB，换小一点的 PDF")
                out.write(chunk)
        if first or total == 0:
            raise HTTPException(status_code=400, detail="文件是空的")
    except HTTPException:
        shutil.rmtree(work_dir, ignore_errors=True)
        with LOCK:
            if CURRENT_JOB_ID == job_id:
                CURRENT_JOB_ID = None
        raise
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        with LOCK:
            if CURRENT_JOB_ID == job_id:
                CURRENT_JOB_ID = None
        raise HTTPException(status_code=500, detail=f"保存上传文件失败：{exc}") from exc
    finally:
        await file.close()

    job = Job(
        job_id=job_id,
        pdf_name=raw_name,
        question=q,
        work_dir=work_dir,
        log_path=work_dir / "job.log",
        progress_path=work_dir / "progress.json",
        result_path=work_dir / f"chain-{job_id}.html",
        created_at=time.time(),
        answer_attempted=(mode == "detail" and answer_available()),
        mode=mode,
        focus=f,
    )
    with LOCK:
        JOBS[job_id] = job
    _persist(job)
    _spawn(job)
    return {"job_id": job_id, "state": "running"}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    return _status_payload(_get_job(job_id))


@app.get("/api/jobs/{job_id}/result")
def get_result(job_id: str) -> FileResponse:
    job = _get_job(job_id)
    if job.state != "succeeded":
        raise HTTPException(status_code=409, detail="结果还没生成")
    if not job.result_path.exists():
        raise HTTPException(status_code=404, detail="结果页不在了，重新提交任务")
    return FileResponse(job.result_path, media_type="text/html")


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    global CURRENT_JOB_ID
    job = _get_job(job_id)
    with LOCK:
        if job.state != "running":
            return {"job_id": job.job_id, "state": job.state}
        job.state = "cancelled"
        job.finished_at = time.time()
        job.error = "已取消"
        if CURRENT_JOB_ID == job.job_id:
            CURRENT_JOB_ID = None
        _persist(job)
        proc = job.process

    if proc and proc.poll() is None:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass
    return {"job_id": job.job_id, "state": "cancelled"}
