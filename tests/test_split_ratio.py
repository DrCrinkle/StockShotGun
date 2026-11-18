"""The one ratio reader (`rsa_domain.ratio`), used by the sweep, the ledger,
the Nasdaq and FINRA sources and the chat-recap parser."""

from __future__ import annotations

import pytest

from rsa_domain.ratio import SplitRatio, canonical_ratio, find_ratio, parse_ratio


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1:25", SplitRatio(1, 25)),
        ("3:1", SplitRatio(3, 1)),
        (" 1:25 ", SplitRatio(1, 25)),
        ("1 : 20", SplitRatio(1, 20)),  # how the Nasdaq calendar writes it
        ("1:2.5", SplitRatio(2, 5)),  # FINRA publishes decimal terms
        ("1:100000", SplitRatio(1, 100000)),
    ],
)
def test_parse_reads_every_written_form(text, expected):
    assert parse_ratio(text) == expected


@pytest.mark.parametrize(
    "text", ["abc", "1:", "", "0:25", "1:0", "5%", "10/15", "1x25", "1:25 merger", None]
)
def test_parse_rejects_what_is_not_a_ratio(text):
    with pytest.raises(ValueError):
        parse_ratio(text)


def test_canonical_text_is_lowest_whole_terms():
    assert str(parse_ratio("1 : 20")) == "1:20"
    assert str(parse_ratio("1:2.5")) == "2:5"


def test_reverse_means_fewer_shares_after():
    assert parse_ratio("1:25").is_reverse
    assert not parse_ratio("3:1").is_reverse
    assert not parse_ratio("1:1").is_reverse


def test_post_split_qty_rounds_a_fraction_up():
    assert parse_ratio("1:25").post_split_qty(1) == 1
    assert parse_ratio("1:25").post_split_qty(3) == 1
    assert parse_ratio("1:25").post_split_qty(51) == 3
    with pytest.raises(ValueError):
        parse_ratio("1:25").post_split_qty(-1)


def test_find_ratio_reads_a_ratio_inside_notes():
    assert find_ratio("1:100 merger") == (SplitRatio(1, 100), "1:100")
    assert find_ratio("OTC") is None
    assert find_ratio("delayed to 10/15") is None
    assert find_ratio("0:5 then 1:5") == (SplitRatio(1, 5), "1:5")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1:20", "1:20"),
        ("1 : 20", "1:20"),
        ("2:40", "1:20"),  # the same split by parse_ratio's reading
        ("1:2.5", "2:5"),
        ("", None),
        ("   ", None),
        (None, None),
        (" TBD ", "TBD"),  # not a ratio: kept, so an old row still equals itself
    ],
)
def test_canonical_ratio_is_one_spelling_per_split(text, expected):
    assert canonical_ratio(text) == expected
