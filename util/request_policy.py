"""브라우저의 쓰기 요청 출처, JSON 형식과 응답 캐시를 관리합니다."""

from starlette.datastructures import Headers, MutableHeaders

from util.response import error_response


class RequestPolicy:
    def __init__(self, app, origins):
        self.app = app
        self.origins = frozenset(origin for origin in origins if origin and origin not in ("null", "*"))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_private(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            headers = Headers(scope=scope)
            origins = headers.getlist("origin")
            if origins and (len(origins) != 1 or origins[0] not in self.origins):
                response = error_response("ORIGIN_FORBIDDEN", "허용되지 않은 요청 출처입니다.", status_code=403)
                return await response(scope, receive, send_private)
            types = headers.getlist("content-type")
            empty_allowed = scope["path"] == "/auth/logout" or scope["path"].endswith("/risk/recalculate")
            if not empty_allowed or types or headers.get("transfer-encoding") or headers.get("content-length", "0") != "0":
                if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
                    response = error_response("JSON_REQUIRED", "JSON 형식으로 요청해 주세요.", status_code=415)
                    return await response(scope, receive, send_private)
        await self.app(scope, receive, send_private)
