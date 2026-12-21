import html
import re
import subprocess
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pytest

from roadbook import api
from roadbook.build import _checkpoints, _snap_to_climbs, build
from roadbook.config import CheckpointsSettings, Settings, load_config
from roadbook.kinds import KINDS
from roadbook.model import Climb, Glyph, Item, Poi, Roadbook, Stop, Track
from roadbook.pois import classify, cluster, emoji_counts
from roadbook.profile import Profile, turning_points
from roadbook.render import _find_browser, html_to_pdf, render_html
from roadbook.render.strips import COUNT_W, DIGIT_W, EMOJI_W, MAIN_H, SUB_H, RowLayout, _row, _wrap, km_col
from roadbook.snap import Snapper

SAMPLE = Path(__file__).parent.parent / "samples" / "paris_le_mans.gpx"
HILLY = Path(__file__).parent.parent / "samples" / "entrainement_ubf.gpx"
PROVENCE = Path(__file__).parent.parent / "samples" / "ubf_300_poi.gpx"  # the UBF 300: Ventoux, Lure


def _track(dist_m: np.ndarray, ele: np.ndarray) -> Track:
    # straight line heading north, 1 degree of latitude ~ 111.2 km
    lat = dist_m / 111_195.0
    return Track("t", lat, np.zeros_like(lat), ele, dist_m)


def test_turning_points_ignore_small_swings() -> None:
    e = np.array([0, 5, 4, 6, 20, 19, 3, 10], dtype=float)
    # the 5 -> 4 dip (1 m) is noise at swing=3; a trailing swing that never reaches the threshold is not a turn
    assert turning_points(e, swing=3) == [0, 4, 6, 7]
    assert turning_points(e, swing=8) == [0, 4, 7]


def test_profile_gain_loss_on_a_ramp() -> None:
    d = np.arange(0, 5001, 50.0)
    t = _track(d, d * 0.05)  # constant 5% => +250 m over 5 km
    p = Profile(t, step_m=25, smooth_m=100, swing_m=3)
    assert p.gain(0, 5) == pytest.approx(250, abs=8)
    assert p.loss(0, 5) == pytest.approx(0, abs=1)


@pytest.mark.parametrize("length", [5000.0, 5011.0])  # a whole number of steps, or not
def test_the_profile_ends_at_the_finish(length: float) -> None:
    d = np.linspace(0, length, 101)
    p = Profile(_track(d, d * 0.05), step_m=25, smooth_m=100, swing_m=3)
    assert p.x[-1] == length
    assert (np.diff(p.x) > 0).all()


def test_a_climb_up_to_the_finish_tops_out_before_it(tmp_path: Path) -> None:
    points = "".join(f'<trkpt lat="{45 + i * 0.0005:.4f}" lon="5"><ele>{200 + i * 3}</ele></trkpt>' for i in range(200))
    gpx = tmp_path / "uphill.gpx"
    gpx.write_text(
        f'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>{points}</trkseg></trk></gpx>',
        encoding="utf-8",
    )
    cfg = load_config()
    cfg["climbs"]["summit_rows"] = True
    items = api.preview(gpx, cfg).book.items
    assert [it.kind for it in items] == ["start", "climb", "summit", "finish"]
    assert items[2].dist_to_next == 0


def test_profile_ele_range_spans_the_stretch_or_falls_back_to_its_start() -> None:
    d = np.arange(0, 5001, 50.0)
    p = Profile(_track(d, d * 0.05), step_m=25, smooth_m=100, swing_m=3)
    assert p.ele_range(1, 2) == pytest.approx((50, 100), abs=1)
    # no grid point between the two km: both ends collapse onto the elevation where the stretch starts
    assert p.ele_range(1.001, 1.002) == (p.ele_at(1.001), p.ele_at(1.001))


def test_snapper_uses_hint_to_disambiguate_out_and_back() -> None:
    # out 0->1 km north, then back south: the same lat is met twice
    lat = np.concatenate([np.linspace(0, 0.009, 50), np.linspace(0.009, 0, 50)])
    dist = np.concatenate([[0], np.cumsum(np.hypot(np.diff(lat) * 111_195, 0))])
    t = Track("oab", lat, np.zeros_like(lat), np.zeros_like(lat), dist)
    s = Snapper(t)
    out_km, *_ = s.snap(0.0045, 0.0, hint_km=0.5)
    back_km, *_ = s.snap(0.0045, 0.0, hint_km=1.5)
    assert out_km == pytest.approx(0.5, abs=0.05)
    assert back_km == pytest.approx(1.5, abs=0.05)


def test_classify_french_and_english_types() -> None:
    cats = Settings.of(load_config()).categories
    pois = [
        Poi("x", t, 0, 0)
        for t in ("Cimetière (eau potable)", "Toilettes", "Restauration rapide", "Restaurant", "drinking water")
    ]
    classify(pois, cats)
    assert [p.category for p in pois] == ["water", "toilets", "fastfood", "food", "water"]


def test_cluster_chains_close_pois_but_caps_span() -> None:
    pois = [Poi("p", "", 0, 0, km=k) for k in (1.0, 1.2, 1.4, 1.6, 1.8, 2.0, 2.2, 5.0)]
    stops = cluster(pois, gap_m=300, max_span_m=1000)
    assert [len(s.pois) for s in stops] == [6, 1, 1]  # 1.0..2.0 fit in 1 km span, 2.2 starts a new stop
    assert stops[0].km == 1.0


def test_cluster_cuts_long_runs_at_their_widest_gap_keeping_one_spot_together() -> None:
    # one chain under a 5 km gap, too long for 1.5 km: the cut falls in the 1.5 km hole, not inside the 123.9 cluster
    kms = (122.4, 122.4, 123.9, 123.9, 123.9, 124.0, 124.2, 124.9, 125.0)
    stops = cluster([Poi("p", "", 0, 0, km=k) for k in kms], gap_m=5000, max_span_m=1500)
    assert [(s.km, s.km_end) for s in stops] == [(122.4, 122.4), (123.9, 125.0)]


@pytest.mark.skipif(not HILLY.exists(), reason="sample GPX not present")
def test_max_span_follows_gap_unless_set() -> None:
    def spans(**stops_cfg: float) -> float:
        cfg = load_config()
        cfg["stops"].update(stops_cfg)
        return max(s.km_end - s.km for s in build(HILLY, Settings.of(cfg)).stops)

    assert spans() <= 1.5  # default gap 500 m -> 1.5 km
    assert spans(gap_m=5000) > 1.5  # the span grows with the gap instead of capping it
    assert spans(gap_m=5000, max_span_m=1000) <= 1.0


def test_a_long_stop_shows_where_it_ends() -> None:
    book = Roadbook("t", 50, 0, 0, [], [], [], 0, 0)
    long_stop, short_stop = (Stop([Poi("p", "", 0, 0, km=10.0), Poi("p", "", 0, 0, km=k)]) for k in (11.2, 10.4))
    long_row = _row(Item("stop", 10.0, 0, stop=long_stop), book, _layout(20))
    # on a strip, at the foot of the km column; on a ribbon's token, a line of its own
    assert (long_row.km_end, long_row.sub, long_row.sub_short) == ("11.2", "", "→11.2")
    assert long_row.h > _row(Item("stop", 10.0, 0, stop=short_stop), book, _layout(20)).h
    # a stop whose emojis already wrap onto a second line puts it there: no taller than another stop
    glyphs = [Glyph(e) for e in "🚰🚻🥖🛒⛽☕"]
    wrapped = RowLayout(avail=12.5, max_emojis=99, sep=" ", range_m=1000, emoji_lines=2, wrap_avail=18.5)
    crowded = Stop([Poi("p", "", 0, 0, km=10.0), Poi("p", "", 0, 0, km=11.2)])
    rows = [_row(Item("stop", 10.0, 0, stop=s, emojis=glyphs), book, wrapped) for s in (crowded, short_stop)]
    assert rows[0].emoji_lines
    assert rows[0].km_end == "11.2"
    assert rows[0].h == rows[1].h


def test_stops_snap_to_the_nearest_climb_edge_within_reach() -> None:
    climbs = [Climb(10.0, 15.0, 400, 8.0, 10.0, "1")]
    near_foot, mid, near_top, far = (Stop([Poi("p", "", 0, 0, km=k)]) for k in (9.8, 12.0, 15.25, 15.5))
    snapped = _snap_to_climbs([near_foot, mid, near_top, far], climbs, snap_m=300)
    assert snapped == {(0, "foot"): near_foot, (0, "summit"): near_top}


def _stops(*kms: float) -> list[Stop]:
    return [Stop([Poi("p", "", 0, 0, km=k)]) for k in kms]


def test_a_stop_whose_nearest_edge_is_taken_falls_back_to_the_next_free_one() -> None:
    # climb 0's summit at 15.0 and climb 1's foot at 15.4: both stops are nearest the summit
    climbs = [Climb(10.0, 15.0, 400, 8.0, 10.0, "1"), Climb(15.4, 18.0, 200, 6.0, 9.0, "3")]
    top, between = _stops(15.05, 15.15)
    assert _snap_to_climbs([top, between], climbs, snap_m=300) == {(0, "summit"): top, (1, "foot"): between}
    # the closer stop wins the edge even when it comes later
    assert _snap_to_climbs([between, top], climbs, snap_m=300) == {(0, "summit"): top, (1, "foot"): between}
    # no other edge in reach: the second stop stays a row of its own
    lone = [Climb(10.0, 15.0, 400, 8.0, 10.0, "1")]
    assert _snap_to_climbs([top, between], lone, snap_m=300) == {(0, "summit"): top}


def test_a_stop_between_a_summit_and_the_next_foot_takes_the_free_one() -> None:
    climbs = [Climb(10.0, 15.0, 400, 8.0, 10.0, "1"), Climb(15.4, 18.0, 200, 6.0, 9.0, "3")]
    at_foot, between = _stops(15.4, 15.25)
    # between is closer to the foot (150 m) but at_foot sits right on it, so between takes the summit (250 m)
    assert _snap_to_climbs([between, at_foot], climbs, snap_m=300) == {(1, "foot"): at_foot, (0, "summit"): between}


def test_snapping_ties_are_deterministic() -> None:
    # kms exact in binary, so the gaps really tie
    climbs = [Climb(10.0, 15.0, 400, 8.0, 10.0, "1"), Climb(15.5, 18.0, 200, 6.0, 9.0, "3")]
    # midway between the summit and the next foot: the earlier edge wins
    (mid,) = _stops(15.25)
    assert _snap_to_climbs([mid], climbs, snap_m=300) == {(0, "summit"): mid}
    # two stops equally far from one foot: the earlier stop wins, the later finds no other edge in reach
    before, after = _stops(9.75, 10.25)
    assert _snap_to_climbs([after, before], climbs[:1], snap_m=300) == {(0, "foot"): before}


@pytest.mark.skipif(not SAMPLE.exists(), reason="sample GPX not present")
def test_sample_end_to_end() -> None:
    cfg = load_config()
    book = build(SAMPLE, Settings.of(cfg))
    assert book.length_km == pytest.approx(269.8, abs=0.5)
    assert book.items[0].kind == "start"
    assert book.items[-1].kind == "finish"
    kms = [i.km for i in book.items]
    assert kms == sorted(kms)
    legs = [i.dist_to_next for i in book.items[:-1] if i.dist_to_next is not None]
    assert len(legs) == len(book.items) - 1  # every row but the finish has a leg
    assert sum(legs) == pytest.approx(book.length_km, abs=1e-6)
    for layout in ("strip", "line"):
        cfg["render"]["layout"] = layout
        assert "<html" in render_html(book, Settings.of(cfg))


@pytest.mark.skipif(not SAMPLE.exists(), reason="sample GPX not present")
def test_each_row_but_the_finish_gives_the_distance_to_the_next() -> None:
    cfg = load_config()
    book = build(SAMPLE, Settings.of(cfg))
    html = render_html(book, Settings.of(cfg))
    assert len(re.findall(r'<span class="dist">↓[\d.]+</span>', html)) == len(book.items) - 1


@pytest.mark.skipif(not SAMPLE.exists(), reason="sample GPX not present")
@pytest.mark.parametrize(("layout", "box"), [("strip", "strip"), ("line", "ribbon")])
def test_watermark_on_each_strip_and_the_reference_sheet(layout: str, box: str) -> None:
    cfg = load_config()
    cfg["booklet"]["format"] = "off"  # the reference sheet in the road book: no booklet
    cfg["render"]["layout"] = layout
    book = build(SAMPLE, Settings.of(cfg))
    html = render_html(book, Settings.of(cfg))
    # every strip carries the name, and nothing more: no version, no link
    strips = html.count(f'<div class="{box}">')
    assert strips > 1
    assert html.count('<span class="wm">gpx2roadbook</span>') == strips
    # the reference sheet says what made it, which version and where to get it, even without the hours credit
    home = "github.com/bnogaro/gpx2roadbook"
    assert f'Made with gpx2roadbook {version("gpx2roadbook")} · <a href="https://{home}">{home}</a>' in html
    assert 'class="credit"' not in html
    cfg["render"]["details"] = False
    assert "Made with" not in render_html(book, Settings.of(cfg))


def _layout(avail: float, *, max_emojis: int = 99) -> RowLayout:
    return RowLayout(avail=avail, max_emojis=max_emojis, sep=" · ", range_m=1000)


def test_a_row_gives_the_bare_distance_to_the_next() -> None:
    book = Roadbook("t", 50, 0, 0, [], [], [], 0, 0)
    row = _row(Item("stop", 10.0, 0, dist_to_next=4.3), book, _layout(20))
    assert (row.dist, row.leg_short, row.h) == ("↓4.3", "4.3", MAIN_H)


def test_climb_row_with_a_stop_folds_its_category_onto_the_emoji() -> None:
    climb = Climb(10.0, 15.0, 400, 8.0, 10.0, "4")
    book = Roadbook("t", 50, 0, 0, [], [], [climb], 0, 0)
    bare = _row(Item("climb", 10.0, 0, climb=climb), book, _layout(12.5))
    loaded = _row(Item("climb", 10.0, 0, climb=climb, emojis=[Glyph("🍔")]), book, _layout(12.5))
    assert bare.emojis == [Glyph("⛰️")]
    assert bare.label == "Cat 4"
    assert loaded.emojis == [Glyph("⛰️", "4"), Glyph("🍔")]
    assert loaded.label == ""
    # even when capped to one emoji, the stop riding on the climb keeps its own
    capped = _row(
        Item("climb", 10.0, 0, climb=climb, emojis=[Glyph("🍔"), Glyph("🚰")]), book, _layout(30, max_emojis=1)
    )
    assert capped.emojis[1:] == [Glyph("🍔")]
    assert capped.more


def test_a_checkpoint_off_the_route_is_left_out_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    settings = CheckpointsSettings(0, ((-3.0, "Before"), (50.0, "Lunch"), (100.04, "Finish"), (250.0, "After")))
    assert _checkpoints(100.0, settings) == [(50.0, "Lunch"), (100.0, "Finish")]
    assert [m.split(" left out")[0] for m in caplog.messages] == ["Checkpoint at km -3", "Checkpoint at km 250"]


@pytest.mark.parametrize(
    ("kind", "category"),
    [
        ("Distributeur automatique", "vending"),
        ("Distributeur automatique de billets", "cash"),
        ("Distributeur de billets", "cash"),
        ("ATM", "cash"),
    ],
)
def test_a_cash_machine_is_no_vending_machine(kind: str, category: str) -> None:
    poi = Poi(name="", type=kind, lat=0, lon=0)
    settings = Settings.of(load_config())
    classify([poi], settings.categories)
    assert poi.category == category
    assert "cash" not in {*settings.pois.enabled, *settings.booklet.food, *settings.booklet.water}


def test_marker_rows_show_their_own_emoji_and_numbered_checkpoints_count_down() -> None:
    book = Roadbook("t", 50, 0, 0, [], [], [], 0, 0)
    rows = [
        _row(Item(kind, km, 0, label=label), book, _layout(20))
        for kind, km, label in (("start", 0, "START"), ("checkpoint", 20, "CP1"), ("checkpoint", 30, "Lunch"))
    ]
    assert [r.emojis for r in rows] == [[Glyph("🟢")], [Glyph("🚩")], [Glyph("🚩")]]
    assert [r.label for r in rows] == ["START", "CP1", "Lunch"]
    # the countdown under the label, where a climb's stats go: the main line has no room for it
    assert [r.sub for r in rows] == ["", "30 km to go", ""]
    assert [r.h for r in rows] == [MAIN_H, MAIN_H + SUB_H, MAIN_H]


# each label and sub line of the checkpoint rows, measured where Chrome lays them out: its text's width, its box's, mm,
# and what its line is made of, to tell what took the room when it is short
_MEASURE = """<script>addEventListener("load", () => {
  const mm = document.createElement("div"); mm.style.width = "100mm"; document.body.append(mm);
  const per = mm.getBoundingClientRect().width / 100;
  const wide = (e) => (e.getBoundingClientRect().width / per).toFixed(1);
  // the text's own width, in fractions of a pixel: scrollWidth rounds to whole ones, a quarter of a mm
  const needs = (e) => {
    const r = document.createRange(); r.selectNodeContents(e); return r.getBoundingClientRect().width;
  };
  const out = [...document.querySelectorAll(".strip .row.checkpoint :is(.lbl, .sub .fig)")].map((e) =>
    [e.textContent, needs(e) / per, e.getBoundingClientRect().width / per,
     [...e.parentElement.children].map((c) => `${c.className} "${c.textContent.trim()}" ${wide(c)}`).join(", ")
       + ` of ${wide(e.parentElement)}`].join("|"));
  const pre = document.createElement("pre"); pre.id = "measured"; pre.textContent = out.join("\\n");
  document.body.append(pre);
});</script>"""


@pytest.mark.skipif(not PROVENCE.exists(), reason="sample GPX not present")
@pytest.mark.skipif(_find_browser() is None, reason="no Edge/Chrome to lay the strips out")
@pytest.mark.parametrize("language", ["en", "fr"])
def test_a_checkpoints_label_and_countdown_fit_their_room(language: str, tmp_path: Path) -> None:
    """Nothing of "CP1" or "256 km to go" is cut, in a 3-digit count, as the strip lays it out (#116)."""
    cfg = load_config()
    cfg["checkpoints"]["every_km"] = 50
    cfg["booklet"]["format"] = "off"
    cfg["render"]["language"] = language
    page = tmp_path / "strips.html"
    page.write_text(api.preview(PROVENCE, cfg).html.replace("</body>", _MEASURE + "</body>"), encoding="utf-8")
    browser = _find_browser()
    assert browser is not None
    dom = subprocess.run(  # noqa: S603  fixed argv, no shell; the browser is the PDF export's
        [browser, "--headless", "--disable-gpu", "--virtual-time-budget=5000", "--dump-dom", page.as_uri()],
        capture_output=True,
        check=True,
        encoding="utf-8",
        timeout=60,
    ).stdout
    found = re.search(r'<pre id="measured">(.*?)</pre>', dom, re.DOTALL)
    assert found, "the page was not measured"
    measured = [line.split("|") for line in html.unescape(found.group(1)).splitlines()]
    assert any(re.search(r"\b\d{3}\b", text) for text, *_ in measured)  # the 3-digit counts, the widest
    cut = [
        f"{text!r} needs {float(needs):.1f} mm, has {float(has):.1f}: {line}"
        for text, needs, has, line in measured
        if float(needs) > float(has) + 0.1
    ]
    assert not cut, "\n".join(cut)


# every row's km, label, sub line and heading that its box cuts, measured where Chrome lays them out in the face the
# page's body names, and whether that face's fonts are installed at all
_CUT = """<script>addEventListener("load", async () => {
  const face = getComputedStyle(document.body).fontFamily.split(",")[0].replaceAll('"', "");
  const faces = [...document.fonts].filter((f) => f.family.replaceAll('"', "") === face);
  const loaded = faces.length > 0
    && (await Promise.allSettled(faces.map((f) => f.load()))).every((r) => r.status === "fulfilled");
  const mm = document.createElement("div"); mm.style.width = "100mm"; document.body.append(mm);
  const per = mm.getBoundingClientRect().width / 100;
  // the text's own width, in fractions of a pixel: scrollWidth rounds to whole ones, a quarter of a mm
  const needs = (e) => {
    const r = document.createRange(); r.selectNodeContents(e); return r.getBoundingClientRect().width;
  };
  const out = [...document.querySelectorAll(".strip .row :is(.km, .lbl, .sub .fig, .head span)")]
    .filter((e) => needs(e) > e.getBoundingClientRect().width + 0.05 * per)
    .map((e) => `${e.className} "${e.textContent.trim()}" needs ${(needs(e) / per).toFixed(2)} mm, `
                + `has ${(e.getBoundingClientRect().width / per).toFixed(2)}`);
  const pre = document.createElement("pre"); pre.id = "cut"; pre.dataset.loaded = loaded;
  pre.textContent = out.join("\\n");
  document.body.append(pre);
});</script>"""


@pytest.mark.skipif(not PROVENCE.exists(), reason="sample GPX not present")
@pytest.mark.skipif(_find_browser() is None, reason="no Edge/Chrome to lay the strips out")
@pytest.mark.parametrize("face", ["", "Roadbook Arial", "Roadbook Noto", "Roadbook DejaVu"])
def test_the_strips_fit_in_each_fallback_for_segoe_ui(face: str, tmp_path: Path) -> None:
    """Where Segoe UI is missing (Linux, macOS), the fonts standing in for it cut none of a strip's lines: unscaled,
    DejaVu Sans cut climbs' grades and labels. The page as it is, then in each fallback face alone."""
    cfg = load_config()
    cfg["hours"]["enabled"] = True
    cfg["ride"].update(date="2026-10-11", start="07:30", speed_kmh=24, breaks=[[95, 45]])
    cfg["booklet"]["format"] = "off"
    cfg["render"]["language"] = "fr"  # longer words
    page = api.preview(PROVENCE, cfg).html
    if face:
        page = re.sub(
            r"body \{ font-family: [^;]*;", f'body {{ font-family: "{face}", "Roadbook Emoji", monospace;', page
        )
    (tmp_path / "strips.html").write_text(page.replace("</body>", _CUT + "</body>"), encoding="utf-8")
    browser = _find_browser()
    assert browser is not None
    dom = subprocess.run(  # noqa: S603  fixed argv, no shell; the browser is the PDF export's
        [
            browser,
            "--headless",
            "--disable-gpu",
            "--virtual-time-budget=5000",
            "--dump-dom",
            (tmp_path / "strips.html").as_uri(),
        ],
        capture_output=True,
        check=True,
        encoding="utf-8",
        timeout=60,
    ).stdout
    found = re.search(r'<pre id="cut" data-loaded="(\w+)">(.*?)</pre>', dom, re.DOTALL)
    assert found, "the page was not measured"
    if face and found.group(1) != "true":
        pytest.skip(f"{face}'s fonts are not installed")
    assert not found.group(2), html.unescape(found.group(2))


def test_summit_elevation_gives_way_to_its_stop() -> None:
    climb = Climb(10.0, 15.0, 400, 8.0, 10.0, "2")
    book = Roadbook("t", 50, 0, 0, [], [], [climb], 0, 0)
    top = Item("summit", 15.0, 1240.4, climb=climb, emojis=[Glyph("🍔")])
    assert _row(top, book, _layout(30)).label == "1240 m"
    assert _row(top, book, _layout(12)).label == ""
    assert _row(top, book, _layout(12)).emojis == [Glyph("🔝"), Glyph("🍔")]


def test_stop_glyphs_carry_a_count_only_when_pois_share_an_emoji() -> None:
    cats = Settings.of(load_config()).categories
    pois = [Poi("p", "", 0, 0, category=c) for c in ("bakery", "water", "bakery")]
    assert emoji_counts(Stop(pois), cats) == [Glyph("🚰"), Glyph("🥖", "2")]


def test_wrap_pays_one_count_width_per_superscript() -> None:
    glyphs = [Glyph("🚰", "12"), Glyph("🥖", "3"), Glyph("🚻")]
    _, _, used = _wrap(glyphs, [99], max_emojis=99)
    assert used == pytest.approx(3 * EMOJI_W + 2 * COUNT_W)


def test_kinds_sort_a_summit_before_whatever_opens_at_its_km() -> None:
    order = sorted(KINDS, key=lambda k: KINDS[k].rank)
    assert order == ["start", "summit", "checkpoint", "stop", "climb", "finish"]


@pytest.mark.skipif(not HILLY.exists(), reason="sample GPX not present")
def test_summit_rows_only_where_a_stop_sits_at_the_top() -> None:
    book = build(HILLY, Settings.of(load_config()))
    summits = [i for i in book.items if i.kind == "summit"]
    assert 0 < len(summits) < len(book.climbs)
    assert all(i.stop is not None and i.climb is not None and i.km == i.climb.end_km for i in summits)
    # a stop moved onto a summit row is not listed a second time on its own
    assert not {id(i.stop) for i in summits} & {id(i.stop) for i in book.items if i.kind == "stop"}


@pytest.mark.skipif(not HILLY.exists(), reason="sample GPX not present")
def test_gutter_follows_gutter_mm() -> None:
    cfg = load_config()
    book = build(HILLY, Settings.of(cfg))
    html = render_html(book, Settings.of(cfg))
    assert html.count('<svg class="gutter"') == html.count('<div class="strip">') > 0
    cfg["render"]["gutter_mm"] = 0
    assert 'class="gutter"' not in render_html(book, Settings.of(cfg))


def test_the_km_column_is_as_wide_as_the_route_s_longest_km() -> None:
    assert km_col(306.2) - km_col(99.9) == pytest.approx(DIGIT_W)  # a digit more, a digit's width more
    assert km_col(1234.5) - km_col(306.2) == pytest.approx(DIGIT_W)
    assert km_col(999.96) == km_col(1000.0)  # as it is printed: "1000.0"
    assert km_col(306.2) < 9.5  # the column every route had, whatever its length


def _crowded(length_km: float) -> str:
    """The emojis a crowded stop shows on the strip of a route `length_km` long, its "+" with them."""
    cfg = load_config()
    cfg["render"]["emoji_lines"] = 1
    stop = Item("stop", 10.0, 0, emojis=[Glyph(e) for e in "🚰🚻🥖🍔🛒"], dist_to_next=1.0)
    items = [Item("start", 0, 0, dist_to_next=10.0), stop, Item("finish", length_km, 0)]
    html = render_html(Roadbook("t", length_km, 0, 0, items, [], [], 0, 0), Settings.of(cfg))
    assert f"--km-col: {km_col(length_km)}mm" in html
    return re.findall(r'<span class="emo">([^<]*)</span>', html)[1]


def test_the_room_a_short_route_s_km_leave_goes_to_the_emojis() -> None:
    assert _crowded(50.0) == "🚰🚻🥖+"
    assert _crowded(1500.0) == "🚰🚻+"


@pytest.mark.parametrize(
    ("kind", "avail", "shown"), [("summit", 12.5, ["🔝", "🚰", "+"]), ("climb", 12.5, ["⛰️", "🚰"])]
)
def test_a_crowded_stop_on_a_climb_or_summit_keeps_its_first_emoji(kind: str, avail: float, shown: list[str]) -> None:
    # 🚰 x3 plus two more kinds: with its count and a "+", not even the first fits beside ⛰️⁴ or 🔝
    climb = Climb(10.0, 15.0, 400, 8.0, 10.0, "4")
    book = Roadbook("t", 50, 0, 0, [], [], [climb], 0, 0)
    glyphs = [Glyph("🚰", "3"), Glyph("🚻"), Glyph("🥖")]
    row = _row(Item(kind, 10.0, 0, climb=climb, emojis=glyphs), book, _layout(avail))
    assert [g.emoji for g in row.emojis] + (["+"] if row.more else []) == shown
    assert row.emojis[1].sup == ""  # the count gave way first


def test_wrap_carries_a_crowded_stop_onto_the_next_line() -> None:
    glyphs = [Glyph(e) for e in "🚰🚻🥖☕🛒⛽🍔"]
    lines, more, _ = _wrap(glyphs, [12.5, 18.5], 99)
    # two fit beside the km; the next line takes three and keeps room for the "+" only there
    assert [len(line) for line in lines] == [2, 3]
    assert more
    lines, more, _ = _wrap(glyphs[:4], [12.5, 18.5], 99)
    assert [len(line) for line in lines] == [2, 2]
    assert not more


def test_a_crowded_row_grows_a_line_and_a_quiet_one_does_not() -> None:
    book = Roadbook("t", 50, 0, 0, [], [], [], 0, 0)
    crowded = Item("stop", 10.0, 0, emojis=[Glyph(e) for e in "🚰🚻🥖☕"])
    quiet = Item("stop", 10.0, 0, emojis=[Glyph("🚰")])
    one = _layout(12.5)
    two = RowLayout(avail=12.5, max_emojis=99, sep=" ", range_m=1000, emoji_lines=2, wrap_avail=18.5)
    cut = _row(crowded, book, one)
    assert cut.more
    assert not cut.emoji_lines
    wrapped = _row(crowded, book, two)
    assert len(wrapped.emojis) + sum(map(len, wrapped.emoji_lines)) == 4
    assert not wrapped.more
    assert wrapped.h > _row(quiet, book, two).h == _row(quiet, book, one).h


def test_the_ubf_300_finds_its_big_climbs_and_fits_two_strips() -> None:
    cfg = load_config()
    book = build(PROVENCE, Settings.of(cfg))
    assert round(book.length_km) == 306
    assert len(book.climbs) == 10
    # Mont Ventoux from Bedoin and the Montagne de Lure: the two Cat HC climbs
    ventoux, lure = (c for c in book.climbs if c.label == "HC")
    assert (round(ventoux.start_km, 1), round(ventoux.length_km), round(ventoux.gain_m, -2)) == (17.8, 21, 1600)
    assert (round(lure.start_km, 1), round(lure.length_km)) == (106.7, 22)
    html = render_html(book, Settings.of(cfg))
    assert re.findall(r"<span>(\d+/\d+)</span></div>", html) == ["1/2", "2/2"]


@pytest.mark.parametrize("layout", ["strip", "line"])
def test_a_climb_always_shows_its_gain(layout: str) -> None:
    cfg = load_config()
    cfg["render"]["layout"] = layout
    html = render_html(build(PROVENCE, Settings.of(cfg)), Settings.of(cfg))
    # Mont Ventoux from Bedoin: the gain has a place of its own, which a narrow strip can't cut ("↗1…")
    assert 'class="gain">↗︎1552</span>' in html.replace('class="sub gain"', 'class="gain"')
    if layout == "strip":
        assert '<span class="fig">21km 7.4%</span>' in html


@pytest.mark.skipif(not HILLY.exists(), reason="sample GPX not present")
@pytest.mark.parametrize(("layout", "box"), [("strip", "row"), ("line", "tok")])
def test_climb_rows_and_the_key_show_each_climb_s_grade(layout: str, box: str) -> None:
    cfg = load_config()
    cfg["booklet"]["format"] = "off"  # the reference sheet in the road book: no booklet
    cfg["render"]["layout"] = layout
    book = build(HILLY, Settings.of(cfg))
    html = render_html(book, Settings.of(cfg))
    climbs = [it for it in book.items if it.kind == "climb"]
    grades = re.findall(rf'class="{box} climb" style="[^"]*--grade: (#[0-9a-f]+)"', html)
    assert len(grades) == len(climbs)
    assert grades[0] == "#ea580c"  # the Col de Menté, 8.9 % on average: in the 6-9 % colour
    key = re.search(r'<p class="key">Climbs by grade:(.*?)</p>', html)
    assert key
    assert re.findall(r"</span>([^<]+)", key.group(1)) == [
        "under 3 %",
        "3\u20136 %",
        "6\u20139 %",
        "9\u201312 %",
        "12 % and more",
    ]


@pytest.mark.skipif(not HILLY.exists(), reason="sample GPX not present")
def test_summit_rows_can_close_every_climb() -> None:
    cfg = load_config()
    assert cfg["climbs"]["summit_rows"] is False
    cfg["climbs"]["summit_rows"] = True
    book = build(HILLY, Settings.of(cfg))
    summits = [i for i in book.items if i.kind == "summit"]
    assert [i.climb for i in summits] == book.climbs
    # a top with no stop gets its elevation on a row of its own
    bare = next(i for i in summits if i.stop is None)
    row = _row(bare, book, _layout(12.5))
    assert row.emojis == [Glyph("🔝")]
    assert row.label == f"{bare.ele:.0f} m"
    assert '<div class="row summit"' in render_html(book, Settings.of(cfg))


@pytest.mark.parametrize("name", ["Google Chrome", "Microsoft Edge"])
def test_a_mac_s_browser_is_found_in_its_applications(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "Applications" / f"{name}.app" / "Contents" / "MacOS" / name
    app.parent.mkdir(parents=True)
    app.touch()
    monkeypatch.setattr("roadbook.render.shutil.which", lambda _name: None)  # no app is on a Mac's PATH
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(Path, "exists", lambda p: p.is_relative_to(tmp_path) and p.is_file())  # not this computer's
    assert _find_browser() == str(app)


@pytest.mark.skipif(_find_browser() is None, reason="no Edge/Chrome to print with")
def test_the_browser_prints_a_pdf(tmp_path: Path) -> None:
    page, pdf = tmp_path / "page.html", tmp_path / "page.pdf"
    page.write_text("<p>km 12.3</p>", encoding="utf-8")
    html_to_pdf(page, pdf)
    assert pdf.read_bytes().startswith(b"%PDF")


def test_a_pdf_the_browser_did_not_write_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page, pdf = tmp_path / "rb.html", tmp_path / "rb.pdf"
    page.write_text("<p>new</p>", encoding="utf-8")
    pdf.write_bytes(b"old")
    monkeypatch.setattr("roadbook.render._find_browser", lambda: "chrome")
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: None)  # exits 0, as Chrome does
    with pytest.raises(RuntimeError, match=r"chrome wrote no rb\.pdf"):
        html_to_pdf(page, pdf)
    assert pdf.read_bytes() == b"old"


def test_a_pdf_that_can_t_be_put_in_place_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def prints(args: list[str], **_kwargs: object) -> None:
        Path(args[4].removeprefix("--print-to-pdf=")).write_bytes(b"%PDF")

    page, blocked = tmp_path / "rb.html", tmp_path / "rb.pdf"
    blocked.mkdir()
    monkeypatch.setattr("roadbook.render._find_browser", lambda: "chrome")
    monkeypatch.setattr("subprocess.run", prints)
    with pytest.raises(OSError, match=r"rb"):
        html_to_pdf(page, blocked)
    assert list(tmp_path.iterdir()) == [blocked]  # nothing left behind
