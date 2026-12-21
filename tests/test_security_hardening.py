"""Adversarial and control tests for security hardening controls.

Every security boundary fix pairs an attack / bypass test with a control test
using valid input on the same code path so a green run proves the guard enforced
the rule without breaking legitimate callers.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from query_builder.ai.agent_tools import execute_agent_tool_call
from query_builder.connectors.base import ConnectionFailedError
from query_builder.connectors.elasticsearch import ElasticsearchConnector
from query_builder.connectors.introspection import (
    introspect_kusto,
    introspect_pulsar,
    introspect_sparksql,
    introspect_timestream,
)
from query_builder.connectors.materialize import MaterializeConnector
from query_builder.connectors.polars import PolarsConnector
from query_builder.connectors.sqlite import SQLiteConnector
from query_builder.connectors.timestream import TimestreamConnector
from query_builder.integrations.fastapi import create_query_builder_router
from query_builder.mcp_server import McpServer
from query_builder.policy import SecurityPolicy
from query_builder.security import SecurityError, clamp_row_limit
from query_builder.server import create_server
from query_builder.templates import TemplateStore


@pytest.fixture
def http_base_url(tmp_path: Any) -> Iterator[str]:
    """Starts an isolated built-in HTTP server for response/header/error tests."""
    server = create_server(
        "127.0.0.1",
        0,
        template_store=TemplateStore(storage_path=tmp_path / "templates.json"),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{int(server.server_address[1])}"
    server.shutdown()
    server.server_close()


def _http_call(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return (
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


class TestTemplateStoreTenantIDOR:
    """Templates owned by one tenant cannot be overwritten or read by another."""

    def test_cross_tenant_save_and_get_blocked_and_same_tenant_allowed(self) -> None:
        store = TemplateStore()
        owned = store.save(
            {
                "id": "shared_id",
                "title": "Acme Revenue",
                "spec": {"table": "orders", "columns": ["id"]},
                "tenant_id": "acme",
            }
        )
        assert owned.tenant_id == "acme"

        # Adversarial: different tenant attempts overwrite using matching id
        with pytest.raises(SecurityError, match="overwrite"):
            store.save(
                {
                    "id": "shared_id",
                    "title": "Rival Hijack",
                    "spec": {"table": "users", "columns": ["id"]},
                    "tenant_id": "rival",
                }
            )

        # Adversarial: caller omits tenant_id to strip ownership from owned template
        with pytest.raises(SecurityError, match="overwrite"):
            store.save(
                {
                    "id": "shared_id",
                    "title": "Anonymous Hijack",
                    "spec": {"table": "users", "columns": ["id"]},
                }
            )

        # Adversarial: mismatched explicit tenant_id argument vs payload tenant_id
        with pytest.raises(SecurityError, match="another tenant"):
            store.save(
                {
                    "id": "other_id",
                    "title": "Spoofed",
                    "spec": {"table": "users", "columns": ["id"]},
                    "tenant_id": "acme",
                },
                tenant_id="rival",
            )

        # Adversarial: rival tenant attempts direct get by ID
        with pytest.raises(SecurityError, match="access"):
            store.get("shared_id", tenant_id="rival")

        # Control: owner can read and update its own template cleanly
        assert store.get("shared_id", tenant_id="acme") is not None
        updated = store.save(
            {
                "id": "shared_id",
                "title": "Acme Revenue v2",
                "spec": {"table": "orders", "columns": ["id", "total"]},
            },
            tenant_id="acme",
        )
        assert updated.title == "Acme Revenue v2"
        assert updated.tenant_id == "acme"

    def test_http_post_templates_cross_tenant_returns_403(
        self, http_base_url: str
    ) -> None:
        status, _, _ = _http_call(
            f"{http_base_url}/api/v1/templates",
            method="POST",
            body={
                "id": "tpl_http_1",
                "title": "Acme Only",
                "spec": {"table": "orders", "columns": ["id"]},
                "tenant_id": "acme",
            },
        )
        assert status == 201

        adv_status, _, adv_raw = _http_call(
            f"{http_base_url}/api/v1/templates",
            method="POST",
            body={
                "id": "tpl_http_1",
                "title": "Hijacked",
                "spec": {"table": "orders", "columns": ["id"]},
                "tenant_id": "rival",
            },
        )
        assert adv_status == 403
        assert json.loads(adv_raw)["error"]["code"] == "FORBIDDEN"


class TestHttpSecurityHeadersAndErrorScrubbing:
    """HTTP server and FastAPI export emit safe headers and scrub credentials from errors."""

    def test_server_headers_on_docs_json_and_export(self, http_base_url: str) -> None:
        for method, path, body in (
            ("GET", "/health", None),
            ("GET", "/docs", None),
            ("POST", "/api/v1/export", {"rows": [{"a": 1}], "format": "csv"}),
        ):
            status, headers, _ = _http_call(f"{http_base_url}{path}", method, body)
            assert status == 200
            assert headers.get("x-content-type-options") == "nosniff"
            assert headers.get("referrer-policy") == "no-referrer"
            if path == "/docs":
                assert headers.get("x-frame-options") == "DENY"

    def test_server_error_response_scrubs_secrets(
        self, http_base_url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class SecretFailingConn:
            def introspect_schema(self, **_: Any) -> Any:
                raise RuntimeError(
                    "Connect failed: postgresql://admin:SuperSecretPass99@127.0.0.1:5432/db"
                )

        monkeypatch.setattr(
            "query_builder.server.get_connector", lambda *a, **kw: SecretFailingConn()
        )
        status, headers, raw = _http_call(
            f"{http_base_url}/api/v1/introspect",
            method="POST",
            body={"connector": "postgres", "config": {}},
        )
        assert status == 400
        assert headers.get("x-content-type-options") == "nosniff"
        text = raw.decode("utf-8")
        assert "SuperSecretPass99" not in text
        assert "Connect failed:" in text

    def test_fastapi_export_includes_nosniff_header(self) -> None:
        fastapi_testclient = pytest.importorskip("fastapi.testclient")
        from fastapi import FastAPI

        conn = SQLiteConnector(database=":memory:")
        app = FastAPI()
        app.include_router(create_query_builder_router(conn))
        client = fastapi_testclient.TestClient(app)

        res = client.post("/export", json={"rows": [{"a": 1}], "format": "csv"})
        assert res.status_code == 200
        assert res.headers.get("x-content-type-options") == "nosniff"

        res_stream = client.post(
            "/export/stream", json={"rows": [{"a": 1}], "format": "csv"}
        )
        assert res_stream.status_code == 200
        assert res_stream.headers.get("x-content-type-options") == "nosniff"


class TestMcpAndAgentToolsHardening:
    """MCP server and agent_tools enforce policy parity, table filtering, row bounds, and secret scrubbing."""

    def test_mcp_validate_enforces_restricted_tables_and_policy(self) -> None:
        policy = SecurityPolicy(restricted_tables=["secret_keys"])
        secured = McpServer(security_policy=policy)
        open_srv = McpServer()

        adv_resp = secured.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "query_builder_validate",
                    "arguments": {"sql": "SELECT id FROM secret_keys"},
                },
            }
        )
        assert adv_resp is not None
        adv_body = json.loads(adv_resp["result"]["content"][0]["text"])
        assert adv_body["valid"] is False

        # Control: unrestricted MCP server accepts the same query
        ctrl_resp = open_srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "query_builder_validate",
                    "arguments": {"sql": "SELECT id FROM secret_keys"},
                },
            }
        )
        assert ctrl_resp is not None
        ctrl_body = json.loads(ctrl_resp["result"]["content"][0]["text"])
        assert ctrl_body["valid"] is True

    def test_mcp_schema_filtering_blocks_schema_qualified_restricted_tables(
        self,
    ) -> None:
        fake_conn = MagicMock()
        fake_conn.introspect_schema.return_value = {
            "tables": {
                "public.users": {"columns": [{"name": "id"}]},
                "public.secrets": {"columns": [{"name": "token"}]},
            }
        }
        policy = SecurityPolicy(
            allowed_tables=["users", "secrets"], restricted_tables=["secrets"]
        )
        srv = McpServer(
            connector=fake_conn, lock_connection=True, security_policy=policy
        )
        catalog = json.loads(srv._read_resource("query-builder://schema/catalog"))
        assert "public.users" in catalog["tables"]
        assert "public.secrets" not in catalog["tables"]

    def test_max_rows_clamp_prevents_negative_slice_and_unbounded_fetch(
        self, tmp_path: Any
    ) -> None:
        assert clamp_row_limit(-1) == 1
        assert clamp_row_limit(0) == 1
        assert clamp_row_limit(999_999) == 1000
        assert clamp_row_limit(True) == 50
        assert clamp_row_limit("invalid") == 50

        db_file = str(tmp_path / "clamp.db")
        con = sqlite3.connect(db_file)
        con.execute("CREATE TABLE items (id INT)")
        con.executemany("INSERT INTO items VALUES (?)", [(1,), (2,), (3,)])
        con.commit()
        con.close()

        conn = SQLiteConnector(database=db_file)
        srv = McpServer(connector=conn, lock_connection=True)

        # Adversarial: max_rows=-1 would return rows[:-1] (2 rows) without clamping
        resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "query_builder_execute",
                    "arguments": {
                        "spec": {"table": "items", "columns": ["id"]},
                        "max_rows": -1,
                    },
                },
            }
        )
        assert resp is not None
        out = json.loads(resp["result"]["content"][0]["text"])
        assert len(out["rows"]) == 1

        # Same guard in execute_agent_tool_call
        agent_out = execute_agent_tool_call(
            "execute_query",
            {
                "spec": {"table": "items", "columns": ["id"]},
                "connector": "sqlite",
                "config": {"database": db_file},
                "max_rows": -1,
            },
        )
        assert agent_out["success"] is True
        assert len(agent_out["rows"]) == 1

    def test_mcp_and_agent_errors_scrub_credentials(self) -> None:
        class BrokenConnector:
            def execute(self, **_: Any) -> Any:
                raise RuntimeError(
                    "Connection failed: postgresql://svc:SecretTok123@db.internal:5432/app"
                )

            def introspect_schema(self, **_: Any) -> Any:
                raise RuntimeError("Auth error: Bearer SecretBearerXYZ")

        srv = McpServer(connector=BrokenConnector(), lock_connection=True)
        tool_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "query_builder_execute",
                    "arguments": {"spec": {"table": "t", "columns": ["a"]}},
                },
            }
        )
        assert tool_resp is not None
        err_text = tool_resp["result"]["content"][0]["text"]
        assert "SecretTok123" not in err_text
        assert "Connection failed:" in err_text

        res_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": "query-builder://schema/catalog"},
            }
        )
        assert res_resp is not None
        assert "SecretBearerXYZ" not in res_resp["error"]["message"]


class TestConnectorIdentifierHardening:
    """Introspection and connector SQL statements escape or reject unsafe identifiers."""

    def test_materialize_rejects_injected_cluster_name(self) -> None:
        bad_driver = MagicMock()
        bad_driver.connect.return_value = MagicMock()
        conn = MaterializeConnector(
            host="127.0.0.1", cluster="quickstart; DROP TABLE secrets"
        )
        with (
            pytest.raises(ConnectionFailedError, match="Invalid Materialize cluster"),
            MagicMock(),
        ):
            import builtins

            orig_import = builtins.__import__

            def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
                if name in ("psycopg", "psycopg2"):
                    return bad_driver
                return orig_import(name, *args, **kwargs)

            mp = pytest.MonkeyPatch()
            mp.setattr(builtins, "__import__", fake_import)
            try:
                conn.connect()
            finally:
                mp.undo()

    def test_introspection_escapes_quotes_and_rejects_unquoted_injection(self) -> None:
        from query_builder.connectors.base import IntrospectionError

        spark_cur = MagicMock()
        with pytest.raises(IntrospectionError, match="Invalid schema identifier"):
            introspect_sparksql(spark_cur, schema_name="my`db")

        spark_cur.execute.side_effect = [
            None,
            RuntimeError("no information_schema"),
            None,
        ]
        spark_cur.fetchall.side_effect = [[("default", "evil`tbl")], []]
        introspect_sparksql(spark_cur, schema_name="my_db")
        executed = [c.args[0] for c in spark_cur.execute.call_args_list]
        assert "SHOW TABLES IN `my_db`;" in executed
        assert "DESCRIBE TABLE `my_db`.`evil``tbl`;" in executed

        ts_cur = MagicMock()
        with pytest.raises(IntrospectionError, match="Invalid database identifier"):
            introspect_timestream(ts_cur, database_name='db"x')

        ts_cur.fetchall.side_effect = [[('t"1',)], []]
        introspect_timestream(ts_cur, database_name="db_x")
        ts_sql = [c.args[0] for c in ts_cur.execute.call_args_list]
        assert 'SHOW TABLES FROM "db_x"' in ts_sql
        assert 'DESCRIBE "db_x"."t""1"' in ts_sql

        # Pulsar & Kusto reject semicolon/space injection in unquoted identifier slots
        pulsar_cur = MagicMock()
        with pytest.raises(Exception, match="Invalid tenant namespace"):
            introspect_pulsar(
                pulsar_cur, tenant_namespace="public/default; DROP TABLE x"
            )

        # Hive-style shared batch & invalid database identifier coverage
        from query_builder.connectors.introspection import introspect_impala

        bad_cur = MagicMock()
        with pytest.raises(IntrospectionError, match="Invalid database identifier"):
            introspect_impala(bad_cur, database="bad;db")

        hive_cur = MagicMock()
        hive_cur.fetchall.side_effect = [
            [("users",), ("orders",)],
            [("# col",), ("user_id", "bigint", "uid"), ("secret", "string", "")],
            [("id", "int", "pk")],
        ]
        hive_cur.nextset.side_effect = [True, None]
        snap_h = introspect_impala(
            hive_cur, database="analytics", filter_sensitive=True
        )
        assert "users" in snap_h["tables"]
        assert "orders" in snap_h["tables"]

        kusto_cur = MagicMock()
        kusto_cur.fetchall.side_effect = [[("valid; DROP",)], []]
        snap = introspect_kusto(kusto_cur)
        assert "valid; DROP" in snap["tables"]
        assert all("DROP" not in c.args[0] for c in kusto_cur.execute.call_args_list)

        # Elasticsearch, Timestream, Polars escape double quotes in direct connector paths
        es_cur = MagicMock()
        es_cur.fetchall.side_effect = [[('idx"q',)], []]
        es_conn = ElasticsearchConnector(cursor=es_cur)
        es_conn.introspect_schema()
        assert any(
            'DESCRIBE "idx""q"' in c.args[0] for c in es_cur.execute.call_args_list
        )

        t_cur = MagicMock()
        t_conn = TimestreamConnector(cursor=t_cur, database_name='ts"db')
        t_conn.test_connection()
        assert 'SHOW TABLES FROM "ts""db"' in t_cur.execute.call_args.args[0]

        ctx = MagicMock()
        ctx.tables.return_value = ['tbl"q']
        ctx.execute.return_value.collect_schema.return_value = {"id": "Int64"}
        p_conn = PolarsConnector(frames={})
        mp2 = pytest.MonkeyPatch()
        mp2.setattr(p_conn, "connect", lambda: ctx)
        try:
            p_conn.introspect_schema()
        finally:
            mp2.undo()
        assert 'SELECT * FROM "tbl""q"' in ctx.execute.call_args.args[0]

    def test_batch_introspection_and_policy_edge_branches(self) -> None:
        from query_builder.compiler import QueryCompiler
        from query_builder.connectors.base import IntrospectionError
        from query_builder.connectors.introspection import (
            introspect_doris,
            introspect_tdengine,
        )
        from query_builder.policy import TenantContext, apply_security_policy

        # SparkSQL batch information_schema.columns success path
        spark_cur = MagicMock()
        spark_cur.fetchall.side_effect = [
            [("analytics", "users", False)],
            [("users", "id", "bigint"), ("users", "user_id", "string")],
        ]
        spark_snap = introspect_sparksql(spark_cur, schema_name="analytics")
        assert spark_snap["tables"]["users"]["has_user_id"] is True

        # TDengine invalid identifier + multi-query nextset batching + single fallback
        with pytest.raises(IntrospectionError, match="Invalid database identifier"):
            introspect_tdengine(MagicMock(), database="bad;db")

        td_cur = MagicMock()
        td_cur.fetchall.side_effect = [
            [("m1",), ("m2",)],
            [],  # information_schema.ins_columns empty
            [("ts", "TIMESTAMP"), ("user_id", "INT")],
            [("id", "INT"), ("val", "FLOAT")],
        ]
        td_cur.description = [("table_name",), ("col_name",), ("col_type",)]
        td_cur.nextset.side_effect = [True, None]
        td_snap = introspect_tdengine(td_cur, database="iot_db")
        assert td_snap["tables"]["m1"]["has_user_id"] is True

        # Doris multi-query nextset batching when information_schema fails
        doris_cur = MagicMock()
        doris_cur.execute.side_effect = [
            None,
            RuntimeError("no info tables"),
            RuntimeError("no info columns"),
            None,
        ]
        doris_cur.fetchall.side_effect = [
            [("t1",), ("t2",)],
            [("id", "bigint", "NO", "PRI"), ("secret_token", "text", "YES", "")],
            [("k", "varchar", "YES", "UNI")],
        ]
        doris_cur.nextset.side_effect = [True, None]
        doris_snap = introspect_doris(doris_cur, database="dw", filter_sensitive=True)
        assert "t1" in doris_snap["tables"]
        assert all(
            c["name"] != "secret_token" for c in doris_snap["tables"]["t1"]["columns"]
        )

        # MCP schema-qualified allow rule, spec validate, and non-dict snapshot fallback
        fake_conn = MagicMock()
        fake_conn.introspect_schema.return_value = None
        srv_qual = McpServer(
            connector=fake_conn,
            lock_connection=True,
            security_policy=SecurityPolicy(
                allowed_tables=["public.orders"],
                enforce_tenant_isolation=False,
            ),
        )
        assert json.loads(
            srv_qual._read_resource("query-builder://schema/catalog")
        ) == {"tables": {}}
        fake_conn.introspect_schema.return_value = {
            "tables": {
                "public.orders": {"columns": []},
                "other.orders": {"columns": []},
            }
        }
        filtered_cat = json.loads(
            srv_qual._read_resource("query-builder://schema/catalog")
        )
        assert "public.orders" in filtered_cat["tables"]
        assert "other.orders" not in filtered_cat["tables"]

        srv = McpServer(
            connector=fake_conn,
            lock_connection=True,
            tenant_context=TenantContext(tenant_id="acme"),
            security_policy=SecurityPolicy(
                allowed_tables=["orders"],
                enforce_tenant_isolation=False,
            ),
        )
        val_spec_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "query_builder_validate",
                    "arguments": {"spec": {"table": "orders", "columns": ["id"]}},
                },
            }
        )
        assert val_spec_resp is not None
        assert (
            json.loads(val_spec_resp["result"]["content"][0]["text"])["valid"] is True
        )

        # Compiler _extra_aggregate_names AST detection + dict-columns schema policy
        sql, _, _, _ = QueryCompiler(
            {
                "table": "events",
                "columns": [{"expression": "BIT_XOR(flags)", "alias": "fx"}],
            }
        ).compile()
        assert "BIT_XOR" in sql

        pol_spec = apply_security_policy(
            {"table": "orders", "columns": ["id", "password"]},
            schema={
                "tables": {"orders": {"columns": {"id": "int", "password": "text"}}}
            },
            context=TenantContext(tenant_id="t1"),
            policy=SecurityPolicy(
                sensitive_column_patterns=["password"], masking_strategy="redact"
            ),
        )
        assert pol_spec["columns"][0] == "id"

        # Implicit empty columns + wildcard expansion edge cases in policy.py
        pol_empty = apply_security_policy(
            {"table": "orders", "columns": []},
            schema={
                "tables": {
                    "public.orders": {"columns": [{"name": "id"}, {"name": "password"}]}
                }
            },
            context=TenantContext(tenant_id="t1"),
            policy=SecurityPolicy(sensitive_column_patterns=["password"]),
        )
        assert len(pol_empty["columns"]) == 2
        pol_star = apply_security_policy(
            {"table": "orders", "columns": ["missing.*", "id"]},
            schema={"tables": {"orders": {"columns": ["id"]}}},
            context=TenantContext(tenant_id="t1"),
        )
        assert "missing.*" in pol_star["columns"]

        # TDengine ins_columns fast-path + nextset exception fallbacks (TDengine/Doris/Impala)
        td_fast = MagicMock()
        td_fast.description = [("table_name",), ("col_name",), ("col_type",)]
        td_fast.fetchall.side_effect = [
            [("m1",)],
            [("m1", "ts", "TIMESTAMP"), ("m1", "user_id", "INT")],
        ]
        assert (
            introspect_tdengine(td_fast, database="db1")["tables"]["m1"]["has_user_id"]
            is True
        )

        from query_builder.connectors.introspection import introspect_impala

        for fn, kw in (
            (introspect_tdengine, {"database": "db1"}),
            (introspect_doris, {"database": "dw"}),
            (introspect_impala, {"database": "analytics"}),
        ):
            cur = MagicMock()
            if fn is introspect_doris:
                cur.execute.side_effect = [
                    None,
                    RuntimeError("no info"),
                    RuntimeError("no cols"),
                    RuntimeError("nextset fail"),
                    None,
                    None,
                ]
                cur.fetchall.side_effect = [
                    [("t1",), ("t2",)],
                    [("id", "int", "NO", "PRI")],
                    [("id", "int", "YES", "")],
                ]
            elif fn is introspect_tdengine:
                cur.execute.side_effect = [
                    None,
                    None,
                    RuntimeError("nextset fail"),
                    None,
                    None,
                ]
                cur.fetchall.side_effect = [
                    [("t1",), ("t2",)],
                    [],
                    [("ts", "TIMESTAMP")],
                    [("ts", "TIMESTAMP")],
                ]
                cur.description = [("table_name",), ("col_name",), ("col_type",)]
            else:
                cur.execute.side_effect = [
                    None,
                    RuntimeError("nextset fail"),
                    None,
                    None,
                ]
                cur.fetchall.side_effect = [
                    [("t1",), ("t2",)],
                    [("user_id", "bigint", "")],
                    [("id", "int", "")],
                ]
            cur.nextset.side_effect = RuntimeError("nextset broken")
            assert "t1" in fn(cur, **kw)["tables"]

        # AST complexity subquery/CTE dataclass branches + multi-host KV network check
        from types import SimpleNamespace

        from query_builder.compiler import _expression_has_aggregate
        from query_builder.config import NetworkSecurityConfig
        from query_builder.models import QuerySpec
        from query_builder.security import (
            calculate_ast_complexity,
            validate_network_target,
        )

        assert calculate_ast_complexity({"table": {"subquery": {}}}) == 0
        assert (
            calculate_ast_complexity(
                {
                    "table": "base",
                    "ctes": [
                        SimpleNamespace(query={"table": "c1"}),
                        QuerySpec(table="c2"),
                    ],
                }
            )
            > 20
        )
        with pytest.raises(SecurityError):
            validate_network_target(
                config={"host": "example.com", "dsn": "host=10.0.0.5 port=5432"},
                network_config=NetworkSecurityConfig(
                    allow_private_networks=False,
                ),
            )
        assert _expression_has_aggregate("LISTAGG(x, ',')", "snowflake") is True
        assert _expression_has_aggregate("SUM(((", "postgres") is True

        # Fuzz regressions: inline comment after WITH and trailing comments after ';'
        from query_builder.ast_validator import validate_sql_ast

        cte_comment_res = validate_sql_ast(
            "WITH /**/ orders_cte AS (SELECT * FROM orders) SELECT * FROM orders_cte"
        )
        assert cte_comment_res["valid"] is True
        assert cte_comment_res["is_read_only"] is True
        trailing_comment_res = validate_sql_ast(
            "SELECT   *   FROM   orders   ;    /**/"
        )
        assert trailing_comment_res["valid"] is True
        assert validate_sql_ast("SELECT 1; /*!50000 SELECT 2 */")["valid"] is False
        assert validate_sql_ast("/**/")["valid"] is False

        # Compiler custom expression errors + masked column + capability gate
        from query_builder.capabilities import (
            DisabledFeatureError,
            EngineCapabilities,
            FeatureTier,
        )
        from query_builder.compiler import CompilationError
        from query_builder.exceptions import ValidationError

        with pytest.raises(ValidationError, match="non-empty string"):
            QueryCompiler({"table": "t", "columns": [{"expression": "   "}]}).compile()
        with pytest.raises(DisabledFeatureError):
            QueryCompiler(
                {"table": "t", "columns": [{"expression": "1 + 1"}]},
                capabilities=EngineCapabilities(
                    custom_expressions=FeatureTier.DISABLED
                ),
            ).compile()
        with pytest.raises(CompilationError, match="AST safety validation"):
            QueryCompiler(
                {"table": "t", "columns": [{"expression": "1; DROP TABLE t"}]}
            ).compile()
        masked_sql, _, _, _ = QueryCompiler(
            {
                "table": "users",
                "columns": [
                    {"column": "email", "masked": True, "masking_strategy": "redact"}
                ],
            }
        ).compile()
        assert "email_masked" in masked_sql

        # SQLite FTS tokenizer fallback + unknown MCP tool error
        from query_builder.connectors.introspection import introspect_sqlite

        fk_cur = MagicMock()
        fk_cur.fetchall.side_effect = [
            [("docs",)],
            [(0, "id", "INT", 0, None, 1), (1, "user_id", "INT", 1, None, 0)],
        ]

        def fk_exec(sql_cmd: str, *_: Any) -> None:
            if "pragma_table_info" in sql_cmd or "foreign_key_list" in sql_cmd:
                raise RuntimeError("unknown tokenizer: icu")

        fk_cur.execute.side_effect = fk_exec
        assert introspect_sqlite(fk_cur)["tables"]["docs"]["has_user_id"] is True

        err_tool_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "does_not_exist", "arguments": {}},
            }
        )
        assert err_tool_resp is not None
        assert err_tool_resp["result"]["isError"] is True

        # MCP locked connection tool schema + string spec validation
        from query_builder.security import apply_column_masking

        locked_tools = {t["name"]: t for t in srv.get_tools()}
        assert (
            "connector"
            not in locked_tools["query_builder_execute"]["inputSchema"]["properties"]
        )
        val_str_resp = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {
                    "name": "query_builder_validate",
                    "arguments": {"spec": '{"table": "orders", "columns": ["id"]}'},
                },
            }
        )
        assert val_str_resp is not None
        assert json.loads(val_str_resp["result"]["content"][0]["text"])["valid"] is True

        # Masking helper edge cases + policy wildcard fallback
        assert apply_column_masking("val", "null") is None
        assert len(str(apply_column_masking("val", "md5"))) == 32
        assert apply_column_masking("no-at-sign", "partial_email") == "no***@***"

        pol_missing_schema = apply_security_policy(
            {"table": "orders", "columns": ["*", {"column": "id"}]},
            schema={"tables": {"other": {"columns": {"secret": "TEXT"}}}},
            context=TenantContext(tenant_id="t1"),
            policy=SecurityPolicy(column_masking={"orders": ["secret"]}),
        )
        assert "*" in pol_missing_schema["columns"]

        pol_dict_cols = apply_security_policy(
            {"table": "orders", "columns": ["*"]},
            schema={"tables": {"Orders": {"columns": {"id": "INT", "secret": "TEXT"}}}},
            context=TenantContext(tenant_id="t1"),
            policy=SecurityPolicy(column_masking={"orders": ["secret"]}),
        )
        assert any(
            isinstance(c, dict) and c.get("column") == "secret"
            for c in pol_dict_cols["columns"]
        )
