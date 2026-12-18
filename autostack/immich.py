"""Minimal async client for the Immich API endpoints this tool needs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx


class ImmichError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class ImmichClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 120):
        base = base_url.rstrip("/")
        if not base.endswith("/api"):
            base += "/api"
        self._http = httpx.AsyncClient(
            base_url=base,
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=timeout,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise ImmichError(f"{method} {path}: cannot reach Immich ({e.__class__.__name__}: {e})") from e
        if r.status_code >= 400:
            detail = r.text[:500]
            try:
                body = r.json()
                detail = body.get("message", detail) if isinstance(body, dict) else detail
            except ValueError:
                pass
            raise ImmichError(f"{method} {path} -> HTTP {r.status_code}: {detail}", r.status_code)
        return r

    # --- info ---------------------------------------------------------------
    async def me(self) -> dict:
        return (await self._request("GET", "/users/me")).json()

    async def check_access(self) -> None:
        """Cheap calls that fail with 403 if the key lacks asset.read or stack.read."""
        await self._request("POST", "/search/metadata", json={"page": 1, "size": 1, "type": "IMAGE"})
        await self._request("GET", "/stacks", params={"primaryAssetId": "00000000-0000-4000-8000-000000000000"})

    async def server_version(self) -> str:
        v = (await self._request("GET", "/server/version")).json()
        return f"{v.get('major')}.{v.get('minor')}.{v.get('patch')}"

    # --- assets -------------------------------------------------------------
    async def search_images(
        self,
        taken_after: datetime | None = None,
        progress: Callable[[int], Awaitable[None] | None] | None = None,
    ) -> list[dict]:
        """All of the user's (non-trashed) images, with EXIF. Stack children included."""
        items: list[dict] = []
        page = 1
        while True:
            body: dict[str, Any] = {"page": page, "size": 1000, "withExif": True, "type": "IMAGE", "order": "asc"}
            if taken_after:
                body["takenAfter"] = taken_after.isoformat()
            data = (await self._request("POST", "/search/metadata", json=body)).json()["assets"]
            items.extend(data.get("items", []))
            if progress:
                res = progress(len(items))
                if res is not None:
                    await res
            nxt = data.get("nextPage")
            if not nxt:
                break
            page = int(nxt)
        return items

    async def thumbnail(self, asset_id: str) -> tuple[bytes, str]:
        r = await self._request("GET", f"/assets/{asset_id}/thumbnail", params={"size": "thumbnail"})
        return r.content, r.headers.get("content-type", "image/jpeg")

    # --- stacks -------------------------------------------------------------
    async def list_stacks(self) -> list[dict]:
        return (await self._request("GET", "/stacks")).json()

    async def create_stack(self, asset_ids: list[str]) -> dict:
        """First id becomes the primary asset."""
        return (await self._request("POST", "/stacks", json={"assetIds": asset_ids})).json()

    async def delete_stack(self, stack_id: str) -> None:
        try:
            await self._request("DELETE", f"/stacks/{stack_id}")
        except ImmichError as e:
            if e.status != 404:  # already gone is fine
                raise

    async def set_primary(self, stack_id: str, asset_id: str) -> None:
        try:
            await self._request("PATCH", f"/stacks/{stack_id}", json={"primaryAssetId": asset_id})
        except ImmichError as e:
            if e.status not in (404, 405):
                raise
            # Older Immich versions only accept PUT
            await self._request("PUT", f"/stacks/{stack_id}", json={"primaryAssetId": asset_id})
