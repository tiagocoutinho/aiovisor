import asyncio
import datetime
import json
import functools
import pathlib
import weakref

from aiohttp import web
from aiohttp_sse import sse_response

from aiovisor.server.core import AIOVisor, remote_changed
from aiovisor.server.process import ProcessState, info_changed
from aiovisor.util import log, setup_event_loop

START = "&#x23F5;"
RESTART = "&#x21BA;"
PAUSE = "&#x23F8;"
STOP = "&#x23F9;"
DELETE = "&#x2672;"
KILL = "&#x1F571;"
LOGS = "&#x2399;"
ATTACH = "&#x2328;"

BUTTON = """<button data-on:click="@post('{post}')" {attrs}>{text}</button>"""
NAVBTN = (
    """<li><button class="{klass}" data-on:click="@get('{url}')">{name}</button></li>"""
)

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
  <main>
  {content}
  </main>
  <div class="error"><span id="error"></span></div>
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


def datastar_patch_elements(sse, elements: str, mode=None):
    lines = []
    if mode is not None and mode != "outer":
        lines.append("mode {mode}")
    lines.extend(f"elements {line}" for line in elements.splitlines())

    return sse.send("\n".join(lines), event=DATASTAR_PATCH_ELEMENTS)


def HTMLResponse(text, **kwargs):
    kwargs["text"] = text
    kwargs["content_type"] = "text/html"
    return web.Response(**kwargs)


def HTTP204(**kwargs):
    kwargs["status"] = 204
    return web.Response(**kwargs)


def Button(text, post, disabled=False):
    attrs = ["disabled"] if disabled else []
    return BUTTON.format(text=text, post=post, attrs=" ".join(attrs))


async def monitor(sse, event, interval=1):
    while sse.is_connected():
        await asyncio.sleep(interval)
    log.warning("client disconnected")
    event.set()


class ProcessesPage:
    name = "Processes"

    def __init__(self, aiovisor):
        self.aiovisor = aiovisor
        self.title = aiovisor.config["main"]["name"]

    def render_content(self):
        return str(ProcessTable(self.aiovisor))

    def render(self):
        return PAGE.format(title=self.title, content=self.render_content())

    __str__ = render


PAGES = {
    "/processes/page": ProcessesPage,
}


def page_html(request):
    aiovisor = request.app[supervisor]
    Page = PAGES.get(request.path, ProcessesPage)
    page = Page(aiovisor)
    html = str(page)
    return HTMLResponse(html)


class Column:
    def __init__(self, name, getter, classes=None):
        self.name = name
        self.getter = getter
        self.classes = classes
        self.class_ = name.lower().replace(" ", "-")

    def render_header(self):
        return f'<th scope="col" class="{self.class_}">{self.name}</th>'

    def render_footer(self):
        return f'<th scope="col" class="{self.class_}">{self.name}</th>'

    def render_cell(self, obj):
        value = self.getter(obj)
        text = value_to_text(value)
        classes = " ".join(self.classes(obj)) if self.classes else ""
        return f"""<td class="{self.class_} {classes}">{text}</td>"""


def render_process_buttons(proc):
    full_name = proc["full_name"]
    state = ProcessState(proc["state"]["state"])
    return "".join(
        (
            Button(
                START, f"/process/start/{full_name}", disabled=not state.is_startable
            ),
            Button(STOP, f"/process/stop/{full_name}", disabled=not state.is_stoppable),
            Button(KILL, f"/process/kill/{full_name}", disabled=not state.is_stoppable),
        )
    )


class ProcessTable:
    cols = [
        Column(
            "State",
            lambda p: p["state"]["state_name"],
            classes=lambda p: [p["state"]["state_name"].lower()],
        ),
        Column("Name", lambda p: p["config"]["name"]),
        Column("Group", lambda p: p["config"]["group"]),
        Column("Location", lambda p: p["config"]["aiovisor"]),
        Column("PID", lambda p: p["state"]["pid"]),
        Column("Started", lambda p: human_timestamp(p["state"]["start_time"])),
        Column("Stopped", lambda p: human_timestamp(p["state"]["stop_time"])),
        Column(
            "RSS",
            lambda p: human_bytes(p["ps"].get("memory_full_info", {}).get("rss")),
        ),
        Column("Controls", render_process_buttons),
    ]

    def __init__(self, aiovisor, table_name="root"):
        self.aiovisor = aiovisor
        self.table_name = table_name

    @property
    def base_path(self):
        return f"/processes/table/{self.table_name}"

    async def rows(self):
        return await self.aiovisor.processes_info()

    def iter_render_header(self):
        yield "<thead><tr>"
        yield from (col.render_header() for col in self.cols)
        yield "</tr></thead>"

    def iter_render_row(self, row):
        yield f"""<tr id="{self.table_name}-{row["full_name"]}">"""
        yield from (col.render_cell(row) for col in self.cols)
        yield "</tr>"

    def iter_render_rows(self, rows):
        for row in rows:
            yield from self.iter_render_row(row)

    def iter_render_body(self, rows):
        yield f"""<tbody id="{self.table_name}-body">"""
        yield from self.iter_render_rows(rows)
        yield "</tbody>"

    def iter_render_content(self, rows):
        yield from self.iter_render_header()
        yield from self.iter_render_body(rows)

    def iter_render_table(self, content=None):
        yield f"""<table id="{self.table_name}-table" data-init="@get('{self.base_path}/events')">"""
        if content:
            yield from content
        yield "</table>"

    def iter_render(self, rows):
        content = self.iter_render_content(rows)
        yield from self.iter_render_table(content)

    def render_row(self, row):
        return "\n".join(self.iter_render_row(row))

    def render_rows(self, rows):
        return "\n".join(self.iter_render_rows(rows))

    def __str__(self):
        return "\n".join(self.iter_render_table())

    async def stream(self, request):
        clis = request.app[clients]
        log.info("%s stream: start (%s)", self.base_path, len(clis))
        finished = asyncio.Event()
        clis.add(finished)

        @info_changed.connect
        async def process_event(sender, info):
            try:
                text = self.render_row(info)
                await datastar_patch_elements(sse, text)
            except Exception:
                log.warning(f"{self.base_path} stream: client closed connection")
                finished.set()

        @remote_changed.connect
        async def remote_event(sender, info):
            try:
                rows = await self.aiovisor.processes_info()
                await datastar_patch_elements(sse, "".join(self.iter_render(rows)))
            except Exception:
                pass

        async with sse_response(request) as sse:
            asyncio.create_task(monitor(sse, finished))
            rows = await self.aiovisor.processes_info()
            await datastar_patch_elements(sse, "".join(self.iter_render(rows)))
            await finished.wait()

        clis.discard(finished)
        log.info("%s stream: stop (%s)", self.base_path, len(clis))
        return sse


@routes.get("/")
async def index(request):
    return page_html(request)


@routes.get("/processes/page")
async def processes_page(request):
    return page_html(request)


@routes.get("/processes/table/root/events")
async def processes_table_events(request):
    aiovisor = request.app[supervisor]
    table = ProcessTable(aiovisor)
    return await table.stream(request)


def process_action(f):
    @functools.wraps(f)
    async def wrapper(request):
        try:
            full_name = request.match_info["full_name"]
            await f(request, full_name)
        except Exception as error:
            text = f'<span id="error">{error}</span>'
            return HTMLResponse(text, reason=str(error), status=200)
        return HTTP204()

    return wrapper


@routes.post("/process/start/{full_name}")
@process_action
async def process_start(request, full_name):
    aiovisor = request.app[supervisor]
    await aiovisor.process_start(full_name)


@routes.post("/process/stop/{full_name}")
@process_action
async def process_stop(request, full_name):
    aiovisor = request.app[supervisor]
    await aiovisor.process_stop(full_name)


@routes.post("/process/kill/{full_name}")
@process_action
async def process_kill(request, full_name):
    aiovisor = request.app[supervisor]
    await aiovisor.process_kill(full_name)


@routes.get("/api/info")
async def api_info(request):
    aiovisor = request.app[supervisor]
    return web.json_response(aiovisor.info())


@routes.get("/api/processes")
async def api_processes(request):
    aiovisor = request.app[supervisor]
    return web.json_response(await aiovisor.processes_info())


@routes.get("/api/events")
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


@routes.post("/api/process/start/{full_name}")
async def api_process_start(request):
    full_name = request.match_info["full_name"]
    aiovisor = request.app[supervisor]
    await aiovisor.process_start(full_name)
    return HTTP204()


@routes.post("/api/process/stop/{full_name}")
async def api_process_stop(request):
    full_name = request.match_info["full_name"]
    aiovisor = request.app[supervisor]
    await aiovisor.process_stop(full_name)
    return HTTP204()


@routes.post("/api/process/kill/{full_name}")
async def api_process_kill(request):
    full_name = request.match_info["full_name"]
    aiovisor = request.app[supervisor]
    await aiovisor.process_kill(full_name)
    return HTTP204()


async def on_startup(app):
    await app[supervisor].start()


async def on_shutdown(app):
    for client in app[clients]:
        client.set()
    await app[supervisor].stop()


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
