from __future__ import annotations

import pytest

from source_discovery.http.robots import RobotsFile, parse_robots

ROBOTS = """
# comment
User-agent: *
Disallow: /private/
Allow: /private/public$
Crawl-delay: 2
Content-Usage: train-ai=n
Content-Usage: /blog/ train-ai=y, search=y
Content-Signal: search=yes, ai-train=no

User-agent: GPTBot
User-agent: CCBot
Disallow: /

User-agent: __usage_ai-training
Disallow: /

Sitemap: https://example.org/sitemap.xml
License: https://example.org/license.xml
"""


@pytest.fixture(scope="module")
def robots() -> RobotsFile:
    return parse_robots(ROBOTS, url="https://example.org/robots.txt")


def test_longest_match_and_allow_precedence(robots: RobotsFile) -> None:
    assert not robots.is_allowed("SourceDiscoveryBot", "/private/x")
    assert robots.is_allowed("SourceDiscoveryBot", "/private/public")
    assert not robots.is_allowed("SourceDiscoveryBot", "/private/public/more")
    assert robots.is_allowed("SourceDiscoveryBot", "https://example.org/blog/post")


def test_explicit_groups_and_product_tokens(robots: RobotsFile) -> None:
    decision = robots.decide("GPTBot/1.1 (+https://openai.com/gptbot)", "/")
    assert not decision.allowed
    assert decision.explicit
    assert not robots.is_allowed("ccbot", "/anything")


def test_policy_tokens_never_fall_back_to_wildcard() -> None:
    robots = parse_robots("User-agent: *\nDisallow: /\n")
    assert not robots.has_group_for("__usage_ai-training")
    groups, _, _ = robots.groups_for("__usage_ai-training")
    assert groups == []


def test_robots_txt_itself_is_allowed(robots: RobotsFile) -> None:
    assert robots.is_allowed("GPTBot", "/robots.txt")


def test_extensions(robots: RobotsFile) -> None:
    assert robots.crawl_delay("SourceDiscoveryBot") == 2.0
    assert robots.sitemaps == ["https://example.org/sitemap.xml"]
    assert robots.licenses == ["https://example.org/license.xml"]
    usage, _ = robots.content_usage("SourceDiscoveryBot", "/blog/post")
    assert usage == {"train-ai": "allow", "search": "allow"}
    usage, _ = robots.content_usage("SourceDiscoveryBot", "/other")
    assert usage == {"train-ai": "disallow"}
    signals, _ = robots.content_signals("SourceDiscoveryBot", "/")
    assert signals.get("ai-train") == "disallow"
    assert signals.get("search") == "allow"


def test_wildcards_and_end_anchor() -> None:
    robots = parse_robots("User-agent: *\nDisallow: /*.pdf$\nDisallow: /tmp*/cache\n")
    assert not robots.is_allowed("bot", "/files/a.pdf")
    assert robots.is_allowed("bot", "/files/a.pdf?download=1")
    assert not robots.is_allowed("bot", "/tmp123/cache/x")
    assert robots.is_allowed("bot", "/files/a.html")


def test_percent_encoding_is_normalised() -> None:
    robots = parse_robots("User-agent: *\nDisallow: /%7Ejoe/\n")
    assert not robots.is_allowed("bot", "/~joe/index.html")


def test_empty_disallow_allows_everything() -> None:
    robots = parse_robots("User-agent: *\nDisallow:\n")
    assert robots.is_allowed("bot", "/anything")


def test_typos_and_case_are_tolerated() -> None:
    robots = parse_robots("user-agent: *\nDISALLOW: /x\nuseragent: Foo\ndissallow: /\n")
    assert not robots.is_allowed("bot", "/x/y")
    assert not robots.is_allowed("Foo", "/")


def test_modes() -> None:
    assert RobotsFile.allow_all(404).is_allowed("bot", "/x")
    assert not RobotsFile.disallow_all(503).is_allowed("bot", "/x")


def test_size_limit_does_not_crash() -> None:
    content = "User-agent: *\n" + "Disallow: /a\n" * 100_000
    robots = parse_robots(content)
    assert not robots.is_allowed("bot", "/a")
