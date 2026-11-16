import asyncio
import json
import pathlib
import time
import weakref

from aiohttp import ClientError, web
from aiohttp_sse import sse_response

from aiovisor.server.core import AIOVisor, remote_changed
from aiovisor.server.process import ProcessState, info_changed
from aiovisor.util import log, setup_event_loop


B = {
    "START": "▶️",
    "PAUSE": "⏸️",
    "RESTART": "🔁",
    "STOP": "⏹️",
    "KILL": "🟥",
    "INFO": "ℹ️",
    "DELETE": "&#x2672;",
    "LOGS": "&#x2399;",
    "ATTACH": "&#x2328;",
}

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
  <main data-signals="{{checkall: false, processes: {{}}, proc_modal_open: false, proc_modal_name: '' }}">
    <div class="content">
      <div class="toolbar">
        <div class="toolbar-groups">
          <button class="control start" data-on:click="@post('/processes/start', {{contentType: 'json'}})" title="Start selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">{B[START]}</button>
          <button class="control stop" data-on:click="@post('/processes/stop', {{contentType: 'json'}})" title="Stop selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">{B[STOP]}</button>
          &nbsp;
          <button class="control restart" data-on:click="@post('/processes/restart', {{contentType: 'json'}})" title="Restart selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">{B[RESTART]}</button>
          <button class="control resume" data-on:click="@post('/processes/resume', {{contentType: 'json'}})" title="Resume selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">{B[START]}</button>
          <button class="control pause" data-on:click="@post('/processes/suspend', {{contentType: 'json'}})" title="Pause selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">{B[PAUSE]}</button>
          &nbsp;
          <button class="control kill" data-on:click="@post('/processes/signal/KILL', {{contentType: 'json'}})" title="Hard kill selected programs" data-attr:disabled="!Object.values($processes).some(Boolean)">{B[KILL]}</button>
        </div>
        <div>
          <input id="processes-table-filter" type="search" data-bind:search placeholder="Filter by name or state" />
        </div>
        </div>
        <div class="processes-table-container">
          <table id="processes-table" class="processes-table" data-init="@get('/processes/table/stream')">
            <thead id="processes-table-head"></thead>
            <tbody id="processes-table-body"></tbody>
            <tfoot id="processes-table-foot"></tfoot>
          </table>
        </div>
        <div class="log"><span id="messages"></span></div>
      </div>
    </div>

    <!-- Process Info Modal -->
    <div class="modal-overlay" data-show="$proc_modal_open" data-on:click="$proc_modal_open = false" data-on:keydown.window="if(evt.key==='Escape') $proc_modal_open = false">
      <div class="modal-panel" role="dialog" aria-modal="true" aria-labelledby="modal-title" data-on:click="evt.stopPropagation()">
        <div class="modal-header">
          <h2 id="modal-title" class="modal-title">Process Info</h2>
          <button class="modal-close" data-on:click="$proc_modal_open = false" title="Close" aria-label="Close">&#x2715;</button>
        </div>
        <div class="modal-body">
          <div id="proc-modal-content"></div>
        </div>
      </div>
    </div>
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


def value_to_text(value, default="---"):
    return default if value is None else str(value)


def human_date_js(timestamp):
    if timestamp is None:
        return "'---'"
    timestamp_ms = int(timestamp * 1000)
    return f"new Date({timestamp_ms}).toLocaleString()"


async def error(coro):
    try:
        await coro
    except ClientError as error:
        log.error("Connection error %s:", error)
        return True
    except Exception:
        log.exception("Unexpected error")
        return True
    return False


def datastar_patch_elements(sse, elements: str, mode="outer"):
    lines = [] if mode == "outer" else ["mode {mode}"]
    lines.extend(f"elements {line}" for line in elements.splitlines())
    return error(sse.send("\n".join(lines), event=DATASTAR_PATCH_ELEMENTS))


def ReplyMessage(message, type):
    now = int(time.time() * 1000)
    return f"""\
selector #messages
mode prepend
elements <div class="fade-out-after-10s">
elements   <span data-text="new Date({now}).toLocaleString()"></span>: <span class="{type}">{message}</span>
elements </div>
"""


async def monitor(sse, event, interval=1):
    while sse.is_connected():
        await asyncio.sleep(interval)
    log.warning("client disconnected")
    event.set()


@routes.get("/")
async def index(request):
    aiovisor = request.app[supervisor]
    title = aiovisor.config["main"]["name"]
    html = PAGE.format(title=title, B=B)
    return web.Response(text=html, content_type="text/html")


TABLE_HEAD = """\
<thead id="processes-table-head"><tr>
  <th scope="col" class="select">
    <input data-bind="checkall" type="checkbox" data-on:change="@setAll($checkall, {{ include: /^processes\\./ }})"/>
  </th>
{columns}
  <th scope="col" class="mobile-controls">Controls</th>
  <th scope="col" class="controls">Controls</th>
</tr></thead>"""

TABLE_HEAD_CELL = """\
<th scope="col" class="{name}">{label}
  <button class="sort" {adisabled} data-on:click="@get('/processes/table/content?sort={name}&order=a', {{filterSignals: {{exclude: '.*'}}}})">▲</button>
  <button class="sort" {ddisabled} data-on:click="@get('/processes/table/content?sort={name}&order=d', {{filterSignals: {{exclude: '.*'}}}})">▼</button>
</th>"""

TABLE_COLUMNS = (
    ("state", "State"),
    ("mobile-name", "Program"),
    ("name", "Name"),
    ("group", "Group"),
    ("location", "Location"),
    ("pid", "PID"),
    ("started", "Last Started"),
    ("stopped", "Last Stopped"),
    ("returncode", "Last return"),
)

CONTROLS = """\
{start_button}
<button class="control stop" data-on:click="el.classList.add('loading'); @post('/process/stop/{full_name}', {{filterSignals: {{exclude: '.*'}}}})" {can_stop} title="Stop the program">{B[STOP]}</button>
<button class="control restart" data-on:click="@post('/process/restart/{full_name}', {{filterSignals: {{exclude: '.*'}}}})" {can_restart} title="Restart the program">{B[RESTART]}</button>
&nbsp;
<button class="control kill" data-on:click="@post('/process/signal/{full_name}/KILL', {{filterSignals: {{exclude: '.*'}}}})" {can_kill} title="Hard kill the program">{B[KILL]}</button>
&nbsp;
<button class="control info" data-on:click="$proc_modal_open = true; @get('/process/info/{full_name}', {{filterSignals: {{exclude: '.*'}}}})" title="Show process details">{B[INFO]}</button>
"""

TABLE_ROW = """\
<tr data-show="'{full_name}'.includes($search) || '{state[state_name]}'.includes($search)" id="{id}">
  <td class="select"><input type="checkbox" data-bind="processes.{full_name}"></td>
  <td class="state"><div class="state {state[state_name]}">{state[state_name]}</div></td>
  <td class="mobile-name">{name}:{config[group]}<br/><i>@{config[aiovisor]}</i></td>
  <td class="name">{name}</td>
  <td class="group">{config[group]}</td>
  <td class="location">{config[aiovisor]}</td>
  <td class="pid">{pid}</td>
  <td class="started" data-text="{start_time}"></td>
  <td class="stopped" data-text="{stop_time}"></td>
  <td class="returncode">{state[last_return]}</td>
  <td class="mobile-controls">
    <span class="mini-state {state[state_name]}">{state[state_name]}</span><br/>
    <div style="display:flex; justify-content:right;">{controls}</div>
  </td>
  <td class="controls">
    <div style="display:flex; justify-content:center;">{controls}</div>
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
        text = B["START"]
        klass = "start"
    else:
        paused = state == ProcessState.Paused
        action = "resume" if paused else "suspend"
        post = f"/process/{action}/{full_name}"
        tooltip = "Resume execution" if paused else "Pause the program"
        text = B["START"] if paused else B["PAUSE"]
        klass = "start" if paused else "pause"
    btn = f"""<button class="control {klass}" data-on:click=\"@post('{post}', {{filterSignals: {{exclude: '.*'}}}})\" title="{tooltip}">{text}</button>"""
    can_stop = "" if state.is_stoppable else "disabled"
    can_restart = "" if state != ProcessState.Backoff else "disabled"
    can_kill = "" if state.is_killable else "disabled"
    start_time_js = human_date_js(proc["state"]["start_time"])
    stop_time_js = human_date_js(proc["state"]["stop_time"])
    id = "processes-table-" + full_name.replace(":", "-")
    controls = CONTROLS.format(start_button=btn,
        can_stop=can_stop,
        can_restart=can_restart,
        can_kill=can_kill,
        B=B,
        **proc,
    )
    return TABLE_ROW.format(
        start_time=start_time_js,
        stop_time=stop_time_js,
        pid=proc["state"]["pid"] or "---",
        id=id,
        controls=controls,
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
    elif sort == "full":
        key = lambda info: info["full_name"]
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
            log.warning("processes table stream: client closed connection")
            finished.set()
        except Exception:
            log.exception("processes table stream: process event")

    remote_errors = set()
    remote_programs = {}

    async def on_remote_error(name):
        if name in remote_errors:
            return
        remote_errors.add(name)
        text = ReplyMessage(f"Remote {name} is offline", "error")
        await sse.send(text, event=DATASTAR_PATCH_ELEMENTS)
        for program in remote_programs.get(name, ()):
            program = program.replace(":", "-")
            text = f"selector #processes-table-{program}\nmode remove"
            await sse.send(text, event=DATASTAR_PATCH_ELEMENTS)

    async def on_remote_changed(name):
        if name in remote_errors:
            text = ReplyMessage(f"Remote {name} is online", "success")
            await sse.send(text, event=DATASTAR_PATCH_ELEMENTS)
            remote_errors.remove(name)
        rows = await aiovisor.processes_info()
        remote_programs[name] = [
            row["full_name"] for row in rows if row["aiovisor"] == name
        ]
        text = render_processes_table_body(rows, "name", "a")
        await datastar_patch_elements(sse, text)

    @remote_changed.connect
    async def on_remote_event(sender, info=None, error=None):
        try:
            if error:
                await on_remote_error(sender.name)
            else:
                await on_remote_changed(sender.name)
        except ClientError:
            log.warning("processes table remote stream: client closed connection")
            finished.set()
        except Exception:
            log.exception("processes table remote stream: remote event")

    async with sse_response(request) as sse:
        procs_info = await aiovisor.processes_info()
        for program in procs_info:
            remote = program["aiovisor"]
            programs = remote_programs.setdefault(remote, [])
            programs.append(program["full_name"])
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
    return web.Response(text=html, content_type="text/html")


async def process_do(request):
    aiovisor = request.app[supervisor]
    action = request.match_info["action"]
    name = request.match_info["full_name"]
    args = [request.match_info["arg"]] if "arg" in request.match_info else []
    return await aiovisor.process_action(action, name, *args)


INFO_ROW = "<tr><th>{key}</th><td>{value}</td></tr>"
INFO_SECTION = """<tr class="info-section-header"><td colspan="2">{title}</td></tr>{rows}"""
INFO_OPEN_FILE_ROW = """<li><code>{path}</code> <span class="info-fd">(fd {fd})</span></li>"""
ABSENT = "---"


def _info_rows(pairs):
    return "\n".join(INFO_ROW.format(key=k, value=v) for k, v in pairs)


def _info_section(title, pairs):
    return INFO_SECTION.format(title=title, rows=_info_rows(pairs))


def _ps_value(raw, fmt=None):
    """Return fmt(raw) when raw is not None, else ABSENT. 0 is a valid value."""
    if raw is None:
        return ABSENT
    return fmt(raw) if fmt else str(raw)


def render_process_info_panel(proc):
    state = proc["state"]
    ps = proc.get("ps", {})
    cfg = proc["config"]

    stopsignal = cfg.get("stopsignal")
    stopsignal_text = (
        stopsignal.name if hasattr(stopsignal, "name") else value_to_text(stopsignal)
    )
    cmd = cfg.get("command_line") or " ".join(cfg.get("command", []))

    # --- Identity section ---
    identity = _info_section(
        "Identity",
        [
            ("Name", proc["name"]),
            ("Full Name", proc["full_name"]),
            ("Group", value_to_text(cfg.get("group"))),
            ("Location", value_to_text(cfg.get("aiovisor"))),
        ],
    )

    # --- Status section ---
    status_section = _info_section(
        "Status",
        [
            (
                "State",
                f'<div class="state {state["state_name"]}">{state["state_name"]}</div>',
            ),
            ("PID", value_to_text(state["pid"])),
            ("Last Return", value_to_text(state["last_return"])),
            (
                "Last Started",
                f'<span data-text="{human_date_js(state["start_time"])}"></span>',
            ),
            (
                "Last Stopped",
                f'<span data-text="{human_date_js(state["stop_time"])}"></span>',
            ),
        ],
    )

    # --- Configuration section ---
    config_section = _info_section(
        "Configuration",
        [
            ("Command", f"<code>{value_to_text(cmd)}</code>"),
            ("Working Dir", f"<code>{value_to_text(cfg.get('directory'))}</code>"),
            ("Auto Start", value_to_text(cfg.get("autostart"))),
            ("Auto Restart", value_to_text(cfg.get("autorestart"))),
            ("Exit Codes", value_to_text(cfg.get("exitcodes"))),
            ("Start Retries", value_to_text(cfg.get("startretries"))),
            ("Start Seconds", value_to_text(cfg.get("startsecs"))),
            ("Stop Signal", stopsignal_text),
            ("Stop Wait Secs", value_to_text(cfg.get("stopwaitsecs"))),
            ("User", value_to_text(cfg.get("user"))),
            ("Shell", value_to_text(cfg.get("shell"))),
            ("Environment", value_to_text(cfg.get("environment"))),
        ],
    )

    # --- Live process section (psutil) ---
    mem = ps.get("memory_full_info") or {}
    cpu = ps.get("cpu_times") or {}
    ctx = ps.get("num_ctx_switches") or {}

    ps_section = _info_section(
        "Live Process Info",
        [
            ("Executable", _ps_value(ps.get("exe"), lambda v: f"<code>{v}</code>")),
            (
                "OS Cmdline",
                _ps_value(ps.get("cmdline"), lambda v: f"<code>{' '.join(v)}</code>"),
            ),
            ("CWD (live)", _ps_value(ps.get("cwd"), lambda v: f"<code>{v}</code>")),
            ("Username", _ps_value(ps.get("username"))),
            (
                "Create Time",
                _ps_value(
                    ps.get("create_time"),
                    lambda v: f'<span data-text="{human_date_js(v)}"></span>',
                ),
            ),
            ("OS Status", _ps_value(ps.get("status"))),
            ("RSS", _ps_value(mem.get("rss"), human_bytes)),
            ("VMS", _ps_value(mem.get("vms"), human_bytes)),
            ("USS", _ps_value(mem.get("uss"), human_bytes)),
            ("Memory %", _ps_value(ps.get("memory_percent"), lambda v: f"{v:.1f}%")),
            ("CPU User Time", _ps_value(cpu.get("user"), lambda v: f"{v:.2f}s")),
            ("CPU System Time", _ps_value(cpu.get("system"), lambda v: f"{v:.2f}s")),
            ("CPU %", _ps_value(ps.get("cpu_percent"), lambda v: f"{v:.1f}%")),
            ("Threads", _ps_value(ps.get("num_threads"))),
            ("Open FDs", _ps_value(ps.get("num_fds"))),
            ("Ctx Switches (vol)", _ps_value(ctx.get("voluntary"))),
            ("Ctx Switches (invol)", _ps_value(ctx.get("involuntary"))),
        ],
    )

    sections = "\n".join(
        s for s in [identity, status_section, config_section, ps_section] if s
    )
    return f"""<div id="proc-modal-content"><table class="info-table"><tbody>{sections}</tbody></table></div>"""


@routes.get("/process/info/{full_name}")
async def html_process_info(request):
    aiovisor = request.app[supervisor]
    full_name = request.match_info["full_name"]
    procs_info = await aiovisor.processes_info()
    proc = next((p for p in procs_info if p["full_name"] == full_name), None)
    async with sse_response(request) as sse:
        if proc is None:
            text = f'<div id="proc-modal-content"><p class="error">Process "{full_name}" not found.</p></div>'
        else:
            text = render_process_info_panel(proc)
        await datastar_patch_elements(sse, text)
    return sse


@routes.post("/process/{action}/{full_name}")
@routes.post("/process/{action}/{full_name}/{arg}")
async def html_process_action(request):
    async with sse_response(request) as sse:
        message, type = await process_do(request)
        text = ReplyMessage(message, type)
        await datastar_patch_elements(sse, text)
        await error(sse.send(text, event=DATASTAR_PATCH_ELEMENTS))
    return sse


@routes.post("/processes/{action}")
@routes.post("/processes/{action}/{arg}")
async def html_processes_action(request):
    aiovisor = request.app[supervisor]
    action = request.match_info["action"]
    args = [request.match_info["arg"]] if "arg" in request.match_info else []
    payload = await request.json()
    tasks = [
        aiovisor.process_action(action, name, *args)
        for name, value in payload["processes"].items()
        if value
    ]
    async with sse_response(request) as sse:
        async for task in asyncio.as_completed(tasks):
            message, type = await task
            text = ReplyMessage(message, type)
            if not await error(sse.send(text, event=DATASTAR_PATCH_ELEMENTS)):
                break
    return sse


@routes.get("/api/info")
async def api_info(request):
    aiovisor = request.app[supervisor]
    return web.json_response(aiovisor.info())


@routes.get("/api/processes")
async def api_processes(request):
    aiovisor = request.app[supervisor]
    return web.json_response(await aiovisor.processes_info())


@routes.get("/api/stream")
async def api_processes_stream(request):
    peer = request.protocol.peername
    log.info("API events stream: client connected %s", peer)
    finished = asyncio.Event()
    request.app[clients].add(finished)

    @info_changed.connect
    async def process_event(sender, info):
        if await error(sse.send(json.dumps(info), event="process")):
            finished.set()

    async with sse_response(request) as sse:
        asyncio.create_task(monitor(sse, finished))
        await finished.wait()

    request.app[clients].discard(finished)
    log.info("API events stream: finished for %s", peer)
    return sse


@routes.post("/api/process/{action}/{full_name}")
@routes.post("/api/process/{action}/{full_name}/{arg}")
async def api_process_action(request):
    message, type = await process_do(request)
    status = 200 if type == "success" else 405
    return web.json_response([message, type], status=status)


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
