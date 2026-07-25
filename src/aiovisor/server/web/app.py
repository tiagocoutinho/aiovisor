import asyncio
import datetime
import json
import pathlib
import time
import weakref

from aiohttp import web, ClientError
from aiohttp_sse import sse_response

from aiovisor.server.core import AIOVisor, remote_changed
from aiovisor.server.process import ProcessState, info_changed
from aiovisor.util import log, setup_event_loop

START = "&#x23F5;"
RESTART = "&#x21BA;"
PAUSE = "&#x23F8;"
PAUSE = "&#9208;"
STOP = "&#x23F9;"
DELETE = "&#x2672;"
KILL = "&#x1F571;"
LOGS = "&#x2399;"
ATTACH = "&#x2328;"

PAGE = """\
<!DOCTYPE html>
<html lang="en">

<head>
  <title>{title}</title>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <script type="module" src="static/datastar.js" defer></script>
  <link rel="stylesheet" href="static/style.css">
</head>

<body>
  <nav class="navbar">
    <div class="navbar-container">
      <a href="#" class="navbar-logo">{title}</a>
    </div>
  </nav>
  <main data-signals="{{checkall: false, processes: {{}} }}">
    <table id="processes-table" data-init="@get('/processes/table/stream')" >
      <caption>
        <div class="toolbar">
          <div>
            <button class="control" data-on:click="@post('/processes/start', {{contentType: 'json'}})" title="Start selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x23F5;</button>
            <button class="control" data-on:click="@post('/processes/stop', {{contentType: 'json'}})" title="Stop selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x23F9;</button>
            <button class="control" data-on:click="@post('/processes/restart', {{contentType: 'json'}})" title="Restart selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x21BA;</button>
            &nbsp;
            <button class="control" data-on:click="@post('/processes/signal/CONT', {{contentType: 'json'}})" title="Resume selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x23F5;</button>
            <button class="control" data-on:click="@post('/processes/signal/STOP', {{contentType: 'json'}})" title="Pause selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#9208;</button>
            &nbsp;
            <button class="control" data-on:click="@post('/processes/signal/KILL', {{contentType: 'json'}})" title="Hard kill selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x1F571;</button>
            &nbsp;
            <button class="control" data-on:click="@post('/processes/signal/USR1', {{contentType: 'json'}})" title="Send USR1 signal to selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x1F464;</button>
            <button class="control" data-on:click="@post('/processes/signal/USR2', {{contentType: 'json'}})" title="Send USR2 signal to selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">&#x1F465;</button>
          </div>
          <div>
            <input id="processes-table-filter" type="search" data-bind:search placeholder="Filter by name or state" />
          </div>
        </div>
      </caption>
      <thead id="processes-table-head"></thead>
      <tbody id="processes-table-body"></tbody>
      <tfoot id="processes-table-foot"></tfoot>
    </table>
    <div><span id="messages"></span></div>
  </main>
</body>

</html>
"""

DATASTAR_PATCH_ELEMENTS = "datastar-patch-elements"

log = log.getChild("web")

clients = web.AppKey("clients", weakref.WeakSet)
supervisor = web.AppKey("supervisor", AIOVisor)

routes = web.RouteTableDef()


def human_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "---"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    for unit in units:
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024

    return f"{num_bytes:.1f} {units[-1]}"


def human_timestamp(value):
    if value is None:
        return "---"
    dt = datetime.datetime.fromtimestamp(value)
    return dt.isoformat(timespec="seconds", sep=" ")


def value_to_text(value):
    return "---" if value is None else str(value)


def datastar_patch_elements(sse, elements: str, mode="outer"):
    lines = []
    if mode != "outer":
        lines.append("mode {mode}")
    lines.extend(f"elements {line}" for line in elements.splitlines())

    return sse.send("\n".join(lines), event=DATASTAR_PATCH_ELEMENTS)


def HTMLResponse(text, **kwargs):
    kwargs["text"] = text
    kwargs["content_type"] = "text/html"
    return web.Response(**kwargs)


def StreamResponse(text, **kwargs):
    kwargs["text"] = text
    kwargs["content_type"] = "text/event-stream"
    return web.Response(**kwargs)


def ReplyMessage(message, type):
    now = int(time.time() * 1000)
    text = f"""\
event: {DATASTAR_PATCH_ELEMENTS}
data: selector #messages
data: mode prepend
data: elements <div class="fade-out-after-10s">
data: elements   <span data-text="new Date({now}).toLocaleString()"></span>: <span class="{type}">{message}</span>
data: elements </div>\r\n\r\n"""
    return StreamResponse(text)


def HTTP204(**kwargs):
    kwargs["status"] = 204
    return web.Response(**kwargs)


async def monitor(sse, event, interval=1):
    while sse.is_connected():
        await asyncio.sleep(interval)
    log.warning("client disconnected")
    event.set()


@routes.get("/")
async def index(request):
    aiovisor = request.app[supervisor]
    title = aiovisor.config["main"]["name"]
    html = PAGE.format(title=title)
    return HTMLResponse(html)


TABLE_HEAD = """\
<thead id="processes-table-head"><tr>
  <th scope="col" class="select">
    <input data-bind="checkall" type="checkbox" data-on:change="@setAll($checkall, {{ include: /^processes\./ }})"/>
  </th>
{columns}
  <th scope="col" class="controls">Controls</th>
</tr></thead>"""

TABLE_HEAD_CELL = """\
<th scope="col" class="{name}">{label}
  <button class="sort" {adisabled} data-on:click="@get('/processes/table/content?sort={name}&order=a', {{filterSignals: {{exclude: '.*'}}}})">▲</button>
  <button class="sort" {ddisabled} data-on:click="@get('/processes/table/content?sort={name}&order=d', {{filterSignals: {{exclude: '.*'}}}})">▼</button>
</th>"""

TABLE_COLUMNS = (
    ("state", "State"),
    ("name", "Name"),
    ("group", "Group"),
    ("location", "Location"),
    ("pid", "PID"),
    ("started", "Started"),
    ("stopped", "Stopped"),
    ("returncode", "Last return"),
)

TABLE_ROW = """\
<tr data-show="'{full_name}'.includes($search) || '{state[state_name]}'.includes($search)" id="processes-table-{full_name}">
  <td class="select"><input type="checkbox" data-bind="processes.{full_name}"></td>
  <td class="state {state[state_name]}">{state[state_name]}</td>
  <td class="name">{name}</td>
  <td class="group">{config[group]}</td>
  <td class="location">{config[aiovisor]}</td>
  <td class="pid">{pid}</td>
  <td class="started" data-text="{start_time}"></td>
  <td class="stopped" data-text="{stop_time}"></td>
  <td class="returncode">{state[last_return]}</td>
  <td class="controls">
    {start_button}
    <button class="control" data-on:click="el.classList.add('loading'); @post('/process/stop/{full_name}', {{filterSignals: {{exclude: '.*'}}}})" {can_stop} title="Stop the program">&#x23F9;</button>
    <button class="control" data-on:click="@post('/process/restart/{full_name}', {{filterSignals: {{exclude: '.*'}}}})" {can_restart} title="Restart the program">&#x21BA;</button>
    &nbsp;
    <button class="control" data-on:click="@post('/process/signal/{full_name}/KILL', {{filterSignals: {{exclude: '.*'}}}})" {can_kill} title="Hard kill the program">&#x1F571;</button>
  </td>
</tr>
"""

TABLE_BODY = """\
<tbody id="processes-table-body">
{rows}
</tbody>
"""


def processes_table_head_cell(name, label, sort, order):
    return TABLE_HEAD_CELL.format(
        name=name,
        label=label,
        adisabled="disabled" if sort == name and order == "a" else "",
        ddisabled="disabled" if sort == name and order == "d" else "",
    )


def render_processes_table_head(sort, order):
    columns = "".join(
        processes_table_head_cell(name, label, sort, order)
        for name, label in TABLE_COLUMNS
    )
    return TABLE_HEAD.format(columns=columns)


def render_processes_table_row(proc):
    state = proc["state"]["state"]
    full_name = proc["full_name"]
    if state.is_startable:
        post = f"/process/start/{full_name}"
        tooltip = "Start the program"
        text = START
    else:
        paused = state == ProcessState.Paused
        sig = "CONT" if paused else "STOP"
        post = f"/process/signal/{full_name}/{sig}"
        tooltip = "Resume execution" if paused else "Pause the program"
        text = START if paused else PAUSE
    btn = f"""<button class="control" data-on:click=\"@post('{post}', {{filterSignals: {{exclude: '.*'}}}})\" title="{tooltip}">{text}</button>"""
    can_stop = "" if state.is_stoppable else "disabled"
    can_restart = "" if state != ProcessState.Backoff else "disabled"
    can_kill = "" if state.is_killable else "disabled"
    start_time = proc["state"]["start_time"]
    start_time_ms = int(start_time * 1000) if start_time else None
    start_time_js = (
        "'---'"
        if start_time_ms is None
        else f"new Date({start_time_ms}).toLocaleString()"
    )
    stop_time = proc["state"]["stop_time"]
    stop_time_ms = int(stop_time * 1000) if stop_time else None
    stop_time_js = (
        "'---'"
        if stop_time_ms is None
        else f"new Date({stop_time_ms}).toLocaleString()"
    )
    return TABLE_ROW.format(
        start_button=btn,
        can_stop=can_stop,
        can_restart=can_restart,
        can_kill=can_kill,
        start_time=start_time_js,
        stop_time=stop_time_js,
        pid=proc["state"]["pid"] or "---",
        **proc,
    )


def render_processes_table_body(procs_info, sort, order):
    reverse = order == "d"
    if sort == "location":
        sort = "aiovisor"
    key = lambda info: info["config"][sort]
    if sort == "state":
        key = lambda info: info["state"]["state_name"]
    elif sort == "pid":
        key = lambda info: info["state"]["pid"] or 0
    elif sort == "started":
        key = lambda info: info["state"]["start_time"] or 0
    elif sort == "stopped":
        key = lambda info: info["state"]["stop_time"] or 0
    elif sort == "returncode":
        key = lambda info: info["state"]["last_return"]
    procs_info = sorted(procs_info, key=key, reverse=reverse)
    rows = "".join(render_processes_table_row(proc_info) for proc_info in procs_info)
    return TABLE_BODY.format(rows=rows)


def render_processes_table(procs_info, sort, order):
    head = render_processes_table_head(sort, order)
    body = render_processes_table_body(procs_info, sort, order)
    return head + body


@routes.get("/processes/table/stream")
async def processes_table_stream(request):
    aiovisor = request.app[supervisor]

    log.info("processes table stream: start (%s)", len(request.app[clients]))
    finished = asyncio.Event()
    request.app[clients].add(finished)

    @info_changed.connect
    async def process_event(sender, info):
        try:
            text = render_processes_table_row(info)
            await datastar_patch_elements(sse, text)
        except ClientError:
            log.warning(f"processes table stream: client closed connection")
            finished.set()
        except Exception:
            log.exception("processes table stream: process event")

    @remote_changed.connect
    async def remote_event(sender, info):
        try:
            rows = await aiovisor.processes_info()
            text = render_processes_table_body(rows, "name", "a")
            await datastar_patch_elements(sse, text)
        except ClientError:
            log.warning(f"processes table stream: client closed connection")
            finished.set()
        except Exception:
            log.exception("processes table stream: remote event")

    async with sse_response(request) as sse:
        procs_info = await aiovisor.processes_info()
        await datastar_patch_elements(
            sse, render_processes_table(procs_info, "name", "a")
        )
        await finished.wait()

    request.app[clients].discard(finished)
    log.info("processes table stream: stop (%s)", len(request.app[clients]))
    return sse


@routes.get("/processes/table/content")
async def processes_table_content(request):
    aiovisor = request.app[supervisor]
    sort_by = request.query.get("sort", "name")
    order = request.query.get("order", "a")
    procs_info = await aiovisor.processes_info()
    html = render_processes_table(procs_info, sort_by, order)
    return HTMLResponse(html)


async def process_do(request):
    aiovisor = request.app[supervisor]
    action = request.match_info["action"]
    full_name = request.match_info["full_name"]
    f = getattr(aiovisor, f"process_{action}")
    await f(full_name)


@routes.post("/process/{action}/{full_name}")
async def process_action(request):
    action = request.match_info["action"]
    name = request.match_info["full_name"]
    try:
        await process_do(request)
    except Exception as error:
        type = "error"
        message = f"Error {action}ing {name}: {error}"
    else:
        type = "success"
        message = f"Success {action}ing {name}"
    return ReplyMessage(message, type)


@routes.post("/process/signal/{full_name}/{signame}")
async def process_signal(request):
    aiovisor = request.app[supervisor]
    name, signame = "---", "---"
    try:
        name = request.match_info["full_name"]
        signame = request.match_info["signame"]
        await aiovisor.process_signal(name, signame)
    except Exception as error:
        type = "error"
        message = f"Error signaling {name} with {signame}: {error}"
    else:
        type = "success"
        message = f"Success signaling {name} with {signame}"
    return ReplyMessage(message, type)



@routes.post("/processes/{action}")
async def processes_action(request):
    aiovisor = request.app[supervisor]
    try:
        action = request.match_info["action"]
        payload = await request.json()
        names = [key for key, value in payload["processes"].items() if value]
        f = getattr(aiovisor, f"processes_{action}")
        await f(names)
    except Exception as error:
        now = int(time.time() * 1000)
        message = f"Success {action}ing"
        text = f'<div class="fade-out-after-10s"><span data-text="new Date({now}).toLocaleString()"></span>: <span class="success">{s}</span></div>\n'
        #return HTMLResponse(text, reason=str(error), status=200)
    else:
        text = "data: selector #messages\ndata: mode prepend\n" + "Succcess "
    text = "data: selector #messages\ndata: mode prepend\n" + text
    StreamResponse(text)
    return HTTP204()


@routes.post("/processes/signal/{signame}")
async def processes_signal(request):
    aiovisor = request.app[supervisor]
    try:
        signame = request.match_info["signame"]
        payload = await request.json()
        names = [key for key, value in payload["processes"].items() if value]
        await aiovisor.processes_signal(names, signame)
    except Exception as error:
        text = f'<span id="error">{error}</span>'
        return HTMLResponse(text, reason=str(error), status=200)
    return HTTP204()


@routes.get("/api/info")
async def api_info(request):
    aiovisor = request.app[supervisor]
    return web.json_response(aiovisor.info())


@routes.get("/api/processes")
async def api_processes(request):
    aiovisor = request.app[supervisor]
    return web.json_response(await aiovisor.processes_info())


@routes.get("/api/stream")
async def api_processes_events(request):
    peer = request.protocol.peername
    log.info("API events stream: client connected %s", peer)
    finished = asyncio.Event()
    request.app[clients].add(finished)

    @info_changed.connect
    async def process_event(sender, info):
        try:
            await sse.send(json.dumps(info), event="process")
        except Exception:
            log.warning("API events stream: client closed connection %s", peer)
            finished.set()

    async with sse_response(request) as sse:
        asyncio.create_task(monitor(sse, finished))
        await finished.wait()

    request.app[clients].discard(finished)
    log.info("API events stream: finished for %s", peer)
    return sse


@routes.post("/api/process/{action}/{full_name}")
async def api_process_action(request):
    try:
        await process_do(request)
    except Exception as error:
        return web.json_response({"error": str(error)}, reason=str(error), status=404)
    return HTTP204()


@routes.post("/api/process/signal/{full_name}/{signame}")
async def api_process_signal(request):
    aiovisor = request.app[supervisor]
    try:
        full_name = request.match_info["full_name"]
        signame = request.match_info["signame"]
        await aiovisor.process_signal(full_name, signame)
    except Exception as error:
        return web.json_response({"error": str(error)}, reason=str(error), status=404)
    return HTTP204()


async def on_startup(app):
    await app[supervisor].start()


async def on_shutdown(app):
    await app[supervisor].stop()
    for client in app[clients]:
        client.set()


async def web_app(aiovisor):
    setup_event_loop()
    app = web.Application()
    app[supervisor] = aiovisor
    app[clients] = weakref.WeakSet()
    app.add_routes([web.static("/static", pathlib.Path(__file__).parent / "static")])
    app.add_routes(routes)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


def run(aiovisor, config):
    web.run_app(web_app(aiovisor), **config)
