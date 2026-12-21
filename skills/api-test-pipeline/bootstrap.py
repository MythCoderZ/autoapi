"""统一依赖校验 + 自动安装入口 — bootstrap.ensure_deps()  （位于 api-test-pipeline）

api-test-pipeline 是流水线编排入口，在**项目开始前**完成环境就绪检查：

  1. 检查关键运行时依赖是否齐全；
  2. 缺失的依赖默认自动安装（本地 `auto_install=True`）；CI（`CI=true`）或
     `API_PIPELINE_NO_AUTO_INSTALL=1` 时默认只校验不安装，可用参数显式覆盖；
  3. 自动安装失败：硬性依赖报错并返回 False（orchestrator 应退出）；可选依赖仅告警降级。

策略说明：早期设计是「缺失即明确报错、不做任何自动 pip install」。用户要求
「项目开始前进行环境检查，不存在的需要自动安装」，故默认开启自动安装；CI/生产
环境可通过 `auto_install=False`（或 CLI `--no-auto-install`）关闭静默安装行为。
依赖版本由各子项目 pyproject.toml 声明并锁定，自动安装使用当前解释器的
`python -m pip install <dist>`。

**归属**：bootstrap 是编排层（api-test-pipeline）的环境就绪工具，由 orchestrator
在启动时做全量探测；各子项目脚本单独运行时也从本目录引用（`sys.path` 指向
api-test-pipeline）以校验自身依赖。bootstrap 为纯校验库，不 import 任何子项目模块，
故不构成循环依赖。
"""
from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys
from typing import Iterable

log = logging.getLogger("bootstrap")


def auto_install_default() -> bool:
    """S7：默认是否自动安装依赖。

    用户明确要求"项目开始前环境检查、缺失自动安装"，因此本地默认开启；
    但 CI / 受限环境不得静默联网装包，故以下情况默认关闭（可由显式参数覆盖）：
      - 环境变量 `API_PIPELINE_NO_AUTO_INSTALL=1/true/yes`
      - 环境变量 `CI=true/1`（大多数 CI 平台内置）
    """
    if os.environ.get("API_PIPELINE_NO_AUTO_INSTALL", "").lower() in ("1", "true", "yes"):
        return False
    if os.environ.get("CI", "").lower() in ("1", "true", "yes"):
        return False
    return True

# 硬性运行时依赖（缺失必须解决）：pipeline 主链路执行所需。
# 仅列所有模块共同必需的最小集（yaml 被 detector/modeler/neg_modeler/
# runner/orchestrator 共用）；jsonschema 仅 assertion_engine 需要且自带降级，
# requests 仅 orchestrator/engine 需要，二者通过 require_* 参数按需开启。
_CORE_REQUIRED = {
    "yaml": "PyYAML",
}

# 执行器所需（engine 模式发起真实 HTTP 请求 / DB 断言）
_EXECUTOR_REQUIRED = {
    "requests": "requests",
    "jsonschema": "jsonschema",
}

# 数据库断言所需（至少一种可用即可，按被测项目实际使用）
_DB_OPTIONAL = {
    "pymysql": "PyMySQL",
    "psycopg2": "psycopg2",
}

# 可选增强（缺失时降级，不影响主链路；自动安装失败仅告警）
_OPTIONAL = {
    "tree_sitter": "tree-sitter",
    "tree_sitter_java": "tree-sitter-java",
}


def _importable(mod: str) -> bool:
    """模块是否可导入（ImportError 视为缺失）。"""
    try:
        importlib.import_module(mod)
        return True
    except ImportError:
        return False


def _install(dist: str) -> bool:
    """用当前解释器安装指定发行包。成功返回 True，失败返回 False。

    使用 `python -m pip` 而非裸 `pip`，避免 PATH 上无 pip 或 pip 指向别的解释器。
    """
    log.info("自动安装依赖: %s ...", dist)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", dist],
            capture_output=True, text=True, timeout=300,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        log.error("安装 %s 失败: %s", dist, e)
        return False
    if result.returncode != 0:
        tail = (result.stderr or result.stdout).strip().splitlines()[-3:]
        log.error("安装 %s 失败（rc=%s）: %s", dist, result.returncode, " | ".join(tail))
        return False
    log.info("已安装: %s", dist)
    return True


def _check(pkgs: dict[str, str], *, hard: bool, tag: str,
           auto_install: bool = True) -> list[str]:
    """检查依赖；缺失时（auto_install）自动安装并重试导入。

    返回**仍缺失**的发行包列表。hard=True 时缺失输出 error，否则输出 info（降级）。
    """
    missing: list[str] = []
    for mod, dist in pkgs.items():
        if _importable(mod):
            continue
        if auto_install and _install(dist) and _importable(mod):
            continue
        missing.append(dist)

    if missing:
        if hard:
            log.error(
                "缺少 %s依赖: %s。自动安装失败，请手动安装：pip install %s",
                tag, ", ".join(missing), " ".join(missing),
            )
        else:
            log.info("可选依赖 %s 缺失: %s（将降级处理）", tag, ", ".join(missing))
    return missing


def ensure_deps(optional: Iterable[str] | None = None,
                *,
                require_http: bool = False,
                require_db: bool = False,
                auto_install: bool | None = None) -> bool:
    """校验运行时依赖，缺失时按 auto_install 决定是否自动安装。

    Args:
        optional: 可选的增强依赖模块名列表（缺失仅告警，不中断）。
        require_http: 需要 HTTP 客户端（requests）与 schema 校验（jsonschema）。
        require_db: 需要数据库驱动（PyMySQL/psycopg2，至少一种可用即可）。
        auto_install: 缺失依赖是否自动 `pip install`；None 表示按
            `auto_install_default()` 判定（本地默认开、CI 默认关）。
    Returns:
        True 表示所有硬性依赖齐全（自动安装成功或原本就有）；
        False 表示存在硬性依赖缺失且自动安装失败（调用方应退出）。
    """
    if auto_install is None:
        auto_install = auto_install_default()
        if not auto_install:
            log.info("自动安装已关闭（CI / API_PIPELINE_NO_AUTO_INSTALL）→ 仅校验依赖")
    hard_missing = _check(_CORE_REQUIRED, hard=True, tag="核心", auto_install=auto_install)
    hard_missing += _check(_EXECUTOR_REQUIRED, hard=require_http, tag="执行器",
                           auto_install=auto_install)

    if require_db:
        # 数据库驱动至少需要一种可用（全部缺失才视为硬性缺失）
        db_missing = _check(_DB_OPTIONAL, hard=False, tag="数据库", auto_install=auto_install)
        if len(db_missing) == len(_DB_OPTIONAL):
            hard_missing.append("PyMySQL/psycopg2")

    if optional:
        _check({m: m.replace("_", "-") for m in optional}, hard=False, tag="可选",
               auto_install=auto_install)

    if hard_missing:
        return False
    return True


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="校验 API pipeline 运行时依赖（缺失自动安装）")
    ap.add_argument("--http", action="store_true", help="要求 requests（engine 执行）")
    ap.add_argument("--db", action="store_true", help="要求数据库驱动（DB 断言）")
    ap.add_argument("--optional", nargs="*", default=None,
                    help="可选增强依赖（如 tree_sitter tree_sitter_java）")
    ap.add_argument("--no-auto-install", action="store_true",
                    help="不自动安装缺失依赖，仅校验并报错（CI/生产用）")
    args = ap.parse_args()
    ok = ensure_deps(optional=args.optional, require_http=args.http, require_db=args.db,
                     auto_install=False if args.no_auto_install else None)
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
