"""Find the copies of a scientific paper that are free to read, and save the first one that is a PDF.

Many papers behind a publisher's paywall also have a copy that anyone may read, in arXiv, in Europe PMC
or in a university repository. This module asks two public indexes where those copies are, tries them in
order and saves the first one that really is a PDF. When none can be saved it says what stopped each
one, so a caller that also has a subscription knows whether it still has to visit the publisher's page.

    from claude_ops import papers
    r = papers.fetch("10.1371/journal.pone.0185809", "/path/to/folder")
    print(r["status"], r["path"])

THE STATUS is one of four words.
  saved         a PDF is in the folder, and `path`, `size`, `sha256`, `address` and `source` describe it
  no_free_copy  both indexes answered, and neither knows a copy that is free to read
  not_reached   a copy exists or an index did not answer, and nothing could be saved. A later try may work
  not_a_doi     the text is not a DOI, an arXiv id or the address of one, and nothing was sent

THE INDEXES are OpenAlex and Europe PMC. Neither needs an account, and nothing about the person who asks is
sent. OpenAlex gives requests without a key a small daily allowance that everybody on the same network shares,
so a key of your own (free from OpenAlex) can be given in the environment variable OPENALEX_API_KEY. An index
that does not answer is listed in `unread` with the reason, and never counted as an index that knows no copy.

ONLY THE FIRST BYTES DECIDE whether an answer is a PDF. A server that refuses a program often answers 200 with
a web page, or calls a web page a PDF, so the status and the content type are reported and never trusted.

A PDF THAT ENDED EARLY is not saved. A file is whole when it is as long as the server said, or when the PDF end
marker closes it. When the server gave no length and the answer simply ends, a marker near the end is enough. A
PDF made for fast web view has a second end marker near its start and also says how long it is, so one that is
shorter than it says is never whole, whatever else speaks for it. One limit is left. A PDF that names no length, from a server that names none, and that was cut
just after an end marker in its middle cannot be told from a whole one.

`tried` has one row for each copy, in the order they were tried, with its `address`, the last HTTP `status`,
`why` it was not saved (None for the one that was) and a `detail` in words. `why` is one of these.
  bot_check           the site wants to check that a person is asking. This module never tries to pass such a check
  sign_in_or_payment  the site wants an account, a subscription or a payment
  not_found           the site has nothing at that address
  not_a_pdf           the answer is something else, or a PDF that ended before its end
  too_large           the file is over the size limit
  timed_out           the copy, or the whole call, was out of time
  refused             any other refusal, a connection that failed, or an address this module does not visit

ADDRESSES come from indexes and from redirects, so each one is checked before it is asked, every redirect
included. Only http and https are used, a name that leads to a loopback, private or link-local address is
refused, and the connection is made to the address that was checked. Proxy settings are not used.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import string
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable, Iterator
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from . import __version__

#: seconds the whole of `fetch` may take, the indexes and every copy included
TOTAL_S = 180.0
#: seconds one copy may take, redirects and reading included
COPY_S = 60.0
#: seconds one index may take
INDEX_S = 20.0
#: seconds one network address gets to accept a connection, so a dead one leaves time for the next
CONNECT_S = 10.0
#: the largest file that is saved, in bytes
MAX_BYTES = 64 * 1024 * 1024
#: redirects followed for one copy
MAX_REDIRECTS = 8
#: the environment variable that may hold an OpenAlex key
KEY_ENV = "OPENALEX_API_KEY"
USER_AGENT = f"claude-ops/{__version__}"

OPENALEX = "https://api.openalex.org/works/doi:"
OPENALEX_FIELDS = "doi,title,publication_year,authorships,open_access,primary_location,best_oa_location,locations"
EUROPE_PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

#: where a copy is, in the order copies are tried. A publisher's own site often refuses programs, so it is last
KINDS = ("arxiv", "europe_pmc", "repository", "other", "publisher")
#: OpenAlex's names for the version of a copy, best first
VERSIONS = ("publishedVersion", "acceptedVersion", "submittedVersion")

#: the command's exit code for each status (1 is a file that could not be written)
EXIT = {"saved": 0, "not_a_doi": 2, "no_free_copy": 3, "not_reached": 4}

_PDF = b"%PDF-"
_END = b"%%EOF"
_END_WITHIN = 4096                  # a PDF's end marker is looked for in this many last bytes
_BLANK = b"\0\t\n\f\r "               # what may follow the end marker that closes a file
_START = 1024                       # a PDF made for fast web view says so, and gives its length, in these first bytes
_FAST_VIEW = re.compile(rb"<<[^<>]*/Linearized\b[^<>]*>>")
_OWN_LENGTH = re.compile(rb"/L\s+(\d+)")
_CHUNK = 64 * 1024
_PAGE_BYTES = 256 * 1024            # how much of a web page is read to learn why it is not a PDF
_INDEX_BYTES = 16 * 1024 * 1024     # the longest answer of an index that is read
_REDIRECTS = {301, 302, 303, 307, 308}
_BROKEN = (OSError, http.client.HTTPException, ValueError)      # what a failed request or read raises


# ── what the text names ────────────────────────────────────────────────────────

_DOI = re.compile(r'10\.\d{4,9}(?:\.\d+)*/[^\s"]+')
_ARCHIVES = ("acc-phys adap-org alg-geom ao-sci astro-ph atom-ph bayes-an chao-dyn chem-ph cmp-lg comp-gas cond-mat cs "
             "dg-ga funct-an gr-qc hep-ex hep-lat hep-ph hep-th math math-ph mtrl-th nlin nucl-ex nucl-th patt-sol "
             "physics plasm-ph q-alg q-bio quant-ph solv-int supr-con").split()
_MONTH = r"\d\d(?:0[1-9]|1[0-2])"
_ARXIV = re.compile(rf"(?:(?P<new>{_MONTH}\.\d{{4,5}})"
                    rf"|(?P<archive>{'|'.join(_ARCHIVES)})(?:\.[a-z]{{2}})?/(?P<old>{_MONTH}\d{{3}}))(?:v\d+)?", re.I)
_SITE = re.compile(r"(?:https?://)?(?P<host>(?:(?:dx|www)\.)?doi\.org|(?:[a-z-]+\.)?arxiv\.org)/(?P<rest>.+)", re.I)
_CLOSERS = {")": "(", "]": "[", "}": "{", ">": "<"}


def _bare(text: str) -> str:
    """The text without the quotes, brackets and punctuation a sentence leaves around an identifier. A closing
    bracket stays when its opening one is inside, because a DOI may hold both."""
    t = text.strip()
    while t:
        if t[0] in "([{<\"'\u201c\u2018":
            t = t[1:].lstrip()
        elif t[-1] in ".,;:!?\"'\u201d\u2019" or (t[-1] in _CLOSERS and t.count(t[-1]) > t.count(_CLOSERS[t[-1]])):
            t = t[:-1].rstrip()
        else:
            break
    return t


def _arxiv_id(text: str) -> "str | None":
    """An arXiv id without its version and its subject class, or None when the text is not one."""
    m = _ARXIV.fullmatch(text)
    if not m:
        return None
    return m["new"] or f"{m['archive'].lower()}/{m['old']}"


def doi_of(text: str) -> "str | None":
    """The DOI a text names, or None. Nothing is sent.

    It takes a bare DOI, `doi:...`, an address at doi.org, an arXiv id, `arXiv:...` and an address at arxiv.org.
    An arXiv id becomes the DOI arXiv gives it (`10.48550/arXiv.<id>`), which names the paper and not one version
    of it. The case is kept as it was written, although DOIs compare without it. The whole text has to be
    the identifier, so a sentence that mentions one is None."""
    t = _bare(text or "")
    site = _SITE.fullmatch(t)
    if site:
        rest = _bare(unquote(re.split(r"[?#]", site["rest"], maxsplit=1)[0])).rstrip("/")
        if site["host"].lower().endswith("arxiv.org"):
            page = re.fullmatch(r"(?:abs|pdf|html|format|src|e-print)/(.+?)(?:\.pdf)?", rest, re.I)
            found = _arxiv_id(page[1]) if page else None
            return f"10.48550/arXiv.{found}" if found else None
        t = rest
    else:
        t = re.sub(r"^(?:doi\s*:?|arxiv\s*:)\s*", "", t, flags=re.I)
        found = _arxiv_id(t)
        if found:
            return f"10.48550/arXiv.{found}"
    if not _DOI.fullmatch(t):
        return None
    own = re.fullmatch(r"10\.48550/arxiv\.(.+)", t, re.I)
    found = _arxiv_id(own[1]) if own else None
    return f"10.48550/arXiv.{found}" if found else t


# ── one request ────────────────────────────────────────────────────────────────

class Unreached(Exception):
    """What was asked did not come. `why` is one of the words of a `tried` row, `detail` says it in a sentence
    and `status` is the last HTTP status seen, or None when there was none."""

    def __init__(self, why: str, detail: str, status: "int | None" = None):
        super().__init__(detail)
        self.why, self.detail, self.status = why, detail, status


@dataclass
class Reply:
    """One HTTP answer, whose body has not been read yet. The names in `headers` are in lower case."""
    status: int
    headers: dict = field(default_factory=dict)
    chunks: Iterable[bytes] = ()
    close: Callable[[], None] = lambda: None


#: what `fetch` and `copies` ask the network through, as `get(address, headers, timeout)`. It makes one GET and
#: follows no redirect, because every address of a redirect is checked first
Get = Callable[[str, dict, float], Reply]


def _public(ip) -> bool:
    """Whether an IP address is one of the public internet. An IPv6 address that carries an IPv4 one inside is
    judged by the one inside, because that is where the connection would arrive."""
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return _public(inner)
        if ip not in ipaddress.ip_network("2000::/3"):
            return False
    return ip.is_global and not ip.is_multicast


def problem(address: str) -> "str | None":
    """Why this module does not visit an address as it is written, or None when it may. Nothing is sent. A name
    is resolved, and the addresses it leads to are checked, only when the connection is made (`request`)."""
    try:
        parts = urlsplit(address)
        parts.port                     # noqa: B018 - a port that is not a number raises here
        host = parts.hostname
    except ValueError as e:
        return f"the address cannot be read ({e})"
    if parts.scheme not in ("http", "https"):
        return f"only http and https addresses are visited, not {parts.scheme or 'one without a scheme'}"
    if not host:
        return "the address names no host"
    if parts.username is not None or parts.password is not None:
        return "the address holds a user name or a password"
    if any(not 32 < ord(c) < 127 for c in address):
        return "the address holds a character that has to be encoded"
    if f".{host}".rstrip(".").endswith(".localhost"):
        return f"{host} is not on the public internet"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    return None if _public(ip) else f"{host} is not on the public internet"


def _addresses(host: str, port: int, timeout: float) -> list:
    """The IP addresses a name leads to, each one checked. One that is not public refuses the name, because a
    name that leads to both kinds is how a public site reaches a private network."""
    got: dict = {}

    def ask() -> None:
        try:
            got["found"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as e:
            got["error"] = e

    worker = threading.Thread(target=ask, daemon=True)      # getaddrinfo takes no time limit of its own
    worker.start()
    worker.join(timeout)
    if "error" in got:
        raise Unreached("refused", f"the name {host} was not found ({got['error']})")
    if "found" not in got:
        raise Unreached("timed_out", f"the name {host} was not resolved in time")
    found = list(dict.fromkeys(info[4][0] for info in got["found"]))
    if not all(_public(ipaddress.ip_address(ip.split("%")[0])) for ip in found):
        raise Unreached("refused", f"{host} leads to an address that is not on the public internet")
    return found


class _Limit:
    """Ends a connection when its time is over. A socket's own timeout starts again with every byte, so a server
    that sends one byte at a time would never reach it."""

    def __init__(self, seconds: float):
        self.over = threading.Event()
        self.sock = None
        self.timer = threading.Timer(max(0.0, seconds), self._end)
        self.timer.daemon = True
        self.timer.start()

    def watch(self, sock) -> None:
        self.sock = sock
        if self.over.is_set():
            self._end()

    def _end(self) -> None:
        self.over.set()
        if self.sock is not None:
            try:                       # the plain socket's method, since an SSLSocket's own one drops the
                socket.socket.shutdown(self.sock, socket.SHUT_RDWR)     # state a read in another thread uses
            except OSError:
                pass


def _connect(found: list, port: int, deadline: float):
    last: Exception = socket.timeout("no time was left to connect")
    for ip in found:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            return socket.create_connection((ip, port), timeout=min(left, CONNECT_S))
        except OSError as e:
            last = e
    raise last


def request(address: str, headers: dict, timeout: float) -> Reply:
    """One GET, given at most `timeout` seconds for everything, the reading of its body included. It connects to
    the very address it checked, so a name cannot lead elsewhere between the check and the connection. It raises
    `Unreached` when there is no answer."""
    deadline = time.monotonic() + timeout
    parts = urlsplit(address)
    host, secure = parts.hostname or "", parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    found = _addresses(host, port, timeout)
    limit = _Limit(deadline - time.monotonic())
    sock = None

    def failed(e: Exception) -> Unreached:
        if limit.over.is_set() or isinstance(e, (socket.timeout, TimeoutError)):
            return Unreached("timed_out", f"{host} did not finish its answer in time")
        return Unreached("refused", f"{host} did not answer ({type(e).__name__}: {e})")

    def close() -> None:
        limit.timer.cancel()
        conn.close()
        if sock is not None:
            sock.close()

    if secure:
        context = ssl.create_default_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, context=context)
    else:
        conn = http.client.HTTPConnection(host, port)
    try:
        sock = _connect(found, port, deadline)
        if secure:
            sock = context.wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
        sock.settimeout(max(0.001, deadline - time.monotonic()))
        limit.watch(sock)
        if secure:
            sock.do_handshake()
        conn.sock = sock
        conn.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""), headers=headers)
        response = conn.getresponse()
        if limit.over.is_set():        # headers cut by the end of the time read like headers that ended
            raise socket.timeout()
    except _BROKEN as e:
        close()
        raise failed(e) from None

    def chunks() -> Iterator[bytes]:
        while True:
            try:
                data = response.read1(_CHUNK)
            except _BROKEN as e:
                raise failed(e) from None
            if limit.over.is_set():    # the end of the time looks like the end of the answer
                raise failed(socket.timeout())
            if not data:
                return
            yield data

    def finish() -> None:
        response.close()
        close()

    return Reply(response.status, {k.lower(): v for k, v in response.getheaders()}, chunks(), finish)


def _tidy(address: str) -> str:
    """An address as it is sent, with every character outside ASCII and every space encoded, and without
    the part after #. It raises ValueError for one that cannot be read."""
    parts = urlsplit(address.strip())
    netloc = parts.netloc if parts.netloc.isascii() else parts.netloc.encode("idna").decode("ascii")
    return urlunsplit((parts.scheme, netloc, quote(parts.path, safe=string.punctuation),
                       quote(parts.query, safe=string.punctuation), ""))


def _origin(address: str) -> tuple:
    parts = urlsplit(address)
    return parts.scheme, parts.hostname, parts.port


def _left(deadline: float, status: "int | None" = None) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise Unreached("timed_out", "no time was left", status)
    return left


def _follow(address: str, headers: dict, deadline: float, get: Get) -> tuple[Reply, str]:
    """The answer at the end of an address's redirects, and the address it came from. Every address on the way is
    held to the same rules as the first, and a key is not sent to another site."""
    asked = {"User-Agent": USER_AGENT, "Accept": "application/pdf, text/html;q=0.5, */*;q=0.1",
             "Accept-Encoding": "identity", "Connection": "close", **headers}
    status = None
    for _ in range(MAX_REDIRECTS + 1):
        try:
            address = _tidy(address)
        except ValueError as e:
            raise Unreached("refused", f"the address cannot be read ({e})", status) from None
        why = problem(address)
        if why:
            raise Unreached("refused", why, status)
        try:
            reply = get(address, dict(asked), _left(deadline, status))
        except Unreached as e:
            e.status = status if e.status is None else e.status
            raise
        except (socket.timeout, TimeoutError) as e:
            raise Unreached("timed_out", str(e) or "no answer in time", status) from None
        except _BROKEN as e:
            raise Unreached("refused", f"no answer ({type(e).__name__}: {e})", status) from None
        onward = reply.headers.get("location")
        if reply.status not in _REDIRECTS or not onward:
            return reply, address
        status = reply.status
        reply.close()
        try:                           # http.client reads a header as latin-1, so this gives back its own bytes
            onward = urljoin(address, quote(onward.strip(), safe=string.punctuation, encoding="latin-1", errors="replace"))
            if _origin(onward) != _origin(address):
                asked.pop("Authorization", None)
        except ValueError as e:
            raise Unreached("refused", f"a redirect to an address that cannot be read ({e})", status) from None
        address = onward
    raise Unreached("refused", f"more than {MAX_REDIRECTS} redirects", status)


def _body(reply: Reply, deadline: float) -> Iterator[bytes]:
    """The body of an answer as it arrives, until the deadline."""
    chunks = iter(reply.chunks)
    while True:
        _left(deadline, reply.status)
        try:
            chunk = next(chunks)
        except StopIteration:
            return
        except (socket.timeout, TimeoutError) as e:
            raise Unreached("timed_out", str(e) or "the answer did not finish in time", reply.status) from None
        except _BROKEN as e:
            raise Unreached("refused", f"the connection ended ({type(e).__name__})", reply.status) from None
        yield chunk


# ── what the indexes know ──────────────────────────────────────────────────────

_PMC = re.compile(r"(?:(?:www\.)?ncbi\.nlm\.nih\.gov/pmc|pmc\.ncbi\.nlm\.nih\.gov|(?:www\.)?europepmc\.org)"
                  r"/articles/(?:PMC)?(\d+)(?:/.*)?", re.I)


def _copy(address: str, source: "str | None", kind: str, version: "str | None", page: bool = False) -> dict:
    """One copy. The page of a paper in arXiv or PubMed Central is replaced by the address of its PDF, so the same
    paper listed by two indexes under different addresses is one copy."""
    address = address.strip()
    try:
        parts = urlsplit(address)
        host = (parts.hostname or "").lower()
    except ValueError:                 # left as it is, and refused when its turn comes
        return {"address": address, "source": source, "kind": kind, "version": version, "page": page}
    paper = doi_of(address) if host == "arxiv.org" or host.endswith(".arxiv.org") else None
    central = _PMC.fullmatch(host + parts.path)
    if paper:
        address, source, kind, page = f"https://arxiv.org/pdf/{paper.split('.', 2)[2]}", "arXiv", "arxiv", False
    elif central:
        address = f"https://europepmc.org/articles/PMC{central[1]}?pdf=render"
        source, kind, page = "Europe PMC", "europe_pmc", False
    return {"address": address, "source": source, "kind": kind, "version": version, "page": page}


def _ask(address: str, headers: dict, deadline: float, get: Get) -> "dict | None":
    """An index's JSON answer, or None when it says it does not know the paper (a 404)."""
    reply, _ = _follow(address, {"Accept": "application/json", **headers}, deadline, get)
    try:
        if reply.status == 404:
            return None
        if reply.status != 200:
            raise Unreached("refused", f"it answered {reply.status}", reply.status)
        data = bytearray()
        for chunk in _body(reply, deadline):
            data += chunk
            if len(data) > _INDEX_BYTES:
                raise Unreached("too_large", f"its answer is over {_INDEX_BYTES} bytes", reply.status)
    finally:
        reply.close()
    try:
        answer = json.loads(bytes(data))
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Unreached("refused", "its answer is not a JSON record", 200)
    return answer


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value) -> list:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _title(value) -> "str | None":
    """A title without the markup and the final full stop some indexes leave in it."""
    if not isinstance(value, str):
        return None
    return " ".join(html.unescape(re.sub(r"</?[A-Za-z][^<>]*>", "", value)).split()).rstrip(".") or None


def _year(value) -> "int | None":
    return int(value) if re.fullmatch(r"\d{4}", str(value)) else None


def _from_openalex(doi: str, key: "str | None", deadline: float, get: Get) -> dict:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        work = _ask(f"{OPENALEX}{quote(doi, safe='/')}?select={OPENALEX_FIELDS}", headers, deadline, get)
    except Unreached as e:
        if key and e.status in (401, 403):
            e.detail += " to a request with the key it was given"
        raise
    if work is None:
        return {}
    # a preprint and its article are one record with one DOI of its own, and the other DOI is on its location
    named = {(doi_of(str(place.get("doi"))) or "").lower() for place in [work, *_dicts(work.get("locations"))]}
    if doi.lower() not in named or not isinstance(work.get("locations"), list):
        raise Unreached("refused", "its answer is not the record of this paper", 200)
    found, landing = [], None
    primary = _dict(work.get("primary_location"))
    for place in [primary, *_dicts(work["locations"])]:
        at = place.get("landing_page_url")
        if landing is None and isinstance(at, str) and _dict(place.get("source")).get("type") not in (None, "repository"):
            landing = at
    for place in [_dict(work.get("best_oa_location")), *_dicts(work["locations"])]:
        pdf, page = place.get("pdf_url"), place.get("landing_page_url")
        if place.get("is_oa") is not True or not isinstance(pdf or page, str):
            continue                   # a paywalled copy may list a PDF address too
        source = _dict(place.get("source"))
        kind = {"repository": "repository", None: "other"}.get(source.get("type"), "publisher")
        found.append(_copy(pdf or page, source.get("display_name"), kind, place.get("version"), page=not pdf))
    access = _dict(work.get("open_access"))
    if access.get("is_oa") is True and isinstance(access.get("oa_url"), str):
        found.append(_copy(access["oa_url"], None, "other", None, page=True))
    first = _dict(next(iter(_dicts(work.get("authorships"))), {}).get("author")).get("display_name")
    names = [n for n in str(first or "").split() if n.strip(".,").lower() not in ("jr", "sr", "ii", "iii", "iv")]
    return {"title": _title(work.get("title")), "year": _year(work.get("publication_year")),
            "author": names[-1] if names else None, "landing": landing, "copies": found}


def _from_europe_pmc(doi: str, deadline: float, get: Get) -> dict:
    query = quote(f'DOI:"{doi}"', safe="")
    answer = _ask(f"{EUROPE_PMC}?format=json&resultType=core&pageSize=5&query={query}", {}, deadline, get)
    hits = _dict(_dict(answer).get("resultList")).get("result")
    if not isinstance(hits, list):
        raise Unreached("refused", "its answer is not a list of papers", 200)
    # the search also finds records that only mention the DOI, such as a correction of the paper
    record = next((r for r in _dicts(hits) if str(r.get("doi")).lower() == doi.lower()), None)
    if record is None:
        return {}
    found = []
    for link in _dicts(_dict(record.get("fullTextUrlList")).get("fullTextUrl")):
        style, code = str(link.get("documentStyle")).lower(), str(link.get("availabilityCode")).upper()
        if style == "pdf" and code != "S" and isinstance(link.get("url"), str):       # S wants a subscription
            found.append(_copy(link["url"], str(link.get("site") or "").replace("_", " ") or None, "other", None))
    first = next(iter(_dicts(_dict(record.get("authorList")).get("author"))), {})
    return {"title": _title(record.get("title")), "year": _year(record.get("pubYear")),
            "author": first.get("lastName"), "landing": None, "copies": found}


def _same(address: str) -> tuple:
    """What two addresses of one file have in common, whichever of http and https they use."""
    try:
        parts = urlsplit(address)
        return (parts.hostname or "").lower(), parts.port, parts.path or "/", parts.query
    except ValueError:
        return (address,)


def _ordered(found: list) -> list:
    """The copies in the order they are tried, each address once. An address known to be a PDF comes before one
    that is only the page of a copy, then `KINDS` decides, then the version."""
    kept: dict = {}
    for copy in found:
        seen = kept.setdefault(_same(copy["address"]), dict(copy))
        if copy["address"].startswith("https:"):
            seen["address"] = copy["address"]
        seen["source"], seen["version"] = seen["source"] or copy["source"], seen["version"] or copy["version"]
        seen["page"] = seen["page"] and copy["page"]
        if seen["kind"] == "other":
            seen["kind"] = copy["kind"]
    return sorted(kept.values(), key=lambda c: (c["page"], KINDS.index(c["kind"]), VERSIONS.index(c["version"])
                                                if c["version"] in VERSIONS else len(VERSIONS)))


def copies(doi: str, *, timeout: float = 2 * INDEX_S, key: "str | None" = None, get: Get = request) -> dict:
    """The free copies of a paper that OpenAlex and Europe PMC know, in the order `fetch` tries them.

    The answer has the `doi`, the `title`, the `year`, the first `author`'s family name, the `landing` address of
    the publisher's page, `copies` and `unread`. Each copy has its `address`, the `source` that holds it, its
    `kind` (one of `KINDS`), its `version` when an index names it, and `page`, which is True when only the page of
    the copy is known and not the PDF itself. `unread` lists each index that did not answer, with `why`
    and `detail`, so an empty `copies` means that no copy is known only while `unread` is empty too.

    `key` is an OpenAlex key, read from OPENALEX_API_KEY when it is not given. It raises ValueError for a text
    that is not a DOI and for a key that could not be sent as one."""
    name = doi_of(doi)
    if name is None:
        raise ValueError(f"{doi!r} is not a DOI or an arXiv id")
    key = (os.environ.get(KEY_ENV, "") if key is None else key).strip()
    if not re.fullmatch(r"[\x21-\x7e]*", key):
        raise ValueError(f"the OpenAlex key (from {KEY_ENV}) holds a character a key cannot hold")
    deadline = time.monotonic() + timeout
    read, unread = [], []
    for index, ask in (("OpenAlex", lambda until: _from_openalex(name, key or None, until, get)),
                       ("Europe PMC", lambda until: _from_europe_pmc(name, until, get))):
        try:
            read.append(ask(min(deadline, time.monotonic() + INDEX_S)))
        except Unreached as e:
            read.append({})
            unread.append({"index": index, "why": e.why, "detail": e.detail})
    openalex, europe = read
    found = [*openalex.get("copies", []), *europe.get("copies", [])]
    if name.startswith("10.48550/arXiv."):
        found.insert(0, _copy(f"https://arxiv.org/pdf/{name.split('.', 2)[2]}", "arXiv", "arxiv", None))
    return {"doi": name, "title": openalex.get("title") or europe.get("title"),
            "year": openalex.get("year") or europe.get("year"),
            # Europe PMC names the family name, where OpenAlex has one name whose last word is taken for it
            "author": europe.get("author") or openalex.get("author"),
            "landing": openalex.get("landing") or f"https://doi.org/{quote(name, safe='/:;()')}",
            "copies": _ordered(found), "unread": unread}


# ── why an answer is not a PDF ─────────────────────────────────────────────────

# a title is matched whole, so the page of a paper called "Are you a robot? A survey" is not a check. The name of
# the site may follow it, as in "Attention Required! | Cloudflare", and then the page has to be a short one too
_CHECK_TITLE = re.compile(
    r"(?:just a moment|one moment, please|attention required|client challenge|human verification|bot verification"
    r"|robot check|(?:performing )?security (?:verification|check)|are you a (?:robot|human)|checking your browser"
    r"|(?:please )?verify(?:ing)? (?:that )?you(?: are|'re) (?:a )?human|pardon our interruption"
    r"|making sure you(?: are|'re) not a bot)\W*(?P<site>[|\u2013\u2014-].*)?", re.I)
_CHECK_TEXT = re.compile(
    r"(?:verify|verifying|confirm|prove) (?:that )?you(?: are|'re) (?:a )?human|are you a robot|you(?: are|'re) not a (?:ro)?bot"
    r"|checking (?:your browser|if the site connection is secure)|review the security of your connection"
    r"|enable javascript and cookies to continue|security verification|client challenge|unusual traffic"
    r"|(?:complete|solve) the captcha", re.I)
_CHECK_LENGTH = 1500                # a check says little else, where a paper's page has menus and an abstract
_SIGN_IN_TITLE = re.compile(r"(?:please )?(?:sign|log)[ -]?in(?: to .*| required)?\s*(?:[|:\u2013\u2014-].*)?", re.I)
_SIGN_IN_PATH = re.compile(r"/(?:login|log-in|signin|sign-in|sso|saml2?)(?:[/.;]|$)", re.I)
_PAYMENT_TEXT = re.compile(
    r"access through your (?:institution|organi[sz]ation)|(?:buy|purchase|rent) (?:this article|article pdf|pdf|access)"
    r"|preview of subscription content|get access to the full version of this article", re.I)


class _Page(HTMLParser):
    """The title and the visible words of a web page."""

    def __init__(self):
        super().__init__()
        self.title: list = []
        self.text: list = []
        self._skipped: "str | None" = None
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if self._skipped is None and tag in ("script", "style", "svg"):
            self._skipped = tag
        elif self._skipped is None:
            self._in_title = tag == "title" and not self.title
            self.text.append(" ")

    def handle_endtag(self, tag):
        if tag == self._skipped:
            self._skipped = None
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title.append(data)
        elif self._skipped is None:
            self.text.append(data)


def _words(page: bytes, content_type: str) -> tuple[str, str]:
    """(title, visible text) of an answer, both empty when it is not a web page."""
    if "html" not in content_type.lower() and not page.lstrip()[:1] == b"<":
        return "", ""
    reader = _Page()
    try:
        reader.feed(page.decode("utf-8", "replace"))
        reader.close()
    except (AssertionError, NotImplementedError, ValueError):       # markup nobody can read, after what was read
        pass
    return tuple(" ".join("".join(t).replace("\u2019", "'").split()) for t in (reader.title, reader.text))


def _checked(headers: dict) -> bool:
    """Whether the answer's own headers say it is a check for a person. Cloudflare and AWS WAF both name one,
    and AWS sends it with a 202 and often with no page at all."""
    return (headers.get("cf-mitigated", "").strip().lower() == "challenge"
            or headers.get("x-amzn-waf-action", "").strip().lower() in ("challenge", "captcha"))


def _why_not(reply: Reply, asked: str, answered: str, page: bytes) -> tuple[str, str]:
    """(why, detail) for an answer that is not a PDF."""
    status, kind = reply.status, reply.headers.get("content-type", "").split(";")[0].strip()
    said = f"{status} from {urlsplit(answered).hostname}"
    if _checked(reply.headers):
        return "bot_check", said
    title, text = _words(page, kind)
    if title:
        said += f', a page called "{title[:80]}"'
    named, short = _CHECK_TITLE.fullmatch(title), len(text) <= _CHECK_LENGTH
    if (named and (short or not named["site"])) or (short and _CHECK_TEXT.search(text)):
        return "bot_check", said
    if status in (404, 410):
        return "not_found", said
    if (status in (401, 402) or _SIGN_IN_TITLE.fullmatch(title) or _PAYMENT_TEXT.search(text)
            or (_same(asked) != _same(answered) and _SIGN_IN_PATH.search(urlsplit(answered).path))):
        return "sign_in_or_payment", said
    if status >= 400:
        return "refused", said
    return "not_a_pdf", said + (f" ({kind or 'no content type'})" if page else " with nothing in it")


# ── saving one copy ────────────────────────────────────────────────────────────

def _plain(text) -> str:
    """Letters, digits, dots and hyphens of plain ASCII, with everything else as one underscore."""
    ascii_only = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9.-]+", "_", ascii_only).strip("._-")


def _file_name(paper: dict) -> str:
    """`<first author>_<year>_<doi>.pdf`, with the start of the title for a paper whose author is not known."""
    who = _plain(paper["author"])[:40] or _plain(paper["title"])[:40].strip("._-") or "paper"
    stem = "_".join(p for p in (who, str(paper["year"] or ""), _plain(paper["doi"])) if p)
    if len(stem) > 150:                # a DOI may be very long, and a file name may not
        stem = f"{stem[:140]}_{hashlib.sha256(paper['doi'].lower().encode()).hexdigest()[:8]}"
    return stem + ".pdf"


def _length(headers: dict) -> "int | None":
    value = headers.get("content-length", "").strip()
    return int(value) if value.isascii() and value.isdigit() else None


def _own_length(start: bytes) -> "int | None":
    """The length a PDF made for fast web view gives for itself, or None. A later change of such a file is added at
    its end, so the file may be longer than this and is never shorter."""
    fast = _FAST_VIEW.search(start)
    said = _OWN_LENGTH.search(fast.group()) if fast else None
    return int(said.group(1)) if said else None


def _save(reply: Reply, head: bytes, body: Iterator[bytes], target: Path, limit: int) -> dict:
    """Write a PDF whose first bytes are `head`, through a temporary file beside `target`. A file that is over the
    limit or that ended early raises Unreached and leaves nothing. An OSError here is this machine's disk."""
    length = _length(reply.headers)
    if length is not None and length > limit:
        raise Unreached("too_large", f"{length} bytes, over the limit of {limit}", reply.status)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".paper-", suffix=".part")
    try:
        digest, size, start, tail, data = hashlib.sha256(), 0, b"", b"", head
        broke = False
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            while data is not None:
                size += len(data)
                if size > limit:
                    raise Unreached("too_large", f"over the limit of {limit} bytes", reply.status)
                f.write(data)
                digest.update(data)
                if len(start) < _START:
                    start += data[:_START]
                tail = (tail + data)[-_END_WITHIN:]
                try:
                    data = next(body, None)
                except Unreached as e:
                    if e.why == "timed_out":
                        raise
                    data, broke = None, True
        # A marker somewhere in the last bytes is not enough for a file that is known to be short, because a PDF made
        # for fast web view has one near its start, which is still there when the transfer stops soon after it. When
        # it stops exactly there, that marker even closes the part that came, and only the PDF's own length tells.
        own = _own_length(start) or 0
        if length is not None or broke:
            whole = tail.rstrip(_BLANK).endswith(_END) or (length is not None and size >= length)
        else:
            whole = _END in tail
        if size < own or not whole:
            said = max(length or 0, own)
            of = f" of {said}" if said else ""
            raise Unreached("not_a_pdf", f"the PDF ended early, after {size}{of} bytes", reply.status)
        os.replace(temporary, target)
    except BaseException:
        os.unlink(temporary)
        raise
    return {"path": str(target), "size": size, "sha256": digest.hexdigest()}


def _more(body: Iterator[bytes], head: bytes, most: int) -> "tuple[bytes, Unreached | None]":
    """`head` with more of the body, until it holds `most` bytes, and what stopped the reading if something did."""
    try:
        while len(head) < most:
            chunk = next(body, None)
            if chunk is None:
                break
            head += chunk
    except Unreached as e:
        return head, e
    return head, None


def _try(address: str, target: Path, limit: int, deadline: float, get: Get) -> tuple[int, dict]:
    """(HTTP status, the saved file) of one copy, or Unreached with the reason."""
    reply, answered = _follow(address, {}, deadline, get)
    try:
        body = _body(reply, deadline)
        head, stopped = _more(body, b"", len(_PDF))
        if head.startswith(_PDF):
            return reply.status, _save(reply, head, body, target, limit)
        if stopped is None and not _checked(reply.headers):
            head, stopped = _more(body, head, _PAGE_BYTES)
        why, detail = _why_not(reply, address, answered, head[:_PAGE_BYTES])
        if stopped is not None and why == "not_a_pdf":
            raise stopped              # nothing was learned from the part that came, so the end of it is the reason
        raise Unreached(why, detail, reply.status)
    finally:
        reply.close()


def fetch(doi: str, folder, *, timeout: float = TOTAL_S, copy_timeout: float = COPY_S, limit: int = MAX_BYTES,
          key: "str | None" = None, get: Get = request) -> dict:
    """Save the first free copy of a paper that is a PDF in `folder`, and say what happened.

    The answer always has the same fields, each None (or an empty list) when there is nothing to say. They are
    `status`, `doi`, `title`, `year`, `author`, `landing`, `path`, `size`, `sha256`, `address`, `source`,
    `version`, `tried` and `unread`. The module's text says what the statuses and the reasons in `tried` mean. A
    copy the whole call had no time for is in `tried` as timed_out, with no HTTP status.

    `timeout` is for the whole call and `copy_timeout` for each copy, both in seconds. `limit` is the largest file
    that is saved, in bytes. The file is named after the first author, the year and the DOI, only its owner
    may read it, and an earlier file of that name is replaced. `key` is as in `copies`. `get` is what every
    network request goes through, so a test can give its own.

    It raises OSError when the file cannot be written here, and ValueError for a key that could not be one."""
    result: dict = dict.fromkeys(("status", "doi", "title", "year", "author", "landing", "path", "size", "sha256",
                                  "address", "source", "version"))
    result.update(tried=[], unread=[])
    if doi_of(doi) is None:
        return {**result, "status": "not_a_doi"}
    deadline = time.monotonic() + timeout
    paper = copies(doi, timeout=min(timeout, 2 * INDEX_S), key=key, get=get)
    result.update({k: paper[k] for k in ("doi", "title", "year", "author", "landing", "unread")})
    target = Path(folder).absolute() / _file_name(paper)
    for copy in paper["copies"]:
        row = {"address": copy["address"], "source": copy["source"], "status": None, "why": None, "detail": None}
        result["tried"].append(row)
        try:
            left = _left(deadline)
            row["status"], saved = _try(copy["address"], target, limit, time.monotonic() + min(left, copy_timeout), get)
        except Unreached as e:
            row.update(status=e.status, why=e.why, detail=e.detail)
            continue
        row["detail"] = "saved"
        return {**result, **saved, "status": "saved", **{k: copy[k] for k in ("address", "source", "version")}}
    result["status"] = "not_reached" if paper["copies"] or paper["unread"] else "no_free_copy"
    return result


# ── the command ────────────────────────────────────────────────────────────────

def _report(r: dict) -> str:
    named = " ".join(str(p) for p in (r["title"], f"({r['year']})" if r["year"] else None) if p) or r["doi"]
    if r["status"] == "saved":
        return f"{r['path']}\n  {named}\n  {r['size']} bytes from {r['source'] or r['address']}" \
               + (f", {r['version']}" if r["version"] else "")
    head = (f"No free copy of {r['doi']} is known." if r["status"] == "no_free_copy"
            else f"No copy of {r['doi']} could be saved.")
    lines = [head, *([f"  {named}"] if r["title"] else [])]
    lines += [f"  {t['why']}  {t['address']}  ({t['detail']})" for t in r["tried"]]
    lines += [f"  {u['index']} could not be read, {u['why']}  ({u['detail']})" for u in r["unread"]]
    return "\n".join([*lines, f"  The publisher's page is {r['landing']}"])


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(
        prog="claude-ops paper", description="Save the first free copy of a scientific paper that is a PDF.",
        epilog="Exit codes: 0 saved, 1 the file could not be written, 2 the text is not a DOI or the key cannot be sent, "
               f"3 no free copy is known, 4 a copy or an index could not be reached. {KEY_ENV} may hold an OpenAlex key.")
    ap.add_argument("doi", help="a DOI, an arXiv id, or an address at doi.org or arxiv.org")
    ap.add_argument("--out", metavar="FOLDER", default=".", help="where the PDF is saved (default: this folder)")
    ap.add_argument("--json", action="store_true", help="print the whole result as JSON")
    a = ap.parse_args(argv)
    try:
        r = fetch(a.doi, a.out)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    except OSError as e:
        print(f"cannot write in {a.out} ({e})", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(r, indent=1))
    elif r["status"] == "not_a_doi":
        print(f"{a.doi!r} is not a DOI or an arXiv id", file=sys.stderr)
    else:
        print(_report(r), file=sys.stdout if r["status"] == "saved" else sys.stderr)
    return EXIT[r["status"]]


if __name__ == "__main__":
    sys.exit(main())
