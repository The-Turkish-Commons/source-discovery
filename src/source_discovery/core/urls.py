"""URL normalisation and host utilities.

Canonical URLs are used as identities of sources, so normalisation has to be
stable: lower-case scheme and host, IDNA (punycode) hosts, no default ports, no
user information, RFC 3986 dot-segment removal, normalised percent-encoding, no
fragment and (optionally) no tracking parameters.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import string
from collections.abc import Iterable
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import idna

__all__ = [
    "DEFAULT_MULTI_LABEL_SUFFIXES",
    "equivalent_uris",
    "host_matches",
    "host_of",
    "ip_is_public",
    "is_http_url",
    "is_ip_address",
    "normalize_url",
    "origin_of",
    "path_and_query",
    "registrable_domain",
    "resolve_href",
    "site_root",
    "source_id_for",
    "tld_of",
]

_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_PCT = re.compile(r"%([0-9A-Fa-f]{2})")
_PATH_SAFE = "/:@!$&'()*+,;=-._~"
_QUERY_SAFE = "/?:@!$&'()*+,;=-._~"
_DEFAULT_PORTS = {"http": 80, "https": 443}

TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "_ga",
        "_gl",
        "_hsenc",
        "_hsmi",
        "mkt_tok",
        "oly_anon_id",
        "oly_enc_id",
        "vero_id",
        "spm",
        "ref_src",
    }
)

#: Second-level suffixes under which registrations happen (subset of the Public
#: Suffix List). Profiles can extend this list through ``data.public_suffixes``.
DEFAULT_MULTI_LABEL_SUFFIXES = frozenset(
    [
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "ltd.uk",
        "plc.uk",
        "me.uk",
        "net.uk",
        "nhs.uk",
        "police.uk",
        "sch.uk",
        "com.tr",
        "org.tr",
        "net.tr",
        "edu.tr",
        "gov.tr",
        "mil.tr",
        "k12.tr",
        "bel.tr",
        "pol.tr",
        "av.tr",
        "dr.tr",
        "gen.tr",
        "web.tr",
        "info.tr",
        "biz.tr",
        "name.tr",
        "tv.tr",
        "tsk.tr",
        "kep.tr",
        "bbs.tr",
        "tel.tr",
        "nc.tr",
        "gov.nc.tr",
        "com.au",
        "net.au",
        "org.au",
        "edu.au",
        "gov.au",
        "asn.au",
        "id.au",
        "co.jp",
        "ac.jp",
        "go.jp",
        "or.jp",
        "ne.jp",
        "gr.jp",
        "ed.jp",
        "lg.jp",
        "com.br",
        "org.br",
        "gov.br",
        "edu.br",
        "net.br",
        "co.in",
        "ac.in",
        "gov.in",
        "org.in",
        "net.in",
        "edu.in",
        "res.in",
        "nic.in",
        "co.za",
        "org.za",
        "gov.za",
        "ac.za",
        "edu.za",
        "co.nz",
        "org.nz",
        "govt.nz",
        "ac.nz",
        "net.nz",
        "school.nz",
        "co.kr",
        "or.kr",
        "go.kr",
        "ac.kr",
        "re.kr",
        "ne.kr",
        "com.cn",
        "net.cn",
        "org.cn",
        "gov.cn",
        "edu.cn",
        "ac.cn",
        "com.az",
        "gov.az",
        "edu.az",
        "org.az",
        "net.az",
        "com.mx",
        "gob.mx",
        "edu.mx",
        "org.mx",
        "com.ar",
        "gob.ar",
        "edu.ar",
        "org.ar",
        "co.il",
        "ac.il",
        "gov.il",
        "org.il",
        "com.sg",
        "gov.sg",
        "edu.sg",
        "org.sg",
        "com.hk",
        "gov.hk",
        "edu.hk",
        "org.hk",
        "com.tw",
        "gov.tw",
        "edu.tw",
        "org.tw",
        "co.id",
        "go.id",
        "ac.id",
        "or.id",
        "com.my",
        "gov.my",
        "edu.my",
        "org.my",
        "com.pk",
        "gov.pk",
        "edu.pk",
        "org.pk",
        "com.eg",
        "gov.eg",
        "edu.eg",
        "com.sa",
        "gov.sa",
        "edu.sa",
        "ac.ir",
        "gov.ir",
        "co.ir",
        "gv.at",
        "ac.at",
        "co.at",
        "or.at",
        "gouv.fr",
        "com.ua",
        "gov.ua",
        "edu.ua",
        "org.ua",
        "com.pl",
        "gov.pl",
        "edu.pl",
        "org.pl",
        "gov.gr",
        "edu.gr",
        "com.cy",
        "gov.cy",
        "ac.cy",
        "com.es",
        "gob.es",
        "edu.es",
        "org.es",
        "com.pt",
        "gov.pt",
        "edu.pt",
        "org.pt",
        "github.io",
        "gitlab.io",
        "blogspot.com",
        "wordpress.com",
        "netlify.app",
        "pages.dev",
        "herokuapp.com",
        "appspot.com",
        "readthedocs.io",
        "wixsite.com",
        "weebly.com",
    ]
)


def _fix_percent(component: str) -> str:
    """Decode escaped unreserved characters and upper-case remaining escapes."""

    def repl(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else "%" + match.group(1).upper()

    return _PCT.sub(repl, component)


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4."""
    output: list[str] = []
    while path:
        if path.startswith("../"):
            path = path[3:]
        elif path.startswith("./"):
            path = path[2:]
        elif path.startswith("/./"):
            path = "/" + path[3:]
        elif path == "/.":
            path = "/"
        elif path.startswith("/../"):
            path = "/" + path[4:]
            if output:
                output.pop()
        elif path == "/..":
            path = "/"
            if output:
                output.pop()
        elif path in (".", ".."):
            path = ""
        else:
            start = 1 if path.startswith("/") else 0
            idx = path.find("/", start)
            if idx == -1:
                output.append(path)
                path = ""
            else:
                output.append(path[:idx])
                path = path[idx:]
    return "".join(output)


def _split_netloc(netloc: str) -> tuple[str, str | None]:
    """Return (raw host, port string) from a netloc, dropping user information."""
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1:
            raise ValueError("invalid IPv6 literal")
        host = netloc[: end + 1]
        rest = netloc[end + 1 :]
        port = rest[1:] if rest.startswith(":") else None
        return host, port or None
    if ":" in netloc:
        host, port = netloc.rsplit(":", 1)
        return host, port or None
    return netloc, None


def _encode_host(raw_host: str) -> str:
    host = raw_host.strip().rstrip(".")
    if not host:
        raise ValueError("empty host")
    if host.startswith("["):
        return host.lower()
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if host.isascii():
        host = host.lower()
        if not re.fullmatch(r"[a-z0-9_.\-]+", host):
            raise ValueError(f"invalid host: {raw_host!r}")
        return host
    try:
        return idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError as exc:  # pragma: no cover - depends on idna data
        raise ValueError(f"invalid internationalised host: {raw_host!r}") from exc


# A scheme without "//" ("mailto:", "javascript:"); "host:8080" is a port, not a scheme.
_SCHEME_PREFIX = re.compile(r"^([a-z][a-z0-9+.-]*):(?![0-9])", re.IGNORECASE)


def normalize_url(
    url: str,
    *,
    keep_fragment: bool = False,
    strip_tracking: bool = True,
    default_scheme: str | None = None,
) -> str:
    """Return the canonical form of an HTTP(S) URL.

    Raises :class:`ValueError` for anything that is not an absolute HTTP(S) URL.
    """
    text = url.strip()
    if default_scheme and "://" not in text:
        other = _SCHEME_PREFIX.match(text)
        if other:  # mailto:…, javascript:…, urn:…, http:example.org — not a host name
            raise ValueError(f"unsupported URL scheme {other.group(1)!r} in {url!r}")
        text = f"{default_scheme}://{text.lstrip('/')}"
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise ValueError(f"unsupported URL scheme in {url!r}")
    raw_host, port_text = _split_netloc(parts.netloc)
    host = _encode_host(raw_host)
    port: int | None = None
    if port_text:
        if not port_text.isdigit():
            raise ValueError(f"invalid port in {url!r}")
        port = int(port_text)
        if not 0 < port < 65536:
            raise ValueError(f"invalid port in {url!r}")
        if port == _DEFAULT_PORTS[scheme]:
            port = None
    netloc = host if port is None else f"{host}:{port}"

    path = _fix_percent(parts.path or "/")
    path = quote(path, safe=_PATH_SAFE + "%")
    path = _remove_dot_segments(path) or "/"
    if not path.startswith("/"):
        path = "/" + path

    query = parts.query
    if query:
        if strip_tracking:
            pairs = parse_qsl(query, keep_blank_values=True)
            kept = [(k, v) for k, v in pairs if not (k.lower().startswith("utm_") or k.lower() in TRACKING_PARAMS)]
            if len(kept) != len(pairs):
                query = urlencode(kept, doseq=False, quote_via=quote, safe=_QUERY_SAFE)
        query = quote(_fix_percent(query), safe=_QUERY_SAFE + "%")

    fragment = parts.fragment if keep_fragment else ""
    return urlunsplit((scheme, netloc, path, query, fragment))


def is_http_url(value: str) -> bool:
    """Return True if *value* is an absolute HTTP(S) URL that can be normalised."""
    try:
        normalize_url(value)
    except ValueError:
        return False
    return True


def host_of(url: str) -> str:
    """Return the normalised host of *url* (punycode for IDNs)."""
    raw_host, _ = _split_netloc(urlsplit(url.strip()).netloc)
    return _encode_host(raw_host)


def origin_of(url: str) -> str:
    """Return ``scheme://host[:port]`` of *url*."""
    canonical = urlsplit(normalize_url(url))
    return f"{canonical.scheme}://{canonical.netloc}"


def site_root(url: str) -> str:
    """Return the root URL (``scheme://host[:port]/``) of *url*."""
    return origin_of(url) + "/"


def path_and_query(url: str) -> str:
    """Return the path and query of a URL, as used for robots.txt matching."""
    parts = urlsplit(url)
    path = parts.path or "/"
    return f"{path}?{parts.query}" if parts.query else path


_SKIP_SCHEMES = ("javascript:", "mailto:", "tel:", "data:", "ftp:", "file:", "about:", "sms:")


def resolve_href(base: str, href: str | None) -> str | None:
    """Resolve a link found on *base* to a canonical absolute URL, or ``None``."""
    if not href:
        return None
    href = href.strip()
    if not href or href.startswith("#") or href.lower().startswith(_SKIP_SCHEMES):
        return None
    try:
        return normalize_url(urljoin(base, href))
    except ValueError:
        return None


def tld_of(host: str) -> str:
    """Return the last label of *host* (the top-level domain)."""
    host = host.rstrip(".").lower()
    return host.rsplit(".", 1)[-1] if "." in host else host


def is_ip_address(host: str) -> bool:
    """Return True if *host* is an IPv4/IPv6 literal (brackets allowed)."""
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def ip_is_public(address: str) -> bool:
    """Return True if *address* is a globally routable unicast address."""
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def registrable_domain(host: str, suffixes: Iterable[str] = DEFAULT_MULTI_LABEL_SUFFIXES) -> str:
    """Approximate the registrable domain ("eTLD+1") of *host*.

    Uses a compact list of multi-label public suffixes. IP addresses are returned
    unchanged.
    """
    host = host.rstrip(".").lower()
    if is_ip_address(host):
        return host
    labels = host.split(".")
    suffix_set = suffixes if isinstance(suffixes, (set, frozenset)) else frozenset(suffixes)
    for size in (3, 2):  # longest suffix first, e.g. gov.nc.tr before nc.tr
        if len(labels) > size and ".".join(labels[-size:]) in suffix_set:
            return ".".join(labels[-(size + 1) :])
    if len(labels) <= 2 or ".".join(labels[-2:]) in suffix_set:
        return host
    return ".".join(labels[-2:])


def host_matches(host: str, pattern: str) -> bool:
    """Match *host* against a suffix pattern.

    ``".gov.tr"``, ``"gov.tr"`` and ``"*.gov.tr"`` all match ``gov.tr`` itself and any
    sub-domain of it; ``"=example.org"`` matches only the exact host.
    """
    host = host.rstrip(".").lower()
    pattern = pattern.strip().lower()
    if not pattern:
        return False
    if pattern.startswith("="):
        return host == pattern[1:]
    pattern = pattern.removeprefix("*").lstrip(".")
    return host == pattern or host.endswith("." + pattern)


def equivalent_uris(uri: str) -> list[str]:
    """Other spellings of the canonical *uri* that name the same source.

    These are the URI under the other scheme (``http``/``https``) and, for a site root, the
    host with or without ``www.``. An official website is often listed as ``http://`` in one
    place and as ``https://www.`` in another.
    """
    scheme, separator, rest = uri.partition("://")
    if not separator or scheme not in _DEFAULT_PORTS:
        return []
    other = "http" if scheme == "https" else "https"
    variants = [f"{other}://{rest}"]
    host, _, tail = rest.partition("/")
    if not tail and "." in host and not host.startswith("["):  # a site root with a host name
        twin = host.removeprefix("www.") if host.startswith("www.") else f"www.{host}"
        variants += [f"{scheme}://{twin}/", f"{other}://{twin}/"]
    return variants


def source_id_for(uri: str) -> str:
    """Stable identifier for a canonical source URI."""
    return hashlib.sha256(uri.encode("utf-8")).hexdigest()[:20]
