"""

Example:

```toml
[main]
name = "aiovisor"
pidfile = "/tmp/aiovisor.pid"
daemon = true
umask = 0o27
user = "homer"
group = "simpsons"
directory = {here}

[main.logging]
config = "./aiovisor_logging.conf"

[program.web-server-lab01]
command = "/bin/apache"
name = "web server"
tags = ["web", "lab01"]

```
"""

import pathlib
import platform
import shlex

from ..util import is_posix

DEFAULT_LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"format": "%(asctime)s %(levelname)8s %(name)s: %(message)s"}
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        }
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}


def load_config_raw(filename):
    filename = pathlib.Path(filename)
    ext = filename.suffix
    if ext == ".toml":
        from tomllib import load
    elif ext in {".yml", ".yaml"}:
        import yaml

        def load(fobj):
            return yaml.load(fobj, Loader=yaml.Loader)

    elif ext == ".json":
        from json import load
    elif ext == ".py":

        def load(fobj):
            r = {}
            exec(fobj.read(), None, r)
            return r

    else:
        raise ValueError(f"Unsupported file {filename.suffix!r}")
    with open(filename, "rb") as fobj:
        return load(fobj)


def config_program(name, cfg, aiovisor):
    result = {
        "name": name,
        "environment": None,
        "directory": None,
        "exitcodes": [0],
        "startsecs": 1,
        "startretries": 3,
        "autostart": True,
        "stopwaitsecs": 10,
        "user": None,
        "umask": -1 if is_posix else None,
        "resources": {},
        "group": "root",
        "shell": False,
        "aiovisor": aiovisor,
    }
    if is_posix:
        import signal

        result["stopsignal"] = signal.SIGTERM
    result.update(cfg)
    cmd = result["command"]
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
        result["command"] = cmd
    result["command_line"] = shlex.join(cmd)
    return result


def config_programs(cfg, aiovisor):
    return {name: config_program(name, pcfg, aiovisor) for name, pcfg in cfg.items()}


def config_logging(cfg):
    result = {"version": 1, "disable_existing_loggers": False}
    result.update(cfg)
    return result


def config_web(cfg):
    if cfg is None:
        return None
    return {"port": 8080, "host": "localhost", **cfg}


def config_main(cfg):
    uname = platform.uname()
    result = {"uname": uname, "name": uname.node}
    result.update(cfg)
    result["logging"] = config_logging(result.get("logging", DEFAULT_LOG_CONFIG))
    return result


def config_remotes(cfg):
    return cfg


def parse_raw_config(config):
    main = config_main(config.get("main", {}))
    name = main["name"]
    return {
        "main": main,
        "programs": config_programs(config.get("programs", {}), name),
        "web": config_web(config.get("web")),
        "aiovisor": config_remotes(config.get("aiovisor", {})),
    }


def load_config(config_file):
    config = load_config_raw(config_file)
    return parse_raw_config(config)
