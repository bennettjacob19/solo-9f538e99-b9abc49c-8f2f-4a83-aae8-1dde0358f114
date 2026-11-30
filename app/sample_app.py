"""真实 HTTP 样例进程：模拟挂了 ConfigMap 的业务容器。

两种挂载模式（环境变量 MODE）：
- dir     : 挂载整个配置目录，每次请求实时读目录里的文件。
            对应 K8s 目录挂载：ConfigMap 发版后原进程就能读到新文件。
- subpath : 只挂一个文件（MOUNT_FILE），该文件是控制器在进程启动时
            生成的逐进程快照。对应 K8s subPath：绑定挂载不随 ConfigMap
            更新，进程不重建就一直读到旧内容。

功能开关重载（仅 dir 进程使用，状态只存在进程内存里）：
- 初始：开关关闭，生效版号为 None（“首次生效前版号为空”）。
- POST /reload：控制器把【受理时刻】的 ConfigMap 版号与 features.txt 正文
  一起送进来；本进程校验正文、比较版号，再原子地更新自己的生效状态。
  * 正文非法 -> 400，沿用旧开关/旧版号。
  * 传入版号小于当前生效版号 -> 409 冲突，沿用旧开关/旧版号。
  * 否则生效，返回 applied。
  校验/比较/生效都在本进程内完成，控制器只负责转发结果。
- GET /serve?trial=true：试单。始终返回进程实读的正文；带 trial 参数时由
  本进程按生效开关放行(200)或拒绝(403)，并返回生效版号。

就绪与故障演练（环境变量）：
- READY_DELAY : 进程启动后多少秒 healthz 才返回 200（暂缓候选就绪）。
- FAIL_START=1: 进程启动后不久直接退出（候选启动失败）。
"""
import os
import re
import sys
import time
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import uvicorn

MODE = os.environ.get("MODE", "dir")
GROUP = os.environ.get("GROUP", "unknown")
PROC_ID = os.environ.get("PROC_ID", "unknown")
PORT = int(os.environ.get("PORT", "9100"))
KEY = os.environ.get("KEY", "")
MOUNT_DIR = os.environ.get("MOUNT_DIR", "")
MOUNT_FILE = os.environ.get("MOUNT_FILE", "")
READY_DELAY = float(os.environ.get("READY_DELAY", "0"))
FAIL_START = os.environ.get("FAIL_START", "0") == "1"

STARTED = time.monotonic()

# 生效中的功能开关。整体替换这个引用，读方一次取引用即可看到一致的快照。
# version 为 ConfigMap 发布版号；首次生效前是 None（空）。
FEATURE_STATE = {"enabled": False, "version": None, "body": None}
RELOAD_LOCK = None  # 在事件循环里懒创建，见 _reload_lock()

# 允许的 features.txt 正文：单行 `feature=on` / `feature=off`，
# 可带一个版本后缀（种子正文 `feature=off v1` 就是这种形式）。
FEATURE_BODY_RE = re.compile(r"^feature=(on|off)(?:[ \t]+v([0-9]+))?$")


def parse_feature_body(text: str) -> bool:
    """返回开关是否打开；非法正文抛 ValueError。"""
    if not isinstance(text, str):
        raise ValueError("features.txt 正文必须是字符串")
    stripped = text.strip()
    if not stripped:
        raise ValueError("features.txt 正文为空")
    lines = stripped.splitlines()
    if len(lines) != 1:
        raise ValueError("features.txt 只允许一行正文")
    m = FEATURE_BODY_RE.fullmatch(lines[0].strip())
    if not m:
        raise ValueError("无法识别 features.txt 正文（应为 feature=on / feature=off，"
                         "可带 v<数字> 后缀）")
    return m.group(1) == "on"


def feature_view() -> dict:
    state = FEATURE_STATE
    return {"enabled": bool(state["enabled"]),
            "version": state["version"],
            "body": state["body"]}


if FAIL_START:
    # 模拟候选进程启动失败：稍微存活片刻后非零退出。
    time.sleep(0.5)
    print(f"[{PROC_ID}] simulated start failure, exiting", flush=True)
    sys.exit(1)

app = FastAPI(title=f"sample-{PROC_ID}")


def read_values() -> dict:
    if MODE == "dir":
        base = Path(MOUNT_DIR)
        return {p.name: p.read_text() for p in sorted(base.iterdir()) if p.is_file()}
    return {KEY: Path(MOUNT_FILE).read_text()}


def _reload_lock():
    global RELOAD_LOCK
    if RELOAD_LOCK is None:
        import asyncio
        RELOAD_LOCK = asyncio.Lock()
    return RELOAD_LOCK


class ReloadIn(BaseModel):
    version: int
    text: str
    reload_id: str | None = None


@app.get("/healthz")
def healthz():
    # 就绪探针：READY_DELAY 秒之内不就绪（未就绪的新进程不接单）。
    if time.monotonic() - STARTED < READY_DELAY:
        return Response(content="not ready", status_code=503)
    return {"ok": True, "proc_id": PROC_ID}


@app.post("/reload")
async def reload_feature(inp: ReloadIn):
    """由本进程校验并生效一次功能开关重载（校验/比较/写入都在本进程内）。"""
    global FEATURE_STATE
    async with _reload_lock():
        before = feature_view()
        # 版号冲突优先于正文校验：生效版号更新时，迟到的旧版必须报冲突。
        if before["version"] is not None and inp.version < before["version"]:
            msg = (f"版号冲突：传入 v{inp.version} 早于已生效 v{before['version']}，"
                   f"本次重载不生效")
            print(f"[{PROC_ID}] reload {inp.reload_id} conflict: {msg}", flush=True)
            return JSONResponse(status_code=409, content={
                "ok": False, "outcome": "conflict", "error": msg,
                "attempted_version": inp.version,
                "effective": before, "effective_version": before["version"],
                "reload_id": inp.reload_id,
            })
        try:
            enabled = parse_feature_body(inp.text)
        except ValueError as exc:
            msg = str(exc)
            print(f"[{PROC_ID}] reload {inp.reload_id} rejected: {msg}", flush=True)
            return JSONResponse(status_code=400, content={
                "ok": False, "outcome": "rejected", "error": msg,
                "attempted_version": inp.version,
                "effective": before, "effective_version": before["version"],
                "reload_id": inp.reload_id,
            })
        after = {"enabled": enabled, "version": inp.version, "body": inp.text}
        FEATURE_STATE = after
        print(f"[{PROC_ID}] reload {inp.reload_id} applied v{inp.version} "
              f"enabled={enabled}", flush=True)
        return {"ok": True, "outcome": "applied",
                "attempted_version": inp.version,
                "previous": before, "effective": after,
                "effective_version": inp.version,
                "reload_id": inp.reload_id}


@app.get("/feature")
def feature():
    return {
        "proc_id": PROC_ID,
        "group": GROUP,
        "pid": os.getpid(),
        "mode": MODE,
        "feature": feature_view(),
        "effective_version": feature_view()["version"],
        "values": read_values(),
    }


@app.get("/serve")
def serve(trial: bool = False, trial_feature: bool = False):
    """业务请求。trial=true 时按生效开关放行/拒绝，但仍返回实读正文与生效版号。"""
    want_trial = bool(trial or trial_feature)
    state = feature_view()
    payload = {
        "proc_id": PROC_ID,
        "group": GROUP,
        "pid": os.getpid(),
        "mode": MODE,
        "values": read_values(),
        "feature": state,
        # 显式再给一次生效版号，首次生效前为 None（空）。
        "effective_version": state["version"],
        "trial": {"requested": want_trial,
                  "allowed": (state["enabled"] if want_trial else None)},
    }
    if want_trial and not state["enabled"]:
        # 拒绝也返回完整正文与生效版号，方便值班员核对。
        return JSONResponse(status_code=403, content=payload)
    return payload


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
