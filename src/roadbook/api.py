"""One road book from a GPX and its settings: what the CLI runs, and a GUI too.

Progress goes through the `roadbook` loggers (see `roadbook -v`): a caller attaches its own handler to show it.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override

from .booklet import render_booklet
from .build import build
from .config import Settings
from .i18n import language, translate
from .parse import GpxError
from .render import html_to_pdf, render_html

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from .model import Roadbook
    from .osm import Report

__all__ = ["GpxError", "Preview", "Result", "booklet_out", "default_out", "lookup_line", "preview", "run"]


@dataclass
class Result:
    """What a run made."""

    book: Roadbook  # with the lookups' reports: book.hours, book.towns, book.climb_names
    html: Path
    pdf: Path | None = None  # None when no PDF was asked for, or it could not be written
    pdf_error: str | None = None  # why a PDF asked for was not written; the HTML is, all the same
    booklet: Path | None = None  # None when no booklet was asked for
    booklet_pdf: Path | None = None
    warnings: list[str] = field(default_factory=list)  # what the run warned of: no elevation, no arrival times…


@dataclass
class Preview:
    """What a preview made: the road book built offline (see `preview`), and its HTML, written nowhere."""

    book: Roadbook  # its lookups' reports count what they left unasked: report.unasked
    html: str
    warnings: list[str] = field(default_factory=list)
    booklet: str | None = None  # its HTML, None without a booklet


class _Collect(logging.Handler):
    """Keeps the warnings logged on this thread, for a Result: a preview may build alongside a run, on another."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.thread = threading.get_ident()
        self.messages: list[str] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        if record.thread == self.thread:
            self.messages.append(record.getMessage())


@contextmanager
def _warnings() -> Generator[list[str]]:
    """The warnings logged within, on this thread."""
    collect = _Collect()
    logger = logging.getLogger("roadbook")
    logger.addHandler(collect)
    try:
        yield collect.messages
    finally:
        logger.removeHandler(collect)


def lookup_line(what: str, r: Report | None, found: str, items: str, lang: str = "en") -> tuple[str, str | None] | None:
    """What an OpenStreetMap lookup found, e.g. "Towns: 5 of 7 busy stops named (Nominatim)", and a warning if some
    went unanswered; None when it wasn't asked for, or had nothing to look up (a flat route has no climbs to name).

    Worded in `lang`, a GUI's, which words `what`, `found` and `items` too; the CLI's summary stays English.
    """
    if r is None or not r.asked:
        return None
    where = [*r.sources, *([translate("{n} from cache", lang, n=r.cached)] if r.cached else [])]
    line = translate("{what}: {found} of {asked} {things}", lang, what=what, found=r.found, asked=r.asked, things=found)
    line += f" ({', '.join(where)})" if where else ""
    failure = None
    if r.failed:
        failure = translate(
            "{what}: {service} did not answer for some {things}; run again later.",
            lang,
            what=what,
            service=r.service,
            things=items,
        )
    return line, failure


def default_out(gpx: Path) -> Path:
    """Where the road book goes when no output is given: next to the GPX."""
    return gpx.with_suffix(".roadbook.html")


def booklet_out(out: Path) -> Path:
    """Where the booklet goes, next to the road book: ride.roadbook.html's is ride.booklet.html."""
    return out.with_name(out.name.removesuffix(".html").removesuffix(".roadbook") + ".booklet.html")


def run(gpx: Path, cfg: dict[str, Any], *, out: Path | None = None, pdf: bool = False) -> Result:
    """Build the road book of `gpx` with the settings `cfg`, write its HTML and its booklet's, and their PDFs if asked
    for.

    An `out` named .pdf asks for the PDF: the HTML it is printed from goes next to it.

    Raises GpxError for a file that is no GPX the road book can use, SettingsError for settings it can't read (see
    Settings.of), OSError for an `out` that can't be written. A PDF that can't be written is not an error: the HTML
    is there all the same, and the Result says why.
    """
    settings = Settings.of(cfg)
    with _warnings() as warnings, language(settings.render.language):
        book = build(gpx, settings)
        out = (out or default_out(gpx)).expanduser()  # a ~ typed at a prompt, or in a window
        if out.suffix.lower() == ".pdf":
            out, pdf = out.with_suffix(".html"), True
        out.write_text(render_html(book, settings), encoding="utf-8")
        result = Result(book, out)
        if (booklet := render_booklet(book, settings)) is not None:
            result.booklet = booklet_out(out)
            result.booklet.write_text(booklet, encoding="utf-8")
        if pdf:
            _pdfs(result)
    result.warnings = warnings
    return result


def _pdfs(result: Result) -> None:
    """Print the road book, and its booklet, each to a PDF next to it; at the first that fails, say why and stop."""
    for html in (result.html, result.booklet):
        if html is None:
            continue
        target = html.with_suffix(".pdf")
        try:
            html_to_pdf(html, target)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:  # the browser failed, or never finished
            result.pdf_error = str(exc)
            return
        if html == result.html:
            result.pdf = target
        else:
            result.booklet_pdf = target


def preview(gpx: Path, cfg: dict[str, Any]) -> Preview:
    """Build the road book of `gpx` with the settings `cfg` and render it, writing nothing: a look before the run.

    The OpenStreetMap lookups only read their cache, whatever its age, and never go online: names and hours not
    cached yet are missing, and the book's reports count them (`unasked`). Raises as `run` does.
    """
    settings = Settings.of(cfg)
    with _warnings() as warnings, language(settings.render.language):
        book = build(gpx, settings, offline=True)
        html = render_html(book, settings)
        booklet = render_booklet(book, settings)
    return Preview(book, html, warnings, booklet)
