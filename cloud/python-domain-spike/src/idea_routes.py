"""Owner-only Idea UI commands; browser authentication/CSRF stays at the gateway."""
from urllib.parse import urlsplit

import database
from index_runtime import index_committed_record
from asset_routes import (
    InvalidRequest, MAX_UI_BODY_BYTES, RouteResponse, _bounded_identifier,
    _json_body, _owner_allowed, _safe_error, _strict_string, _ui_receipt, request_method,
)
from nebula.founder_graph_postgres_idea_write import PostgresIdeaWriteService
from nebula.local_home import LocalIdeaWriter


def _arguments(payload, *, edit):
    fields = {"expected_revision", "idempotency_key"}
    if edit:
        fields |= {"title", "description"}
    if set(payload) != fields:
        raise InvalidRequest()
    revision = payload.get("expected_revision")
    if type(revision) is not int or revision < 0:
        raise InvalidRequest()
    result = {
        "expected_revision": revision,
        "idempotency_key": _strict_string(payload.get("idempotency_key"), maximum=128),
    }
    if edit:
        result.update(
            title=_strict_string(payload.get("title"), maximum=200),
            description=_strict_string(payload.get("description"), maximum=4000, allow_empty=True),
        )
    return result


async def route_idea_request(request, env):
    path = urlsplit(request.url).path
    parts = path.split("/")
    if path.startswith("/ideas/"):
        if request_method(request) != "PUT":
            return RouteResponse({"code": "method_not_allowed"}, 405)
        if len(parts) != 3 or not parts[2]:
            return RouteResponse({"code": "not_found"}, 404)
        encoded_id, action = parts[2], "edit"
    elif path.startswith("/records/idea/"):
        if request_method(request) != "POST":
            return RouteResponse({"code": "method_not_allowed"}, 405)
        if len(parts) != 5 or not parts[3] or parts[4] not in {"archive", "restore"}:
            return RouteResponse({"code": "not_found"}, 404)
        encoded_id, action = parts[3], parts[4]
    else:
        return None
    if not _owner_allowed(request):
        return RouteResponse({"code": "forbidden"}, 403)
    try:
        idea_id = _bounded_identifier(encoded_id)
        arguments = _arguments(await _json_body(request, limit=MAX_UI_BODY_BYTES), edit=action == "edit")
    except InvalidRequest:
        return RouteResponse({"code": "invalid_request"}, 400)
    try:
        async with database.cursor_transaction(env, write=True) as cursor:
            writer = PostgresIdeaWriteService(cursor, database.OWNER_ID)
            if action == "edit":
                receipt = LocalIdeaWriter(writer).save(idea_id, **arguments)
            else:
                command = writer.archive_idea if action == "archive" else writer.restore_idea
                receipt = command(idea_id, **arguments)
            body = _ui_receipt(receipt)
        if action != "archive":
            await index_committed_record(env, receipt)
        return RouteResponse(body)
    except Exception as error:
        return _safe_error(error)
