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


if __name__ == "__main__":
    for test in (test_good_feed, test_collapsed_feed, test_one_stop_below_minimum,
                 test_minimum_stop_count, test_missing_one_line):
        test()
    print("GTFS sanity tests passed")
