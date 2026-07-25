import json
import aiohttp
import functools

from aiovisor.server.process import ProcessState

@functools.cache
def session():
    return aiohttp.ClientSession()


async def stream(client, path):
    async with client.get(path, timeout=None) as response:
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

    def stream(self):
        return stream(self.client, f"{self.api}/stream")

    async def info(self):
        response = await self.client.get(f"{self.api}/info")
        return await response.json()

    async def processes_info(self):
        response = await self.client.get(f"{self.api}/processes")
        info = await response.json()
        for pinfo in info:
            pinfo["state"]["state"] = ProcessState(pinfo["state"]["state"])
        return info

    async def process_info(self, full_name):
        response = await self.client.get(f"{self.api}/process/info/{full_name}")
        return await response.json()

    async def process_start(self, full_name):
        response = await self.client.post(f"{self.api}/process/start/{full_name}")
        response.raise_for_status()
        assert response.status == 204

    async def process_stop(self, full_name):
        response = await self.client.post(f"{self.api}/process/stop/{full_name}")
        response.raise_for_status()
        assert response.status == 204

    async def process_kill(self, full_name):
        response = await self.client.post(f"{self.api}/process/kill/{full_name}")
        response.raise_for_status()
        assert response.status == 204

    async def process_signal(self, full_name, signame):
        response = await self.client.post(f"{self.api}/process/signal/{full_name}/{signame}")
        response.raise_for_status()
        assert response.status == 204
