"""Forward capture against saved NSE responses. No network, no database."""
import datetime as dt
import json
from pathlib import Path

import pytest

from prism_scrape import nse_forward
from prism_scrape.nse_forward import ANNOUNCEMENTS_URL, OUTPUT_FILE, Universe, capture, read_cursor

FIXTURES = Path(__file__).parent / "fixtures" / "nse"
UNTIL = dt.date(2027, 1, 5)


@pytest.fixture
def universe():
    return Universe.from_csv(FIXTURES / "universe.csv")


@pytest.fixture
def fetch():
    payload = json.loads((FIXTURES / "announcements.json").read_text())
    calls = []

    def _fetch(url, params):
        calls.append((url, params))
        return payload

    _fetch.calls = calls
    return _fetch


def _records(out):
    return [json.loads(line) for line in (out / OUTPUT_FILE).read_text().splitlines()]


def test_universe_keeps_main_board_only(universe):
    assert len(universe) == 2
    assert universe.current_isin("INE000S01011") is None
    assert universe.current_isin("INE000B01014") == "INE000B01022"


def test_default_cursor_is_snapshot_date(universe, fetch, tmp_path):
    stats = capture(universe, tmp_path, until=UNTIL, fetch_json=fetch)
    url, params = fetch.calls[0]
    assert url == ANNOUNCEMENTS_URL
    assert params["from_date"] == "01-01-2027" and params["to_date"] == "05-01-2027"
    assert stats["before_cursor"] == 1
    assert read_cursor(tmp_path) == UNTIL


def test_duplicate_filing_refused_within_and_across_runs(universe, fetch, tmp_path):
    first = capture(universe, tmp_path, until=UNTIL, fetch_json=fetch)
    assert first["written"] == 2 and first["duplicates"] == 1
    # a rerun over the same window refuses everything already on disk
    again = capture(universe, tmp_path, since=nse_forward.SNAPSHOT_DATE, until=UNTIL, fetch_json=fetch)
    assert again["written"] == 0 and again["duplicates"] == 3
    keys = [r["key"] for r in _records(tmp_path)]
    assert len(keys) == len(set(keys)) == 2


def test_old_isin_maps_to_current_isin(universe, fetch, tmp_path):
    capture(universe, tmp_path, until=UNTIL, fetch_json=fetch)
    beta = next(r for r in _records(tmp_path) if r["symbol"] == "BETA")
    assert beta["isin"] == "INE000B01022"
    assert beta["filed_isin"] == "INE000B01014"
    assert beta["key"] == "INE000B01022:100002"


def test_non_main_board_filtered_out(universe, fetch, tmp_path):
    stats = capture(universe, tmp_path, until=UNTIL, fetch_json=fetch)
    assert stats["not_main_board"] == 1
    assert all(r["symbol"] != "SMEONE" for r in _records(tmp_path))


def test_nothing_fetched_when_window_is_empty(universe, fetch, tmp_path):
    stats = capture(universe, tmp_path, until=nse_forward.SNAPSHOT_DATE, fetch_json=fetch)
    assert stats["written"] == 0 and fetch.calls == []
