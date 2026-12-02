import json
import tempfile
from pathlib import Path

import build_static
from build_static import sanity_check


ALL_LINES = {"S-C": {}, "E-W": {}, "O-W": {}, "HUIA": {}}


def test_good_feed():
    assert sanity_check(ALL_LINES, {str(i): {} for i in range(102)}) == []


def test_collapsed_feed():
    problems = sanity_check({"HUIA": {}}, {str(i): {} for i in range(9)})
    assert problems
    text = " ".join(problems)
    assert "S-C" in text
    assert "E-W" in text
    assert "O-W" in text
    assert "9" in text


def test_one_stop_below_minimum():
    problems = sanity_check(ALL_LINES, {str(i): {} for i in range(79)})
    assert len(problems) == 1
    assert "79" in problems[0]


def test_minimum_stop_count():
    assert sanity_check(ALL_LINES, {str(i): {} for i in range(80)}) == []


def test_missing_one_line():
    problems = sanity_check({"S-C": {}, "E-W": {}, "HUIA": {}},
                            {str(i): {} for i in range(80)})
    assert len(problems) == 1
    assert "O-W" in problems[0]


def test_keep_last_good_valid():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fallback = root / "fallback"
        fallback.mkdir()
        output = root / "output"
        web_dir = root / "web"
        web_dir.mkdir()
        routes = {line: {} for line in ("S-C", "E-W", "O-W")}
        stops = {str(i): {} for i in range(80)}
        web = {"routes": routes, "stops": stops}
        server = {"routes": routes, "stops": stops, "padding": "x" * 1_100_000}
        (fallback / "rail_geo.json").write_text(json.dumps(server))
        (fallback / "rail_geo.web.json").write_text(json.dumps(web))
        old_root, old_out = build_static.ROOT, build_static.OUT
        try:
            build_static.ROOT, build_static.OUT = root, output
            build_static.os.environ["GEO_LASTGOOD_DIR"] = str(fallback)
            assert build_static.keep_last_good(["bad feed"], "v-test") is True
            assert json.loads((output / "rail_geo.json").read_text()) == server
            assert json.loads((web_dir / "rail_geo.json").read_text()) == web
            assert json.loads((output / "geo_fallback.json").read_text())["fallback"] is True
        finally:
            build_static.ROOT, build_static.OUT = old_root, old_out
            build_static.os.environ.pop("GEO_LASTGOOD_DIR", None)


def test_keep_last_good_missing_dir():
    with tempfile.TemporaryDirectory() as td:
        old_root, old_out = build_static.ROOT, build_static.OUT
        try:
            build_static.ROOT, build_static.OUT = Path(td), Path(td) / "output"
            build_static.os.environ["GEO_LASTGOOD_DIR"] = str(Path(td) / "missing")
            assert build_static.keep_last_good(["bad feed"], "v-test") is False
        finally:
            build_static.ROOT, build_static.OUT = old_root, old_out
            build_static.os.environ.pop("GEO_LASTGOOD_DIR", None)


def test_keep_last_good_collapsed_fallback():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        fallback = root / "fallback"
        fallback.mkdir()
        (fallback / "rail_geo.json").write_text(json.dumps({"padding": "x" * 1_100_000}))
        (fallback / "rail_geo.web.json").write_text(json.dumps({
            "routes": {"HUIA": {}}, "stops": {str(i): {} for i in range(9)}}))
        old_root, old_out = build_static.ROOT, build_static.OUT
        try:
            build_static.ROOT, build_static.OUT = root, root / "output"
            build_static.os.environ["GEO_LASTGOOD_DIR"] = str(fallback)
            assert build_static.keep_last_good(["bad feed"], "v-test") is False
        finally:
            build_static.ROOT, build_static.OUT = old_root, old_out
            build_static.os.environ.pop("GEO_LASTGOOD_DIR", None)


if __name__ == "__main__":
    for test in (test_good_feed, test_collapsed_feed, test_one_stop_below_minimum,
                 test_minimum_stop_count, test_missing_one_line,
                 test_keep_last_good_valid, test_keep_last_good_missing_dir,
                 test_keep_last_good_collapsed_fallback):
        test()
    print("GTFS sanity tests passed")
