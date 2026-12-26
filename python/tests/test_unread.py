"""A file the model cannot be given is named to it, with the reason.

    .venv/bin/python -m pytest python/tests/test_unread.py -q
"""
import io

import pytest
from test_pdf import pdf

import attachments

DO_NOT_GUESS = "Do not guess what is in it."


def sent(records, send_images=True, text="What does it say?"):
    """The text part of the turn, as it goes to the model."""
    turn, = attachments.openai_messages(
        {}, [{"role": "user", "content": text,
              "attachments": attachments.persistable(records)}], send_images=send_images)
    return turn["content"][0]["text"]


@pytest.mark.parametrize("name, data, why", [
    ("bank.pdf", pdf(password="a real one"), "password-protected: open it, save a copy"),
    ("broken.pdf", b"%PDF-1.7 and nothing more", "could not read PDF"),
    ("broken.docx", b"PK not a zip", "could not read .docx"),
    ("program.txt", bytes(range(256)) * 8, "unknown format: it is not a text file"),
    ("nothing.txt", b"", "the file is empty"),
    ("broken.png", b"not a picture", "could not read image"),
])
def test_the_model_is_told_which_file_and_why(name, data, why):
    said = sent([attachments.extract(name, data)])
    assert f'The file "{name}" could not be read: {why}' in said, said
    assert said.count(name) == 1 and DO_NOT_GUESS in said
    assert said.endswith("What does it say?")
    assert "<attached_file" not in said and "Use them to answer" not in said


def test_the_files_that_were_read_are_still_given():
    said = sent([attachments.extract("a.txt", b"forty-two"), attachments.extract("b.txt", b"")])
    assert '<attached_file name="a.txt">\nforty-two' in said
    assert 'The file "b.txt" could not be read: the file is empty.' in said
    assert 'The file "a.txt"' not in said


def test_nothing_is_added_when_all_were_read():
    assert DO_NOT_GUESS not in sent([attachments.extract("a.txt", b"forty-two")])
    assert sent([]) == "What does it say?"


def test_an_image_the_model_does_not_get_is_named_too():
    from PIL import Image
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, format="PNG")
    record = attachments.extract("cat.png", png.getvalue())
    assert "the model in use cannot see images" in sent([record], send_images=False)
    # with its bytes gone from the session and no bucket, as after a reload
    assert 'The file "cat.png" could not be read: the image was not kept.' in sent([record])


@pytest.mark.parametrize("text, encoding", [
    ("déjà vu, même là", "utf-8"), ("déjà vu, même là", "latin-1"),
    ("déjà vu, même la", "latin-1"),            # an even and an odd number of bytes
    ("déjà vu", "utf-16"), ("deja vu", "utf-16-le"), ("a\tb\r\nc", "utf-8")])
def test_text_is_still_text(text, encoding):
    record = attachments.extract("a.txt", text.encode(encoding))
    assert (record["error"], record["text"]) == (None, text)
