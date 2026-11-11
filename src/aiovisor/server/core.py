import asyncio
import enum
import functools
import os
import socket
import time

from .. import util
from ..client import AIOVisor as Client
from ..util import log
from . import process


class State(enum.IntEnum):
    Stopped = 0
    Starting = 1
    Running = 2
    Stopping = 3


remote_changed = util.Signal()


async def remote_stream(remote):
    log.info("Streaming from remote %s", remote.name)
    async for event in remote.stream():
        if event["event"] == "process":
            event["data"]["state"]["state"] = process.ProcessState(
                event["data"]["state"]["state"]
            )
            await process.info_changed.send_async(None, info=event["data"])


async def remote_task(remote):
    errors, info = 0, None
    while True:
        log.info("Connecting to remote %s", remote.name)
        try:
            info = await remote.info()
            errors = 0
            await remote_changed.send_async(remote, info=info)
            await remote_stream(remote)
        except Exception as error:
            log.warning("Remote error (%d): %s", errors, error)
            await remote_changed.send_async(remote, info=info, error=error)
            errors += 1
            await asyncio.sleep(min(errors, 3))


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

    async def _update_remotes(self, sender, info=None, error=None):
        name = info["name"] if info else sender.name
        self.remote_map[name] = sender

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
        sig = util.signal("server_state")
        return await sig.send_async(self, old_state=old_state, new_state=state)

    def process(self, name):
        return self.local_procs[name]

    async def processes_info(self):
        info = [proc.info() for proc in self.local_procs.values()]
        for remote in self.remotes.values():
            try:
                info += await remote.processes_info()
            except Exception as error:
                log.info("Skipped remote %s. Reason: %r", remote.name, error)
        return info

    async def remote_processes_info(self, name):
        remote = self.remotes[name]
        try:
            return await remote.processes_info()
        except Exception as error:
            log.info("Skipped remote %s. Reason: %r", remote.name, error)
            return []

    async def process_action(self, action, full_name, *args):
        remote, name = full_name.split(":", 1)
        verb = "resuming" if action == "resume" else f"{action}ing"
        msg = f"{verb} {full_name}{' with ' + args[0] if args else ''}"
        try:
            if remote == self.name:
                proc = self.process(name)
                func = getattr(proc, action)
                await func(*args)
                return f"Success {msg}", "success"
            aiovisor = self.remote_map.get(remote)
            if aiovisor:
                return await aiovisor.process_action(action, full_name, *args)
        except Exception as error:
            return f"Error {msg}: {error}", "error"

    @functools.cached_property
    def remotes(self):
        return {
            name: Client(remote["url"], name=name)
            for name, remote in self.config.get("aiovisor", {}).items()
        }
