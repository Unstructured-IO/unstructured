import io
from typing import IO, BinaryIO, Optional

import pypdf
from pypdf import PasswordType, PdfReader
from pypdf.errors import WrongPasswordError


def open_pdf_reader(stream: IO[bytes], password: Optional[str] = None) -> PdfReader:
    """Open `stream` with pypdf, using `password` only if the document is encrypted.

    `PdfReader(stream, password=...)` rejects a password for an unencrypted document, whereas
    poppler ignores it; callers pass one password for every file, so it is ignored here too.
    """
    reader = PdfReader(stream)
    if (
        reader.is_encrypted
        and password is not None
        and reader.decrypt(password) == PasswordType.NOT_DECRYPTED
    ):
        raise WrongPasswordError("Wrong password")
    return reader


def pdf_page_count(reader: PdfReader) -> int:
    """Return the catalog page count without flattening the page tree.

    Matches poppler ``pdfinfo`` ``Pages`` (PDF catalog ``/Pages`` ``/Count``).
    """
    return int(reader.root_object["/Pages"]["/Count"])


def get_page_data(fp: BinaryIO, page_number: int):
    """Find the binary data for a given page number from a PDF binary file."""
    pdf_reader = pypdf.PdfReader(fp)
    pdf_writer = pypdf.PdfWriter()
    page = pdf_reader.pages[page_number]
    pdf_writer.add_page(page)
    page_data = io.BytesIO()
    pdf_writer.write(page_data)
    return page_data
