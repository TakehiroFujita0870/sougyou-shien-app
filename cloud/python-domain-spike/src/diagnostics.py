"""Fixed diagnostic categories; never log exception messages or command data."""
from collections.abc import Mapping
import json
import re

_TYPES = frozenset({
    "DatabaseUnavailable", "GraphWriteError", "GraphReadNotFoundError",
    "GraphReadUnavailableError", "McpReadError", "McpWriteError",
    "ResearchCampaignUnavailableError", "GraphIndexUnavailable", "ValueError", "TypeError",
})
_OPERATIONS = frozenset({
    "search", "fetch", "fetch_idea_brief", "capture_asset", "capture_idea",
    "capture_source", "append_claim", "capture_evidence", "save_idea_brief",
    "append_research_finding", "audit_graph", "propose_graph_cleanup", "apply_graph_cleanup",
    "search_index",
})
_ORIGIN_FILES = frozenset({
    "database.py", "founder_graph_postgres_admin_read.py",
    "founder_graph_postgres_brief_write.py", "founder_graph_postgres_workspace.py",
    "founder_graph_source_decode.py", "founder_graph_mcp_research.py",
    "founder_graph_postgres_index.py", "founder_graph_postgres_search.py",
    "founder_graph_postgres_mcp_read.py", "index_runtime.py",
})


def record_mcp_failure(error, operation):
    kind = type(error).__name__
    record = {
        "event": "nebula_mcp_failure",
        "operation": operation if operation in _OPERATIONS else "unknown",
        "category": kind if kind in _TYPES else "unexpected",
    }
    current, seen = error, set()
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        trace = current.__traceback__
        while trace is not None:
            name = trace.tb_frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1]
            if name in _ORIGIN_FILES:
                record["origin"] = f"{name}:{trace.tb_lineno}"
            trace = trace.tb_next
        for argument in getattr(current, "args", ()):
            if isinstance(argument, Mapping):
                state = argument.get("C")
                if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state):
                    record["sqlstate"] = state
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    # Only fixed operation names and error categories can reach the log.
    print("NEBULA_DIAGNOSTIC " + json.dumps(record, separators=(",", ":")))
