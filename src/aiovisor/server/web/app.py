import asyncio
import datetime
import functools
import pathlib

from aiohttp import ClientConnectionResetError, web
from aiohttp_sse import sse_response

from aiovisor.util import log, setup_event_loop, signal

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
    return web.Response(text=text, content_type="text/html", **kwargs)


def Button(text, post, disabled=False):
    attrs = ["disabled"] if disabled else []
    return BUTTON.format(text=text, post=post, attrs=" ".join(attrs))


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
    aiovisor = request.app["aiovisor"]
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
    name, state = proc["name"], proc["state"]["state"]
    return "".join(
        (
            Button(START, f"/process/start/{name}", disabled=not state.is_startable),
            Button(STOP, f"/process/stop/{name}", disabled=not state.is_stoppable),
            Button(KILL, f"/process/kill/{name}", disabled=not state.is_stoppable),
        )
    )


class ProcessTable:
    cols = [
        Column(
            "State",
            lambda p: p["state"]["state"].name,
            classes=lambda p: [p["state"]["state"].name.lower()],
        ),
        Column("Name", lambda p: p["config"]["name"]),
        Column("Group", lambda p: p["config"]["group"]),
        Column("PID", lambda p: p["state"]["pid"]),
        Column("Started", lambda p: human_timestamp(p["state"]["start_time"])),
        Column("Stopped", lambda p: human_timestamp(p["state"]["stop_time"])),
        Column(
            "RSS",
            lambda p: human_bytes(p["ps"].get("memory_full_info", {}).get("rss")),
        ),
        Column("Controls", render_process_buttons),
        Column("Last<br/>return", lambda p: p["state"]["last_returncode"]),
    ]

    def __init__(self, aiovisor, table_name="root"):
        self.aiovisor = aiovisor
        self.table_name = table_name

    @property
    def base_path(self):
        return f"/processes/table/{self.table_name}"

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
        log.info(f"{self.base_path} stream: start")

        def on_process_state_event(sender, old_state, new_state):
            if self.filter(sender):
                events.put_nowait(sender)

        state_event = signal("process_state")
        state_event.connect(on_process_state_event)
        try:
            async with sse_response(request) as sse:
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
            log.info(f"{self.base_path} stream: cleanup")
            state_event.disconnect(on_process_state_event)
        return sse


@routes.get("/")
async def index(request):
    return page_html(request)


@routes.get("/processes/page")
async def processes_page(request):
    return page_html(request)


@routes.get("/processes/table/root/events")
async def processes_table_events(request):
    aiovisor = request.app["aiovisor"]
    table = ProcessTable(aiovisor)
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
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


def run(aiovisor, config):
    web.run_app(web_app(aiovisor), **config)
