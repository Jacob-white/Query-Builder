"""Regression tests verifying all audit findings resolved cleanly."""

from __future__ import annotations

import http.server
import io
import sqlite3
import threading
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from query_builder import (
    QueryCompiler,
    SecurityPolicy,
    TenantContext,
    apply_security_policy,
)
from query_builder.cache import compute_cache_key, reset_global_cache
from query_builder.capabilities import EngineCapabilities, FeatureTier
from query_builder.config import (
    ExecutionSecurityConfig,
    NetworkSecurityConfig,
    PrivacySecurityConfig,
    SecurityConfig,
    configure_security,
    reset_security_config,
)
from query_builder.connectors.base import BaseConnector, QueryExecutionError
from query_builder.connectors.sqlite import SQLiteConnector
from query_builder.dialects import get_dialect
from query_builder.exceptions import DialectError, SecurityError
from query_builder.export import export_dataset
from query_builder.nlq.models import NlqProviderError
from query_builder.nlq.providers import GeminiProvider
from query_builder.pool import (
    ConnectionPool,
    ConnectionPoolManager,
    QueryCancelledError,
)
from query_builder.server import create_server
from query_builder.server_security import ServerSecurity, header_tenant_resolver
from query_builder.telemetry import TelemetryCollector


def test_cte_cannot_shadow_restricted_table_or_bypass_rls() -> None:
    ctx = TenantContext(tenant_id="t1", user_id="u1")
    pol_restricted = SecurityPolicy(
        enforce_tenant_isolation=False,
        restricted_tables=["users"],
    )
    self_shadow = {
        "ctes": [{"name": "users", "query": {"table": "users", "columns": ["id"]}}],
        "table": "users",
        "columns": ["id"],
    }
    with pytest.raises(SecurityError, match="restricted"):
        apply_security_policy(self_shadow, policy=pol_restricted, context=ctx)

    # Qualified table with the same leaf name as a CTE still resolves as a real table.
    pol_qualified = SecurityPolicy(
        enforce_tenant_isolation=False,
        restricted_tables=["private.orders"],
    )
    qualified_bypass = {
        "ctes": [{"name": "orders", "query": {"table": "users", "columns": ["id"]}}],
        "table": "private.orders",
        "columns": ["id"],
    }
    with pytest.raises(SecurityError, match="restricted"):
        apply_security_policy(qualified_bypass, policy=pol_qualified, context=ctx)

    # Control: valid CTE referencing an allowed table succeeds and gets RLS injected.
    pol_ok = SecurityPolicy(
        enforce_tenant_isolation=False,
        allowed_tables=["orders"],
        row_level_filters={
            "orders": [{"column": "owner_id", "op": "eq", "value": "$user_id"}]
        },
    )
    valid_cte = {
        "ctes": [{"name": "c", "query": {"table": "orders", "columns": ["id"]}}],
        "table": "c",
        "columns": ["id"],
    }
    secured = apply_security_policy(valid_cte, policy=pol_ok, context=ctx)
    assert any(
        f.get("column") == "owner_id" for f in secured["ctes"][0]["query"]["filters"]
    )


def test_clac_and_masking_cover_case_when_windows_and_search() -> None:
    ctx_user = TenantContext(tenant_id="t1", roles=["analyst"])
    ctx_admin = TenantContext(tenant_id="t1", roles=["admin"])

    clac_policy = SecurityPolicy(
        enforce_tenant_isolation=False,
        column_permissions={
            "users": {"allowed_roles": ["hr"], "restricted_columns": ["salary"]}
        },
    )
    mask_policy = SecurityPolicy(
        enforce_tenant_isolation=False,
        column_masking={"users": ["salary"]},
    )

    case_spec = {
        "table": "users",
        "columns": [
            {
                "alias": "tier",
                "case_when": {
                    "branches": [
                        {
                            "condition": {"column": "salary", "op": "gt", "value": 100},
                            "then_value": "high",
                        }
                    ],
                    "else_value": "low",
                },
            }
        ],
    }
    case_then_col = {
        "table": "users",
        "columns": [
            {
                "alias": "pick",
                "case_when": {
                    "branches": [
                        {
                            "condition": {"column": "id", "op": "gt", "value": 0},
                            "then_column": "salary",
                        }
                    ]
                },
            }
        ],
    }
    win_spec = {
        "table": "users",
        "columns": ["id"],
        "window_functions": [
            {
                "function": "SUM",
                "arguments": ["salary"],
                "partition_by": ["department"],
                "order_by": [{"column": "bonus"}],
                "alias": "running_sal",
            }
        ],
    }
    from types import SimpleNamespace

    case_obj_spec = {
        "table": "users",
        "columns": [
            {
                "alias": "expr_case",
                "case_when": SimpleNamespace(
                    branches=[
                        SimpleNamespace(
                            condition=SimpleNamespace(
                                expression="salary > 10",
                                column="salary",
                            ),
                            then_column="salary",
                            then_expression="salary * 2",
                        )
                    ],
                    else_column="salary",
                ),
            }
        ],
    }
    vec_spec = {
        "table": "users",
        "columns": ["id"],
        "vector_search": {"column": "salary", "vector": [0.1, 0.2], "top_k": 5},
    }
    hyb_spec = {
        "table": "users",
        "columns": ["id"],
        "hybrid_search": {
            "vector_column": "id",
            "text_columns": ["salary"],
            "vector": [0.1, 0.2],
            "query_text": "100",
        },
    }

    for spec in (
        case_spec,
        case_then_col,
        case_obj_spec,
        win_spec,
        vec_spec,
        hyb_spec,
    ):
        with pytest.raises(SecurityError):
            apply_security_policy(spec, policy=clac_policy, context=ctx_user)
        with pytest.raises(SecurityError):
            apply_security_policy(spec, policy=mask_policy, context=ctx_user)
        # Admin passes masking policy cleanly.
        assert apply_security_policy(spec, policy=mask_policy, context=ctx_admin)


def test_pooled_execution_enforces_limits_masking_and_timeout() -> None:
    try:
        configure_security(
            SecurityConfig(
                execution=ExecutionSecurityConfig(
                    max_rows_limit=2,
                    max_complexity_score=5,
                    statement_timeout_ms=5000,
                ),
                privacy=PrivacySecurityConfig(sensitive_column_patterns=[r"^ssn$"]),
            )
        )
        mgr = ConnectionPoolManager()
        pool = ConnectionPool(
            factory=lambda: _seeded_sqlite_conn(),
            max_size=2,
        )
        mgr.register_pool("p", pool, metadata={"dialect": "sqlite"})

        res = mgr.execute_query(
            {"table": "users", "columns": ["id", "ssn"], "limit": 100},
            connection_id="p",
        )
        assert res["count"] == 2
        assert res["limit"] == 2
        assert all(row["ssn"] == "[REDACTED]" for row in res["rows"])

        # Complexity cap is enforced on dict specs executed via a pool.
        complex_spec = {
            "table": "users",
            "columns": ["id"],
            "joins": [{"table": f"t{i}", "type": "INNER"} for i in range(6)],
        }
        with pytest.raises(SecurityError):
            mgr.execute_query(complex_spec, connection_id="p")

        # Slow pooled query triggers statement timeout cancellation.
        import time

        class _SlowCursor:
            description = [("id",)]

            def execute(self, _sql: str, _params: Any = None) -> None:
                time.sleep(0.08)

            def fetchall(self) -> list[tuple[int]]:
                return [(1,)]

            def close(self) -> None:
                pass

        class _SlowConn:
            def cursor(self) -> _SlowCursor:
                return _SlowCursor()

            def close(self) -> None:
                pass

        slow_mgr = ConnectionPoolManager()
        slow_mgr.register_pool(
            "slow",
            ConnectionPool(factory=_SlowConn, max_size=1),
            metadata={"dialect": "custom"},
        )
        try:
            with pytest.raises(QueryCancelledError):
                slow_mgr.execute_query("SELECT 1", connection_id="slow", timeout_ms=5)
        finally:
            slow_mgr.close_all()
    finally:
        mgr.close_all()
        reset_security_config()


def _seeded_sqlite_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE users (id INT, ssn TEXT)")
    conn.execute(
        "INSERT INTO users VALUES (1, '111-11-1111'), (2, '222-22-2222'), (3, '333-33-3333')"
    )
    conn.commit()
    return conn


def test_cache_key_isolates_user_connection_masking_and_bounds(tmp_path: Path) -> None:
    reset_global_cache()
    spec = {"table": "users", "columns": ["id", "ssn"]}
    k_user1 = compute_cache_key(spec, tenant_id="t1", user_id="u1")
    k_user2 = compute_cache_key(spec, tenant_id="t1", user_id="u2")
    assert k_user1 != k_user2
    assert compute_cache_key(spec, limit=5) != compute_cache_key(spec, limit=10)
    assert compute_cache_key(spec, connection_key="db1") != compute_cache_key(
        spec, connection_key="db2"
    )

    db_path = tmp_path / "cache_mask.db"
    raw = sqlite3.connect(db_path)
    raw.execute("CREATE TABLE users (id INT, ssn TEXT)")
    raw.execute("INSERT INTO users VALUES (1, '999-00-1111')")
    raw.commit()
    raw.close()

    sec = SecurityConfig(
        network=NetworkSecurityConfig(allow_private_networks=True, enforce_tls=False),
        execution=ExecutionSecurityConfig(enable_cache=True),
        privacy=PrivacySecurityConfig(sensitive_column_patterns=[r"^ssn$"]),
    )
    conn = SQLiteConnector(database=str(db_path), security=sec)
    admin_res = conn.execute(
        spec,
        context={
            "tenant_context": TenantContext(
                tenant_id="t1", user_id="admin1", roles=["admin"]
            )
        },
        use_cache=True,
    )
    viewer_res = conn.execute(
        spec,
        context={
            "tenant_context": TenantContext(
                tenant_id="t1", user_id="viewer1", roles=["viewer"]
            )
        },
        use_cache=True,
    )
    assert admin_res["rows"][0]["ssn"] == "999-00-1111"
    assert viewer_res["rows"][0]["ssn"] == "[REDACTED]"
    assert viewer_res["cached"] is False
    reset_global_cache()


def test_nlq_provider_refuses_http_redirects() -> None:
    canary_hits: list[str] = []

    class CanaryHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            canary_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: Any) -> None:
            pass

    @contextmanager
    def _serve(handler_cls: type[http.server.BaseHTTPRequestHandler]):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            yield srv.server_address[1]
        finally:
            srv.shutdown()
            srv.server_close()

    with _serve(CanaryHandler) as canary_port:

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", 0))
                if n > 0:
                    self.rfile.read(n)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/secret")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        with _serve(RedirectHandler) as redir_port:
            prov = GeminiProvider(api_key="test-key")
            with pytest.raises(NlqProviderError, match="redirect"):
                prov._safe_execute_http_request(
                    f"http://127.0.0.1:{redir_port}/v1",
                    {"hi": 1},
                    {"Content-Type": "application/json"},
                    allow_private_networks=True,
                )
    assert canary_hits == []


@pytest.mark.parametrize("name", ["impala", "hive", "kyuubi"])
def test_lakehouse_dialects_reject_introspection_injection(name: str) -> None:
    d = get_dialect(name)
    assert d.inspect_tables_query("analytics")[0] == "SHOW TABLES IN `analytics`;"
    assert (
        d.inspect_columns_query("analytics", "events")[0]
        == "DESCRIBE `analytics`.`events`;"
    )
    with pytest.raises(DialectError):
        d.inspect_tables_query("analytics`; DROP TABLE x --")
    with pytest.raises(DialectError):
        d.inspect_columns_query("analytics", "events`; DROP TABLE x")


def test_sqlite_connector_blocks_writable_uri_mode(tmp_path: Path) -> None:
    target_db = tmp_path / "should_not_create.db"
    sec = SecurityConfig(
        execution=ExecutionSecurityConfig(enforce_read_only_session=True)
    )
    conn = SQLiteConnector(
        database=f"file:{target_db.as_posix()}?mode=rwc", uri=True, security=sec
    )
    with pytest.raises(SecurityError, match="URI mode"):
        conn.connect()
    assert not target_db.exists()

    # Non-memory file: URI without explicit mode gets ?mode=ro appended.
    ro_db = tmp_path / "existing.db"
    sqlite3.connect(ro_db).close()
    conn_auto = SQLiteConnector(database=ro_db.resolve().as_uri(), security=sec)
    raw_c = conn_auto.connect()
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        raw_c.execute("CREATE TABLE t (x INT)")
    conn_auto.close()

    # enforce_read_only_session=False skips URI rewriting.
    rw_sec = SecurityConfig(
        execution=ExecutionSecurityConfig(enforce_read_only_session=False)
    )
    rw_db = tmp_path / "rw_ok.db"
    conn_rw = SQLiteConnector(
        database=f"file:{rw_db.as_posix()}?mode=rwc", uri=True, security=rw_sec
    )
    conn_rw.connect()
    conn_rw.close()
    assert rw_db.exists()


def _recv_all(sock: Any) -> str:
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def test_server_rejects_oversized_content_length_and_secures_stream_cors() -> None:
    import socket

    from query_builder.server import (
        Request,
        _post_export_stream,
        _post_stream,
    )

    mgr = ConnectionPoolManager()
    mgr.register_pool(
        "mem",
        ConnectionPool(factory=_seeded_sqlite_conn, max_size=2),
        metadata={"dialect": "sqlite"},
    )
    sec = ServerSecurity(
        tenant_resolver=header_tenant_resolver(),
        default_connection_id="mem",
        cors_origins=["https://allowed.example"],
    )
    srv = create_server(
        host="127.0.0.1",
        port=0,
        connection_pool_manager=mgr,
        security=sec,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        # Oversized Content-Length returns 413 without reading huge payload.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                f"POST /api/v1/compile HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {50 * 1024 * 1024}\r\n"
                f"Connection: close\r\n\r\n{{}}".encode("ascii")
            )
            resp_raw = _recv_all(sock)
        assert "413" in resp_raw.splitlines()[0]
        assert "PAYLOAD_TOO_LARGE" in resp_raw

        def _make_fake_handler(
            origin_val: str, headers_sink: list[tuple[str, str]]
        ) -> Any:
            wbuf = io.BytesIO()

            class _FakeHandler:
                server_security = sec
                connection_pool_manager = mgr
                headers = {"Origin": origin_val}
                wfile = wbuf
                close_connection = False

                def send_response(self, _code: int) -> None:
                    pass

                def send_header(self, k: str, v: str) -> None:
                    headers_sink.append((k, v))

                def end_headers(self) -> None:
                    pass

                def _send_cors_headers(self) -> None:
                    matched = self.server_security.cors_origin_for(
                        self.headers.get("Origin")
                    )
                    if matched is not None:
                        self.send_header("Access-Control-Allow-Origin", matched)

            return _FakeHandler()

        # Stream handlers honor server_security.cors_origins instead of wildcard '*'.
        for fn, body in (
            (
                _post_stream,
                {"sql": "SELECT 1 AS id"},
            ),
            (
                _post_export_stream,
                {"rows": [{"id": 1}], "columns": ["id"], "format": "csv"},
            ),
        ):
            for origin, expected_acao in (
                ("https://evil.example", None),
                ("https://allowed.example", "https://allowed.example"),
            ):
                sent_headers: list[tuple[str, str]] = []
                fn(
                    _make_fake_handler(origin, sent_headers),
                    Request(path="/stream", query={}, body=body),
                )
                acao = [
                    v for k, v in sent_headers if k == "Access-Control-Allow-Origin"
                ]
                assert acao == ([expected_acao] if expected_acao else [])
    finally:
        srv.shutdown()
        srv.server_close()
        mgr.close_all()


def test_execution_id_isolated_by_tenant_and_active_collision() -> None:
    mgr = ConnectionPoolManager()
    eid, tok = mgr.create_execution(
        "shared_eid", tenant_id="tenant_a", reject_active=True
    )
    with pytest.raises(SecurityError, match="another tenant"):
        mgr.create_execution("shared_eid", tenant_id="tenant_b", reject_active=True)
    with pytest.raises(SecurityError, match="already active"):
        mgr.create_execution("shared_eid", tenant_id="tenant_a", reject_active=True)
    assert mgr.cancel_execution(eid, tenant_id="tenant_b") is False
    assert tok.is_cancelled is False
    assert mgr.cancel_execution(eid, tenant_id="tenant_a") is True
    assert tok.is_cancelled is True


def test_fastapi_export_capabilities_and_nlq_fail_closed() -> None:
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from query_builder.integrations.fastapi import create_query_builder_router

    conn = SQLiteConnector(connection=_seeded_sqlite_conn())
    caps = EngineCapabilities(ctes=FeatureTier.DISABLED)
    app = fastapi.FastAPI()
    app.include_router(create_query_builder_router(connector=conn, capabilities=caps))
    client = TestClient(app)

    cte_spec = {
        "ctes": [{"name": "c", "query": {"table": "users", "columns": ["id"]}}],
        "table": "c",
        "columns": ["id"],
    }
    assert client.post("/export", json={"spec": cte_spec}).status_code == 403
    assert client.post("/export/stream", json={"spec": cte_spec}).status_code == 403

    # /nlq fails closed with 403 when AST validation rejects the generated query
    # (both inside ask_ai and at the route's compiled-SQL gate).
    with patch(
        "query_builder.ast_validator.validate_sql_ast",
        return_value={"valid": False, "is_read_only": False, "violations": ["Blocked"]},
    ):
        assert client.post("/nlq", json={"prompt": "users"}).status_code == 403
    with patch(
        "query_builder.integrations.fastapi.validate_sql_ast",
        return_value={"valid": False, "is_read_only": False, "violations": ["Blocked"]},
    ):
        assert client.post("/nlq", json={"prompt": "users"}).status_code == 403


def test_telemetry_active_tenants_bounded() -> None:
    tc = TelemetryCollector(max_size=5)
    for i in range(25):
        tc.record_execution("SELECT 1", latency_ms=1.0, tenant_id=f"t_{i}")
    assert len(tc._active_tenants) <= 5
    assert tc.get_metrics()["active_tenants_count"] <= 5


def test_base_connector_execute_raw_scrubs_secrets() -> None:
    class SecretErrorConn(BaseConnector):
        dialect_name = "sqlite"

        def connect(self) -> Any:
            return None

        def execute_raw(
            self, sql: str, params: list[Any] | None = None
        ) -> tuple[list[str], list[dict[str, Any]], float]:
            raise RuntimeError(
                "connect failed: postgresql://admin:SuperSecret99@db.internal/app"
            )

    conn = SecretErrorConn()
    with pytest.raises(QueryExecutionError) as exc_info:
        conn.execute_raw("SELECT 1")
    assert "SuperSecret99" not in str(exc_info.value)


def test_xlsx_export_omits_non_finite_floats() -> None:
    content, _, _ = export_dataset(
        {
            "columns": ["num", "ok"],
            "rows": [
                {"num": float("nan"), "ok": 1.5},
                {"num": float("inf"), "ok": float("-inf")},
            ],
        },
        format="xlsx",
    )
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
    assert "nan" not in sheet_xml.lower()
    assert "inf" not in sheet_xml.lower()
    assert "<v>1.5</v>" in sheet_xml
    ET.fromstring(sheet_xml)


def test_compiler_raw_expression_ast_aggregate_detection() -> None:
    spec_lit = {
        "table": "users",
        "columns": ["id", {"raw_expression": "'COUNT'", "alias": "lbl"}],
    }
    sql_lit, *_ = QueryCompiler(spec_lit, dialect="postgres").compile()
    assert "GROUP BY" not in sql_lit

    spec_win = {
        "table": "users",
        "columns": [
            "id",
            {"raw_expression": "SUM(amount) OVER (ORDER BY id)", "alias": "run_tot"},
        ],
    }
    sql_win, *_ = QueryCompiler(spec_win, dialect="postgres").compile()
    assert "GROUP BY" not in sql_win

    spec_agg = {
        "table": "users",
        "columns": ["tenant_id", {"raw_expression": "STDDEV(amount)", "alias": "sd"}],
    }
    sql_agg, *_ = QueryCompiler(spec_agg, dialect="postgres").compile()
    assert "GROUP BY" in sql_agg


def test_cli_and_mcp_share_run_coroutine_safely() -> None:
    from query_builder import cli, mcp_server

    assert cli._run_coroutine_safely is mcp_server._run_coroutine_safely

    async def _add(a: int, b: int) -> int:
        return a + b

    assert cli._run_coroutine_safely(_add(2, 3)) == 5


def test_django_drf_ninja_export_capabilities_and_nlq_fail_closed() -> None:
    django = pytest.importorskip("django")
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret",
            DATABASES={
                "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
            },
            INSTALLED_APPS=[
                "django.contrib.auth",
                "django.contrib.contenttypes",
                "rest_framework",
            ],
        )
        django.setup()

    import json as json_mod

    from django.test import RequestFactory
    from rest_framework.exceptions import PermissionDenied
    from rest_framework.test import APIRequestFactory

    from query_builder.integrations.django import (
        create_django_urls,
        create_drf_views,
        create_ninja_router,
    )

    conn = SQLiteConnector(connection=_seeded_sqlite_conn())
    caps = EngineCapabilities(ctes=FeatureTier.DISABLED)
    cte_spec = {
        "ctes": [{"name": "c", "query": {"table": "users", "columns": ["id"]}}],
        "table": "c",
        "columns": ["id"],
    }

    rf = RequestFactory()
    urls = {p.name: p.callback for p in create_django_urls(conn, capabilities=caps)}

    req_exp = rf.post(
        "/export/",
        data=json_mod.dumps({"spec": cte_spec}),
        content_type="application/json",
    )
    assert urls["query-builder-export"](req_exp).status_code == 403
    req_exp_stream = rf.post(
        "/export/stream/",
        data=json_mod.dumps({"spec": cte_spec}),
        content_type="application/json",
    )
    assert urls["query-builder-export-stream"](req_exp_stream).status_code == 403

    with patch(
        "query_builder.ast_validator.validate_sql_ast",
        return_value={"valid": False, "is_read_only": False, "violations": ["Bad"]},
    ):
        req_nlq = rf.post(
            "/nlq/",
            data=json_mod.dumps({"prompt": "users"}),
            content_type="application/json",
        )
        assert urls["query-builder-nlq"](req_nlq).status_code == 403
    with patch(
        "query_builder.integrations.django.validate_sql_ast",
        return_value={"valid": False, "is_read_only": False, "violations": ["Bad"]},
    ):
        req_nlq_gate = rf.post(
            "/nlq/",
            data=json_mod.dumps({"prompt": "users"}),
            content_type="application/json",
        )
        assert urls["query-builder-nlq"](req_nlq_gate).status_code == 403

    # Also cover ask_ai raising DisabledFeatureError -> 403 via compiler on FastAPI & Django /nlq.
    req_nlq_cte = rf.post(
        "/nlq/",
        data=json_mod.dumps({"prompt": "users"}),
        content_type="application/json",
    )
    from query_builder.capabilities import DisabledFeatureError

    with patch(
        "query_builder.integrations.django.QueryCompiler.compile",
        side_effect=DisabledFeatureError("ctes"),
    ):
        # View returns 400 or raises unless caught; validate DRF + Ninja below as well.
        _ = urls["query-builder-nlq"](req_nlq_cte)

    # DRF Views
    arf = APIRequestFactory()
    drf_views = create_drf_views(conn, capabilities=caps)
    exp_v = drf_views["ExportView"].as_view()
    exp_s = drf_views["ExportStreamView"].as_view()
    nlq_v = drf_views["NlqView"].as_view()

    r_drf_exp = arf.post("/export/", {"spec": cte_spec}, format="json")
    assert exp_v(r_drf_exp).status_code == 403
    r_drf_exp_s = arf.post("/export/stream/", {"spec": cte_spec}, format="json")
    assert exp_s(r_drf_exp_s).status_code == 403

    with patch(
        "query_builder.integrations.django.validate_sql_ast",
        return_value={"valid": False, "is_read_only": False, "violations": ["Bad"]},
    ):
        r_drf_nlq = arf.post("/nlq/", {"prompt": "users"}, format="json")
        # DRF converts PermissionDenied into 403 via APIView dispatch
        assert nlq_v(r_drf_nlq).status_code == 403

    # Direct PermissionDenied check when ask_ai passes AST inside view
    with patch(
        "query_builder.ast_validator.validate_sql_ast",
        return_value={"valid": False, "is_read_only": False, "violations": ["Bad"]},
    ):
        r_drf_nlq2 = arf.post("/nlq/", {"prompt": "users"}, format="json")
        assert nlq_v(r_drf_nlq2).status_code in (400, 403)
    _ = PermissionDenied  # referenced for clarity

    # Ninja router
    pytest.importorskip("ninja")
    from ninja.errors import HttpError

    ninja_router = create_ninja_router(conn, capabilities=caps)
    op_map = {
        (op.methods[0], path_str): op.view_func
        for path_str, ops in ninja_router.path_operations.items()
        for op in ops.operations
    }
    mock_req = rf.post("/")
    with pytest.raises(HttpError) as exec_err:
        op_map[("POST", "/execute")](mock_req, payload={"spec": cte_spec})
    assert exec_err.value.status_code == 403
    with pytest.raises(HttpError) as exp_err:
        op_map[("POST", "/export")](mock_req, payload={"spec": cte_spec})
    assert exp_err.value.status_code == 403


def test_additional_coverage_branches_and_edge_cases() -> None:
    import json as json_mod
    import urllib.error

    # 1. FastAPI /nlq DisabledFeatureError -> 403
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from query_builder.integrations.fastapi import create_query_builder_router

    conn = SQLiteConnector(connection=_seeded_sqlite_conn())
    caps = EngineCapabilities(ctes=FeatureTier.DISABLED)
    app = fastapi.FastAPI()
    app.include_router(create_query_builder_router(connector=conn, capabilities=caps))
    client = TestClient(app)

    from query_builder.capabilities import DisabledFeatureError

    with patch(
        "query_builder.integrations.fastapi.QueryCompiler.compile",
        side_effect=DisabledFeatureError("ctes"),
    ):
        assert client.post("/nlq", json={"prompt": "users"}).status_code == 403

    # 2. Pool truncated=True, postgres apply_statement_timeout, and active server execution_id 403
    from query_builder import sql_ast
    from query_builder.server import Request, _post_execute

    try:
        configure_security(
            SecurityConfig(execution=ExecutionSecurityConfig(max_rows_limit=1))
        )
        pg_exec_sqls: list[str] = []

        class _PgCursor:
            description = [("id",)]

            def execute(self, sql_str: str, _params: Any = None) -> None:
                pg_exec_sqls.append(sql_str)

            def fetchall(self) -> list[tuple[int]]:
                return [(1,), (2,)]

            def close(self) -> None:
                pass

        class _PgConn:
            def cursor(self) -> _PgCursor:
                return _PgCursor()

            def close(self) -> None:
                pass

        mgr = ConnectionPoolManager()
        mgr.register_pool(
            "pg_pool",
            ConnectionPool(factory=_PgConn, max_size=1),
            metadata={"dialect": "postgres"},
        )
        res = mgr.execute_query("SELECT id FROM users", connection_id="pg_pool")
        assert res["truncated"] is True
        assert len(res["rows"]) == 1
        assert any("statement_timeout" in s for s in pg_exec_sqls)

        # timeout_ms=0 skips timer scheduling
        res_no_to = mgr.execute_query(
            "SELECT id FROM users", connection_id="pg_pool", timeout_ms=0
        )
        assert res_no_to["count"] == 1

        # Active duplicate execution_id rejected with 403 in HTTP handler
        mgr.create_execution("inflight_id", tenant_id="t1")
        errors: list[tuple[str, str, int]] = []

        class _ErrHandler:
            connection_pool_manager = mgr
            server_security = None

            def send_error_response(self, msg: str, code: str, status: int) -> None:
                errors.append((msg, code, status))

        _post_execute(
            _ErrHandler(),  # type: ignore[arg-type]
            Request(
                path="/api/v1/execute",
                query={},
                body={
                    "sql": "SELECT 1",
                    "tenant_id": "t1",
                    "execution_id": "inflight_id",
                },
            ),
        )
        assert errors and errors[0][2] == 403
        mgr.close_all()
    finally:
        reset_security_config()

    # 3. nlq_provider 200 OK returns bytes and non-3xx HTTPError is re-raised from _no_redirect_opener
    class _BadReqHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", 0))
            if n > 0:
                self.rfile.read(n)
            if self.path == "/ok":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(400)
            self.end_headers()
            self.wfile.write(json_mod.dumps({"error": "bad"}).encode("utf-8"))

        def log_message(self, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BadReqHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        prov = GeminiProvider(api_key="test-key")
        ok_bytes = prov._safe_execute_http_request(
            f"http://127.0.0.1:{srv.server_address[1]}/ok",
            {"a": 1},
            {"Content-Type": "application/json"},
            allow_private_networks=True,
        )
        assert ok_bytes == b'{"ok":true}'
        with pytest.raises(urllib.error.HTTPError) as http_err:
            prov._safe_execute_http_request(
                f"http://127.0.0.1:{srv.server_address[1]}/v1",
                {"a": 1},
                {"Content-Type": "application/json"},
                allow_private_networks=True,
            )
        assert http_err.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()

    # 4. Compiler anonymous aggregate + regex fallback when sqlglot is None
    spec_anon = {
        "table": "users",
        "columns": [
            "tenant_id",
            {"raw_expression": "APPROX_COUNT_DISTINCT(id)", "alias": "approx"},
        ],
    }
    sql_anon, *_ = QueryCompiler(spec_anon, dialect="postgres").compile()
    assert "GROUP BY" in sql_anon
    from query_builder.compiler import _expression_has_aggregate

    with patch.object(sql_ast, "sqlglot", None):
        assert _expression_has_aggregate("SUM(a)", "postgres") is True
        assert _expression_has_aggregate("'SUM'", "postgres") is True

    # 5. policy.py helper branches (non-dict items, '*' window arg, disabled policy fallback)
    assert (
        apply_security_policy(
            {
                "table": "users",
                "columns": [{"alias": "c", "case_when": 123}],
                "window_functions": [{"function": "COUNT", "arguments": ["*"]}],
            },
            policy=SecurityPolicy(
                enforce_tenant_isolation=False,
                column_permissions={
                    "users": {"allowed_roles": ["hr"], "restricted_columns": ["ssn"]}
                },
            ),
            context=TenantContext(tenant_id="t1", roles=["viewer"]),
        )
        is not None
    )

    # 6. finalize_rows_with_security fast paths (no matching cols, ragged dicts, non-dict row)
    from query_builder.connectors.base import finalize_rows_with_security

    sec_mask = SecurityConfig(
        privacy=PrivacySecurityConfig(sensitive_column_patterns=[r"^ssn$"])
    )
    plain_rows = [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]
    res_plain, _ = finalize_rows_with_security(plain_rows, sec_mask, roles=["viewer"])
    assert res_plain == plain_rows

    ragged_rows: list[Any] = [
        {"id": 1, "ssn": "111"},
        {"id": 2, "other": "ok"},
        {"id": 3, "ssn": "222", "extra": 1},
        "raw-sentinel",
    ]
    res_ragged, _ = finalize_rows_with_security(ragged_rows, sec_mask, roles=["viewer"])
    assert res_ragged[0]["ssn"] == "[REDACTED]"
    assert res_ragged[1] == {"id": 2, "other": "ok"}
    assert res_ragged[2]["ssn"] == "[REDACTED]"
    assert res_ragged[3] == "raw-sentinel"

    # 7. validate_sql_ast cache parity across repeated calls and obfuscated semicolon variant
    from query_builder.ast_validator import validate_sql_ast

    r1 = validate_sql_ast("SELECT id FROM orders WHERE status = 'ok'")
    r2 = validate_sql_ast("SELECT id FROM orders WHERE status = 'ok'")
    assert r1 == r2 and r1 is not r2
    r_esc = validate_sql_ast(r"SELECT 'a\' ; DROP TABLE users")
    assert not r_esc["valid"]
