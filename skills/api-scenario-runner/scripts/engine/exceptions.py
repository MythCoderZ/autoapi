"""结构化异常层次 — 让调用方能精确区分失败原因。"""
from __future__ import annotations

from typing import Any


class EngineError(Exception):
    """Engine 基类异常。"""

    def __init__(self, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.context = context or {}

    def as_dict(self) -> dict[str, Any]:
        return {
            "error_type": type(self).__name__,
            "message": str(self),
            "context": self.context,
        }


# ── 网络层 ──────────────────────────────────────────────────────────────────

class NetworkError(EngineError):
    """网络请求失败的统称。"""


class ConnectionRefusedError(NetworkError):
    """目标服务不可达 (DNS 解析失败/Connection refused)。"""


class TimeoutError(NetworkError):
    """请求超时 (connect timeout / read timeout)。"""


class HTTPStatusError(NetworkError):
    """收到非预期 HTTP 状态码, 但网络层本身通。"""

    def __init__(self, message: str, *, status_code: int,
                 url: str = "", context: dict[str, Any] | None = None) -> None:
        super().__init__(message, context=context)
        self.status_code = status_code
        self.url = url


# ── 鉴权层 ──────────────────────────────────────────────────────────────────

class AuthError(EngineError):
    """鉴权相关异常基类。"""


class TokenExpiredError(AuthError):
    """token 过期, 可以触发自动重登录。"""


class AuthConfigError(AuthError):
    """auth 配置缺失/不合法, 无法尝试自动登录。"""


class LoginFailedError(AuthError):
    """auto_login 收到非 2xx 响应, 凭据可能不对。"""


# ── 断言层 ──────────────────────────────────────────────────────────────────

class AssertionError(EngineError):
    """断言失败 (与 builtin AssertionError 同名, 但带 context)。"""

    def __init__(self, message: str, *, assertion_type: str = "",
                 expected: Any = None, actual: Any = None,
                 context: dict[str, Any] | None = None) -> None:
        super().__init__(message, context=context)
        self.assertion_type = assertion_type
        self.expected = expected
        self.actual = actual


class SchemaValidationError(AssertionError):
    """JSON schema 校验失败 — 环境漂移/响应结构变更。"""


# ── 变量层 ──────────────────────────────────────────────────────────────────

class VariableResolutionError(EngineError):
    """变量解析失败 (未知变量名 / 循环引用深度超限)。"""


class ExtractionError(EngineError):
    """extract 变量注入失败 (JSONPath 找不到 / transform 异常)。"""


# ── DB 层 ───────────────────────────────────────────────────────────────────

class DbError(EngineError):
    """DB 层异常基类。"""


class DbConnectionError(DbError):
    """驱动缺失 / 连接失败 (用户可选择忽略)。"""


class DbSecurityError(DbError):
    """SQL 安全红线触发 (非 SELECT / 标识符不合法)。"""


# ── Step 编排层 ──────────────────────────────────────────────────────────────

class StepExecutionError(EngineError):
    """单个 step 执行过程中的不可恢复错误。"""


class ConditionEvalError(EngineError):
    """condition/if 表达式不在白名单内或 eval 失败 (默认降级为跳过)。"""


class ParallelExecutionError(EngineError):
    """parallel block 中有 worker 抛异常, 且 continue_on_error=False。"""
