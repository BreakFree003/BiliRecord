"""把一次后处理跑在独立进程组里，复播/关机时直接 SIGKILL，重启后清理重做。

crash-only 实现：不依赖取消标志在边界上慢慢退出；父进程只负责
起 job、转发日志、登记 killer。job 被杀后：
- 旧稿未公开：保留 `session_resumable` 和 marker，worker 复播时解封续录；
- 旧稿已公开：清掉 marker/临时产物，保留旧稿给扫描器补收尾，不参与续录；
- daemon 关机或崩溃：下次启动/扫描发现父进程已死的 marker，清理残留后重排。
"""

import json
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import proc, session, workflow

PROTOCOL = "bilirec-post-job-v1"


class PostJobError(Exception):
    """扫描器用：把子进程交回的错误还原成可重试/终态异常。"""

    def __init__(self, message, retryable=True):
        super().__init__(message)
        self.retryable = bool(retryable)


_PROTO_OUT = None
_EMIT_LOCK = threading.Lock()


def _emit(obj):
    # 协议行只写原 stdout，并且加锁整行写出；普通 print 在 _child 里改道 stderr，
    # 避免分析/上传线程的日志或第三方 print 把 JSON 行打断。
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _EMIT_LOCK:
        out = _PROTO_OUT if _PROTO_OUT is not None else sys.stdout
        out.write(line)
        out.flush()


def _watch_parent(parent_pid):
    while True:
        time.sleep(0.5)
        if os.getppid() != parent_pid:
            try:
                proc.kill_tree(os.getpid())
            except Exception:
                os._exit(1)
            return


def _child(payload):
    global _PROTO_OUT
    _PROTO_OUT = sys.stdout
    sys.stdout = sys.stderr
    info = dict(payload.get("info") or {})
    remark = str(payload.get("remark") or "")
    config = payload.get("config") or {}
    parent_pid = int(payload.get("parent_pid") or 0)
    lock_held = bool(payload.get("lock_held"))
    video = str(info.get("file") or "")
    if parent_pid:
        threading.Thread(target=_watch_parent, args=(parent_pid,),
                         name="post-job-parent-watch", daemon=True).start()
    try:
        if video and os.path.isfile(video):
            session.mark_job(
                video, os.getpid(), parent_pid or os.getppid(),
                parent_started_at=payload.get("parent_started_at"))
    except Exception:
        pass

    def log(msg, level="INFO"):
        _emit({"type": "log", "level": str(level), "msg": str(msg)})

    try:
        result = workflow.run(info, remark=remark, log=log, config=config,
                              cancel=None, notify=(
                                  _notify() if payload.get("notify") else None),
                              lock_held=lock_held)
        _emit({"type": "result",
               "result": result if isinstance(result, dict) else {"result": result}})
        return 0
    except BaseException as exc:  # noqa: BLE001 —— job 要把失败交回父进程
        _emit({
            "type": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "retryable": bool(getattr(exc, "retryable", True)),
            "traceback": traceback.format_exc(),
        })
        return 0


def _notify():
    from ..notify import desktop

    return desktop


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] != "--child":
        print("usage: python -m bilirec.post.job --child", file=sys.stderr)
        return 2
    try:
        payload = json.load(sys.stdin)
    except Exception as e:
        print(f"bilirec.post.job: 读取 payload 失败: {e}", file=sys.stderr)
        return 2
    return _child(payload)


def _env():
    env = os.environ.copy()
    root = str(Path(__file__).resolve().parents[2])
    old = env.get("PYTHONPATH") or ""
    env["PYTHONPATH"] = root + (os.pathsep + old if old else "")
    env["PYTHONUNBUFFERED"] = "1"
    return env, root


def _kill_pid(proc_obj, state):
    state["aborted"] = True
    if proc_obj.poll() is not None:
        return
    lock = state.get("kill_lock")
    if lock is None:
        lock = threading.Lock()
        state["kill_lock"] = lock
    with lock:
        if proc_obj.poll() is not None:
            return
        try:
            proc.kill_tree(proc_obj.pid)
        except Exception:
            try:
                proc_obj.kill()
            except OSError:
                pass


def _watch_cancel(cancel, proc_obj, state):
    while not state["stop"].wait(0.1):
        if cancel is not None and cancel.is_set():
            _kill_pid(proc_obj, state)
            # 进程还活着就继续重试（kill_tree 可能只命中部分进程）；子进程退出即止。
            while not state["stop"].wait(0.5):
                if proc_obj.poll() is not None:
                    return
                _kill_pid(proc_obj, state)
            return


def run_job(info, remark, config, log, *, notify=False, lock_held=False,
            lock_fds=(), cancel=None, on_spawn=None, parent_pid=None):
    """起一个独立 post job，阻塞到退出；返回结果 dict。

    `cancel` 置位或调用 `on_spawn(killer)` 返回的 killer 会直接杀整棵进程树。
    返回 `{"canceled": True, "killed": True}` 表示被中止；子进程报错返回
    `{"error": ..., "retryable": ...}`；正常返回 workflow.run 的 dict。
    """
    log = log or (lambda msg, level="INFO": None)
    info = dict(info or {})
    info.pop("cancel", None)
    video = str(info.get("file") or "")
    if cancel is not None and cancel.is_set():
        return {"canceled": True, "killed": True}
    owner_pid = int(os.getpid() if parent_pid is None else parent_pid)
    parent_started_at = proc.process_started_at(owner_pid)
    payload = {
        "protocol": PROTOCOL,
        "info": info,
        "remark": remark,
        "config": config,
        "notify": bool(notify),
        "lock_held": bool(lock_held),
        "parent_pid": owner_pid,
        "parent_started_at": parent_started_at,
    }
    env, root = _env()
    cmd = [sys.executable, "-u", "-m", "bilirec.post.job", "--child"]
    lock_fds = tuple(int(fd) for fd in lock_fds)
    try:
        child = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=root,
            env=env,
            start_new_session=True,
            pass_fds=lock_fds,
        )
    except OSError as e:
        return {"error": f"启动后处理进程失败: {type(e).__name__}: {e}",
                "retryable": True}
    state = {"aborted": False, "stop": threading.Event(),
             "kill_lock": threading.Lock()}
    finalized = False
    stderr_thread = None

    def finalize(killed, preserve_resumable=False):
        nonlocal finalized
        if finalized:
            return
        finalized = True
        aborted = state["aborted"] or (cancel is not None and cancel.is_set())
        try:
            session.finalize_job(video, killed=killed, aborted=aborted, log=log,
                                 preserve_resumable=preserve_resumable)
        except Exception as e:
            log(f"post: 清理后处理 marker 失败 {type(e).__name__}: {e}", "WARN")

    try:
        try:
            child.stdin.write(json.dumps(payload, ensure_ascii=False, default=str))
            child.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        if video and os.path.isfile(video):
            try:
                session.mark_job(video, child.pid, os.getpid(),
                                 parent_started_at=parent_started_at)
            except Exception:
                pass
        killer = lambda: _kill_pid(child, state)  # noqa: E731
        if cancel is not None:
            threading.Thread(target=_watch_cancel, args=(cancel, child, state),
                             name="post-job-cancel-watch", daemon=True).start()
        if on_spawn is not None:
            try:
                on_spawn(killer)
            except Exception:
                pass
        def relay_stderr():
            try:
                for raw in child.stderr:
                    line = raw.rstrip("\n")
                    if line:
                        log(line, "INFO")
            except Exception:
                pass

        stderr_thread = threading.Thread(target=relay_stderr,
                                         name="post-job-stderr", daemon=True)
        stderr_thread.start()
        result = None
        error = None
        for raw in child.stdout:
            line = raw.rstrip("\n")
            if not line:
                continue
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                log(line, "INFO")
                continue
            kind = event.get("type")
            if kind == "log":
                log(event.get("msg") or "", event.get("level") or "INFO")
            elif kind == "result":
                result = event.get("result") or {}
            elif kind == "error":
                error = event
                if event.get("traceback"):
                    log(event["traceback"].rstrip(), "ERR")
            else:
                log(line, "INFO")
        rc = child.wait()
        state["stop"].set()
        if result is None and error is None:
            if state["aborted"] or (rc is not None and rc < 0):
                aborted = state["aborted"] or (cancel is not None and cancel.is_set())
                finalize(True)
                if aborted or (cancel is not None and cancel.is_set()):
                    return {"canceled": True, "killed": True}
                return {"error": f"后处理进程异常退出（exit {rc}）",
                        "retryable": True, "killed": True}
            error = {"error": f"后处理进程退出但没有返回结果（exit {rc}）",
                     "retryable": True}
        deferred = bool(
            isinstance(result, dict)
            and (result.get("deferred") or result.get("skipped") == "locked"))
        canceled = state["aborted"] or (
            cancel is not None and cancel.is_set())
        finalize(False, preserve_resumable=deferred or canceled)
        if error is not None:
            return {"error": error.get("error") or "后处理失败",
                    "retryable": bool(error.get("retryable", True))}
        return result or {}
    finally:
        state["stop"].set()
        if child.poll() is None:
            _kill_pid(child, state)
            try:
                child.wait(timeout=2.0)
            except Exception:
                pass
        if not finalized:
            finalize(True)
        try:
            if child.stdin is not None and not child.stdin.closed:
                child.stdin.close()
        except Exception:
            pass
        try:
            if child.stdout is not None:
                child.stdout.close()
        except Exception:
            pass
        try:
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.0)
        except Exception:
            pass
        try:
            if child.stderr is not None:
                child.stderr.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
