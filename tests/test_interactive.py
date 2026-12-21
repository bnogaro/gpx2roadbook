from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from typer.testing import CliRunner

from roadbook.cli import app
from roadbook.config import load_config
from roadbook.interactive import ask, command

HILLY = Path(__file__).parent.parent / "samples" / "entrainement_ubf.gpx"
pytestmark = pytest.mark.skipif(not HILLY.exists(), reason="sample GPX not present")

ENTER, DOWN, SPACE, CLEAR = "\r", "\x1b[B", " ", "\x15"  # Ctrl+U clears a pre-filled answer


def _session(
    keys: str, gpx: Path | None = None, flags: dict[tuple[str, str], Any] | None = None
) -> tuple[Path, Path, bool, dict, str]:
    """Answer the prompts with `keys`, as typed in a terminal; returns the run set up and its `Same as:` command.

    `flags` stand for options given next to -i, as (section, key): value.
    """
    cfg = load_config()
    for (section, key), value in (flags or {}).items():
        cfg[section][key] = value
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        gpx, out, pdf = ask(gpx, None, pdf=False, cfg=cfg, input=pipe, output=DummyOutput())
    return gpx, out, pdf, cfg, command(gpx, out, pdf=pdf, cfg=cfg, base=load_config(), config=None)


def test_pressing_enter_throughout_keeps_the_defaults() -> None:
    # layout, paper, booklet, checkpoints, towns, opening hours, ride date (none: no start or speed asked),
    # categories, PDF, output, advanced
    _, out, pdf, cfg, same = _session(ENTER * 7 + ENTER + "n" + ENTER + ENTER, gpx=HILLY)
    assert (out, pdf) == (HILLY.with_suffix(".roadbook.html"), False)
    assert cfg == load_config()
    assert same.replace('"', "").replace("'", "") == f"roadbook {HILLY}"


def test_a_session_picks_from_menus_and_reaches_the_command() -> None:
    keys = (
        CLEAR
        + "nope.gpx"
        + ENTER  # no such file: the prompt stays
        + CLEAR
        + str(HILLY)
        + ENTER
        + DOWN
        + ENTER  # layout: line
        + DOWN
        + ENTER  # paper: A5
        + ENTER  # booklet: A5, as by default
        + CLEAR
        + "x"
        + ENTER  # not a number: the prompt stays
        + CLEAR
        + "50"
        + ENTER  # checkpoint every 50 km
        + "n"  # town names: on by default, turned off
        + "y"  # opening hours
        + "12/10"
        + ENTER  # not a date: the prompt stays
        + CLEAR
        + "2026-10-12"
        + ENTER  # ride date
        + "6h"
        + ENTER  # not a time: the prompt stays
        + CLEAR
        + "06:00"
        + ENTER  # start time
        + CLEAR
        + "0"
        + ENTER  # no speed, no arrival times: the prompt stays
        + CLEAR
        + "22"
        + ENTER  # average speed
        + "lunch"
        + ENTER  # not KM:MINUTES: the prompt stays
        + CLEAR
        + "95:45 180:30"
        + ENTER  # planned breaks
        + DOWN * 3
        + (SPACE + DOWN) * 5
        + DOWN  # cash, unticked by default
        + (SPACE + DOWN) * 2
        + ENTER  # categories: untick cafe … icecream, keep water, toilets, bakery
        + "y"  # PDF
        + ENTER  # output: as offered
        + DOWN * 4
        + SPACE
        + DOWN * 2
        + SPACE
        + ENTER  # advanced: smallest climb, reference sheet
        + CLEAR
        + "50"
        + ENTER
        + "n"  # no reference sheet
    )
    gpx, _, pdf, cfg, same = _session(keys)
    assert gpx == HILLY
    assert pdf
    assert cfg["pois"]["enabled"] == ["water", "toilets", "bakery"]
    assert cfg["ride"]["breaks"] == [[95, 45], [180, 30]]
    parts = (
        "--layout line",
        "--page A5",
        "--checkpoint-every 50",
        "--no-towns",
        "--hours",
        "--date 2026-10-12",
        "--start 06:00",
        "--speed 22",
        "--break 95:45",
        "--break 180:30",
        "--min-climb 50",
        "--no-details",
        "--pdf",
    )
    for part in parts:
        assert part in same
    assert "--categories water,toilets,bakery" in same


def test_an_automatic_value_accepted_as_offered_stays_automatic() -> None:
    # line layout: width 0 stands for 16 mm, longest stop 0 for 3 x gap; Enter on their offered values keeps them 0
    keys = DOWN + ENTER + ENTER * 7 + "n" + ENTER + SPACE + DOWN * 3 + SPACE + ENTER + ENTER + ENTER
    _, _, _, cfg, same = _session(keys, gpx=HILLY)
    assert cfg["render"]["width_mm"] == 0
    assert cfg["stops"]["max_span_m"] == 0
    assert "--width" not in same
    assert "--max-span" not in same


def test_arrival_times_are_asked_for_without_opening_hours() -> None:
    keys = (
        ENTER * 6  # layout, paper, booklet, checkpoints, towns, opening hours: left off
        + "2026-10-17"
        + ENTER  # ride date
        + "07:00"
        + ENTER  # start time
        + CLEAR
        + "28"
        + ENTER  # average speed
        + ENTER  # no planned breaks
        + ENTER  # categories
        + "n"  # PDF
        + ENTER  # output
        + ENTER  # advanced
    )
    _, _, _, cfg, same = _session(keys, gpx=HILLY)
    assert not cfg["hours"]["enabled"]
    assert (cfg["ride"]["date"], cfg["ride"]["start"], cfg["ride"]["speed_kmh"]) == ("2026-10-17", "07:00", 28)
    assert cfg["ride"]["breaks"] == []
    for part in ("--date 2026-10-17", "--start 07:00", "--speed 28"):
        assert part in same
    assert "--hours" not in same
    assert "--break" not in same


def test_a_break_from_the_command_line_is_offered_and_kept() -> None:
    keys = ENTER * 6 + "2026-10-17" + ENTER + "07:00" + ENTER + CLEAR + "28" + ENTER + ENTER + ENTER + "n" + ENTER * 2
    _, _, _, cfg, same = _session(keys, gpx=HILLY, flags={("ride", "breaks"): [[95.0, 45.0]]})
    assert cfg["ride"]["breaks"] == [[95, 45]]  # offered as "95:45", and Enter keeps it
    assert "--break 95:45" in same


def test_flags_given_with_i_are_the_defaults_and_stay_in_the_command() -> None:
    keys = ENTER * 8 + "n" + ENTER + ENTER
    _, _, _, cfg, same = _session(keys, gpx=HILLY, flags={("stops", "gap_m"): 800})
    assert cfg["stops"]["gap_m"] == 800
    assert "--gap 800" in same


def test_i_needs_a_terminal() -> None:
    result = CliRunner().invoke(app, ["-i", str(HILLY)])
    assert result.exit_code == 2
    assert "terminal" in result.output


def test_without_a_gpx_or_i_it_says_what_is_missing() -> None:
    result = CliRunner().invoke(app, [])
    assert result.exit_code == 2
    assert "use -i" in result.output
