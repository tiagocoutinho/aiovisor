# aiovisor

<img align="right" alt="supervisor in action" width="600" src="screen.png" />

aiovisor is a program that allows its users to control a number of processes on UNIX-like operating systems.
It was heavily inspired by the well established [supervisor](https://supervisord.org/) which is also written
in python.

The main advantages over supervisor are:

* Small memory footprint
* Reactive web interface
* Hierarchical: Centralized Supervisor may reference other supervisors
* Support pause/resume process
* Process resources (not yet!)

Major missing features:

* Hot reload config
* Log stdout and stderr
* Multiple instances of same program
* Multiple configuration files (probably won't do)

## Install

Within your favorite python environment:

```sh
pip install aiovisor
```

## Running

```sh
aiovisor -c config.toml
```

## Configuration

All configuration is stored in a JSON config file.

It is an object consisting of 4 sections:

### name

Optional supervisor name (defaults to 'supervisor').

### web 

An optional object consisting of:
  * **address**: TCP address (default to 127.0.0.1). To expose on all interfaces use 0.0.0.0
  * **port**: TCP port (default to 5882)
  * **title**: (default to name). Optional title that shows up on the web interface navbar

### programs

An optional list of programs to run. Each program is an object consisting of:

* **name**: (mandatory)
* **command**: a list of command arguments (mandatory)
* **group**: optional group name (optional, defaults to 'root')
* **directory**: A file path representing a directory to which supervisord should
  temporarily chdir before exec’ing the child (optional, default use supervisor
  current working directory).
* **environment**: an object describing extra environment variables
* **startsecs**: The total number of seconds which the program needs to stay running
  after a startup to consider the start successful (moving the process from the
  STARTING state to the RUNNING state). Set to 0 to indicate that the program
  needn't stay running for any particular amount of time. (optional, defaults to 1)
* **startretries**: The number of serial failure attempts that supervisor will allow
  when attempting to start the program before giving up and putting the process
  into an FATAL state. After each failed restart, process will be put in BACKOFF 
  state and each retry attempt will take increasingly more time.
* **stopwaitsecs**: The number of seconds to wait for the OS to report to supervisor
  after the program has been sent a stopsignal. If this number of seconds
  elapses before supervisor is notified, it will attempt to kill it with a final
  SIGKILL.
* **uid**: Instruct supervisor to use this UNIX user account as the account which
  runs the program. The user can only be switched if supervisor is run as the
  root user (optional, defaults to null which means don't change user)
* **gid**: Instruct supervisor to use this UNIX group account as the account which
  runs the program. The usgrouper can only be switched if supervisor is run as
  the root user (optional, defaults to null which means don't change group)

### remotes

An optional list of remote supervisors to connect to. Each remote is an object consisting of:

* **name**: remote name (mandatory)
* **uri**: remote address (mandatory. Example: http://192.168.1.4:5882)


### Examples

You can find plenty of examples in the examples/ directory.

Here is another one:

```json
{
  "name": "vbl9901",
  "web": {
    "address": "0.0.0.0",
    "port": 5882,
    "title": "BL99 - vbl9901"
  },
  "programs": [
    {
      "name": "redis",
      "command": ["redis-server", "/etc/redis/redis.conf"],
      "group": "BL",
      "startsecs": 3,
      "startretries": 3,
      "stopwaitsecs": 60
    },
    {
      "name": "tango-db",
      "command": ["/usr/app/tangodb"],
      "group": "BL"
    },
    {
      "name": "MySQL",
      "command": ["mariadb-server"],
      "group": "BL"
    }
  ]
}
```
