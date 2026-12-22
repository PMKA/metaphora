import httpx
import respx

from metaphora.core.http import request, retry_after_seconds


@respx.mock
async def test_long_retry_after_is_returned_not_retried() -> None:
    route = respx.get("https://api.example.test/x").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "3600"})
    )
    async with httpx.AsyncClient() as client:
        resp = await request(client, "GET", "https://api.example.test/x", max_wait=5)
    assert resp.status_code == 429
    assert retry_after_seconds(resp) == 3600
    assert route.call_count == 1


@respx.mock
async def test_short_retry_after_is_retried() -> None:
    route = respx.get("https://api.example.test/y").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    async with httpx.AsyncClient() as client:
        resp = await request(client, "GET", "https://api.example.test/y", max_wait=5)
    assert resp.status_code == 200
    assert route.call_count == 2
