"""PDFs as attachments: their text, also of an encrypted one that opens without a
password, and what is said of one that needs a password or has no text.

The files are made here. "Protected" is how most are: no password to open it, only an
owner password against copying and printing.

    .venv/bin/python -m pytest python/tests/test_pdf.py -q
"""
import io
import logging
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import attachments

NAME = "Référence.pdf"
TEXT = "MARKER hello from the page"
CIPHERS = ["AES-256", "AES-256-R5", "AES-128", "RC4-128", "RC4-40"]
NEEDS_PASSWORD = ("Référence.pdf is password-protected: open it, save a copy without a "
                  "password, and attach that.")


def pdf(text=TEXT, password=None, cipher="AES-256"):
    """One page; `password` opens it, None leaves it unencrypted."""
    writer = PdfWriter()
    page = writer.add_blank_page(300, 100)
    if text:
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 50 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if password is not None:
        writer.encrypt(password, owner_password="the owner's", algorithm=cipher)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.fixture
def chips(monkeypatch):
    """What the page says of the attached files."""
    said = []
    monkeypatch.setattr(attachments, "st", SimpleNamespace(caption=said.append, session_state={}))

    def render(*records):
        attachments.render({}, list(records))
        return said.pop()
    return render


def test_a_plain_pdf():
    record = attachments.extract(NAME, pdf())
    assert record["error"] is None and record["text"] == f"--- page 1 ---\n{TEXT}"


@pytest.mark.parametrize("cipher", CIPHERS)
def test_an_encrypted_pdf_that_opens_without_a_password(cipher):
    data = pdf(password="", cipher=cipher)
    assert b"/Encrypt" in data and TEXT.encode() not in data
    record = attachments.extract(NAME, data)
    assert record["error"] is None and TEXT in record["text"]
    assert TEXT in attachments.prompt_with_context("?", [record])       # the model gets it


@pytest.mark.parametrize("cipher", CIPHERS)
def test_a_pdf_that_needs_a_password_says_what_to_do(chips, cipher):
    record = attachments.extract(NAME, pdf(password="a real one", cipher=cipher))
    assert record["error"] == NEEDS_PASSWORD and "text" not in record
    # on the page the name is there once
    assert chips(record).replace("`", "") == f":material/warning: {NEEDS_PASSWORD}"
    assert "decrypted" not in record["error"]


@pytest.mark.parametrize("password", [None, ""])
def test_a_pdf_without_text_says_so(chips, password):
    record = attachments.extract("scan.pdf", pdf(text=None, password=password))
    assert "no text found — it may be a scanned image" in record["error"]
    assert "text" not in record and record["error"] in chips(record)


def test_a_broken_pdf_is_still_an_error():
    for data in (b"", b"not a pdf at all", pdf()[:200]):
        record = attachments.extract("x.pdf", data)
        assert record["error"].startswith("could not read PDF") and "text" not in record


def test_the_text_of_a_pdf_is_in_no_log(caplog, capfd):
    caplog.set_level(logging.DEBUG)
    # pypdf quotes the bytes it stumbles on: here five, of a header that is the text
    for data in (pdf(), pdf(password=""), pdf(password="x"), TEXT.encode() + b"\n" + pdf(),
                 TEXT.encode(), pdf().replace(b"xref", b"MARKER")):
        attachments.extract(NAME, data)
    assert "MARKE" not in caplog.text + "".join(capfd.readouterr())
