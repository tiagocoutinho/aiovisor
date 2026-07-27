import json
import aiohttp
import functools

from aiovisor.server.process import ProcessState


@functools.cache
def session():
    return aiohttp.ClientSession()


class AIOVisor:
    def __init__(self, base_url, name=None):
        self.base_url = base_url
        self.name = name
        self.api = f"{base_url}/api"
        self.client = session()

    async def __aenter__(self):
        return self

    async def __aexit__(self, ext_type, exc_value, tb):
        await self.aclose()

    async def aclose(self):
        await self.client.aclose()

    async def stream(self):
        async with self.client.get(f"{self.api}/stream", timeout=None) as response:
            event = {}
            async for line_in_bytes in response.content:
                line = line_in_bytes.rstrip(b"\n").rstrip(b"\r").decode()
                if line.startswith(": ping"):
                    event = None
                elif line.startswith("event:"):
                    event["event"] = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    event["data"] = json.loads(line.split(":", 1)[1])
                elif not line:
                    if event is not None:
                        yield event
                    event = {}
                else:
                    print("ups:", line_in_bytes)

    async def info(self):
        response = await self.client.get(f"{self.api}/info")
        return await response.json()

    async def processes_info(self):
        response = await self.client.get(f"{self.api}/processes")
        info = await response.json()
        for pinfo in info:
            pinfo["state"]["state"] = ProcessState(pinfo["state"]["state"])
        return info

    async def post(self, path):
        response = await self.client.post(f"{self.api}{path}")
        if response.status == 405:
            reply = await response.json()
            raise ValueError(reply["error"])
        return response

    async def process_info(self, full_name):
        response = await self.client.get(f"{self.api}/process/info/{full_name}")
        return await response.json()

    async def process_action(self, action, *args):
        response = await self.post(f"/process/{action}/{'/'.join(args)}")
        response.raise_for_status()
        assert response.status == 204
