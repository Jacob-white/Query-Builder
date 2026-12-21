"""
Base Database Connector Specification and Execution Protocol.
=============================================================
Defines the foundational connector contract for execution, transaction management,
statement timeout isolation, health checks, schema introspection, and security
governance boundaries.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import os
import re
import time
import types
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from typing import Any, NoReturn, Self, cast

from query_builder.ast_validator import validate_sql_ast
from query_builder.compiler import CompilationError, QueryCompiler
from query_builder.config import (
    SecurityConfig,
    get_security_config,
    security_explicitly_configured,
)
from query_builder.dialects import BaseDialect, get_dialect
from query_builder.egress_guard import egress_guard
from query_builder.exceptions import QueryBuilderError
from query_builder.executor import execute_cursor_query
from query_builder.middleware import (
    LifecycleInterceptor,
    MiddlewarePipeline,
    _is_mutating_sql,
)
from query_builder.models import QuerySpec
from query_builder.security import (
    SecurityError,
    apply_column_masking,
    calculate_ast_complexity,
    check_cartesian_products,
    collect_target_config,
    resolve_and_validate_target,
    scrub_secrets,
    validate_network_target,
)
from query_builder.telemetry import TelemetryCollector


class ConnectorError(Exception):
    """Base exception for all database connector failures."""


class DriverNotInstalledError(ConnectorError):
    """Raised when an optional third-party database driver is required but not installed."""


class ConnectionFailedError(ConnectorError):
    """Raised when establishing a connection to the target database fails."""


class QueryExecutionError(ConnectorError):
    """Raised when executing a database query fails."""


class IntrospectionError(ConnectorError):
    """Raised when schema introspection cannot complete successfully."""


_PASSTHROUGH_ERRORS: tuple[type[BaseException], ...] = (
    ConnectorError,
    QueryBuilderError,
    ValueError,
    TypeError,
    KeyError,
    TimeoutError,
    NotImplementedError,
)


def as_connector_error(exc: Exception) -> Exception:
    """Map an unexpected driver exception onto :class:`QueryExecutionError`.

    Our own error families (and plain argument/validation errors) pass through
    unchanged; anything else is a vendor exception and is wrapped, chained with
    ``from exc`` so the original stays available as ``__cause__``.
    """
    if isinstance(exc, _PASSTHROUGH_ERRORS):
        return exc
    try:
        detail = str(exc)
    except Exception:  # noqa: BLE001 - a vendor __str__ may itself fail
        detail = repr(exc.args)
    message = f"{type(exc).__name__}: {detail}"
    wrapped: Exception
    try:
        # Also an instance of the vendor class, so existing ``except sqlite3.Error`` /
        # ``except psycopg.Error`` handlers keep working alongside ``except ConnectorError``.
        cls = cast("Any", _compat_class)(type(exc))  # lru_cache rejects type[...] keys
        wrapped = cls.__new__(cls)
        # vendor ``__str__``/``__repr__`` may read attributes set in their ``__init__``
        wrapped.__dict__.update(getattr(exc, "__dict__", {}))
        BaseException.__init__(wrapped, message)
        str(wrapped)
        repr(wrapped)
    except Exception:  # noqa: BLE001 - layout conflict or vendor str() needing real state
        wrapped = QueryExecutionError(message)
    wrapped.__cause__ = exc
    return wrapped


@functools.lru_cache(maxsize=256)
def _compat_class(vendor: type[BaseException]) -> type[QueryExecutionError]:
    return type(
        f"QueryExecutionError[{vendor.__name__}]",
        (QueryExecutionError, vendor),
        {"__module__": QueryExecutionError.__module__},
    )


def enforce_spec_security_limits(
    spec_dict: dict[str, Any],
    sec: SecurityConfig,
    *,
    default_limit_cap: int | None = None,
) -> int:
    """Enforces AST complexity, cartesian-product, join-depth, and max-row limits on ``spec_dict``."""
    complexity = calculate_ast_complexity(spec_dict)
    if (
        sec.execution.max_complexity_score > 0
        and complexity > sec.execution.max_complexity_score
    ):
        raise SecurityError(
            f"AST complexity score ({complexity}) exceeds maximum allowed limit ({sec.execution.max_complexity_score})."
        )
    if sec.execution.prevent_cartesian_products:
        check_cartesian_products(spec_dict)
    joins = spec_dict.get("joins", [])
    if sec.execution.max_join_depth > 0 and len(joins) > sec.execution.max_join_depth:
        raise SecurityError(
            f"Query join depth ({len(joins)}) exceeds maximum allowed limit ({sec.execution.max_join_depth})."
        )
    spec_limit = spec_dict.get("limit")
    if spec_limit is None:
        if default_limit_cap is not None:
            spec_dict["limit"] = min(default_limit_cap, sec.execution.max_rows_limit)
        else:
            spec_dict["limit"] = sec.execution.max_rows_limit
    elif int(spec_limit) > sec.execution.max_rows_limit:
        spec_dict["limit"] = sec.execution.max_rows_limit
    return complexity


@functools.lru_cache(maxsize=64)
def _compile_sensitive_patterns(
    patterns: tuple[str, ...],
) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p) for p in patterns)


def finalize_rows_with_security(
    dict_rows: list[dict[str, Any]],
    sec: SecurityConfig,
    roles: Sequence[Any] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Clamps result rows to ``max_rows_limit`` and applies sensitive-column masking for non-admins."""
    truncated = False
    if len(dict_rows) > sec.execution.max_rows_limit:
        dict_rows = dict_rows[: sec.execution.max_rows_limit]
        truncated = True

    if sec.privacy.sensitive_column_patterns and dict_rows:
        is_admin = bool(roles and any(str(r).lower() == "admin" for r in roles))
        if not is_admin:
            compiled_pats = _compile_sensitive_patterns(
                tuple(sec.privacy.sensitive_column_patterns)
            )
            strat = sec.privacy.masking_strategy
            col_cache: dict[Any, bool] = {}

            def _is_sensitive_col(col_k: Any) -> bool:
                hit = col_cache.get(col_k)
                if hit is None:
                    col_str = str(col_k)
                    hit = any(p.search(col_str) for p in compiled_pats)
                    col_cache[col_k] = hit
                return hit

            first_row = dict_rows[0]
            if isinstance(first_row, dict):
                sens_cols = [col_k for col_k in first_row if _is_sensitive_col(col_k)]
                first_keys = first_row.keys()
            else:
                sens_cols = []
                first_keys = None

            masked_rows: list[Any] = []
            for row in dict_rows:
                if isinstance(row, dict):
                    if first_keys is not None and row.keys() == first_keys:
                        if not sens_cols:
                            masked_rows.append(row)
                            continue
                        row_copy = dict(row)
                        for col_k in sens_cols:
                            row_copy[col_k] = apply_column_masking(
                                row_copy[col_k], strategy=strat
                            )
                        masked_rows.append(row_copy)
                    else:
                        row_sens = [col_k for col_k in row if _is_sensitive_col(col_k)]
                        if not row_sens:
                            masked_rows.append(row)
                            continue
                        row_copy = dict(row)
                        for col_k in row_sens:
                            row_copy[col_k] = apply_column_masking(
                                row_copy[col_k], strategy=strat
                            )
                        masked_rows.append(row_copy)
                else:
                    masked_rows.append(row)
            dict_rows = masked_rows

    return dict_rows, truncated


def raise_mapped(exc: Exception) -> NoReturn:
    """Re-raise ``exc`` unchanged if it is ours, else as a chained ``QueryExecutionError``."""
    mapped = as_connector_error(exc)
    if mapped is exc:
        raise exc
    raise mapped from exc


def effective_network_config(
    owner: Any, security_config: SecurityConfig | None = None
) -> Any:
    """The ``NetworkSecurityConfig`` that applies to ``owner`` (env overrides folded in), or
    ``None`` when security is disabled. Shared by the sync and async connector bases."""
    sec = security_config or getattr(owner, "security", None) or get_security_config()
    if not sec or not sec.network:
        return None
    net_cfg = sec.network
    # The permissive "nothing configured" defaults apply only when neither the connector nor the
    # application (configure_security / configure_query_builder / --profile) chose a policy.
    if not getattr(owner, "_explicit_security", False) and not (
        security_explicitly_configured()
    ):
        net_cfg = copy.copy(net_cfg)
        if "QB_ALLOW_PRIVATE_NETWORKS" in os.environ:
            from query_builder.config import _parse_bool

            net_cfg.allow_private_networks = _parse_bool(
                os.environ["QB_ALLOW_PRIVATE_NETWORKS"], "QB_ALLOW_PRIVATE_NETWORKS"
            )
        elif "QB_SECURITY_PROFILE" not in os.environ:
            net_cfg.allow_private_networks = True
        if "QB_ENFORCE_TLS" in os.environ:
            from query_builder.config import _parse_bool

            net_cfg.enforce_tls = _parse_bool(
                os.environ["QB_ENFORCE_TLS"], "QB_ENFORCE_TLS"
            )
        elif "QB_SECURITY_PROFILE" not in os.environ:
            net_cfg.enforce_tls = False
    return net_cfg


#: Connector entry points that can open a connection; each runs under the egress guard.
_EGRESS_GUARDED_METHODS = (
    "execute",
    "execute_raw",
    "introspect_schema",
    "test_connection",
)


def _egress_guarded(fn: Any) -> Any:
    if getattr(fn, "_egress_guarded", False):
        return fn

    @functools.wraps(fn)
    def guarded(self: Any, *args: Any, **kw: Any) -> Any:
        with egress_guard(self._network_policy_config()):
            return fn(self, *args, **kw)

    guarded._egress_guarded = True  # type: ignore[attr-defined]
    return guarded


class BaseConnector(ABC):
    """
    Abstract base database connector providing standardized query compilation,
    read-only transaction execution, statement timeout guards, schema introspection,
    and automated security sandboxing boundaries.
    """

    dialect_name: str = "postgres"
    default_timeout_ms: int = 5000

    #: How strongly the engine can enforce a read-only session (see ``apply_read_only``):
    #: ``"enforced"`` (the engine refuses writes), ``"best_effort"`` (the statement is sent
    #: but the engine/driver may not honour it), ``"none"`` (no mechanism available; rely
    #: on a read-only database role).  Documented per engine in docs/THREAT_MODEL.md.
    read_only_support: str = "none"

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "execute_raw" in cls.__dict__:
            orig_raw = cls.execute_raw
            if not getattr(orig_raw, "_error_mapped", False):

                @functools.wraps(orig_raw)
                def mapped_execute_raw(self: Any, *args: Any, **kw: Any) -> Any:
                    try:
                        return orig_raw(self, *args, **kw)
                    except Exception as exc:
                        self._raise_raw_error(exc)

                mapped_execute_raw._error_mapped = True  # type: ignore[attr-defined]
                cls.execute_raw = mapped_execute_raw  # type: ignore[method-assign]
        if "connect" in cls.__dict__:
            orig_connect = cls.connect
            if not getattr(orig_connect, "_security_wrapped", False):

                @functools.wraps(orig_connect)
                def wrapped_connect(self: Any, *args: Any, **kw: Any) -> Any:
                    self._validate_network_target()
                    self._pin_network_target()
                    try:
                        with egress_guard(self._network_policy_config()):
                            conn = orig_connect(self, *args, **kw)
                            self._ensure_read_only(conn)
                        return conn
                    except Exception as exc:
                        scrubbed = self._scrub_exception(exc)
                        if scrubbed is exc:
                            raise
                        if scrubbed.__cause__ is not None:
                            raise scrubbed from scrubbed.__cause__
                        raise scrubbed from None

                wrapped_connect._security_wrapped = True  # type: ignore[attr-defined]
                cls.connect = wrapped_connect  # type: ignore[method-assign]  # intentional wrap
        for name in _EGRESS_GUARDED_METHODS:
            fn = cls.__dict__.get(name)
            if callable(fn) and not getattr(fn, "_egress_guarded", False):
                setattr(cls, name, _egress_guarded(fn))

    def __init__(
        self,
        connection: Any = None,
        cursor: Any = None,
        dialect: str | BaseDialect | None = None,
        middleware: MiddlewarePipeline | list[LifecycleInterceptor] | None = None,
        security: SecurityConfig | None = None,
        **config: Any,
    ) -> None:
        self._connection = connection
        self._cursor = cursor
        self.config = config
        self.middleware = MiddlewarePipeline.ensure(middleware)
        self.telemetry_collector: TelemetryCollector = TelemetryCollector()

        self._explicit_security: bool = security is not None
        self.security: SecurityConfig = (
            security if security is not None else get_security_config()
        )

        if dialect is not None:
            self.dialect = (
                dialect if isinstance(dialect, BaseDialect) else get_dialect(dialect)
            )
            self.dialect_name = self.dialect.name
        else:
            self.dialect = get_dialect(self.dialect_name)

    def __repr__(self) -> str:
        mask = (
            getattr(self, "security", None) is None
            or self.security.logging.mask_credentials
        )
        patterns = (
            self.security.logging.sensitive_key_patterns
            if getattr(self, "security", None)
            else None
        )
        safe_config = (
            scrub_secrets(self.config, patterns=patterns) if mask else self.config
        )
        return f"<{self.__class__.__name__}(dialect={self.dialect_name!r}, config={safe_config!r})>"

    def __str__(self) -> str:
        mask = (
            getattr(self, "security", None) is None
            or self.security.logging.mask_credentials
        )
        patterns = (
            self.security.logging.sensitive_key_patterns
            if getattr(self, "security", None)
            else None
        )
        safe_config = (
            scrub_secrets(self.config, patterns=patterns) if mask else self.config
        )
        return f"{self.__class__.__name__}(dialect={self.dialect_name}, config={safe_config})"

    @property
    def effective_network_config(self) -> Any:
        return effective_network_config(self, self.security)

    def _validate_network_target(
        self, security_config: SecurityConfig | None = None
    ) -> None:
        ctx = self._network_context(security_config)
        if ctx is None:
            return
        net_cfg, target_config = ctx
        validate_network_target(
            config=target_config,
            network_config=net_cfg,
        )

    def _pin_network_target(self) -> None:
        """Resolves the configured host ONCE, validates every address, and remembers the
        validated address in ``self._pinned_target`` for the connector to connect to.

        Only plain ``host``/``hostname``/``server`` configs are pinnable; URL/DSN based
        drivers resolve internally and are documented as not pinnable.
        """
        self._pinned_target = None
        ctx = self._network_context(None)
        if ctx is None:
            return
        net_cfg, target_config = ctx
        if not getattr(net_cfg, "pin_resolved_addresses", True):
            return
        host = None
        for key in ("host", "hostname", "server"):
            if isinstance(target_config.get(key), str) and target_config[key].strip():
                host = target_config[key].strip()
                break
        if host is None or "://" in host:
            return
        port = target_config.get("port")
        try:
            port = int(port) if port is not None else None
        except (TypeError, ValueError):
            return
        self._pinned_target = resolve_and_validate_target(
            host,
            port,
            net_cfg,
            resolver=getattr(self, "_dns_resolver", None),
            fail_closed=bool(getattr(net_cfg, "fail_closed_on_dns_error", False)),
        )

    def pinned_connect_config(self, address_key: str = "hostaddr") -> dict[str, Any]:
        """``self.config`` plus ``address_key=<validated IP>`` when the host was pinned.

        For drivers that accept a separate numeric address next to the hostname (libpq's
        ``hostaddr``): the hostname is still used for TLS verification, but no DNS lookup
        happens at connect time.
        """
        cfg = dict(self.config)
        target = getattr(self, "_pinned_target", None)
        if target is not None and target.pinned_address and not cfg.get(address_key):
            cfg[address_key] = target.pinned_address
        return cfg

    def _network_policy_config(self) -> Any:
        """The network policy the egress guard enforces for this connector (or ``None``)."""
        return effective_network_config(self)

    def _network_context(
        self, security_config: SecurityConfig | None
    ) -> tuple[Any, dict[str, Any]] | None:
        net_cfg = effective_network_config(self, security_config)
        if net_cfg is None:
            return None

        target_config = collect_target_config(self)

        return net_cfg, target_config

    def validate_network(self, security_config: SecurityConfig | None = None) -> None:
        """Validates network egress target against active network security policy."""
        self._validate_network_target(security_config)

    def _scrub_exception(
        self,
        exc: Exception,
        security_config: SecurityConfig | None = None,
    ) -> Exception:
        """Sanitizes exception messages and causes so sensitive credentials are never leaked."""
        sec = security_config or getattr(self, "security", None)
        if sec and not sec.logging.mask_credentials:
            return exc

        patterns = sec.logging.sensitive_key_patterns if sec else None
        clean_msg = scrub_secrets(str(exc), patterns=patterns)

        has_dirty_cause = False
        if exc.__cause__ is not None:
            clean_cause_msg = scrub_secrets(str(exc.__cause__), patterns=patterns)
            has_dirty_cause = clean_cause_msg != str(exc.__cause__)

        if clean_msg == str(exc) and not has_dirty_cause:
            return exc

        exc_cls = type(exc)
        try:
            new_exc = exc_cls(clean_msg)
        except Exception:  # noqa: BLE001
            new_exc = ConnectionFailedError(clean_msg)

        if exc.__cause__ is not None:
            clean_cause_msg = scrub_secrets(str(exc.__cause__), patterns=patterns)
            cause_cls = type(exc.__cause__)
            try:
                new_cause = cause_cls(clean_cause_msg)
            except Exception:  # noqa: BLE001
                new_cause = Exception(clean_cause_msg)
            new_exc.__cause__ = new_cause
        else:
            new_exc.__cause__ = None

        new_exc.__traceback__ = exc.__traceback__
        return new_exc

    @abstractmethod
    def connect(self) -> Any:
        """Establishes or returns an active database connection."""

    def close(self) -> None:
        """Closes the active connection if managed by this connector."""
        if self._cursor is not None:
            with contextlib.suppress(Exception):
                self._cursor.close()
            self._cursor = None

        if self._connection is not None:
            with contextlib.suppress(Exception):
                self._connection.close()
            self._connection = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        self.close()

    @contextlib.contextmanager
    def get_cursor(self) -> Iterator[Any]:
        """Context manager yielding a DB-API 2.0 cursor."""
        if self._cursor is not None:
            yield self._cursor
            return

        conn = self.connect()
        if hasattr(conn, "cursor"):
            cur = conn.cursor()
            try:
                yield cur
            finally:
                with contextlib.suppress(Exception):
                    cur.close()
        else:
            yield conn

    def apply_read_only(self, connection: Any) -> None:
        """Hook: make ``connection`` refuse writes at the DATABASE (defense in depth).

        Called automatically from the wrapped ``connect()`` whenever
        ``security.execution.enforce_read_only_session`` is on, once per connection object,
        so a connector cannot forget it.  Engines without a mechanism keep this no-op
        (``read_only_support == "none"``).  Raising here fails the connection closed.
        """
        return None

    def _ensure_read_only(self, connection: Any) -> None:
        if connection is None:
            return
        sec = getattr(self, "security", None)
        if sec is None or not sec.execution.enforce_read_only_session:
            return
        if getattr(self, "_read_only_applied_to", None) is connection:
            return
        self.apply_read_only(connection)
        self._read_only_applied_to = connection

    def prepare_raw_sql(self, sql: str, params: list[Any]) -> tuple[str, list[Any]]:
        """Hook: adapt a caller-supplied raw SQL string for the driver (default: unchanged).

        Runs after the safety checks, so validators always see the statement as written.
        """
        return sql, params

    def apply_statement_timeout(self, cursor: Any, timeout_ms: int) -> None:
        """Hook for dialect-specific statement timeout configuration."""
        # Base implementation is a no-op; subclasses override with dialect-specific SQL.
        return None

    def test_connection(self) -> dict[str, Any]:
        """Validates connection health and returns dialect and engine metadata."""
        start = time.perf_counter()
        with self.get_cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        latency_ms = (time.perf_counter() - start) * 1000.0
        return {
            "status": "healthy",
            "dialect": self.dialect_name,
            "latency_ms": round(latency_ms, 2),
        }

    def _raise_raw_error(self, exc: Exception) -> NoReturn:
        """Scrubs credentials before mapping a raw-execution failure to ConnectorError."""
        scrubbed = self._scrub_exception(exc)
        raise_mapped(scrubbed)

    def _connection_cache_fingerprint(self) -> str:
        """Non-secret SHA256 fingerprint distinguishing distinct connector targets."""
        import hashlib

        cfg_items = sorted((str(k), repr(v)) for k, v in self.config.items())
        raw_id = repr(
            (
                type(self).__name__,
                self.dialect_name,
                getattr(self, "database", None),
                getattr(self, "host", None),
                getattr(self, "port", None),
                cfg_items,
            )
        )
        return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()

    def execute_raw(
        self, sql: str, params: list[Any] | None = None
    ) -> tuple[list[str], list[dict[str, Any]], float]:
        """Executes a raw SQL statement against a cursor and maps rows to dicts."""
        try:
            with self.get_cursor() as cur:
                return execute_cursor_query(cur, sql, params)
        except Exception as exc:
            self._raise_raw_error(exc)

    execute_raw._error_mapped = True  # type: ignore[attr-defined]

    def _process_raw_query_sync(
        self,
        sql: str | None,
        params: list[Any] | None,
        sec: SecurityConfig,
        validate_ast: bool,
        pipeline: MiddlewarePipeline,
        ctx: dict[str, Any],
        timeout: int | None,
    ) -> tuple[bool, Any]:
        if sql is None:
            raise CompilationError(
                "Specification must be a dictionary or dataclass instance."
            )
        main_sql = sql
        main_params = params or []
        count_sql = ""
        count_params: list[Any] = []
        compiled_spec: dict[str, Any] = {
            "table": "raw_query",
            "limit": 50,
            "offset": 0,
        }

        if sec.execution.enforce_read_only_session and _is_mutating_sql(main_sql):
            raise SecurityError(
                f"Read-only session violation: mutating statement detected in '{main_sql[:60]}'."
            )

        if validate_ast and sec.validation.validate_ast:
            v_res = validate_sql_ast(main_sql, dialect=self.dialect_name)
            if not v_res["valid"]:
                raise SecurityError(
                    f"Generated query failed AST safety validation: {v_res['message']}"
                )

        execution_plan = {
            "main_sql": main_sql,
            "main_params": main_params,
            "count_sql": count_sql,
            "count_params": count_params,
            "spec": compiled_spec,
        }
        short_circuited, result_or_plan = pipeline.run_pre_execute(execution_plan, ctx)
        if short_circuited:
            return True, pipeline.run_post_execute(result_or_plan, ctx)

        main_sql, main_params = self.prepare_raw_sql(main_sql, main_params)
        try:
            with self.get_cursor() as cur:
                if timeout is not None:
                    self.apply_statement_timeout(cur, timeout)
                col_names, dict_rows, latency_ms = execute_cursor_query(
                    cur, main_sql, main_params
                )
        except Exception as db_exc:
            from query_builder.connectors.base import raise_mapped

            raise_mapped(db_exc)

        return False, {
            "main_sql": main_sql,
            "main_params": main_params,
            "compiled_spec": compiled_spec,
            "col_names": col_names,
            "dict_rows": dict_rows,
            "latency_ms": latency_ms,
            "total_count": len(dict_rows),
            "spec_table": "unknown",
        }

    def _process_spec_query_sync(
        self,
        spec: Any,
        schema: dict[str, Any] | None,
        user_id: Any,
        sec: SecurityConfig,
        validate_ast: bool,
        pipeline: MiddlewarePipeline,
        ctx: dict[str, Any],
        timeout: int | None,
        kwargs: dict[str, Any],
    ) -> tuple[bool, Any]:
        if not isinstance(spec, dict) and not hasattr(spec, "__dict__"):
            raise CompilationError(
                "Specification must be a dictionary or dataclass instance."
            )

        spec_dict = (
            dict(spec)
            if isinstance(spec, dict)
            else {k: v for k, v in spec.__dict__.items() if not k.startswith("_")}
        )
        spec_table = spec_dict.get("table", "unknown")

        complexity = calculate_ast_complexity(spec_dict)
        ctx["ast_complexity"] = complexity
        if (
            sec.execution.max_complexity_score > 0
            and complexity > sec.execution.max_complexity_score
        ):
            raise SecurityError(
                f"AST complexity score ({complexity}) exceeds maximum allowed limit ({sec.execution.max_complexity_score})."
            )
        if sec.execution.prevent_cartesian_products:
            check_cartesian_products(spec_dict)
        joins = spec_dict.get("joins", [])
        if (
            sec.execution.max_join_depth > 0
            and len(joins) > sec.execution.max_join_depth
        ):
            raise SecurityError(
                f"Query join depth ({len(joins)}) exceeds maximum allowed limit ({sec.execution.max_join_depth})."
            )
        spec_limit = spec_dict.get("limit")
        if spec_limit is None or int(spec_limit) > sec.execution.max_rows_limit:
            spec_dict["limit"] = sec.execution.max_rows_limit

        compiled_spec = pipeline.run_pre_compile(spec_dict, ctx)
        spec_table = compiled_spec.get("table", spec_table)

        resolved_tenant_id = kwargs.get(
            "tenant_id",
            compiled_spec.get("tenant_id")
            if isinstance(compiled_spec, dict)
            else getattr(compiled_spec, "tenant_id", None),
        )
        compiler = QueryCompiler(
            spec=compiled_spec,
            schema=schema,
            user_id=user_id,
            force_user_filter=bool(user_id),
            dialect=self.dialect,
            tenant_id=resolved_tenant_id,
        )
        main_sql, main_params, count_sql, count_params = compiler.compile()

        compilation: dict[str, Any] = {
            "main_sql": main_sql,
            "main_params": main_params,
            "count_sql": count_sql,
            "count_params": count_params,
        }
        compilation = pipeline.run_post_compile(compilation, ctx)
        main_sql = compilation["main_sql"]
        main_params = compilation["main_params"]
        count_sql = compilation["count_sql"]
        count_params = compilation["count_params"]

        if validate_ast:
            v_main = validate_sql_ast(main_sql, dialect=self.dialect_name)
            if not v_main["valid"]:
                raise SecurityError(
                    f"Generated query failed AST safety validation: {v_main['message']}"
                )
            v_count = validate_sql_ast(count_sql, dialect=self.dialect_name)
            if not v_count["valid"]:
                raise SecurityError(
                    f"Generated count query failed AST safety validation: {v_count['message']}"
                )

        if sec.execution.enforce_read_only_session:
            if main_sql and _is_mutating_sql(main_sql):
                raise SecurityError(
                    f"Read-only session violation: mutating statement detected in '{main_sql[:60]}'."
                )
            if count_sql and _is_mutating_sql(count_sql):
                raise SecurityError(
                    f"Read-only session violation: mutating statement detected in '{count_sql[:60]}'."
                )

        execution_plan = {
            "main_sql": main_sql,
            "main_params": main_params,
            "count_sql": count_sql,
            "count_params": count_params,
            "spec": compiled_spec,
        }

        short_circuited, result_or_plan = pipeline.run_pre_execute(execution_plan, ctx)
        if short_circuited:
            return True, pipeline.run_post_execute(result_or_plan, ctx)

        try:
            with self.get_cursor() as cur:
                if timeout is not None:
                    self.apply_statement_timeout(cur, timeout)

                if count_params:
                    cur.execute(count_sql, count_params)
                else:
                    cur.execute(count_sql)
                count_row = cur.fetchone()
                total_count = count_row[0] if (count_row and len(count_row) > 0) else 0

                col_names, dict_rows, latency_ms = execute_cursor_query(
                    cur, main_sql, main_params
                )
        except Exception as db_exc:
            from query_builder.connectors.base import raise_mapped

            raise_mapped(db_exc)

        return False, {
            "main_sql": main_sql,
            "main_params": main_params,
            "compiled_spec": compiled_spec,
            "col_names": col_names,
            "dict_rows": dict_rows,
            "latency_ms": latency_ms,
            "total_count": total_count,
            "spec_table": spec_table,
        }

    def _setup_execution_context(
        self,
        statement_timeout_ms: int | None,
        timeout_ms: int | None,
        security: SecurityConfig | None,
        context: dict[str, Any] | None,
        middleware: MiddlewarePipeline | list[LifecycleInterceptor] | None,
    ) -> tuple[SecurityConfig, int, dict[str, Any], MiddlewarePipeline]:
        sec = security or getattr(self, "security", None) or get_security_config()
        timeout = (
            timeout_ms
            if timeout_ms is not None
            else (
                statement_timeout_ms
                if statement_timeout_ms is not None
                else (sec.execution.statement_timeout_ms or self.default_timeout_ms)
            )
        )
        if timeout <= 0:
            raise ValueError("statement_timeout_ms must be positive.")

        ctx = context if context is not None else {}
        ctx.setdefault("statement_timeout_ms", timeout)
        ctx.setdefault("security", sec)

        pipeline = (
            MiddlewarePipeline.ensure(middleware)
            if middleware is not None
            else self.middleware
        )
        return sec, timeout, ctx, pipeline

    def _check_cache(
        self,
        spec: dict[str, Any] | QuerySpec | None,
        sql: str | None,
        params: list[Any] | None,
        use_cache: bool,
        tenant_id: Any,
        *,
        sec: SecurityConfig | None = None,
        ctx: dict[str, Any] | None = None,
        user_id: Any = None,
        kwargs: dict[str, Any] | None = None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        if not use_cache:
            return None, None
        from query_builder.cache import compute_cache_key, get_global_cache

        kw = kwargs or {}
        target = spec if spec is not None else {"sql": sql, "params": params or []}
        t_ctx = ctx.get("tenant_context") if isinstance(ctx, dict) else None
        ctx_roles = getattr(t_ctx, "roles", None) or kw.get("roles") or []
        eff_user = (
            user_id
            if user_id is not None
            else (
                getattr(t_ctx, "user_id", None)
                if t_ctx is not None
                else ctx.get("user_id")
                if isinstance(ctx, dict)
                else None
            )
        )
        eff_tenant = kw.get(
            "tenant_id", getattr(t_ctx, "tenant_id", None) if t_ctx else tenant_id
        )
        eff_limit = (
            spec.get("limit")
            if isinstance(spec, dict)
            else getattr(spec, "limit", None)
            if spec is not None
            else kw.get("limit")
        )
        eff_offset = (
            spec.get("offset")
            if isinstance(spec, dict)
            else getattr(spec, "offset", None)
            if spec is not None
            else kw.get("offset")
        )
        conn_fp = (
            self._connection_cache_fingerprint()
            if hasattr(self, "_connection_cache_fingerprint")
            else None
        )
        masking_key = (
            {
                "patterns": list(sec.privacy.sensitive_column_patterns),
                "strategy": sec.privacy.masking_strategy,
                "roles": sorted(str(r).lower() for r in ctx_roles),
            }
            if sec is not None
            else None
        )
        cache_key = compute_cache_key(
            target,
            dialect=self.dialect_name,
            tenant_id=eff_tenant,
            connection_key=conn_fp,
            user_id=eff_user,
            masking_key=masking_key,
            limit=eff_limit,
            offset=eff_offset,
            max_rows_limit=sec.execution.max_rows_limit if sec is not None else None,
        )
        cached_res = get_global_cache().get(cache_key)
        if cached_res is not None and isinstance(cached_res, dict):
            res_copy = dict(cached_res)
            res_copy["cached"] = True
            return cache_key, res_copy
        return cache_key, None

    def _handle_execution_error(
        self,
        exc: Exception,
        sec: SecurityConfig,
        pipeline: MiddlewarePipeline,
        ctx: dict[str, Any],
        spec_table: str,
        user_id: Any,
    ) -> Exception:
        scrubbed_exc = self._scrub_exception(exc, security_config=sec)
        pipeline.run_error(scrubbed_exc, ctx)
        if sec and sec.logging.emit_audit_events:
            t_id = (
                getattr(ctx.get("tenant_context"), "tenant_id", None)
                if ctx is not None
                else None
            )
            self.telemetry_collector.record_audit_event(
                event_type="query_execution",
                action="execute",
                resource=str(spec_table),
                status="error",
                tenant_id=t_id,
                user_id=str(user_id) if user_id is not None else None,
                error_message=str(scrubbed_exc),
                details={"dialect": self.dialect_name},
            )
        return scrubbed_exc

    def _finalize_execution_result_sync(
        self,
        process_res: dict[str, Any],
        sec: SecurityConfig,
        pipeline: MiddlewarePipeline,
        ctx: dict[str, Any],
        user_id: Any,
        use_cache: bool,
        cache_key: str | None,
        cache_ttl: int,
    ) -> dict[str, Any]:
        main_sql = process_res["main_sql"]
        main_params = process_res["main_params"]
        compiled_spec = process_res["compiled_spec"]
        col_names = process_res["col_names"]
        dict_rows = process_res["dict_rows"]
        latency_ms = process_res["latency_ms"]
        total_count = process_res["total_count"]
        spec_table = process_res["spec_table"]

        limit = int(compiled_spec.get("limit", 50))
        offset = int(compiled_spec.get("offset", 0))

        truncated = False
        if len(dict_rows) > sec.execution.max_rows_limit:
            dict_rows = dict_rows[: sec.execution.max_rows_limit]
            truncated = True

        if sec.privacy.sensitive_column_patterns and dict_rows:
            t_ctx = ctx.get("tenant_context")
            is_admin = bool(
                t_ctx
                and any(str(r).lower() == "admin" for r in getattr(t_ctx, "roles", []))
            )
            if not is_admin:
                compiled_pats = [
                    re.compile(p) for p in sec.privacy.sensitive_column_patterns
                ]
                strat = sec.privacy.masking_strategy
                masked_rows = []
                for row in dict_rows:
                    if isinstance(row, dict):
                        row_copy = dict(row)
                        for col_k, col_v in row_copy.items():
                            if any(p.search(str(col_k)) for p in compiled_pats):
                                row_copy[col_k] = apply_column_masking(
                                    col_v, strategy=strat
                                )
                        masked_rows.append(row_copy)
                    else:
                        masked_rows.append(row)
                dict_rows = masked_rows

        raw_result = {
            "sql": main_sql,
            "params": [str(p) for p in main_params],
            "columns": col_names,
            "rows": dict_rows,
            "count": total_count,
            "limit": limit,
            "offset": offset,
            "page": (offset // limit) + 1 if limit else 1,
            "latency_ms": round(latency_ms, 2),
            "dialect": self.dialect_name,
        }
        if truncated:
            raw_result["truncated"] = True

        if sec.logging.emit_audit_events:
            t_id = getattr(ctx.get("tenant_context"), "tenant_id", None)
            self.telemetry_collector.record_audit_event(
                event_type="query_execution",
                action="execute",
                resource=str(spec_table),
                status="success",
                tenant_id=t_id,
                user_id=str(user_id) if user_id is not None else None,
                details={
                    "dialect": self.dialect_name,
                    "row_count": len(dict_rows),
                    "total_count": total_count,
                    "latency_ms": round(latency_ms, 2),
                },
            )
            self.telemetry_collector.record_execution(
                sql=main_sql,
                latency_ms=latency_ms,
                row_count=len(dict_rows),
                status="success",
                dialect=self.dialect_name,
                tenant_id=t_id,
                user_id=str(user_id) if user_id is not None else None,
                parameters=main_params,
                redact_parameters=sec.logging.redact_parameters,
            )

        raw_result["cached"] = False
        if use_cache and cache_key is not None:
            from query_builder.cache import get_global_cache

            get_global_cache().set(cache_key, raw_result, ttl=cache_ttl)

        return pipeline.run_post_execute(raw_result, ctx)

    def execute(
        self,
        spec: dict[str, Any] | QuerySpec | None = None,
        schema: dict[str, Any] | None = None,
        user_id: Any = None,
        statement_timeout_ms: int | None = None,
        validate_ast: bool = True,
        middleware: MiddlewarePipeline | list[LifecycleInterceptor] | None = None,
        context: dict[str, Any] | None = None,
        *,
        sql: str | None = None,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
        security: SecurityConfig | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """
        Compiles a query specification into the connector's dialect, validates AST safety,
        applies statement timeouts, executes count and paginated data queries with middleware hooks,
        and enforces dynamic security sandboxing boundaries.
        """
        sec, timeout, ctx, pipeline = self._setup_execution_context(
            statement_timeout_ms, timeout_ms, security, context, middleware
        )

        use_cache = kwargs.get("use_cache", sec.execution.enable_cache)
        cache_ttl = kwargs.get("cache_ttl", sec.execution.default_ttl_seconds)
        cache_key, cached_result = self._check_cache(
            spec,
            sql,
            params,
            use_cache,
            kwargs.get("tenant_id"),
            sec=sec,
            ctx=ctx,
            user_id=user_id,
            kwargs=kwargs,
        )
        if cached_result is not None:
            return cached_result

        spec_table = "unknown"
        try:
            if spec is None:
                short_circuited, process_res = self._process_raw_query_sync(
                    sql, params, sec, validate_ast, pipeline, ctx, timeout
                )
            else:
                short_circuited, process_res = self._process_spec_query_sync(
                    spec,
                    schema,
                    user_id,
                    sec,
                    validate_ast,
                    pipeline,
                    ctx,
                    timeout,
                    kwargs,
                )

            if short_circuited:
                return process_res

            spec_table = process_res.get("spec_table", "unknown")
            return self._finalize_execution_result_sync(
                process_res,
                sec,
                pipeline,
                ctx,
                user_id,
                use_cache,
                cache_key,
                cache_ttl,
            )
        except Exception as exc:
            scrubbed_exc = self._handle_execution_error(
                exc, sec, pipeline, ctx, spec_table, user_id
            )
            if scrubbed_exc is exc:
                raise
            raise scrubbed_exc from None

    def introspect_schema(self, filter_sensitive: bool = True) -> dict[str, Any]:
        """
        Automatically reverse-engineers tables, columns, primary keys, and relationships.

        Fallback implementation attempts dialect-specific inspection via cursor:
        1. SQLite introspection if dialect is sqlite or connection is sqlite3.
        2. ANSI information_schema catalog query if supported.
        3. Returns a normalized empty schema snapshot if catalogs are unavailable.
        """
        try:
            with self.get_cursor() as cur:
                if self.dialect_name in ("sqlite", "sqlite3") or hasattr(
                    self._connection, "backup"
                ):
                    from query_builder.connectors.introspection import (
                        introspect_sqlite,
                    )

                    return introspect_sqlite(cur, filter_sensitive=filter_sensitive)

                schema_name = getattr(self, "schema_name", None) or self.config.get(
                    "schema_name", "public"
                )
                from query_builder.connectors.introspection import (
                    introspect_information_schema,
                )

                return introspect_information_schema(
                    cur, schema_name=schema_name, filter_sensitive=filter_sensitive
                )
        except Exception:  # noqa: BLE001
            from query_builder.schema import normalize_schema_snapshot

            return normalize_schema_snapshot(
                {"tables": {}, "foreign_keys": [], "relationships": []},
                filter_sensitive=filter_sensitive,
            )

    def inspect_tables(self) -> list[str]:
        """Returns a sorted list of table names in the database schema."""
        snapshot = self.introspect_schema()
        return sorted(snapshot.get("tables", {}).keys())

    def inspect_columns(self, table_name: str) -> list[dict[str, Any]]:
        """Returns column metadata dictionaries for the specified table."""
        snapshot = self.introspect_schema()
        table_meta = snapshot.get("tables", {}).get(table_name)
        if not table_meta:
            return []
        return table_meta.get("columns", [])

    def inspect_primary_keys(self, table_name: str) -> list[str]:
        """Returns the primary key column names for the specified table."""
        cols = self.inspect_columns(table_name)
        return [c["name"] for c in cols if c.get("is_primary")]

    def inspect_foreign_keys(
        self, table_name: str | None = None
    ) -> list[dict[str, Any]]:
        """Returns foreign key relationships, optionally filtered by table."""
        snapshot = self.introspect_schema()
        fks = snapshot.get("foreign_keys", [])
        if table_name is not None:
            return [fk for fk in fks if fk.get("table") == table_name]
        return fks


for _name in _EGRESS_GUARDED_METHODS:
    _fn = BaseConnector.__dict__.get(_name)
    if callable(_fn):
        setattr(BaseConnector, _name, _egress_guarded(_fn))
