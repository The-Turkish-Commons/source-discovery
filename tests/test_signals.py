from __future__ import annotations

import pytest

from source_discovery.http.signals import (
    combine_preferences,
    parse_aipref,
    parse_content_signal,
    parse_robots_directives,
    parse_tdm_reservation,
    parse_x_robots_tag,
)
from source_discovery.http.structured_fields import (
    StructuredFieldError,
    Token,
    parse_dictionary,
    parse_item,
    parse_list,
)


class TestStructuredFields:
    def test_dictionary(self) -> None:
        parsed = parse_dictionary('a=1, b="two", c=?0, d, e=tok;p=1, f=(1 2)')
        assert parsed["a"].value == 1
        assert parsed["b"].value == "two"
        assert parsed["c"].value is False
        assert parsed["d"].value is True
        assert isinstance(parsed["e"].value, Token)
        assert parsed["e"].params == {"p": 1}

    def test_items_and_lists(self) -> None:
        assert parse_item("12.5").value == 12.5
        assert parse_item(":aGVsbG8=:").value == b"hello"
        assert [i.value for i in parse_list("a, b, c")] == ["a", "b", "c"]

    @pytest.mark.parametrize("value", ["A=1", "a=", 'a="unterminated', "a=1,,b=2", "a=1;"])
    def test_invalid(self, value: str) -> None:
        with pytest.raises(StructuredFieldError):
            parse_dictionary(value)


class TestAipref:
    def test_basic(self) -> None:
        assert parse_aipref("train-ai=n, search=y") == {"train-ai": "disallow", "search": "allow"}

    def test_unknown_labels_and_params_ignored(self) -> None:
        assert parse_aipref("train-ai=n;x=1, future-label=y") == {"train-ai": "disallow"}

    def test_parse_failure_means_no_preference(self) -> None:
        assert parse_aipref("TRAIN-AI=n") == {}
        assert parse_aipref("train-ai=") == {}

    def test_non_token_values_ignored(self) -> None:
        assert parse_aipref('train-ai="n", search=1') == {}

    def test_duplicate_keys_last_wins(self) -> None:
        assert parse_aipref("train-ai=n, train-ai=y") == {"train-ai": "allow"}

    def test_combination_most_restrictive(self) -> None:
        combined = combine_preferences({"train-ai": "allow"}, {"train-ai": "disallow", "search": "allow"})
        assert combined == {"train-ai": "disallow", "search": "allow"}


def test_content_signal() -> None:
    assert parse_content_signal("search=yes, ai-train=no, ai-input=yes") == {
        "search": "allow",
        "ai-train": "disallow",
        "ai-input": "allow",
    }


def test_robots_meta_and_x_robots_tag() -> None:
    assert parse_robots_directives("NoIndex, noAI ,noimageai") == {"noindex", "noai", "noimageai"}
    parsed = parse_x_robots_tag(["noai", "googlebot: noindex, nofollow"])
    assert parsed["*"] == {"noai"}
    assert parsed["googlebot"] == {"noindex", "nofollow"}


@pytest.mark.parametrize(("value", "expected"), [("1", 1), (0, 0), ("0", 0), (True, 1), ("yes", None), (None, None)])
def test_tdm_reservation(value: object, expected: int | None) -> None:
    assert parse_tdm_reservation(value) == expected
