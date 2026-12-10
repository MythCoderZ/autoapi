"""统一环境变量池 — env_config.load_env_config()  （位于 api-test-pipeline）

P2-4：将散落在各子项目（detector / runner / auth_handler / db_helper）的环境变量
读取集中到单一事实源，避免配置漂移（如 detector 与 runner 用不同 base_url）。

设计约定（工程约束：禁止在场景文件中硬编码绝对 URL）：
  1. **优先级**：CLI 参数（显式传入） > 环境变量 > `.env` 文件 > 缺省值；
  2. **加载顺序**：`os.environ` 优先于 `.env`（真实环境配置覆盖本地开发文件）；
  3. **必填校验**：pipeline 入口调用 `validate_required()`，缺失必填项直接中止，
     不静默回退到假值（避免跑到一个错误的默认 host 上产生假失败）；
  4. **纯加载层**：本模块只读配置，不发起请求、不 import 子项目模块，不构成循环依赖。

支持配置项（统一命名 `API_*` / `DB_*`）：
  - API_BASE_URL        被测服务 base URL（必填）
  - API_TEST_USERNAME   鉴权测试用户名（可选，仅在需要 token 时）
  - API_TEST_PASSWORD   鉴权测试密码（可选）
  - DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME  数据库断言配置（可选）
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger("env_config")

# 可选键的缺省值（仅当未从 CLI/env/.env 读取到且该键允许缺省时使用）
_DEFAULTS: dict[str, Any] = {
    "API_BASE_URL": None,
    "API_TEST_USERNAME": None,
    "API_TEST_PASSWORD": None,
    "DB_HOST": "localhost",
    "DB_PORT": None,
    "DB_USER": "root",
    "DB_PASSWORD": "",
    "DB_NAME": "test",
}

# 必填键：缺失时 validate_required() 返回 False（pipeline 应中止）
_REQUIRED = ("API_BASE_URL",)

# 键名 → CLI/外部别名映射（允许调用方用更贴近领域的名字传入，如 base_url）
_ALIASES: dict[str, tuple[str, ...]] = {
    "API_BASE_URL": ("base_url", "API_BASE_URL"),
    "API_TEST_USERNAME": ("username", "API_TEST_USERNAME"),
    "API_TEST_PASSWORD": ("password", "API_TEST_PASSWORD"),
    "DB_HOST": ("db_host", "DB_HOST"),
    "DB_PORT": ("db_port", "DB_PORT"),
    "DB_USER": ("db_user", "DB_USER"),
    "DB_PASSWORD": ("db_password", "DB_PASSWORD"),
    "DB_NAME": ("db_name", "DB_NAME"),
}


def _read_env_file(path: Path) -> dict[str, str]:
    """读取 `.env` 文件（KEY=VALUE 每行，支持 # 注释与引号包裹）。"""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"").strip()
            if key:
                result[key] = val
    except OSError as e:
        log.warning("读取 .env 失败（忽略）: %s (%s)", path, e)
    return result


def load_env_config(
    cli_overrides: dict[str, Any] | None = None,
    env_file: str | Path | None = None,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """加载统一环境配置，返回规范化的配置 dict（键为 API_*/DB_*）。

    优先级（高 → 低）：CLI overrides > os.environ > .env 文件 > 缺省值。

    Args:
        cli_overrides: 显式传入的 CLI/参数值（如 {"base_url": "http://..."}）。
        env_file: 指定 .env 文件路径；None 时自动探测 cwd/.env（无则跳过）。
        cwd: 探测 .env 的工作目录，默认当前进程工作目录。
    """
    overrides = dict(cli_overrides or {})
    base_dir = Path(cwd) if cwd else Path.cwd()

    # 1) .env 文件（最低优先级，仅当未在真实环境变量中显式设置时兜底）
    env_path = Path(env_file) if env_file else base_dir / ".env"
    file_cfg = _read_env_file(env_path)

    cfg: dict[str, Any] = {}

    for key in _DEFAULTS:
        aliases = _ALIASES.get(key, (key,))
        # 3) 环境变量（真实配置优先于 .env 文件）
        env_val = None
        for a in aliases:
            if os.environ.get(a) is not None:
                env_val = os.environ.get(a)
                break
        if env_val is None:
            # 4) .env 文件兜底
            for a in aliases:
                if a in file_cfg:
                    env_val = file_cfg[a]
                    break
        cfg[key] = env_val if env_val is not None else _DEFAULTS[key]

    # 2) CLI overrides（最高优先级，显式传入覆盖一切）
    for key, aliases in _ALIASES.items():
        for a in aliases:
            if a in overrides and overrides[a] is not None:
                cfg[key] = overrides[a]
                break

    # DB_PORT 缺省值依赖于 DB 类型，此处仅保留显式值；调用方在解析 db 配置时补全。
    return cfg


def validate_required(cfg: dict[str, Any]) -> bool:
    """校验必填项是否齐全；缺失时记录错误并返回 False（调用方应中止）。"""
    missing = [k for k in _REQUIRED if not cfg.get(k)]
    if missing:
        log.error("环境配置缺少必填项: %s（请通过环境变量、.env 或 CLI 传入）", ", ".join(missing))
        return False
    return True


def require_env_config(
    cli_overrides: dict[str, Any] | None = None,
    env_file: str | Path | None = None,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """加载并校验的便捷入口：缺必填项直接抛出 ValueError（pipeline 启动即中止）。"""
    cfg = load_env_config(cli_overrides, env_file, cwd)
    if not validate_required(cfg):
        raise ValueError("环境配置不完整，无法启动 pipeline")
    return cfg
