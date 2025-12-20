import functools
import os
import enum
import time
import socket
import asyncio

from ..client import AIOVisor as Client
from ..util import log, signal, Signal
from . import process


class State(enum.IntEnum):
    Stopped = 0
    Starting = 1
    Running = 2
    Stopping = 3


remote_changed = Signal()


async def remote_stream(remote):
    log.info("Streaming from remote %s", remote.name)
    async for event in remote.stream():
        if event["event"] == "process":
            await process.info_changed.send_async(None, info=event["data"])


async def remote_task(remote):
    while True:
        log.info("Connecting to remote %s", remote.name)
        try:
            info = await remote.info()
            await remote_changed.send_async(remote, info=info)
            await remote_stream(remote)
        except Exception as error:
            log.warning("Remote error: %r", error)
            await asyncio.sleep(5)


class AIOVisor:
    def __init__(self, config):
        self.config = config
        self.name = self.config["main"]["name"]
        self.start_time = None
        self.state = State.Stopped
        self.pid = os.getpid()
        self.hostname = socket.gethostname()
        self.log = log.getChild("core")
        self.local_procs = {}
        self.remote_map = {}
        remote_changed.connect(self._update_remotes)

    async def __aenter__(self):
        if self.state is State.Stopped:
            await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, tb):
        if self.state in {State.Stopping, State.Stopped}:
            return
        await self.stop()

    async def _update_remotes(self, sender, info):
        self.remote_map[info["name"]] = sender

    def info(self):
        return dict(
            self.config["main"],
            state=self.state.name,
            start_time=self.start_time,
            pid=self.pid,
            hostname=self.hostname,
        )

    async def start(self):
        await self.change_state(State.Starting)
        self.start_time = time.time()
        programs = self.config["programs"]
        self.local_procs = {
            name: process.Process(name, cfg)
            for name, cfg in programs.items()
            if cfg["autostart"]
        }
        starts = (proc.start() for proc in self.local_procs.values())
        await asyncio.gather(*starts)
        for remote in self.remotes.values():
            remote.task = asyncio.create_task(remote_task(remote))
        await self.change_state(State.Running)

    async def stop(self):
        await self.change_state(State.Stopping)
        local_stops = (proc._stop() for proc in self.local_procs.values())
        for remote in self.remotes.values():
            remote.task.cancel()
        remote_closes = (remote.client.close() for remote in self.remotes.values())
        await asyncio.gather(*local_stops, *remote_closes)
        await self.change_state(State.Stopped)

    async def change_state(self, state):
        old_state = self.state
        if state == old_state:
            return
        self.state = state
        self.log.info("State changed from %s to %s", old_state.name, state.name)
        sig = signal("server_state")
        return await sig.send_async(self, old_state=old_state, new_state=state)

    def process(self, name):
        return self.local_procs[name]

    async def processes_info(self):
        info = [proc.info() for proc in self.local_procs.values()]
        for remote in self.remotes.values():
            try:
                info += await remote.processes_info()
            except Exception as error:
                log.info("Skipped remote %s. Reason: %s", remote.name, error)
        return info

    async def process_start(self, full_name):
        remote, name = full_name.split(":", 1)
        if remote == self.name:
            return await self.process(name).start()
        remote_name = self.remote_procs.get(full_name)
        if remote_name:
            aiovisor = self.remote_map.get(remote_name)
            if aiovisor:
                return await aiovisor.process_start(full_name)

    async def process_stop(self, full_name):
        remote, name = full_name.split(":", 1)
        if remote == self.name:
            return await self.process(name).stop()
        aiovisor = self.remote_map.get(remote)
        if aiovisor:
            return await aiovisor.process_stop(full_name)

    async def process_kill(self, full_name):
        remote, name = full_name.split(":", 1)
        if remote == self.name:
            return await self.process(name).kill()
        aiovisor = self.remote_map.get(remote)
        if aiovisor:
            return await aiovisor.process_kill(full_name)

    @functools.cached_property
    def remotes(self):
        return {
            name: Client(remote["url"], name=name)
            for name, remote in self.config.get("aiovisor", {}).items()
        }
