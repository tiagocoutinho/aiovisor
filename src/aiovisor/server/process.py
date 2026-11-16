import asyncio
import ctypes.util
import enum
import os
import resource
import signal
import subprocess
import time

import psutil

from .. import util
from ..util import AIOVisorError, Signal, log

PSUTIL_ATTRS = (
    "cmdline",
    "cpu_percent",
    "cpu_times",
    "create_time",
    "cwd",
    "exe",
    "memory_full_info",
    "memory_percent",
    "name",
    "num_ctx_switches",
    "num_fds",
    "num_threads",
    "status",
    "username",
)


info_changed = util.signal("process_info_changed")
child_changed = util.signal("process_child_changed")


class ProcessEvent(enum.IntEnum):
    Exited = 0
    Killed = 1
    Suspended = 2
    Resumed = 3

    @classmethod
    def from_posix(cls, code):
        if code == os.CLD_EXITED:
            return cls.Exited
        elif code == os.CLD_KILLED:
            return cls.Killed
        elif code == os.CLD_CONTINUED:
            return cls.Resumed
        elif code == os.CLD_STOPPED:
            return cls.Suspended


class ProcessState(enum.IntEnum):
    Stopped = 0
    Starting = 1
    Running = 2
    Backoff = 3
    Stopping = 4
    Exited = 5
    Fatal = 6
    Paused = 7
    Unknown = 1000

    @property
    def is_stopped(self):
        return self in STOPPED_STATES

    @property
    def is_running(self):
        return self in RUNNING_STATES

    @property
    def is_startable(self):
        return self in STARTABLE_STATES

    @property
    def is_stoppable(self):
        return self in STOPPABLE_STATES

    @property
    def is_killable(self):
        return self.is_stoppable or self == ProcessState.Stopping

    @property
    def is_restartable(self):
        return self != ProcessState.Backoff


STOPPED_STATES = {
    ProcessState.Stopped,
    ProcessState.Exited,
    ProcessState.Fatal,
    ProcessState.Unknown,
}
RUNNING_STATES = {ProcessState.Starting, ProcessState.Running, ProcessState.Paused}
STARTABLE_STATES = {
    ProcessState.Stopped,
    ProcessState.Exited,
    ProcessState.Fatal,
    ProcessState.Backoff,
}
STOPPABLE_STATES = {
    ProcessState.Starting,
    ProcessState.Running,
    ProcessState.Paused,
    ProcessState.Unknown,
}


libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)


def _check(ret: int, msg: str) -> None:
    if ret < 0:
        e = ctypes.get_errno()
        raise OSError(e, f"{msg}: {os.strerror(e)}")


def mount(source, target, fs_type, flags=0, data=None):
    ret = libc.mount(source, target, fs_type, flags, data)
    _check(ret, f"Failed to mount {target}")


class Process:
    state_changed = Signal()

    def __init__(self, name, config):
        self.name = name
        self.config = config
        self.state = ProcessState.Stopped
        self.start_time = None
        self.stop_time = None
        self.log = log.getChild(f"{type(self).__name__}.{name}")
        self._proc = None
        self.psutil = None
        self.last_returncode = None
        self.last_return = "---"
        self._attempt = 0
        child_changed.connect(Process._on_child_changed, sender=self)

    def __getattr__(self, name):
        return self.config[name]

    @property
    def proc(self):
        return self._proc

    @proc.setter
    def proc(self, proc):
        self._proc = proc
        if proc is None or proc.returncode is not None:
            self.psutil = None
        else:
            self.psutil = psutil.Process(proc.pid)

    @property
    def full_name(self):
        return f"{self.aiovisor}:{self.name}"

    @property
    def is_running(self):
        if self.proc is None:
            return False
        return self.proc.returncode is None

    @property
    def pid(self):
        if self.proc:
            return self.proc.pid

    def info(self):
        ps_data = {}
        try:
            if self.psutil:
                ps_data |= {
                    k: v._asdict() if isinstance(v, tuple) else v
                    for k, v in self.psutil.as_dict(PSUTIL_ATTRS).items()
                }
        except (FileNotFoundError, psutil.NoSuchProcess):
            pass
        return {
            "name": self.name,
            "full_name": self.full_name,
            "config": self.config,
            "aiovisor": self.aiovisor,
            "state": {
                "state": self.state,
                "state_name": self.state.name,
                "start_time": self.start_time,
                "stop_time": self.stop_time,
                "last_return": self.last_return,
                "last_returncode": self.last_returncode,
                "pid": self.pid,
            },
            "ps": ps_data,
        }

    def _pre_exec(self):
        for key, value in self.config["resources"].items():
            if value is None:
                continue
            res = getattr(resource, "RLIMIT_" + key.upper())
            _soft, hard = resource.getrlimit(res)
            resource.setrlimit(res, (value, hard))

    async def change_state(self, state):
        old_state = self.state
        if state == old_state:
            return
        self.state = state
        self.log.info("State changed from %s to %s", old_state.name, state.name)
        return await self.state_changed.send_async(
            self, old_state=old_state, new_state=state
        )

    async def _on_child_changed(self, code, status):
        if code == ProcessEvent.Exited:
            self.stop_time = time.time()
            exit_code = status
            self.last_returncode = exit_code
            self.last_return = f"Exited ({exit_code})"
            self.log.info(f"Finished with {exit_code}")
            if self.state == ProcessState.Starting:
                attempts = self.config["startretries"] + 1
                if self._attempt < attempts:
                    state = ProcessState.Backoff
                else:
                    state = ProcessState.Fatal
            else:
                state = ProcessState.Exited
            self.proc = None
        elif code == ProcessEvent.Killed:
            self.stop_time = time.time()
            sig = status
            self.log.info(f"Killed by {sig}")
            self.proc = None
            state = ProcessState.Stopped
            self.last_return = f"Stopped ({sig})"
        elif code == ProcessEvent.Suspended:
            state = ProcessState.Paused
        elif code == ProcessEvent.Resumed:
            state = ProcessState.Running
        await self.change_state(state)

    async def start(self):
        if self.is_running:
            raise AIOVisorError(f"{self.name} already running!")
        if not self.state.is_startable:
            raise AIOVisorError(
                f"{self.name} not in startable state (is {self.state.name})"
            )
        self._attempt = 0
        asyncio.create_task(self._start())

    async def _wait_for_state_change(self, timeout):
        if self.proc is None:
            return False
        try:
            exit_code = await asyncio.wait_for(self.proc.wait(), timeout)
        except TimeoutError:
            return False
        status = ProcessEvent.Exited
        if util.is_posix and exit_code < 0:
            exit_code = -exit_code
            status = ProcessEvent.Killed
        await self._on_child_changed(status, exit_code)
        return True

    def _create_process_args(self):
        if shell := self.config["shell"]:
            args = [self.config["command_line"]]
        else:
            args = self.config["command"]
        kwargs = {
            "env": self.config["environment"],
            "cwd": self.config["directory"],
            "close_fds": True,
            "shell": shell,
            "universal_newlines": False,
            "bufsize": 0,
        }
        if util.is_posix:
            kwargs["start_new_session"] = True
            kwargs["user"] = self.config["user"]
            kwargs["preexec_fn"] = self._pre_exec
        else:
            kwargs["creationflags"] = [subprocess.CREATE_NEW_PROCESS_GROUP]
        return args, kwargs

    async def _create_process(self):
        args, kwargs = self._create_process_args()
        if self.config["shell"]:
            create = asyncio.create_subprocess_shell
        else:
            create = asyncio.create_subprocess_exec
        try:
            return await create(*args, **kwargs)
        except FileNotFoundError as error:
            self.log.error("Cannot start program: %r", error)
            self.last_return = f"{error.strerror}: {error.filename}"

    async def _start(self):
        attempts = self.config["startretries"] + 1
        startsecs = self.config["startsecs"]

        while self.state != ProcessState.Fatal:
            if self._attempt:
                await asyncio.sleep(self._attempt)
            self._attempt += 1
            self.log.info("Starting (attempt %d of %d)", self._attempt, attempts)
            self.start_time = time.time()
            await self.change_state(ProcessState.Starting)
            try:
                self.proc = await self._create_process()
            except FileNotFoundError as error:
                self.log.error("Cannot start program: %r", error)
                self.last_return = f"{error.strerror}: {error.filename}"
            except Exception as error:
                self.log.error("Cannot start program: %r", error)
                self.last_return = str(error)
            else:
                happened = (
                    (await self._wait_for_state_change(startsecs)) if startsecs else False
                )
                if happened:
                    continue
                else:
                    break
            # Exception handling
            state = ProcessState.Backoff if self._attempt < attempts else ProcessState.Fatal
            await self.change_state(state)

        if self.state != ProcessState.Starting:
            return

        self.log.info("Successfull start")
        await self.change_state(ProcessState.Running)

        await self._wait_for_state_change(None)
        self.log.error("Finished %s", self.state.name)

    async def restart(self):
        if self.state.is_stoppable:
            await self.stop()
        await self.start()

    async def stop(self):
        if self.state == ProcessState.Stopped:
            raise AIOVisorError(f"{self.name} already stopped!")
        if not self.state.is_stoppable:
            raise AIOVisorError(
                f"{self.name} not in stoppable state (is {self.state.name})"
            )
        if self.state == ProcessState.Backoff:
            await self.change_state(ProcessState.Stopped)
            return
        return await self._stop()

    async def _stop(self):
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        start_stop_time = time.monotonic()
        self.log.info("Sending stop...")
        await self.change_state(ProcessState.Stopping)
        proc.send_signal(self.config["stopsignal"])
        timeout = self.config["stopwaitsecs"]
        if await self._wait_for_state_change(timeout):
            end_stop_time = time.monotonic()
            self.log.info("Stopped (took %g seconds)", end_stop_time - start_stop_time)
        else:
            self.log.warning(
                "Refused to stop in %g seconds. Going in for the kill", timeout
            )
            await self._kill()
        await proc.wait()

    async def kill(self):
        if self.state == ProcessState.Stopped:
            raise AIOVisorError(f"{self.name} already stopped!")
        if not self.state.is_stoppable:
            raise AIOVisorError(
                f"{self.name} not in stoppable state (is {self.state.name})"
            )
        await self._kill()

    async def _kill(self):
        if self.state == ProcessState.Backoff:
            await self.change_state(ProcessState.Stopped)
            return
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        await self.change_state(ProcessState.Stopping)
        proc.kill()
        await proc.wait()
        self.log.info("Killed")

    async def signal(self, signame):
        if not self.state.is_running:
            raise AIOVisorError(f"{self.name} is not running!")
        sig = signal.Signals[f"SIG{signame}"]
        self.proc.send_signal(sig)

    async def suspend(self):
        if self.state == ProcessState.Paused:
            raise AIOVisorError(f"{self.name} already paused!")
        if self.state != ProcessState.Running:
            raise AIOVisorError(
                f"Cannot pause {self.name} when it is {self.state.name}!"
            )
        self.psutil.suspend()
        await child_changed.send_async(self, code=ProcessEvent.Suspended, status=None)

    async def resume(self):
        if self.state != ProcessState.Paused:
            raise AIOVisorError(
                f"Cannot resume {self.name} when it is {self.state.name}!"
            )
        self.psutil.resume()
        await child_changed.send_async(self, code=ProcessEvent.Resumed, status=None)


@Process.state_changed.connect
async def state_event_to_info(sender, old_state, new_state):
    await info_changed.send_async(sender, info=sender.info())
