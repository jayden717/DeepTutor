import asyncio
import time

import httpx

from family_gateway.app import create_app
from family_gateway.storage import write_json


def test_disconnect_releases_concurrency_slot(tmp_path):
    write_json(tmp_path / "config.json", {"api_key": "test-key", "models": ["gpt-6.2-sol"], "default_model": "gpt-6.2-sol", "concurrency": 1})
    write_json(tmp_path / "credentials.json", {"access_token": "token", "account_id": "owner", "expires_at": time.time() + 3600})

    async def run():
        entered = asyncio.Event()

        class EndlessStream(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                entered.set()
                yield b'data: {"type":"response.created"}\n\n'
                await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        stream = EndlessStream()
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream)))
        app = create_app(tmp_path, upstream)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                task = asyncio.create_task(client.post("/v1/responses", headers={"Authorization": "Bearer test-key"}, json={"input": "test", "stream": True}))
                await asyncio.wait_for(entered.wait(), timeout=3)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                assert app.state.backend.slots._value == 1
                assert stream.closed
        await upstream.aclose()

    asyncio.run(run())
