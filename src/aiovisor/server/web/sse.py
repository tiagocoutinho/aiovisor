import io
import re

from aiohttp.web import StreamResponse


SEPARATOR = "\r\n"
LINE_RE = re.compile(r"\r\n|\r|\n")
HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def encode(
    data: str,
    id: str | None = None,
    event: str | None = None,
    separator: str = SEPARATOR,
) -> None:
    buffer = io.StringIO()
    if id is not None:
        buffer.write(LINE_RE.sub("", f"id: {id}"))
        buffer.write(separator)
        # buffer.write(f"id: {id}{separator}")

    if event is not None:
        buffer.write(LINE_RE.sub("", f"event: {event}"))
        buffer.write(separator)
        # buffer.write(f"event: {event}{separator}")

    for chunk in LINE_RE.split(data):
        buffer.write(f"data: {chunk}{separator}")

    buffer.write(separator)
    return buffer.getvalue().encode()


async def send(
    response: StreamResponse,
    data: str,
    id: str | None = None,
    event: str | None = None,
):
    payload = encode(data, id, event)
    return await response.write(payload)


async def SSEResponse(request):
    response = StreamResponse(headers=HEADERS)
    await response.prepare(request)
    response.enable_chunked_encoding()
    response.send = send
    return response
