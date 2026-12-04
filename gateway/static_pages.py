"""Serve PWA pages so an unchanged page is answered with 304 instead of a full download."""
from email.utils import parsedate_to_datetime
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, Response


def _not_modified(request: Request, etag: str, modified: str) -> bool:
    match = request.headers.get("if-none-match")
    if match:
        tags = {tag.strip().removeprefix("W/") for tag in match.split(",")}
        return etag.removeprefix("W/") in tags or "*" in tags
    since = request.headers.get("if-modified-since")
    if not since:
        return False
    try:
        return parsedate_to_datetime(modified) <= parsedate_to_datetime(since)
    except (TypeError, ValueError):
        return False


def page_file(request: Request, path: Path, cache: str = "no-cache") -> Response:
    # Cloudflare drops the ETag of compressed pages, so Last-Modified is the usual validator.
    response = FileResponse(path, stat_result=path.stat(), headers={"Cache-Control": cache})
    if _not_modified(request, response.headers["etag"], response.headers["last-modified"]):
        keep = ("etag", "last-modified", "cache-control")
        return Response(status_code=304, headers={key: response.headers[key] for key in keep})
    return response
