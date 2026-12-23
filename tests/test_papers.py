"""Finding and saving the free copy of a paper. Nothing here uses the network: `fetch` and `copies` ask through a
stand-in, and `request` speaks to one end of a socket pair whose other end the test writes."""
import hashlib
import json
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time

import pytest

from claude_ops import cli, papers as p

DOI = "10.1000/example.5"
PDF = b"%PDF-1.7\n" + b"x" * 5000 + b"\nstartxref\n9\n%%EOF\n"
#: one made for fast web view, which names its own length and has an end marker near its start too
FAST = b"%PDF-1.5\n1 0 obj\n<< /Linearized 1 /L 9000 /H [ 687 160 ] /O 5 /N 3 >>\nendobj\nstartxref\n0\n%%EOF\n"
FAST += b"x" * (9000 - len(FAST) - 7) + b"\n%%EOF\n"
HTML = {"content-type": "text/html; charset=utf-8"}
REPO = "https://repository.example.org/5.pdf"
PRESS = "https://press.example.org/5.pdf"


def reply(status=200, body=b"", **headers):
    chunks = body if not isinstance(body, bytes) else [body[i:i + 1000] for i in range(0, len(body), 1000)]
    return p.Reply(status, {k.replace("_", "-"): v for k, v in headers.items()}, chunks)


def place(pdf=None, page=None, kind="repository", oa=True, version=None, name="A repository", **more):
    return {"is_oa": oa, "pdf_url": pdf, "landing_page_url": page, "version": version,
            "source": {"type": kind, "display_name": name} if kind else None, **more}


def openalex(*places, doi=DOI, **more):
    return {"doi": f"https://doi.org/{doi.lower()}", "title": "A study of <i>small</i> things.", "publication_year": 2021,
            "authorships": [{"author": {"display_name": "Ana de Souza"}}], "open_access": {"is_oa": bool(places)},
            "primary_location": place(page="https://doi.org/x", kind="journal", oa=False),
            "best_oa_location": places[0] if places else None, "locations": list(places), **more}


def europe(*links, doi=DOI):
    return {"resultList": {"result": [{"doi": doi, "title": "A study", "pubYear": "2021", "authorList": {"author": [
        {"lastName": "de Souza"}]}, "fullTextUrlList": {"fullTextUrl": list(links)}}]}}


NOTHING = {"resultList": {"result": []}}


class Net:
    """The network of one test. `work` and `central` are what the two indexes answer, and `site` adds an address
    with its answer, which is a reply, a function that makes one, or an exception."""

    def __init__(self, work=None, central=NOTHING):
        self.work, self.central = work, central
        self.answers: dict = {}
        self.asked: list = []

    def site(self, address, answer):
        self.answers[address] = answer
        return self

    def __call__(self, address, headers, timeout):
        self.asked.append((address, headers, timeout))
        if address.startswith(p.OPENALEX):
            got = self.work if self.work is not None else reply(404)
        elif address.startswith(p.EUROPE_PMC):
            got = self.central
        else:
            got = self.answers[address]
        if isinstance(got, Exception):
            raise got
        if isinstance(got, dict):
            got = reply(200, json.dumps(got).encode())
        return got() if callable(got) else got

    @property
    def sites(self):
        return [a for a, _, _ in self.asked if not a.startswith((p.OPENALEX, p.EUROPE_PMC))]


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    monkeypatch.delenv(p.KEY_ENV, raising=False)


def why(tmp_path, answer, address=REPO, **more):
    """The one `tried` row of a paper whose only copy gives this answer."""
    r = p.fetch(DOI, tmp_path, get=Net(openalex(place(address))).site(address, answer), **more)
    assert r["status"] == "not_reached" and len(r["tried"]) == 1 and list(tmp_path.iterdir()) == []
    return r["tried"][0]


# ── the identifier ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, doi", [
    ("10.1016/S0140-6736(18)32487-5", "10.1016/S0140-6736(18)32487-5"),
    ("(10.1016/S0140-6736(18)32487-5).", "10.1016/S0140-6736(18)32487-5"),
    ("https://doi.org/10.1016/S0140-6736%2818%2932487-5", "10.1016/S0140-6736(18)32487-5"),
    ("10.1002/(SICI)1097-4636(199823)43:4<433::AID-X>3.0.CO;2-X", "10.1002/(SICI)1097-4636(199823)43:4<433::AID-X>3.0.CO;2-X"),
    ("doi: 10.1000/ABC.5,", "10.1000/ABC.5"),
    ("http://dx.doi.org/10.1000/abc?ref=mail#top", "10.1000/abc"),
    ("1505.04597v2", "10.48550/arXiv.1505.04597"),
    ("arXiv:1505.04597", "10.48550/arXiv.1505.04597"),
    ("https://arxiv.org/pdf/1505.04597v1.pdf", "10.48550/arXiv.1505.04597"),
    ("10.48550/arxiv.1505.04597", "10.48550/arXiv.1505.04597"),
    ("math.GT/0309136", "10.48550/arXiv.math/0309136"),
])
def test_an_identifier_in_each_of_its_forms(text, doi):
    assert p.doi_of(text) == doi


@pytest.mark.parametrize("text", [
    "", "10.1000", "10.1000/", "see 10.1000/abc", "https://example.org/10.1000/abc", "https://arxiv.org/list/cs/1505.04597",
    "1534.04597",             # there is no month 34, so this is a number and not an arXiv id
    "maths/0309136",          # not one of arXiv's archives
])
def test_a_text_that_only_resembles_an_identifier_is_none(text):
    assert p.doi_of(text) is None


def test_a_text_that_is_not_a_doi_sends_nothing(tmp_path):
    net = Net()
    r = p.fetch("a paper about things", tmp_path, get=net)
    assert r["status"] == "not_a_doi" and r["tried"] == [] and net.asked == []
    with pytest.raises(ValueError):
        p.copies("a paper about things", get=net)


# ── which copies there are ─────────────────────────────────────────────────────

def test_the_copies_come_in_order_and_each_address_once():
    work = openalex(
        place(PRESS, kind="journal", version="publishedVersion", name="A journal"),
        place(page="https://repository.example.org/page/5"),
        place(REPO, version="submittedVersion"),
        place("https://second.example.org/5.pdf", version="acceptedVersion"),
        place(page="https://www.ncbi.nlm.nih.gov/pmc/articles/77", name="PubMed Central"),
        place("http://arxiv.org/pdf/1505.04597v3", page="http://arxiv.org/abs/1505.04597"),
        place(REPO.replace("https", "http") + "#page=2"),
        place(REPO + "?version=2"))
    links = [{"documentStyle": "pdf", "availabilityCode": "OA", "site": "Europe_PMC",
              "url": "https://europepmc.org/articles/PMC77?pdf=render"},
             {"documentStyle": "pdf", "availabilityCode": "S", "site": "DOI", "url": "https://paid.example.org/5.pdf"},
             {"documentStyle": "html", "availabilityCode": "OA", "site": "Europe_PMC", "url": "https://europepmc.org/x"}]
    r = p.copies(DOI, get=Net(work, europe(*links)))
    assert [(c["kind"], c["address"]) for c in r["copies"]] == [
        ("arxiv", "https://arxiv.org/pdf/1505.04597"),
        ("europe_pmc", "https://europepmc.org/articles/PMC77?pdf=render"),
        ("repository", "https://second.example.org/5.pdf"),       # accepted before submitted
        ("repository", REPO),                                     # http, https and #page are one address
        ("repository", REPO + "?version=2"),                      # a different query is another one
        ("publisher", PRESS),
        ("repository", "https://repository.example.org/page/5")]  # only a page, so after every known PDF
    assert [c["page"] for c in r["copies"]] == [False] * 6 + [True]
    assert (r["title"], r["year"], r["author"]) == ("A study of small things", 2021, "de Souza")
    assert r["landing"] == "https://doi.org/x" and r["unread"] == []


def test_a_paywalled_address_is_not_a_free_copy():
    r = p.copies(DOI, get=Net(openalex(place(PRESS, kind="journal", oa=False))))
    assert r["copies"] == [] and r["unread"] == []


def test_an_arxiv_paper_has_its_copy_even_when_no_index_answers():
    r = p.copies("arXiv:1505.04597", get=Net(reply(503), reply(503)))
    assert [c["address"] for c in r["copies"]] == ["https://arxiv.org/pdf/1505.04597"]
    assert [u["index"] for u in r["unread"]] == ["OpenAlex", "Europe PMC"]


def test_a_record_of_another_paper_is_not_used():
    other = europe({"documentStyle": "pdf", "availabilityCode": "OA", "url": REPO}, doi=DOI + "0")
    assert p.copies(DOI, get=Net(None, other))["copies"] == []
    r = p.copies(DOI, get=Net(openalex(place(REPO), doi=DOI + "0")))
    assert r["copies"] == [] and [u["index"] for u in r["unread"]] == ["OpenAlex"]
    # a preprint and its article share one record, whose own DOI may be the other one
    r = p.copies(DOI, get=Net(openalex(place(REPO, doi=f"https://doi.org/{DOI}"), doi=DOI + "0")))
    assert [c["address"] for c in r["copies"]] == [REPO] and r["unread"] == []


@pytest.mark.parametrize("answer", [reply(429), reply(200, b"<html>busy</html>"), reply(200, b"{}"),
                                    socket.timeout("slow"), ConnectionResetError("reset")])
def test_an_index_that_does_not_answer_is_unread_and_never_empty(tmp_path, answer):
    r = p.fetch(DOI, tmp_path, get=Net(None, answer))
    assert r["status"] == "not_reached" and [u["index"] for u in r["unread"]] == ["Europe PMC"]


def test_two_indexes_that_answer_and_know_no_copy_are_no_free_copy(tmp_path):
    r = p.fetch(DOI, tmp_path, get=Net(None, NOTHING))
    assert r["status"] == "no_free_copy" and r["unread"] == [] and r["landing"] == f"https://doi.org/{DOI}"


def test_an_index_that_never_stops_answering_is_not_read_for_ever(monkeypatch):
    monkeypatch.setattr(p, "_INDEX_BYTES", 5000)
    read = []

    def endless():
        while len(read) < 50:
            read.append(1)
            yield b" " * 1000
    r = p.copies(DOI, get=Net(reply(200, endless())))
    assert [(u["index"], u["why"]) for u in r["unread"]] == [("OpenAlex", "too_large")] and len(read) == 6


def test_one_index_that_fails_does_not_stop_the_other(tmp_path):
    link = {"documentStyle": "pdf", "availabilityCode": "F", "site": "Unpaywall", "url": REPO}
    r = p.fetch(DOI, tmp_path, get=Net(reply(500), europe(link)).site(REPO, reply(200, PDF)))
    assert r["status"] == "saved" and [u["index"] for u in r["unread"]] == ["OpenAlex"]


def test_a_key_goes_to_openalex_alone_and_only_when_there_is_one(monkeypatch, tmp_path):
    def keys(net):
        p.fetch(DOI, tmp_path, get=net)
        return {a.split("/")[2]: h.get("Authorization") for a, h, _ in net.asked}
    assert set(keys(Net(openalex(place(REPO))).site(REPO, reply(404))).values()) == {None}
    monkeypatch.setenv(p.KEY_ENV, "invented-key\n")
    assert keys(Net(openalex(place(REPO))).site(REPO, reply(404))) == {
        "api.openalex.org": "Bearer invented-key", "www.ebi.ac.uk": None, "repository.example.org": None}
    # a redirect to another site does not take the key with it, and one within the site does
    moved = Net(reply(302, location="https://api.openalex.org/moved")).site(
        "https://api.openalex.org/moved", reply(302, location="https://elsewhere.example.org/x")).site(
        "https://elsewhere.example.org/x", reply(404))
    p.copies(DOI, get=moved)
    assert [h.get("Authorization") for _, h, _ in moved.asked[:3]] == ["Bearer invented-key"] * 2 + [None]
    # nor does one to the same name without encryption, where anyone on the way could read it
    plain = Net(reply(302, location="http://api.openalex.org/moved")).site("http://api.openalex.org/moved", reply(404))
    p.copies(DOI, get=plain)
    assert [h.get("Authorization") for _, h, _ in plain.asked[:2]] == ["Bearer invented-key", None]
    with pytest.raises(ValueError) as e:
        p.copies(DOI, key="two words", get=moved)
    assert "two words" not in str(e.value)


# ── saving ─────────────────────────────────────────────────────────────────────

def test_the_first_pdf_is_saved_whatever_its_status_and_type_say(tmp_path):
    net = Net(openalex(place(REPO), place(PRESS, kind="journal", version="publishedVersion", name="A journal")))
    net.site(REPO, reply(200, b"<html>no</html>", content_type="application/pdf"))
    net.site(PRESS, reply(202, PDF, content_type="text/html"))
    r = p.fetch(DOI, tmp_path / "new", get=net)
    saved = tmp_path / "new" / "Souza_2021_10.1000_example.5.pdf"
    assert r["status"] == "saved" and r["path"] == str(saved) and saved.read_bytes() == PDF
    assert r["size"] == len(PDF) and r["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert (r["address"], r["source"], r["version"]) == (PRESS, "A journal", "publishedVersion")
    assert [(t["status"], t["why"]) for t in r["tried"]] == [(200, "not_a_pdf"), (202, None)]
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600 and [f.name for f in saved.parent.iterdir()] == [saved.name]


def test_a_pdf_whose_first_bytes_come_one_at_a_time_is_a_pdf(tmp_path):
    answer = reply(200, [bytes([b]) for b in PDF[:20]] + [PDF[20:]])
    assert p.fetch(DOI, tmp_path, get=Net(openalex(place(REPO))).site(REPO, answer))["status"] == "saved"


def test_the_file_name_is_safe_whatever_the_index_says(tmp_path):
    paper = {"author": "../../etc/Ñandú", "title": None, "year": 2020, "doi": "10.1016/S0140-6736(18)32487-5"}
    assert p._file_name(paper) == "etc_Nandu_2020_10.1016_S0140-6736_18_32487-5.pdf"
    assert p._file_name({**paper, "author": "\u738b", "title": "-rf /", "year": None}).startswith("rf_10.1016")
    long = [p._file_name({**paper, "doi": "10.1000/" + "a" * 400 + end}) for end in "xy"]
    assert len(long[0]) < 170 and long[0] != long[1]


@pytest.mark.parametrize("length, body, saved", [
    (len(PDF), PDF, True),
    (len(PDF), PDF[:3000], False),                           # it ended before the length the server gave
    (len(PDF) + 50, PDF, True),                              # the length was wrong, the end marker is there
    (3000, PDF[:3000], True),                                # as long as the server said, without a marker
    (None, PDF[:3000], False),                               # nothing shows this one is whole
    (None, PDF, True),
])
def test_a_pdf_that_ended_early_is_not_saved(tmp_path, length, body, saved):
    headers = {} if length is None else {"content_length": str(length)}
    r = p.fetch(DOI, tmp_path, get=Net(openalex(place(REPO))).site(REPO, reply(200, body, **headers)))
    assert (r["status"] == "saved") is saved and len(list(tmp_path.iterdir())) == int(saved)
    if not saved:
        assert r["tried"][0]["why"] == "not_a_pdf" and "ended early, after 3000" in r["tried"][0]["detail"]


def breaks(body):
    yield body
    raise ConnectionResetError("reset")


@pytest.mark.parametrize("length, body, saved", [
    (500_000, FAST[:3000], None),                            # the marker of its first part is in what came
    (500_000, breaks(FAST[:3000]), None),                    # the server's length still counts when it breaks
    (None, breaks(FAST[:3000]), None),
    (None, breaks(FAST.replace(b"/L 9000", b"/X 9000")[:3000]), None),
    (None, FAST[:3000], None),                               # no length from the server, but the PDF names its own
    (None, FAST.replace(b"/L 9000", b"/X 9000")[:3000], 3000),     # and the limit the module's text names
    (len(FAST), FAST, 9000),
    (None, FAST, 9000),
    (None, breaks(FAST), 9000),                              # it broke after the marker that closes the file
    (None, FAST + b"added later\n%%EOF", 9017),
    (None, PDF + b"<!-- a line some servers add -->", len(PDF) + 32),
    (len(PDF) + 50, PDF + b"\r\n\0 ", len(PDF) + 4),
])
def test_an_end_marker_in_the_first_part_does_not_make_a_cut_pdf_whole(tmp_path, length, body, saved):
    headers = {} if length is None else {"content_length": str(length)}
    r = p.fetch(DOI, tmp_path, get=Net(openalex(place(REPO))).site(REPO, reply(200, body, **headers)))
    assert r["size"] == saved and len(list(tmp_path.iterdir())) == int(saved is not None)
    if saved is None:
        said = f" of {length or 9000}" if length or not hasattr(body, "gi_frame") else ""
        assert r["tried"][0]["why"] == "not_a_pdf" and f"ended early, after 3000{said}" in r["tried"][0]["detail"]


FIRST_PART = FAST[:FAST.index(b"%%EOF") + 6]                 # its own end marker closes this part


@pytest.mark.parametrize("length, body", [
    (9000, breaks(FIRST_PART)), (None, breaks(FIRST_PART)), (None, FIRST_PART), (len(FIRST_PART), FIRST_PART)])
def test_a_pdf_shorter_than_it_says_is_never_whole(tmp_path, length, body):
    row = why(tmp_path, reply(200, body, **({} if length is None else {"content_length": str(length)})))
    assert row["why"] == "not_a_pdf" and row["detail"] == f"the PDF ended early, after {len(FIRST_PART)} of 9000 bytes"


def test_a_length_in_another_dictionary_is_not_the_length_of_the_file(tmp_path):
    body = PDF.replace(b"\n", b"\n1 0 obj\n<< /Type /Example /L 500000 >>\nendobj\n", 1)
    r = p.fetch(DOI, tmp_path, get=Net(openalex(place(REPO))).site(REPO, reply(200, body)))
    assert (r["status"], r["size"]) == ("saved", len(body))


def test_a_connection_that_breaks_in_the_middle_saves_nothing(tmp_path):
    def broken():
        yield PDF[:3000]
        raise ConnectionResetError("reset")
    row = why(tmp_path, reply(200, broken()))
    assert row["why"] == "not_a_pdf" and "ended early" in row["detail"]


def test_the_size_limit_holds_while_reading_and_before_it(tmp_path):
    read = []

    def endless():
        while True:
            read.append(1)
            yield b"%PDF-" + b"x" * 995
    assert why(tmp_path, reply(200, endless()), limit=10_000)["why"] == "too_large"
    assert len(read) == 11
    said = reply(200, iter([PDF]), content_length=str(len(PDF)))
    assert why(tmp_path, said, limit=len(PDF) - 1)["why"] == "too_large"
    net = Net(openalex(place(REPO))).site(REPO, reply(200, PDF, content_length=str(len(PDF))))
    assert p.fetch(DOI, tmp_path, limit=len(PDF), get=net)["status"] == "saved"          # exactly the limit


def test_a_folder_that_cannot_be_written_is_an_error_here_and_not_a_refusal(tmp_path):
    (tmp_path / "file").write_text("x")
    with pytest.raises(OSError):
        p.fetch(DOI, tmp_path / "file", get=Net(openalex(place(REPO))).site(REPO, reply(200, PDF)))


# ── why not ────────────────────────────────────────────────────────────────────

def page(title, text="", status=200, **headers):
    return reply(status, f"<html><head><title>{title}</title></head><body>{text}</body></html>".encode(), **HTML, **headers)


SIGN_IN = b"<html><head><title>Sign in</title></head><body>Sign in to read this paper.</body></html>"
LONG = "<p>" + "The abstract of a paper about people and machines. " * 60 + "</p>"


@pytest.mark.parametrize("answer, expected", [
    # a check for a person, by the answer's own header or by a page that says little else
    (reply(403, b"<html></html>", cf_mitigated="challenge", **HTML), "bot_check"),
    (reply(202, b"", x_amzn_waf_action="challenge", **HTML), "bot_check"),
    (page("Just a moment...", status=403), "bot_check"),
    (page("Attention Required! | Cloudflare", "Sorry, you have been blocked", 403), "bot_check"),
    (page("Client Challenge", "JavaScript is disabled in your browser."), "bot_check"),
    (page("press.example.org", "<script>var a = 1</script>Verify you are human by completing the action below."), "bot_check"),
    (page("press.example.org", "Making sure. Verifying you\u2019re human."), "bot_check"),
    # and what only resembles one
    (reply(202, b"", **HTML), "not_a_pdf"),
    (reply(403, b"", cf_mitigated="block", **HTML), "refused"),
    (page("Are you a robot? How people answer", LONG), "not_a_pdf"),
    (page("Attention required - a review", LONG), "not_a_pdf"),
    (page("A study", LONG + "Some sites ask you to verify you are human."), "not_a_pdf"),
    (page("A study", "<script>verify you are human</script>Download"), "not_a_pdf"),
    # an account or a payment
    (reply(401), "sign_in_or_payment"),
    (reply(402), "sign_in_or_payment"),
    (page("Sign in to your account"), "sign_in_or_payment"),
    (page("Login | Example Press"), "sign_in_or_payment"),
    (reply(200, SIGN_IN, content_type="application/pdf", content_length=str(len(SIGN_IN))), "sign_in_or_payment"),
    (page("A study", LONG + "Access through your institution", 403), "sign_in_or_payment"),
    (page("A study", LONG + "Log in"), "not_a_pdf"),                             # every repository has that link
    (page("Login behaviour of library users", LONG), "not_a_pdf"),
    # the rest
    (reply(404), "not_found"),
    (page("Log in", status=410), "not_found"),
    (reply(403), "refused"),
    (reply(503), "refused"),
    (reply(200, b" %PDF-1.7"), "not_a_pdf"),
    (reply(200, b"%PDF"), "not_a_pdf"),
    (socket.timeout("slow"), "timed_out"),
    (ConnectionRefusedError("no"), "refused"),
])
def test_what_stopped_a_copy_is_named(tmp_path, answer, expected):
    row = why(tmp_path, answer)
    assert row["why"] == expected, row
    assert row["status"] == (None if isinstance(answer, Exception) else answer.status)


def test_a_redirect_to_a_login_page_is_a_sign_in_and_one_to_a_paper_about_logins_is_not(tmp_path):
    def moved(to):
        net = Net(openalex(place(REPO))).site(REPO, reply(302, location=to)).site(to, page("Example", LONG))
        return p.fetch(DOI, tmp_path, get=net)["tried"][0]["why"]
    assert moved("https://id.example.org/login?next=5") == "sign_in_or_payment"
    assert moved("https://id.example.org/login-habits.html") == "not_a_pdf"


# ── the addresses ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("address", [
    "http://127.0.0.1/5.pdf", "http://10.0.0.8/5.pdf", "http://169.254.169.254/latest", "http://[::1]/", "http://localhost:80/",
    "http://[::ffff:10.0.0.8]/", "http://[64:ff9b::a00:8]/", "http://[fe80::1]/", "http://100.64.0.9/", "http://a.localhost/",
    "file:///etc/hosts", "ftp://example.org/5.pdf", "https://user:word@example.org/5.pdf",
])
def test_an_address_that_is_not_a_public_web_one_is_never_asked(tmp_path, address):
    # as the address of a copy, and as the place a public site redirects to
    net = Net(openalex(place(address), place(REPO))).site(REPO, reply(302, location=address))
    r = p.fetch(DOI, tmp_path, get=net)
    assert net.sites == [REPO] and [t["why"] for t in r["tried"]] == ["refused", "refused"]
    assert sorted(str(t["status"]) for t in r["tried"]) == ["302", "None"]


def test_a_redirect_within_the_public_web_is_followed(tmp_path):
    end = "http://8.8.8.8/files/a%20b.pdf"
    net = Net(openalex(place(REPO))).site(REPO, reply(302, location="/next")).site(
        "https://repository.example.org/next", reply(303, location="//8.8.8.8/files/a b.pdf")).site(
        end.replace("http:", "https:"), reply(200, PDF))
    assert p.fetch(DOI, tmp_path, get=net)["status"] == "saved"
    assert p.problem("https://notlocalhost/") is None and p.problem(end) is None
    assert "no host" in p.problem("https:///5.pdf") and "cannot be read" in p.problem("https://example.org:x/")


def test_a_loop_of_redirects_ends(tmp_path):
    row = why(tmp_path, lambda: reply(302, location=REPO))
    assert row["why"] == "refused" and "redirects" in row["detail"] and row["status"] == 302


@pytest.mark.parametrize("redirects, status", [(p.MAX_REDIRECTS, "saved"), (p.MAX_REDIRECTS + 1, "not_reached")])
def test_a_chain_of_redirects_is_followed_up_to_its_limit(tmp_path, redirects, status):
    net = Net(openalex(place(f"{REPO}?{redirects}"))).site(f"{REPO}?0", reply(200, PDF))
    for i in range(redirects):
        net.site(f"{REPO}?{i + 1}", reply(302, location=f"{REPO}?{i}"))
    assert p.fetch(DOI, tmp_path, get=net)["status"] == status and len(net.sites) == p.MAX_REDIRECTS + 1


def test_a_host_with_a_space_in_it_is_never_asked(tmp_path):
    net = Net(openalex(place("https://repository .example.org/5.pdf")))
    assert p.fetch(DOI, tmp_path, get=net)["tried"][0]["why"] == "refused" and net.sites == []


# ── the time ───────────────────────────────────────────────────────────────────

def trickle():
    pause = threading.Event()
    yield b"%PDF-"
    while True:
        pause.wait(0.02)
        yield b"x"


def test_a_copy_that_never_ends_is_stopped_and_the_next_one_is_tried(tmp_path):
    net = Net(openalex(place(REPO), place(PRESS, kind="journal"))).site(REPO, reply(200, trickle())).site(PRESS, reply(200, PDF))
    r = p.fetch(DOI, tmp_path, copy_timeout=0.3, timeout=600, get=net)
    assert [t["why"] for t in r["tried"]] == ["timed_out", None] and len(list(tmp_path.iterdir())) == 1


def test_the_whole_call_has_a_deadline_and_names_the_copies_it_had_no_time_for(tmp_path):
    net = Net(openalex(place(REPO), place(PRESS, kind="journal"))).site(REPO, reply(200, trickle()))
    r = p.fetch(DOI, tmp_path, timeout=0.5, get=net)
    assert r["status"] == "not_reached" and [t["why"] for t in r["tried"]] == ["timed_out", "timed_out"]
    assert r["tried"][1]["status"] is None and PRESS not in net.sites
    assert all(t <= 0.5 for _, _, t in net.asked)


# ── one real request, over a socket pair ───────────────────────────────────────

@pytest.fixture
def wire(monkeypatch):
    """`wire(sent, *addresses)` makes the next connection read `sent`, and answers what was connected to and asked."""
    ours: list = []

    def lay(sent, *found, end=True):
        near, far = socket.socketpair()
        ours.append(far)
        if sent:
            far.sendall(sent)
        if end:
            far.shutdown(socket.SHUT_WR)
        to: list = []
        monkeypatch.setattr(p.socket, "getaddrinfo", lambda host, port, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in found or ("8.8.8.8",)])
        monkeypatch.setattr(p.socket, "create_connection", lambda at, timeout: to.append(at) or near)
        return to, far
    yield lay
    for s in ours:
        s.close()


def test_request_reads_an_answer_and_connects_to_the_address_it_checked(wire):
    to, far = wire(b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\nContent-Length: %d\r\n\r\n" % len(PDF) + PDF)
    r = p.request("http://example.org/5.pdf?a=1", {"User-Agent": p.USER_AGENT}, 60)
    assert r.status == 200 and r.headers["content-type"] == "application/pdf" and b"".join(r.chunks) == PDF
    r.close()
    said = far.recv(4096).decode()
    assert to == [("8.8.8.8", 80)] and said.startswith("GET /5.pdf?a=1 HTTP/1.1\r\n") and "Host: example.org\r\n" in said


def test_request_refuses_a_name_that_leads_to_a_private_address(wire):
    for found in (("127.0.0.1",), ("8.8.8.8", "10.0.0.8"), ("fe80::1%en0",)):
        to, _ = wire(b"", *found)
        with pytest.raises(p.Unreached) as e:
            p.request("http://example.org/", {}, 60)
        assert e.value.why == "refused" and to == []


def test_a_redirect_to_a_name_with_a_private_address_is_refused_by_request(wire, tmp_path):
    to, _ = wire(b"", "192.168.1.1")
    inside = "http://intranet.example.org/5.pdf"
    net = Net(openalex(place(REPO))).site(REPO, reply(302, location=inside))
    r = p.fetch(DOI, tmp_path, get=lambda a, h, t: p.request(a, h, t) if a == inside else net(a, h, t))
    assert (r["tried"][0]["why"], r["tried"][0]["status"], to) == ("refused", 302, [])


@pytest.mark.parametrize("sent", [b"", b"HTTP/1.1 200 OK\r\nX-Slow: a", b"HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n%PDF-"])
def test_request_ends_at_its_deadline_wherever_the_answer_stops(wire, sent):
    wire(sent, end=False)
    with pytest.raises(p.Unreached) as e:
        list(p.request("http://example.org/", {}, 0.4).chunks)
    assert e.value.why == "timed_out"


def test_request_ends_at_its_deadline_when_the_headers_come_one_byte_at_a_time(wire):
    _, far = wire(b"HTTP/1.1 200 OK\r\nX-Slow: ", end=False)
    over = threading.Event()

    def drip():
        while not over.wait(0.02):
            try:
                far.send(b"a")
            except OSError:
                return
    threading.Thread(target=drip, daemon=True).start()
    threading.Timer(4, over.set).start()
    began = time.monotonic()
    with pytest.raises(p.Unreached) as e:
        p.request("http://example.org/", {}, 0.4)
    over.set()
    assert e.value.why == "timed_out" and time.monotonic() - began < 3


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """A certificate for example.org that nobody has signed, made here so that no key is kept in the repository."""
    if not shutil.which("openssl"):
        pytest.skip("openssl is not installed, so no certificate can be made")
    d = tmp_path_factory.mktemp("certificate")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=example.org",
                    "-addext", "subjectAltName=DNS:example.org", "-keyout", d / "key", "-out", d / "cert"],
                   check=True, capture_output=True)
    return d


@pytest.mark.parametrize("trusted, host, answers", [
    (True, "example.org", True), (True, "other.example.org", False), (False, "example.org", False)])
def test_a_certificate_must_be_trusted_and_name_the_host(wire, certificate, monkeypatch, trusted, host, answers):
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate / "cert"))
    _, far = wire(b"", end=False)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate / "cert", certificate / "key")

    def serve():
        try:
            with context.wrap_socket(far, server_side=True) as s:
                s.recv(4096)
                s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        except OSError:
            far.close()
    threading.Thread(target=serve, daemon=True).start()
    if answers:
        r = p.request(f"https://{host}/", {}, 20)
        assert r.status == 200 and b"".join(r.chunks) == b"ok"
        r.close()
    else:
        with pytest.raises(p.Unreached) as e:
            p.request(f"https://{host}/", {}, 20)
        assert e.value.why == "refused" and "CERTIFICATE_VERIFY_FAILED" in e.value.detail


def test_a_body_cut_short_on_the_wire_is_not_saved(wire, tmp_path):
    wire(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(PDF) + PDF[:3000])
    net = Net(openalex(place(REPO.replace("https", "http"))))
    r = p.fetch(DOI, tmp_path, get=lambda a, h, t: net(a, h, t) if "example.org" not in a else p.request(a, h, t))
    assert r["tried"][0]["detail"] == f"the PDF ended early, after 3000 of {len(PDF)} bytes" and not list(tmp_path.iterdir())


# ── the command ────────────────────────────────────────────────────────────────

def test_the_command_says_what_happened_and_exits_by_it(monkeypatch, tmp_path, capsys):
    fetch = p.fetch

    def run(net, *args, out=tmp_path):
        monkeypatch.setattr(p, "fetch", lambda doi, folder: fetch(doi, folder, get=net))
        code = cli.main(["paper", *args, "--out", str(out)])
        return code, capsys.readouterr()
    good = Net(openalex(place(REPO))).site(REPO, lambda: reply(200, PDF))
    code, said = run(good, DOI)
    assert code == 0 and said.out.startswith(str(tmp_path)) and "A repository" in said.out
    code, said = run(good, DOI, "--json")
    assert code == 0 and json.loads(said.out)["status"] == "saved"
    code, said = run(Net(None, NOTHING), DOI)
    assert code == 3 and "No free copy" in said.err and f"https://doi.org/{DOI}" in said.err
    code, said = run(Net(openalex(place(REPO)), reply(503)).site(REPO, lambda: reply(403)), DOI)
    assert code == 4 and f"refused  {REPO}" in said.err and "Europe PMC could not be read" in said.err
    assert run(good, "not a doi")[0] == 2
    (tmp_path / "file").write_text("x")
    code, said = run(good, DOI, out=tmp_path / "file")
    assert code == 1 and "cannot write in" in said.err
