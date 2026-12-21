import logging
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from roadbook import api
from roadbook.cli import app
from roadbook.config import load_config
from roadbook.osm import Report
from roadbook.parse import read_gpx

FLAT = Path(__file__).parent.parent / "samples" / "paris_le_mans.gpx"
pytestmark = pytest.mark.skipif(not FLAT.exists(), reason="sample GPX not present")


def test_a_run_writes_the_road_book_next_to_the_gpx(tmp_path: Path) -> None:
    gpx = tmp_path / "ride.gpx"
    shutil.copy(FLAT, gpx)
    result = api.run(gpx, load_config())
    assert result.html == tmp_path / "ride.roadbook.html" == api.default_out(gpx)
    assert "<html" in result.html.read_text(encoding="utf-8")
    assert result.booklet == tmp_path / "ride.booklet.html"  # by default, its own file beside it
    assert 'class="booklet"' in result.booklet.read_text(encoding="utf-8")
    assert result.book.length_km > 0
    assert (result.pdf, result.booklet_pdf, result.pdf_error, result.warnings) == (None, None, None, [])
    cfg = load_config()
    cfg["booklet"]["format"] = "off"
    assert api.run(gpx, cfg, out=tmp_path / "off.html").booklet is None
    assert not (tmp_path / "off.booklet.html").exists()


def test_a_pdf_that_fails_leaves_the_html_and_says_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_html: Path, _pdf: Path) -> None:
        msg = "No Edge/Chrome found"
        raise RuntimeError(msg)

    monkeypatch.setattr(api, "html_to_pdf", fail)
    result = api.run(FLAT, load_config(), out=tmp_path / "rb.html", pdf=True)
    assert result.html.exists()
    assert (result.pdf, result.pdf_error) == (None, "No Edge/Chrome found")


def test_a_run_keeps_its_warnings_and_leaves_the_log_as_it_found_it(tmp_path: Path) -> None:
    gpx = tmp_path / "flat.gpx"
    points = "".join(f'<trkpt lat="{45 + i / 100:.2f}" lon="5.0"/>' for i in range(3))  # no elevation
    gpx.write_text(f'<gpx version="1.1" creator="t"><trk><trkseg>{points}</trkseg></trk></gpx>', encoding="utf-8")
    handlers = list(logging.getLogger("roadbook").handlers)
    result = api.run(gpx, load_config(), out=tmp_path / "rb.html")
    assert result.warnings == ["flat.gpx has no elevation: no climbs, and a flat profile."]
    assert logging.getLogger("roadbook").handlers == handlers


@pytest.mark.parametrize(
    ("content", "says"),
    [("not xml", "not a GPX file the road book can read"), ('<gpx version="1.1"></gpx>', "no track or route points")],
)
def test_a_file_the_road_book_cannot_be_made_from_is_a_gpx_error(tmp_path: Path, content: str, says: str) -> None:
    gpx = tmp_path / "bad.gpx"
    gpx.write_text(content, encoding="utf-8")
    with pytest.raises(api.GpxError, match=says):
        api.run(gpx, load_config(), out=tmp_path / "rb.html")
    # the CLI says so in one line, not with a traceback
    result = CliRunner().invoke(app, [str(gpx), "-o", str(tmp_path / "rb.html")])
    assert result.exit_code == 1
    assert says in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    ("declared", "encoding"),
    [("ISO-8859-1", "iso-8859-1"), ("UTF-16", "utf-16"), ("UTF-8", "utf-8-sig"), ("utf-8", "utf-8"), (None, "utf-8")],
)
def test_a_gpx_is_read_in_the_encoding_it_declares(declared: str | None, encoding: str, tmp_path: Path) -> None:
    gpx = tmp_path / "ride.gpx"
    head = f'<?xml version="1.0" encoding="{declared}"?>' if declared else ""
    points = "".join(f'<trkpt lat="43.0" lon="{0.01 * i}"/>' for i in range(3))
    text = f'{head}<gpx version="1.1" creator="t"><trk><name>Été</name><trkseg>{points}</trkseg></trk></gpx>'
    gpx.write_bytes(text.encode(encoding))
    assert read_gpx(gpx)[0].name == "Été"


@pytest.mark.parametrize("declared", ["klingon", "UTF-8"])
def test_a_gpx_in_no_encoding_it_declares_is_said(declared: str, tmp_path: Path) -> None:
    gpx = tmp_path / "ride.gpx"
    gpx.write_bytes(f'<?xml version="1.0" encoding="{declared}"?><gpx>Été</gpx>'.encode("iso-8859-1"))
    with pytest.raises(api.GpxError, match=r"ride\.gpx: not a GPX file"):
        read_gpx(gpx)


def test_a_preview_builds_offline_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gpx = tmp_path / "ride.gpx"
    shutil.copy(FLAT, gpx)
    asked: list[bool] = []

    def towns(_stops: object, _cfg: object, *, offline: bool) -> Report:
        asked.append(offline)
        return Report(asked=3, cached=1, unasked=2)

    monkeypatch.setattr("roadbook.build.name_towns", towns)
    shot = api.preview(gpx, load_config())
    assert asked == [True]
    assert shot.book.towns == Report(asked=3, cached=1, unasked=2)
    assert "<html" in shot.html
    assert shot.booklet is not None
    assert 'class="booklet"' in shot.booklet
    assert shot.warnings == []
    assert list(tmp_path.iterdir()) == [gpx]


def test_a_pdf_asked_for_comes_next_to_the_html(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[tuple[Path, Path]] = []
    monkeypatch.setattr(api, "html_to_pdf", lambda html, pdf: printed.append((html, pdf)))
    result = api.run(FLAT, load_config(), out=tmp_path / "rb.html", pdf=True)
    assert printed == [
        (tmp_path / "rb.html", tmp_path / "rb.pdf"),
        (tmp_path / "rb.booklet.html", tmp_path / "rb.booklet.pdf"),
    ]
    assert (result.pdf, result.booklet_pdf, result.pdf_error) == (
        tmp_path / "rb.pdf",
        tmp_path / "rb.booklet.pdf",
        None,
    )


def test_the_booklet_goes_beside_the_road_book() -> None:
    assert api.booklet_out(Path("rides/ride.roadbook.html")) == Path("rides/ride.booklet.html")
    assert api.booklet_out(Path("my book.html")) == Path("my book.booklet.html")


def test_an_output_named_pdf_keeps_the_html_beside_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[tuple[Path, Path]] = []
    monkeypatch.setattr(api, "html_to_pdf", lambda html, pdf: printed.append((html, pdf)))
    result = api.run(FLAT, load_config(), out=tmp_path / "ride.pdf")
    assert (result.html, result.pdf) == (tmp_path / "ride.html", tmp_path / "ride.pdf")
    assert printed[0] == (tmp_path / "ride.html", tmp_path / "ride.pdf")


def test_an_output_in_the_home_folder_goes_there(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for home in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(home, str(tmp_path))
    assert api.run(FLAT, load_config(), out=Path("~/ride.html")).html == tmp_path / "ride.html"
