"""T2：同一 output 目录防重叠执行锁（默认关闭）。

两个流水线实例（本地重跑 + CI 触发叠加、或误双击）指向同一 output 时，会交叉
覆盖 execution_report.json / scenario_*_report.json，使产物自洽校验失去意义。
这里用 `O_CREAT|O_EXCL` 创建 `.pipeline.lock`（Windows 无 fcntl，故不用 POSIX 锁），
已被占用时直接失败退出；超时/进程已消失的陈旧锁可回收，并留显式逃生口。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time

log = logging.getLogger("engine.output_lock")

LOCK_NAME = ".pipeline.lock"
DEFAULT_TTL_SECONDS = 24 * 3600


class OutputLockError(RuntimeError):
    """output 目录已被其他运行实例占用。"""


class OutputLock:
    def __init__(self, output_dir: str, ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 host: str | None = None, pid: int | None = None) -> None:
        self.output_dir = output_dir
        self.path = os.path.join(output_dir, LOCK_NAME)
        self.ttl_seconds = float(ttl_seconds or DEFAULT_TTL_SECONDS)
        self.host = host or socket.gethostname()
        self.pid = pid if pid is not None else os.getpid()
        self._held = False

    # ── 内部 ────────────────────────────────────────────────────────
    def _payload(self) -> dict:
        return {
            "pid": self.pid,
            "host": self.host,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "started_ts": time.time(),
        }

    def _read_holder(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _is_stale(self, holder: dict) -> bool:
        started = holder.get("started_ts")
        if not isinstance(started, (int, float)):
            # 内容不可解析：按 TTL 判定，避免把损坏锁当活锁永久阻断
            try:
                age = time.time() - os.path.getmtime(self.path)
            except OSError:
                return True
            return age > self.ttl_seconds
        if time.time() - float(started) > self.ttl_seconds:
            return True
        # Windows 上 os.kill(pid, 0) 会结束进程，不能用来探活；跨主机同样跳过
        if os.name == "nt" or holder.get("host") != self.host:
            return False
        return not _pid_alive(int(holder.get("pid") or 0))

    # ── 对外 ────────────────────────────────────────────────────────
    def acquire(self, force: bool = False) -> dict:
        os.makedirs(self.output_dir, exist_ok=True)
        payload = json.dumps(self._payload(), ensure_ascii=False)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                self._held = True
                return json.loads(payload)
            except FileExistsError:
                holder = self._read_holder()
                if force or self._is_stale(holder):
                    log.warning("回收陈旧 output 锁 %s（holder=%s/%s）",
                                self.path, holder.get("host"), holder.get("pid"))
                    try:
                        os.unlink(self.path)
                    except OSError:
                        pass
                    force = False
                    continue
                raise OutputLockError(
                    f"output 目录已被占用（pid={holder.get('pid')} host={holder.get('host')} "
                    f"started_at={holder.get('started_at')}）：{self.path}")
            except OSError as exc:
                raise OutputLockError(f"无法创建 output 锁 {self.path}: {exc}") from exc
        raise OutputLockError(f"无法获取 output 锁（回收后仍存在）: {self.path}")

    def release(self) -> None:
        if not self._held:
            return
        try:
            os.unlink(self.path)
        except OSError:
            pass
        self._held = False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
