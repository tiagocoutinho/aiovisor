#!/usr/bin/env python
import ctypes.util
import os
import random
import signal
import sys
import time

pid = os.getpid()
c = ctypes.CDLL(ctypes.util.find_library("c"))
name, subname, duration, return_code, stop_time = sys.argv[1:6]
duration = float(duration)
return_code = random.randint(1, 127) if return_code == "r" else int(return_code)
stop_time = float(stop_time)


def setproctitle(name):
    PR_SET_NAME = 15
    name = name.encode()[:15] + b"\0"
    c.prctl(PR_SET_NAME, name, 0, 0, 0)


if sys.stdout.isatty():

    def out(*message):
        msg = " ".join([f"{name}-{subname} {pid}:", *map(str, message)])
        cols = os.get_terminal_size().columns
        if (prefix := cols - len(msg) - 1) > 0:
            msg = prefix * " " + msg
        print(msg, file=sys.stderr)
else:

    def out(*message):
        print(f"   {name}-{subname} {pid}:", *message)


def main():
    setproctitle(name)

    out("Running at", os.getcwd())

    def on_stop(sig, _):
        out("Stopping because of:", sig)
        if stop_time > 0:
            time.sleep(stop_time)
        out("Stopped!")
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)

    signal.signal(signal.SIGTERM, on_stop)  # Termination signal
    signal.signal(signal.SIGINT, on_stop)  # Interrupt from keyboard
    signal.signal(signal.SIGQUIT, on_stop)  # Quit from keyboard

    signal.signal(signal.SIGCONT, lambda a, b: out("I was resumed"))
    signal.signal(
        signal.SIGHUP,
        lambda a, b: out(
            "Hangup detected on controlling terminal or death of controlling process"
        ),
    )
    # signal.signal(signal.SIGTSTP, lambda a, b: out("Stop from terminal"))
    signal.signal(signal.SIGUSR1, lambda a, b: out("Got USR1"))
    signal.signal(signal.SIGUSR2, lambda a, b: out("Got USR2"))

    leak = []
    start = time.time()
    if os.getenv("VERBOSE"):
        out("I have VERBOSE env var")
    if duration > 0:
        while (time.time() - start) < duration:
            time.sleep(0.1)
            leak.append(str(start) * 1000)
        out("Finished!", return_code)
        sys.exit(return_code)
    elif duration < 0:
        while True:
            time.sleep(10)
            leak.append(str(start) * 1000)


try:
    main()
except KeyboardInterrupt:
    out("Ctrl-C pressed. Bailing out")
