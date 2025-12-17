import asyncio
import datetime
import functools
import pathlib

from aiohttp import ClientConnectionResetError, web
from aiohttp_sse import sse_response

from aiovisor.util import log, setup_event_loop, signal
from aiovisor.server.web.api import create_app as create_api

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
  <script type="module" src="static/datastar.js"></script>
  <link rel="stylesheet" href="static/pico.min.css">
  <link rel="stylesheet" href="static/style.css">
</head>

<body>
  <nav id="navbar">
    <ul><li><strong>{title}</strong></li></ul>
    <ul>
    {navitems}
    </ul>
  </nav>
  <main id="main" class="container-fluid">
  {page}
  </main>
  <div class="error"><span id="error"></span></div>
</body>

</html>
"""

DATASTAR_PATCH_ELEMENTS = "datastar-patch-elements"

log = log.getChild("web.app")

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
    return str(datetime.datetime.fromtimestamp(value))


def value_to_text(value):
    return "---" if value is None else str(value)


def datastar_patch_elements(sse, elements: str, mode=None):
    lines = []
    if mode is not None and mode != "outer":
        lines.append("mode {mode}")
    lines.extend(f"elements {line}" for line in elements.splitlines())

    return sse.send("\n".join(lines), event=DATASTAR_PATCH_ELEMENTS)


def HTMLResponse(text, **kwargs):
    return web.Response(text=text, content_type="text/html", **kwargs)


def Button(text, post, disabled=False):
    attrs = ["disabled"] if disabled else []
    return BUTTON.format(text=text, post=post, attrs=" ".join(attrs))


def NavItem(klass, url, name):
    return NAVBTN.format(klass=klass, url=url, name=name)


class ProcessesPage:
    name = "Processes"

    def render(self, aiovisor):
        table = ProcessTable(aiovisor)
        return f"""<h1>Processes page</h1>{table}"""


class GroupsPage:
    name = "Groups"

    def render(self, aiovisor):
        groups = (
            (group, ProcessGroupTable(aiovisor, group)) for group in aiovisor.groups
        )
        groups = "\n".join(f"""<h3>{group}</h3>{table}""" for group, table in groups)
        return f"""<h1>Groups page</h1>{groups}"""


PAGES = {
    "/processes/page": ProcessesPage,
    "/groups/page": GroupsPage,
}


def page_content(aiovisor, page):
    name = aiovisor.config["main"]["name"]
    title = f"AIOVisor {name}"
    navitems = "\n".join(
        NavItem("" if page.name == p.name else "secondary", url, p.name)
        for url, p in PAGES.items()
    )
    return PAGE.format(title=title, navitems=navitems, page=page.render(aiovisor))


def page_html(request):
    aiovisor = request.app["aiovisor"]
    page = PAGES.get(request.path, ProcessesPage)()
    html = page_content(aiovisor, page)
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
    name, state = proc["name"], proc["state"]["state"]
    return "".join(
        (
            Button(START, f"/process/start/{name}", disabled=not state.is_startable),
            Button(STOP, f"/process/stop/{name}", disabled=not state.is_stoppable),
            Button(KILL, f"/process/kill/{name}", disabled=not state.is_stoppable),
        )
    )


class BaseProcessTable:
    def __init__(self, aiovisor, table_name):
        self.aiovisor = aiovisor
        self.table_name = table_name

    @property
    def base_path(self):
        raise NotImplementedError

    def rows(self):
        return self.aiovisor.procs.values()

    def iter_render_header(self):
        yield "<thead><tr>"
        yield from (col.render_header() for col in self.cols)
        yield "</tr></thead>"

    def iter_render_row(self, row):
        info = row.info()
        yield f"""<tr id="{self.table_name}-{row.name}">"""
        yield from (col.render_cell(info) for col in self.cols)
        yield "</tr>"

    def iter_render_rows(self, rows):
        for row in rows:
            yield from self.iter_render_row(row)

    def iter_render_body(self, rows=None):
        if rows is None:
            rows = self.rows()
        yield f"""<tbody id="{self.table_name}-body">"""
        yield from self.iter_render_rows(rows)
        yield "</tbody>"

    def iter_render_footer(self):
        yield "<tfoot><tr>"
        yield from (col.render_header() for col in self.cols)
        yield "</tr></tfoot>"

    def iter_render_content(self, rows=None):
        yield from self.iter_render_header()
        yield from self.iter_render_body(rows)
        yield from self.iter_render_footer()

    def iter_render_table(self, content=None):
        yield f"""<table id="{self.table_name}-table" data-init="@get('{self.base_path}/events')">"""
        if content:
            yield from content
        yield "</table>"

    def iter_render(self, rows=None):
        content = self.iter_render_content(rows)
        yield from self.iter_render_table(content)

    def render_row(self, row):
        return "\n".join(self.iter_render_row(row))

    def __str__(self):
        return "\n".join(self.iter_render_table())

    def filter(self, proc):
        return True

    async def stream(self, request):
        events = asyncio.Queue()
        global STREAMS
        STREAMS += 1
        log.warning(f"{self.base_path} stream: start ({STREAMS})")

        def on_process_state_event(sender, old_state, new_state):
            if self.filter(sender):
                events.put_nowait(sender)

        state_event = signal("process_state")
        state_event.connect(on_process_state_event)
        try:
            async with sse_response(request) as sse:
                try:
                    await datastar_patch_elements(sse, "".join(self.iter_render()))
                    while sse.is_connected():
                        proc = await events.get()
                        text = self.render_row(proc)
                        await datastar_patch_elements(sse, text)
                except ClientConnectionResetError:
                    log.warning(f"{self.base_path} stream: client closed connection")
                except Exception:
                    log.exception("Unexpected")
                finally:
                    sse.stop_streaming()
        finally:
            STREAMS -= 1
            log.warning(f"{self.base_path} stream: cleanup ({STREAMS})")
            state_event.disconnect(on_process_state_event)
        return sse


STREAMS = 0


class ProcessTable(BaseProcessTable):
    cols = [
        Column("Name", lambda p: p["name"]),
        Column(
            "State",
            lambda p: p["state"]["state"].name,
            classes=lambda p: [p["state"]["state"].name.lower()],
        ),
        Column("PID", lambda p: p["state"]["pid"]),
        Column("Started", lambda p: human_timestamp(p["state"]["start_time"])),
        Column("Stopped", lambda p: human_timestamp(p["state"]["stop_time"])),
        Column(
            "RSS",
            lambda p: human_bytes(p["ps"].get("memory_full_info", {}).get("rss")),
        ),
        Column("Command", lambda p: p["ps"].get("cmdline")),
        Column("Process name", lambda p: p["ps"].get("name")),
        Column("Controls", render_process_buttons),
        Column("Last return code", lambda p: p["state"]["last_returncode"]),
        Column("Last error", lambda p: p["state"]["last_error"]),
    ]

    def __init__(self, aiovisor):
        super().__init__(aiovisor, "master")

    @property
    def base_path(self):
        return "/processes/table/master"


class ProcessGroupTable(BaseProcessTable):
    cols = [
        Column("Name", lambda p: p["name"]),
        Column(
            "State",
            lambda p: p["state"]["state"].name,
            classes=lambda p: [p["state"]["state"].name.lower()],
        ),
        Column("Controls", render_process_buttons),
    ]

    @property
    def group(self):
        return self.table_name

    @property
    def base_path(self):
        return f"/groups/table/{self.group}"

    def rows(self):
        return self.aiovisor.group_processes(self.group)

    def filter(self, proc):
        return proc.group == self.group


@routes.get("/")
async def index(request):
    return page_html(request)


@routes.get("/processes/page")
async def processes_page(request):
    return page_html(request)


@routes.get("/processes/table/master/events")
async def processes_table_events(request):
    aiovisor = request.app["aiovisor"]
    table = ProcessTable(aiovisor)
    return await table.stream(request)


@routes.get("/groups/page")
async def groups_page(request):
    return page_html(request)


@routes.get("/groups/table/{group}/events")
async def groups_table_events(request):
    group = request.match_info["group"]
    aiovisor = request.app["aiovisor"]
    table = ProcessGroupTable(aiovisor, group)
    return await table.stream(request)


def process_action(f):
    @functools.wraps(f)
    async def wrapper(request):
        try:
            name = request.match_info["name"]
            process = request.app["aiovisor"].process(name)
            await f(request, process)
        except Exception as error:
            text = f'<span id="error">{error}</span>'
            return HTMLResponse(text, reason=str(error), status=200)
        return web.Response(status=204)

    return wrapper


@routes.post("/process/start/{name}")
@process_action
async def process_start(request, process):
    await process.start()


@routes.post("/process/stop/{name}")
@process_action
async def process_stop(request, process):
    await process.stop()


@routes.post("/process/kill/{name}")
@process_action
async def process_kill(request, process):
    await process.kill()


async def on_startup(app):
    await app["aiovisor"].start()


async def on_shutdown(app):
    await app["aiovisor"].stop()


async def web_app(aiovisor):
    setup_event_loop()
    app = web.Application()
    app["aiovisor"] = aiovisor
    app.add_routes([web.static("/static", pathlib.Path(__file__).parent / "static")])
    app.add_routes(routes)
    api = await create_api(aiovisor)
    app.add_subapp("/api/", api)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


def run_app(aiovisor, config):
    web.run_app(web_app(aiovisor), **config)
