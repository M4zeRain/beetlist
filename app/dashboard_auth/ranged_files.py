"""Serve one byte range, so browsers can seek in review audio."""

import os
import re
from typing import BinaryIO

from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header


BLOCK_SIZE = 64 * 1024
# A player that asks for the rest of a song gets this much and then asks again. A paused player keeps no thread busy.
PART_SIZE = 1024 * 1024


class FileRange:
    """Django closes this with the response, even if the browser stops reading early."""

    def __init__(self, file, length: int):
        self.file, self.remaining = file, length

    def __iter__(self):
        while self.remaining > 0 and (block := self.file.read(min(BLOCK_SIZE, self.remaining))):
            self.remaining -= len(block)
            yield block

    def close(self):
        self.file.close()


def requested_range(header: str, size: int) -> tuple[int, int] | None:
    """Return the first and last byte, or None to send the whole file."""
    match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", header.strip())
    if match is None or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        return max(0, size - int(last)) if int(last) else size, size - 1
    if last and int(last) < int(first):
        return None
    return int(first), min(int(last), size - 1) if last else size - 1


def ranged_file(request, file: BinaryIO, *, content_type: str, filename: str, attachment: bool) -> HttpResponse:
    """Answer with this open file and close it afterwards."""
    size = os.fstat(file.fileno()).st_size
    # The dashboard sends no validators, so a conditional range can't be confirmed.
    wanted = None if "If-Range" in request.headers else requested_range(request.headers.get("Range", ""), size)
    if wanted is None:
        response = FileResponse(file, as_attachment=attachment, filename=filename, content_type=content_type)
    elif wanted[0] >= size:
        file.close()
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{size}"
    else:
        first, last = wanted
        if not attachment:
            last = min(last, first + PART_SIZE - 1)
        file.seek(first)
        response = StreamingHttpResponse(FileRange(file, last - first + 1), status=206, content_type=content_type)
        response["Content-Length"] = str(last - first + 1)
        response["Content-Range"] = f"bytes {first}-{last}/{size}"
        response["Content-Disposition"] = content_disposition_header(attachment, filename)
    response["Accept-Ranges"] = "bytes"
    if request.method == "HEAD" and response.streaming:
        response.close()
        return HttpResponse(status=response.status_code, headers=dict(response.items()))
    return response
