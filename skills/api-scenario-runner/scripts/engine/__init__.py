"""engine 子包 — API Scenario Runner 核心引擎。

对外暴露的统一 API:
    from engine import VariablesPool, AuthHandler, DbHelper
    from engine import execute_step, run_scenario
    from engine import jsonpath_get, JsonPathEngine
    from engine.exceptions import EngineError, TimeoutError, AuthError, ...
"""
from .variable_pool import VariablesPool
from .auth_handler import AuthHandler
from .db_helper import DbHelper, run_db_asserts
from .assertion_engine import (
    run_status_assertion,
    run_jsonpath_assertions,
    run_header_assertions,
    run_schema_assertion,
)
from .extractor import extract_vars
from .step_executor import execute_step, RequestThrottle, configure_throttle, current_throttle
from .preflight_lint import lint_scenario as preflight_lint_scenario
from .output_lock import OutputLock, OutputLockError
from .jsonpath_engine import jsonpath_get
from .security_check import _env_safety_check, _step_safety_check
from .oracle_learner import OracleKnowledge, StatusLearner, JsonPathLearner, HeaderLearner
from .predict import Predictor
from .evolution import EvolutionEngine
from .capability_matrix import reconcile as reconcile_capabilities
from .hermetic import hermetic_validate, HermeticResult
from .telemetry import LLMCostLedger, build_cost_report
from .selector import select_cases
from .fixtures import load_fixtures
from .confidence import build_confidence, summarize_confidence
from .exceptions import (
    EngineError,
    NetworkError,
    ConnectionRefusedError,
    TimeoutError,
    HTTPStatusError,
    AuthError,
    TokenExpiredError,
    AuthConfigError,
    LoginFailedError,
    AssertionError,
    SchemaValidationError,
    VariableResolutionError,
    ExtractionError,
    DbError,
    DbConnectionError,
    DbSecurityError,
    StepExecutionError,
    ConditionEvalError,
    ParallelExecutionError,
)

__all__ = [
    "VariablesPool",
    "AuthHandler",
    "DbHelper",
    "run_db_asserts",
    "execute_step",
    "RequestThrottle",
    "configure_throttle",
    "current_throttle",
    "preflight_lint_scenario",
    "OutputLock",
    "OutputLockError",
    "extract_vars",
    "jsonpath_get",
    "run_status_assertion",
    "run_jsonpath_assertions",
    "run_header_assertions",
    "run_schema_assertion",
    "EngineError",
    "NetworkError",
    "ConnectionRefusedError",
    "TimeoutError",
    "HTTPStatusError",
    "AuthError",
    "TokenExpiredError",
    "AuthConfigError",
    "LoginFailedError",
    "AssertionError",
    "SchemaValidationError",
    "VariableResolutionError",
    "ExtractionError",
    "DbError",
    "DbConnectionError",
    "DbSecurityError",
    "StepExecutionError",
    "ConditionEvalError",
    "ParallelExecutionError",
    "OracleKnowledge",
    "StatusLearner",
    "JsonPathLearner",
    "HeaderLearner",
    "Predictor",
    "EvolutionEngine",
    "reconcile_capabilities",
    "hermetic_validate",
    "HermeticResult",
    "LLMCostLedger",
    "build_cost_report",
    "select_cases",
    "load_fixtures",
    "build_confidence",
    "summarize_confidence",
]
