"""Offline unit tests (no network). Run with: python -m pytest"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import eurostat as m  # noqa: E402


# A tiny synthetic JSON-stat payload: 2 geos x 2 years, two observations.
#   flat 0 -> (DE, 2020) = 10 ;  flat 3 -> (FR, 2021) = 40
PAYLOAD = {
    "id": ["geo", "time"],
    "size": [2, 2],
    "dimension": {
        "geo": {"label": "Geo", "category": {
            "index": {"DE": 0, "FR": 1},
            "label": {"DE": "Germany", "FR": "France"}}},
        "time": {"label": "Time", "category": {
            "index": {"2020": 0, "2021": 1},
            "label": {"2020": "2020", "2021": "2021"}}},
    },
    "value": {"0": 10, "3": 40},
    "status": {"3": "p"},
}


def test_unravel_decodes_dimensions():
    rows = list(m._tidy(PAYLOAD, include_labels=True))
    assert len(rows) == 2
    by = {(r["geo"], r["time"]): r for r in rows}
    assert by[("DE", "2020")]["value"] == 10
    assert by[("DE", "2020")]["geo_label"] == "Germany"
    assert by[("FR", "2021")]["value"] == 40
    assert by[("FR", "2021")]["flag"] == "p"       # status flag attached


def test_include_labels_false():
    rows = list(m._tidy(PAYLOAD, include_labels=False))
    assert "geo_label" not in rows[0]
    assert set(rows[0]) >= {"geo", "time", "value"}


def test_client_base_and_session():
    es = m.Eurostat()
    assert es.base.endswith("/data")
    assert "eurostat-client" in m.build_session().headers["User-Agent"]
