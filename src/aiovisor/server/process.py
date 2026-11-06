import enum
import functools
import os
import time
import asyncio
import resource
import signal
import subprocess

try:
    import psutil
except ModuleNotFoundError:
    psutil = None

from ..util import is_posix, Signal, log, AIOVisorError

PSUTIL_ATTRS = (
    "cmdline",
    "cpu_times",
    "create_time",
    "cwd",
    "exe",
    "memory_full_info",
    "name",
    "num_ctx_switches",
    "num_fds",
    "num_threads",
    "open_files",
)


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


OSProcess = functools.lru_cache(1024)(psutil.Process)

info_changed = Signal()


def get_ps(pid):
    if psutil is None or pid is None:
        return {}
    try:
        proc = OSProcess(pid)
        return {
            k: v._asdict() if isinstance(v, tuple) else v
            for k, v in proc.as_dict(PSUTIL_ATTRS).items()
        }
    except psutil.NoSuchProcess:
        return {}


class Process:
    state_changed = Signal()

    def __init__(self, name, config):
        self.name = name
        self.config = config
        self.state = ProcessState.Stopped
        self.start_time = None
        self.stop_time = None
        self.log = log.getChild(f"{type(self).__name__}.{name}")
        self.proc = None
        self.last_returncode = None
        self.last_return = "---"
        self._attempt = 0
        self._start_task = None

    def __getattr__(self, name):
        return self.config[name]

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
        if self.is_running:
            return self.proc.pid

    def info(self):
        return dict(
            name=self.name,
            full_name=self.full_name,
            config=self.config,
            aiovisor=self.aiovisor,
            state=dict(
                state=self.state,
                state_name=self.state.name,
                start_time=self.start_time,
                stop_time=self.stop_time,
                last_return=self.last_return,
                last_returncode=self.last_returncode,
                pid=self.pid,
            ),
            ps=get_ps(self.pid),
        )

    def _pre_exec(self):
        if not (resources := self.config["resources"]):
            return
        for key, value in resources.items():
            if value is None:
                continue
            res = getattr(resource, "RLIMIT_" + key.upper())
            soft, hard = resource.getrlimit(res)
            resource.setrlimit(res, (value, hard))

    async def _create_process(self):
        kwargs = dict(
            env=self.config["environment"],
            cwd=self.config["directory"],
            close_fds=True,
        )
        if is_posix:
            kwargs["shell"] = self.config["shell"]
            kwargs["universal_newlines"] = False
            kwargs["bufsize"] = 0
            kwargs["start_new_session"] = True
            kwargs["user"] = self.config["user"]
            kwargs["preexec_fn"] = self._pre_exec

            async def create():
                return subprocess.Popen(self.config["command"], **kwargs)

        else:
            #kwargs["creationflags"] = [subprocess.CREATE_NEW_PROCESS_GROUP]
            async def create():
                if self.config["shell"]:
                    return await asyncio.create_subprocess_shell(self.config["command_line"], **kwargs)
                else:
                    args = self.config["command"]
                    return await asyncio.create_subprocess_exec(*args, **kwargs)
        try:
            return await create()
        except FileNotFoundError as error:
            self.log.error("Cannot start program: %r", error)
            self.last_return = f"{error.strerror}: {error.filename}"
        except Exception as error:
            self.log.error("Cannot start program: %r", error)
            self.last_return = str(error)

    async def change_state(self, state):
        old_state = self.state
        if state == old_state:
            return
        self.state = state
        self.log.info("State changed from %s to %s", old_state.name, state.name)
        return await self.state_changed.send_async(
            self, old_state=old_state, new_state=state
        )

    async def update(self, code, status):
        if code == os.CLD_EXITED:
            self.stop_time = time.time()
            self.last_returncode = code
            self.last_return = f"Exited ({code})"
            self.log.info(f"Finished with {code}")
            if self.state == ProcessState.Starting:
                if self._start_task:
                    self._start_task.cancel()
                    self._start_task = None
                if self._attempt < self.config["startretries"] + 1:
                    await self.change_state(ProcessState.Backoff)
                    self._start_task = asyncio.create_task(self._start())
                    return
                else:
                    state = ProcessState.Fatal
            else:
                state = ProcessState.Exited
            self.proc = None
        elif code == os.CLD_KILLED:
            self.stop_time = time.time()
            sig = status
            self.log.info(f"Killed by {sig}")
            self.proc = None
            state = ProcessState.Stopped
            self.last_return = f"Stopped ({sig})"
        elif code == os.CLD_STOPPED:
            state = ProcessState.Paused
        elif code == os.CLD_CONTINUED:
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

    async def _start(self):
        attempts = self.config["startretries"] + 1
        startsecs = self.config["startsecs"]
        if self._attempt == attempts:
            self.change_state(ProcessState.Backoff)
        if self._attempt:
            await asyncio.sleep(self._attempt)
        self._attempt += 1
        attempt = self._attempt
        self.log.info("Starting (attempt %d of %d)", attempt, attempts)
        await self.change_state(ProcessState.Starting)
        if (proc := await self._create_process()) is None:
            print("FATAL", self.name)
            await self.change_state(ProcessState.Fatal)
            return
        self.proc = proc
        self.start_time = time.time()
        await self.change_state(ProcessState.Starting)
        if is_posix:
            if startsecs:
                await asyncio.sleep(startsecs)            
            self._start_task = None
            self.log.info("Successfull start")
            await self.change_state(ProcessState.Running)
        else:
            if startsecs:
                try:
                    async with asyncio.timeout(startsecs):
                        await proc.wait()
                    
                except TimeoutError:
                    pass
            self.log.info("Successfull start")
            await self.change_state(ProcessState.Running)
            await self.proc.wait()
            await self.change_state(ProcessState.Stopped)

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
        if self._start_task:
            self._start_task.cancel()
            self._start_task = None
        await self.change_state(ProcessState.Stopping)
        if is_posix:
            proc.send_signal(self.config["stopsignal"])
        else:
            proc.terminate()
        event = asyncio.Event()

        async def on_change(p, old_state, new_state):
            event.set()

        self.state_changed.connect(on_change, sender=self)
        timeout = self.config["stopwaitsecs"]
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            self.log.warning(
                "Refused to stop in %g seconds. Going in for the kill", timeout
            )
            await self._kill()
        else:
            end_stop_time = time.monotonic()
            self.log.info("Stopped (took %g seconds)", end_stop_time - start_stop_time)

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
        if self._start_task:
            self._start_task.cancel()
            self._start_task = None
        await self.change_state(ProcessState.Stopping)
        proc.kill()

        self.log.info("Killed")

    async def signal(self, signame):
        if not self.state.is_running:
            raise AIOVisorError(f"{self.name} is not running!")
        sig = signal.Signals[f"SIG{signame}"]
        self.proc.send_signal(sig)


@Process.state_changed.connect
async def process_state_event(sender: Process, old_state, new_state):
    await info_changed.send_async(sender, info=sender.info())
