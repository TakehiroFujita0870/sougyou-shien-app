import json
import unittest
from unittest.mock import patch

from diagnostics import record_mcp_failure


class DiagnosticsTests(unittest.TestCase):
    def test_origin_contains_only_allowed_source_location_not_local_data(self):
        try:
            exec(compile("raise ValueError('private source text')", "database.py", "exec"))
        except ValueError as error:
            with patch("builtins.print") as output:
                record_mcp_failure(error, "save_idea_brief")
        text = output.call_args.args[0]
        self.assertNotIn("private", text)
        self.assertNotIn("test_diagnostics.py", text)
        self.assertEqual(json.loads(text.removeprefix("NEBULA_DIAGNOSTIC "))["origin"], "database.py:1")

    def test_brief_error_wrapper_retains_safe_category_and_sqlstate(self):
        from nebula.founder_graph_mcp_write import McpWriteError
        from nebula.founder_graph_write import GraphWriteError

        try:
            try:
                try:
                    raise RuntimeError({"C": "42501", "M": "private database text"})
                except RuntimeError:
                    raise GraphWriteError("private provider detail") from None
            except GraphWriteError:
                raise McpWriteError("unavailable", "private command detail") from None
        except McpWriteError as error:
            with patch("builtins.print") as output:
                record_mcp_failure(error, "save_idea_brief")
        text = output.call_args.args[0]
        self.assertNotIn("private", text)
        record = json.loads(text.removeprefix("NEBULA_DIAGNOSTIC "))
        self.assertEqual(record["category"], "McpWriteError")
        self.assertEqual(record["sqlstate"], "42501")

    def test_messages_and_driver_details_are_not_logged(self):
        try:
            try:
                raise RuntimeError({"C": "42501", "M": "private SQL and document"})
            except RuntimeError:
                raise ValueError("private node and quote") from None
        except ValueError as error:
            with patch("builtins.print") as output:
                record_mcp_failure(error, "save_idea_brief")
        text = output.call_args.args[0]
        self.assertNotIn("private", text)
        record = json.loads(text.removeprefix("NEBULA_DIAGNOSTIC "))
        self.assertEqual(record, {"event": "nebula_mcp_failure", "operation": "save_idea_brief", "category": "ValueError", "sqlstate": "42501"})

    def test_unknown_exception_and_invalid_state_are_redacted(self):
        class PrivateExceptionName(Exception):
            pass
        with patch("builtins.print") as output:
            record_mcp_failure(PrivateExceptionName({"C": "secret payload"}), "private-node-id")
        text = output.call_args.args[0]
        self.assertNotIn("PrivateExceptionName", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("sqlstate", text)
        self.assertNotIn("private-node-id", text)

    def test_index_failure_records_only_allowlisted_origin_and_standard_state(self):
        class GraphIndexUnavailable(Exception):
            pass

        try:
            exec(compile(
                "raise GraphIndexUnavailable({'C': '42501', 'M': 'private brief text and node-id'})",
                "founder_graph_postgres_index.py", "exec",
            ), {"GraphIndexUnavailable": GraphIndexUnavailable})
        except GraphIndexUnavailable as error:
            with patch("builtins.print") as output:
                record_mcp_failure(error, "search_index")

        text = output.call_args.args[0]
        self.assertNotIn("private", text)
        self.assertNotIn("node-id", text)
        self.assertNotIn("test_diagnostics.py", text)
        record = json.loads(text.removeprefix("NEBULA_DIAGNOSTIC "))
        self.assertEqual(record["operation"], "search_index")
        self.assertEqual(record["category"], "GraphIndexUnavailable")
        self.assertEqual(record["sqlstate"], "42501")
        self.assertEqual(record["origin"], "founder_graph_postgres_index.py:1")
