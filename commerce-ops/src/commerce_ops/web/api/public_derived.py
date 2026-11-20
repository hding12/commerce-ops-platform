"""Public GET/HEAD endpoint for a frozen Paris replacement rendition."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response


def create_public_derived_router(service) -> APIRouter:
    router = APIRouter()

    @router.api_route("/public/channel-media/{submission_id}/{sha256}.jpg", methods=["GET", "HEAD"], include_in_schema=False)
    def read(submission_id: str, sha256: str, request: Request):
        try:
            media = service.read(submission_id, sha256)
        except Exception:
            raise HTTPException(status_code=404, detail="not found") from None
        headers = {
            "Cache-Control": "public, max-age=3600",
            "ETag": f'"{media.sha256}"',
            "X-Content-Type-Options": "nosniff",
        }
        headers["Content-Length"] = str(len(media.content))
        return Response(content=b"" if request.method == "HEAD" else media.content,
                        media_type="image/jpeg", headers=headers)

    return router
