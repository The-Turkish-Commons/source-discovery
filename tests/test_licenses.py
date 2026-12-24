from __future__ import annotations

import pytest

from source_discovery.core.knowledge import KnowledgeBase


@pytest.fixture(scope="module")
def kb():  # type: ignore[no-untyped-def]
    return KnowledgeBase.builtin().licenses


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("CC BY-SA 4.0", "CC-BY-SA-4.0"),
        ("https://creativecommons.org/licenses/by-nc/4.0/deed.tr", "CC-BY-NC-4.0"),
        ("cc-by-4.0", "CC-BY-4.0"),
        ("CC0", "CC0-1.0"),
        ("odbl", "ODbL-1.0"),
        ("http://creativecommons.org/licenses/by/3.0/tr/", "CC-BY-3.0"),
        ("Creative Commons Atıf-GayriTicari 4.0 Uluslararası", "CC-BY-NC-4.0"),
        ("MIT", "MIT"),
        ("other-pd", "LicenseRef-Public-Domain"),
        ({"id": "cc-by-sa-4.0"}, "CC-BY-SA-4.0"),
        ({"url": "https://opendatacommons.org/licenses/odbl/1-0/"}, "ODbL-1.0"),
        ("https://creativecommons.org/publicdomain/zero/1.0/", "CC0-1.0"),
    ],
)
def test_resolve(kb, value, expected) -> None:  # type: ignore[no-untyped-def]
    definition = kb.resolve(value)
    assert definition is not None, value
    assert definition.id == expected


def test_unknown_values(kb) -> None:  # type: ignore[no-untyped-def]
    assert kb.resolve("my very own terms") is None
    assert kb.resolve("") is None
    assert kb.resolve(None) is None


def test_match_text_multilingual(kb) -> None:  # type: ignore[no-untyped-def]
    text = (
        "Bu eser Creative Commons Atıf-AynıLisanslaPaylaş 4.0 Uluslararası Lisansı ile lisanslanmıştır. "
        "Tüm hakları saklıdır. Content under CC BY-NC-ND 3.0."
    )
    ids = [m.license.id for m in kb.match_text(text)]
    assert "CC-BY-SA-4.0" in ids
    assert "LicenseRef-All-Rights-Reserved" in ids
    assert "CC-BY-NC-ND-3.0" in ids


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Creative Commons Atif-GayriTicari-Turetilemez 4.0 Uluslararasi Lisansi", "CC-BY-NC-ND-4.0"),
        ("creative commons atıf aynı lisansla paylaş 4.0", "CC-BY-SA-4.0"),
        ("CREATIVE COMMONS ATIF 4.0 ULUSLARARASI", "CC-BY-4.0"),
        ("Tum haklari saklidir.", "LicenseRef-All-Rights-Reserved"),
        ("© 2026 Belediye. TÜM HAKLARI SAKLIDIR.", "LicenseRef-All-Rights-Reserved"),
        ("Bütün hakkı saklıdır", "LicenseRef-All-Rights-Reserved"),
        ("Creative Commons Paternite - Pas d'Utilisation Commerciale 4.0", "CC-BY-NC-4.0"),
    ],
)
def test_match_text_without_diacritics(kb, text, expected) -> None:  # type: ignore[no-untyped-def]
    assert [m.license.id for m in kb.match_text(text)] == [expected]


def test_attributes_and_openness(kb) -> None:  # type: ignore[no-untyped-def]
    by = kb.get("CC-BY-4.0")
    nc = kb.get("CC-BY-NC-4.0")
    assert by.attributes["open_definition"] is True
    assert nc.attributes["commercial_use"] is False
    assert kb.openness(by) == 1.0
    assert kb.openness(nc) < 0.5
    assert kb.openness(None) == 0.0
