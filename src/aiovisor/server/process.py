import asyncio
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


async def create_process(config, preexec_fn=None):
    return psutil.Popen(
        config["command"],
        env=config["environment"],
        cwd=config["directory"],
        shell=config["shell"],
        user=config["user"],
        close_fds=True,
        universal_newlines=False,
        bufsize=0,
        start_new_session=True,
        preexec_fn=preexec_fn,
    )


class PosixProcess:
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
        self._start_task = None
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
            self.psutil = proc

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
        if not (resources := self.config["resources"]):
            return
        for key, value in resources.items():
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
        self._start_task = asyncio.create_task(self._start())

    async def _wait_for_state_change(self, timeout):
        event = asyncio.Event()

        async def on_change_event(sender, **kwargs):
            event.set()

        self.state_changed.connect(on_change_event, sender=self)
        try:
            async with asyncio.timeout(timeout):
                await event.wait()
        except TimeoutError:
            self.state_changed.disconnect(on_change_event)
            return False
        return True

    async def _create_process(self):
        return await create_process(self.config, self._pre_exec)

    async def _start(self):
        attempts = self.config["startretries"] + 1
        startsecs = self.config["startsecs"]

        while True:
            if self._attempt:
                await asyncio.sleep(self._attempt)
            self._attempt += 1
            self.log.info("Starting (attempt %d of %d)", self._attempt, attempts)
            try:
                self.proc = await self._create_process()
            except FileNotFoundError as error:
                self.log.error("Cannot start program: %r", error)
                self.last_return = f"{error.strerror}: {error.filename}"
            except Exception as error:
                self.log.error("Cannot start program: %r", error)
                self.last_return = str(error)
            self.start_time = time.time()
            await self.change_state(ProcessState.Starting)
            happened = (
                (await self._wait_for_state_change(startsecs)) if startsecs else False
            )
            if not happened or self.state == ProcessState.Fatal:
                break

        if self.state != ProcessState.Starting:
            return

        self.log.info("Successfull start")
        await self.change_state(ProcessState.Running)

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
        if self._start_task and self.state == ProcessState.Starting:
            self._start_task.cancel()
            self._start_task = None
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

    async def kill(self):
        if self.state == ProcessState.Stopped:
            raise AIOVisorError(f"{self.name} already stopped!")
        if not self.state.is_stoppable:
            raise AIOVisorError(
                f"{self.name} not in stoppable state (is {self.state.name})"
            )
        await self._kill()

    async def _kill(self):
        if self._start_task:
            self._start_task.cancel()
            self._start_task = None
        if self.state == ProcessState.Backoff:
            await self.change_state(ProcessState.Stopped)
            return
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        await self.change_state(ProcessState.Stopping)
        proc.kill()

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

    async def resume(self):
        if self.state != ProcessState.Paused:
            raise AIOVisorError(
                f"Cannot resume {self.name} when it is {self.state.name}!"
            )
        self.psutil.resume()


class AsyncIOProcess(PosixProcess):
    @PosixProcess.proc.setter
    def proc(self, proc):
        self._proc = proc
        if proc is None or proc.returncode is not None:
            self.psutil = None
        else:
            self.psutil = psutil.Process(proc.pid)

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

    async def _wait_for_state_change(self, timeout):
        if self.proc is None:
            return False
        try:
            exit_code = await asyncio.wait_for(self.proc.wait(), timeout)
        except TimeoutError:
            return False
        status = ProcessEvent.Exited
        if util.is_posix and exit_code < 0:
            exit_code -= exit_code
            status = ProcessEvent.Killed
        await self._on_child_changed(status, exit_code)
        return True

    async def _start(self):
        await super()._start()
        await self._wait_for_state_change(None)

    async def suspend(self):
        super().suspend()
        await child_changed.send_async(self, code=ProcessEvent.Suspended, status=None)

    async def resume(self):
        super().resume()
        await child_changed.send_async(self, code=ProcessEvent.Resumed, status=None)


Process = PosixProcess if util.use_posix else AsyncIOProcess


@Process.state_changed.connect
async def state_event_to_info(sender, old_state, new_state):
    await info_changed.send_async(sender, info=sender.info())
