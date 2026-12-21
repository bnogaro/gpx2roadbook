"""The GUI, through NiceGUI's User fixture: a simulated user, no browser (see nicegui/llms.md, "Testing")."""

import asyncio
import shutil
import sys
import tomllib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("nicegui", reason="the GUI is an optional extra: uv sync --extra gui")

from nicegui import app, ui
from nicegui.elements.upload_files import SmallFileUpload
from nicegui.testing.user import User
from nicegui.testing.user_simulation import user_simulation

import roadbook.gui
import roadbook.gui.app
from roadbook.api import Preview
from roadbook.config import load_config
from roadbook.gui.components.memory import Memory
from roadbook.gui.components.preview import framed, notes, widest
from roadbook.gui.models import memory
from roadbook.gui.models.form import Form, Row
from roadbook.gui.pages import main
from roadbook.gui.pages.main import is_here, page
from roadbook.i18n import catalog
from roadbook.model import Roadbook
from roadbook.osm import Report

FLAT = Path(__file__).parent.parent / "samples" / "paris_le_mans.gpx"


@pytest.fixture(autouse=True)
def remembered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The last settings go to a file of the test's own, never the user's config folder."""
    file = tmp_path / "config" / "gui.toml"
    monkeypatch.setattr(memory, "path", lambda: file)
    return file


@pytest.fixture
def restored(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Set once a window has looked for the last settings, a moment after it opens."""
    done = asyncio.Event()
    restore = Memory.restore

    async def then_say(self: Memory) -> None:
        await restore(self)
        done.set()

    monkeypatch.setattr(Memory, "restore", then_say)
    return done


@pytest.fixture
async def user() -> AsyncIterator[User]:
    async with user_simulation(root=page) as simulated:
        yield simulated


async def test_the_window_shows_the_common_settings_and_folds_the_others(user: User) -> None:
    await user.open("/")
    await user.should_see("gpx2roadbook")
    for marker in ("gpx", "out", "layout", "page", "towns", "hours", "date", "make"):
        await user.should_see(marker=marker)
    await user.should_see(marker="category-water")
    await user.should_see("Advanced settings")


async def test_the_start_time_and_speed_come_once_there_is_a_date(user: User) -> None:
    await user.open("/")
    await user.should_not_see(marker="start")
    _pick(user, "date", "2026-10-17")  # pickers take no typing: set them as a pick does
    await user.should_see(marker="start")
    await user.should_not_see(marker="speed")
    _pick(user, "start", "07:00")
    await user.should_see(marker="speed")
    await user.should_see(marker="break-add")  # planned breaks too, once there are arrival times
    user.find(marker="break-add").click()
    await user.should_see(marker="break-km-0")
    user.find(marker="break-remove-0").click()
    await user.should_not_see(marker="break-km-0")


def _pick(user: User, marker: str, value: str) -> None:
    for element in user.find(marker=marker).elements:
        element.value = value  # ty: ignore[missing-attribute]  # a date or time input


@pytest.mark.skipif(not FLAT.exists(), reason="sample GPX not present")
async def test_picking_a_gpx_and_making_the_road_book(user: User, tmp_path: Path) -> None:
    gpx = tmp_path / "ride.gpx"
    shutil.copy(FLAT, gpx)
    await user.open("/")
    user.find(marker="make").click()
    await user.should_see("Pick a GPX file first")
    user.find(marker="gpx").type(str(gpx))
    await user.should_see(str(tmp_path / "ride.roadbook.html"))  # the output, next to it
    for chip in user.find(marker="category-water").elements:  # unticked: no water on this road book
        chip.selected = False  # ty: ignore[missing-attribute]  # as a click does in a window; the simulation can't
    user.find(marker="make").click()
    await user.should_see(marker="wrote", retries=50)
    assert (tmp_path / "ride.roadbook.html").is_file()
    await user.should_see(marker="wrote-booklet")
    assert (tmp_path / "ride.booklet.html").is_file()
    await user.should_see(marker="open-booklet")
    await user.should_see("Strips PDF")  # the road book holds the strips alone: its buttons say so
    await user.should_see("690 POIs")
    await user.should_see(marker="command")
    command = next(iter(user.find(marker="command").elements)).text  # ty: ignore[missing-attribute]  # a label
    assert "--categories toilets,bakery,cafe" in command
    await user.should_see(kind=ui.log)
    _switch(user, "fr")  # what the run made, said again in French
    await user.should_see("POI sur 690, en")
    await user.should_see("PDF des bandes")
    await user.should_see(f"Enregistré\N{NO-BREAK SPACE}: {tmp_path / 'ride.roadbook.html'}")


@pytest.mark.skipif(not FLAT.exists(), reason="sample GPX not present")
async def test_the_run_s_log_says_each_step_once_while_the_preview_builds_too(user: User, tmp_path: Path) -> None:
    gpx = tmp_path / "ride.gpx"
    shutil.copy(FLAT, gpx)
    await user.open("/")
    user.find(marker="gpx").type(str(gpx))
    user.find(marker="make").click()  # at once: the preview of the new GPX builds while the road book is made
    await user.should_see(marker="wrote", retries=80)
    await user.should_see(marker="preview-frame", retries=50)
    log = next(iter(user.find(kind=ui.log).elements))
    lines = [line.text for line in log.default_slot.children]  # ty: ignore[missing-attribute]  # its labels
    assert lines.count("Read ride.gpx: 4304 track points, 690 waypoints") == 1
    assert len(lines) == len(set(lines))


@pytest.mark.skipif(not FLAT.exists(), reason="sample GPX not present")
async def test_the_preview_follows_the_settings_from_the_cache_only(
    user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline_calls: list[bool] = []

    def towns(_stops: object, _cfg: object, *, offline: bool) -> Report:
        offline_calls.append(offline)
        return Report(asked=3, cached=1, unasked=2)

    monkeypatch.setattr("roadbook.build.name_towns", towns)
    gpx = tmp_path / "ride.gpx"
    shutil.copy(FLAT, gpx)
    await user.open("/")
    await user.should_see(marker="preview-empty")
    user.find(marker="gpx").type(str(gpx))
    await user.should_see(marker="preview-frame", retries=50)
    assert set(offline_calls) == {True}  # never online
    await user.should_see("Towns: 2 stops not looked up yet")
    _switch(user, "fr")
    await user.should_see("Villes\N{NO-BREAK SPACE}: 2 arrêts restent à chercher")
    _switch(user, "en")
    assert not (tmp_path / "ride.roadbook.html").is_file()  # a preview writes nothing
    assert ".details, .climb-pages { display: none; }" in _srcdoc(user)
    await user.should_see("Fit")  # the width of the pane, at most true size
    assert "@media (min-width:" in _srcdoc(user)
    user.find(marker="zoom-in").click()  # a step up from true size
    await user.should_see("125%")
    assert "zoom: 1.25" in _srcdoc(user)
    assert "@media (min-width:" not in _srcdoc(user)
    user.find(marker="zoom").click()
    await user.should_see("Fit")
    for tabs in user.find(kind=ui.tabs).elements:
        tabs.value = "sheet"  # as a click does in a window
    assert 'class="booklet"' in _srcdoc(user)  # the booklet, a file of its own: nothing to hide
    assert next(iter(user.find(marker="preview-sheet").elements)).props["label"] == "Booklet"
    assert "display: none; }" not in _srcdoc(user).split("</head>")[0].rsplit("<style>", 1)[1]
    for tabs in user.find(kind=ui.tabs).elements:
        tabs.value = "strips"
    _pick(user, "layout", "line")
    for _ in range(50):  # built again, a moment after the change
        await asyncio.sleep(0.1)
        if 'class="ribbon"' in _srcdoc(user):
            break
    assert 'class="ribbon"' in _srcdoc(user)


def _srcdoc(user: User) -> str:
    return next(iter(user.find(marker="preview-frame").elements)).props["srcdoc"]


def test_fit_picks_the_largest_zoom_the_widest_piece_has_room_for() -> None:
    cfg = load_config()
    assert widest(cfg) == pytest.approx(45)  # a 35 mm strip, its frame and margin
    cfg["render"]["layout"] = "line"
    assert widest(cfg) == pytest.approx(cfg["render"]["length_mm"] + 10)  # a ribbon, the long way
    fitted = framed("<head></head>", "strips", None, 100)
    assert "html { zoom: 0.25; }" in fitted  # the narrowest frame
    assert "@media (min-width: 378px) { html { zoom: 1; } }" in fitted  # 100 mm, true size, once it has room
    assert "zoom: 1.25" not in fitted  # never above true size
    assert "@media" not in framed("<head></head>", "strips", 0.5, 100)


def test_the_map_shows_with_the_reference_sheet_and_says_which_tiles_it_lacks() -> None:
    html = '<head></head><div class="sheet"></div><div class="map-page"></div>'
    hidden = lambda tab: framed(html, tab, 1.0, 50).split("{ display: none; }")[0]  # noqa: E731
    assert ".map-page" in hidden("strips")
    assert ".map-page" not in hidden("sheet")
    book = Roadbook("t", 1, 0, 0, [], [], [], 0, 0, tiles=Report(asked=12, cached=4, unasked=8))
    assert notes(Preview(book, html), "en")[0].startswith("Map: 8 tiles not looked up yet.")


def test_only_this_computer_is_here() -> None:
    assert is_here("127.0.0.1")
    assert is_here("::1")
    assert is_here("localhost")
    assert not is_here("192.168.1.20")
    assert not is_here("")


@pytest.fixture
async def phone(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[User]:
    """A device on the network, as roadbook-gui --lan serves it."""
    monkeypatch.setattr(main, "is_here", lambda _ip: False)

    async def root() -> None:
        await page(lan=True)

    async with user_simulation(root=root) as simulated:
        yield simulated


@pytest.mark.skipif(not FLAT.exists(), reason="sample GPX not present")
async def test_a_device_on_the_network_uploads_and_downloads_and_gets_no_path(phone: User) -> None:
    await phone.open("/")
    for marker in ("gpx", "out", "browse"):  # no path on this computer, to read or to write
        await phone.should_not_see(marker=marker)
    await phone.should_see("No GPX yet")
    for upload in phone.find(marker="upload").elements:
        await upload.handle_uploads(  # ty: ignore[missing-attribute]  # as a browser's upload does
            [SmallFileUpload("ride.gpx", "application/gpx+xml", FLAT.read_bytes())]
        )
    await phone.should_see("ride.gpx", retries=50)
    phone.find(marker="make").click()
    await phone.should_see(marker="wrote", retries=50)
    for marker in ("open", "folder"):  # they would open on this computer
        await phone.should_not_see(marker=marker)
    phone.find(marker="download").click()
    response = await phone.download.next(timeout=5)
    assert response.content.startswith(b"<!doctype html>")


async def test_a_device_on_the_network_leaves_this_computer_s_settings_as_they_are(
    phone: User, remembered: Path
) -> None:
    _write(remembered, '[render]\npage = "A5"\n')
    await phone.open("/")
    await _shows(phone, "page", "A5")  # where it starts from
    _pick(phone, "page", "A3")
    _switch(phone, "fr")
    await phone.should_see("Réglages avancés")
    await asyncio.sleep(1.5)  # a window of this computer saves within a second
    assert _read(remembered) == {"render": {"page": "A5"}}
    assert not await asyncio.to_thread(memory.language_path().exists)


@pytest.mark.skipif(not FLAT.exists(), reason="sample GPX not present")
async def test_an_output_that_can_t_be_written_is_said(user: User, tmp_path: Path) -> None:
    gpx = tmp_path / "ride.gpx"
    shutil.copy(FLAT, gpx)
    await user.open("/")
    user.find(marker="gpx").type(str(gpx))
    _pick(user, "out", str(tmp_path / "nowhere" / "ride.html"))
    user.find(marker="make").click()
    await user.should_see("Road book not made", retries=50)
    await user.should_not_see(marker="wrote")


def test_the_same_command_says_the_road_book_s_language() -> None:
    form = Form()
    form.choose(Path("ride.gpx"))
    assert "--lang" not in form.command()
    form.cfg["render"]["language"] = "fr"
    assert "--lang fr" in form.command()


def test_the_form_hands_its_rows_and_refresh_to_the_run() -> None:
    form = Form()
    form.choose(Path("ride.gpx"))
    assert form.out == "ride.roadbook.html"
    form.breaks = [Row(180.0, 30.0), Row(95.0, 45.0)]
    form.checkpoints = [Row(50.0, "Lunch")]
    form.refresh = True
    cfg = form.settings()
    assert cfg["ride"]["breaks"] == [[95.0, 45.0], [180.0, 30.0]]  # in route order
    assert cfg["checkpoints"]["extra"] == [[50.0, "Lunch"]]
    assert cfg["towns"]["max_age_days"] == 0
    assert form.cfg["ride"]["breaks"] == load_config()["ride"]["breaks"]  # the form's own settings are left as they are
    same = form.command()
    for part in ("--break 95:45", "--break 180:30", "--checkpoint 50:Lunch", "--refresh"):
        assert part in same


def test_roadbook_gui_starts_the_window_or_says_how_to_install_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started: list[tuple[bool, bool]] = []
    monkeypatch.setattr(roadbook.gui.app, "start", lambda *, native, lan: started.append((native, lan)))
    for argv, how in (
        (["roadbook-gui"], (True, False)),
        (["roadbook-gui", "--browser"], (False, False)),
        (["roadbook-gui", "--lan"], (False, True)),  # a browser tab, for the network
    ):
        monkeypatch.setattr(sys, "argv", argv)
        roadbook.gui.main()
        assert started.pop() == how
    monkeypatch.setitem(sys.modules, "roadbook.gui.app", None)  # as if the extra were not installed
    monkeypatch.setattr(sys, "argv", ["roadbook-gui"])
    with pytest.raises(SystemExit):
        roadbook.gui.main()
    assert 'uv tool install "gpx2roadbook[gui]"' in capsys.readouterr().err


async def test_the_last_settings_come_back_and_are_saved_as_they_change(user: User, remembered: Path) -> None:
    _write(remembered, '[ride]\ndate = "2026-10-17"\nstart = "07:00"\nbreaks = [[95, 45]]\n')
    await user.open("/")
    await user.should_see(marker="break-km-0")  # the rows too, which no binding reaches
    await user.should_see("2026-10-17")
    _pick(user, "start", "08:30")
    saved = await _saved(remembered, lambda cfg: cfg["ride"]["start"] == "08:30")
    assert saved == {"ride": {"date": "2026-10-17", "start": "08:30", "breaks": [[95.0, 45.0]]}}
    assert load_config(remembered)["ride"]["start"] == "08:30"  # a file the CLI takes with --config
    for chip in user.find(marker="category-water").elements:
        chip.selected = False  # ty: ignore[missing-attribute]  # as a click does
    await _saved(remembered, lambda cfg: "water" not in cfg.get("pois", {}).get("enabled", ["water"]))
    user.find(marker="settings-menu").click()
    user.find(marker="reset").click()
    await user.should_see("Settings back to the defaults")
    await user.should_not_see(marker="break-km-0")
    await user.should_not_see(marker="start")  # no date any more
    assert all(chip.selected for chip in user.find(marker="category-water").elements)  # ty: ignore[missing-attribute]
    assert await _saved(remembered, lambda cfg: not cfg) == {}


async def test_a_broken_or_outdated_file_is_left_out_with_a_notice(user: User, remembered: Path) -> None:
    _write(remembered, "[render]\nlayout = 3\n")
    await user.open("/")
    await user.should_see("Your last settings are left out")
    await user.should_see("strip")  # the default layout
    _write(remembered, "[ride\n")
    await user.open("/")
    await user.should_see("Your last settings are left out")


async def test_save_as_downloads_the_settings_in_a_browser_tab(user: User) -> None:
    await user.open("/")
    _pick(user, "date", "2026-10-17")
    await user.should_see(marker="start")
    user.find(marker="settings-menu").click()
    user.find(marker="save-as").click()
    response = await user.download.next()
    assert tomllib.loads(response.text) == {"ride": {"date": "2026-10-17"}}


async def test_save_as_writes_where_the_dialog_says_in_a_window(
    user: User, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shared = tmp_path / "event.toml"

    class Window:
        async def create_file_dialog(self, *_args: object, **_kwargs: object) -> str:
            return str(shared)  # Windows hands the path back as it is; others as a tuple of one

    await user.open("/")
    with monkeypatch.context() as window:  # a window only for the dialog: nicegui would shut it down after the test
        window.setattr(app.native, "main_window", Window())
        user.find(marker="settings-menu").click()
        user.find(marker="save-as").click()
        await user.should_see("Saved")
    assert tomllib.loads(shared.read_text(encoding="utf-8")) == {}  # the defaults: nothing to say


async def test_the_switch_words_the_whole_window_in_french_and_back_keeping_what_was_typed(
    user: User, remembered: Path
) -> None:
    _write(remembered, '[render]\nlayout = "line"\n')  # not a first launch: the road book keeps its language
    await user.open("/")
    await user.should_see("Advanced settings")
    await user.should_see("line")
    _pick(user, "date", "2026-10-17")
    user.find(marker="out").type("ride.html")
    _switch(user, "fr")
    for french in ("Réglages avancés", "Créer le roadbook", "Mise en page", "ruban", "🚰 eau", "Bandes", "Ajuster"):
        await user.should_see(french)
    await user.should_not_see("Advanced settings")
    assert not _english_left(user)
    await user.should_see("2026-10-17")  # what was typed and picked, kept
    await user.should_see("ride.html")
    assert _value(user, "lang") == "en"  # the road book's language is its own
    _switch(user, "en")
    await user.should_see("Advanced settings")
    await user.should_see("line")
    await user.should_not_see("Réglages avancés")
    await user.should_see("ride.html")


def _english_left(user: User) -> list[str]:
    """What the window shows that is still an English message with a French of its own: texts, labels, hints,
    tooltips and a menu's choices, shown or folded away."""
    english = {text for text, french in catalog("fr").items() if french != text}
    shown: list[str] = []
    for element in user.client.elements.values():  # ty: ignore[missing-union-attribute]  # opened: a client
        shown += [getattr(element, "text", ""), element.props.get("label", ""), element.props.get("hint", "")]
        shown += [
            str(option.get("label", "")) for option in element.props.get("options", []) if isinstance(option, dict)
        ]
    return [text for text in shown if text in english]


async def test_the_window_s_language_is_remembered_apart_from_the_settings(user: User, remembered: Path) -> None:
    _write(remembered, '[ride]\ndate = "2026-10-17"\n')
    await user.open("/")
    await user.should_see("2026-10-17")
    _switch(user, "fr")
    await _remembered_language(remembered, "fr")
    assert _read(remembered) == {"ride": {"date": "2026-10-17"}}  # a --config file: no window in it
    await user.open("/")  # the next launch
    await user.should_see("Réglages avancés")
    _write(memory.language_path(), "language = 'de'\n")  # broken: English, as on a first launch
    await user.open("/")
    await user.should_see("Advanced settings")


async def _remembered_language(remembered: Path, lang: str) -> None:
    file = memory.language_path()
    assert file.parent == remembered.parent  # next to the settings, in a file of its own
    for _ in range(40):
        if file.is_file() and memory.read_language(file) == lang:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(file)


async def test_on_a_first_launch_a_french_window_makes_a_french_road_book(
    user: User, remembered: Path, restored: asyncio.Event
) -> None:
    await user.open("/")
    await user.should_see("Advanced settings")
    await asyncio.wait_for(restored.wait(), 10)  # the last settings looked for, and none found
    _switch(user, "fr")
    assert await _saved(remembered, lambda cfg: cfg.get("render", {}).get("language") == "fr")
    _switch(user, "en")
    await _remembered_language(remembered, "en")
    await user.open("/")  # not a first launch any more: the two languages are each their own
    await _shows(user, "lang", "fr")  # the last settings are back: else they would come over what is picked below
    _switch(user, "fr")
    _pick(user, "lang", "en")
    await _remembered_language(remembered, "fr")
    _switch(user, "en")
    _switch(user, "fr")
    assert _value(user, "lang") == "en"


def _switch(user: User, lang: str) -> None:
    for toggle in user.find(marker="language").elements:
        toggle.value = lang  # ty: ignore[missing-attribute]  # as a click does


def _value(user: User, marker: str) -> Any:  # noqa: ANN401  a field's value
    return next(iter(user.find(marker=marker).elements)).value  # ty: ignore[missing-attribute]


async def _shows(user: User, marker: str, value: object) -> None:
    """Wait for a field to show `value`: the last settings reach the fields a moment after the window opens."""
    for _ in range(100):
        if _value(user, marker) == value:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(_value(user, marker))


async def _saved(file: Path, done: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """The remembered settings, once they say what the test waits for: they are saved within a second."""
    for _ in range(40):
        if (cfg := _read(file)) is not None and done(cfg):
            return cfg
        await asyncio.sleep(0.1)
    raise AssertionError(_read(file))


def _write(file: Path, text: str) -> None:
    file.parent.mkdir(exist_ok=True)
    file.write_text(text, encoding="utf-8")


def _read(file: Path) -> dict[str, Any] | None:
    return tomllib.loads(file.read_text(encoding="utf-8")) if file.is_file() else None
