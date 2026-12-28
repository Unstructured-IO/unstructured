from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import IO

from unstructured.errors import UnprocessableEntityError
from unstructured.partition.common.common import exactly_one
from unstructured.utils import requires_dependencies

ORG_TO_HTML_TEMPLATE = Path(__file__).with_name("org_to_html.template")


@requires_dependencies(["pypandoc"])
def convert_file_to_text(filename: str, source_format: str, target_format: str) -> str:
    """Uses pandoc to convert the source document to a raw text string."""
    import pypandoc

    # -- Pandoc reads the title, author, date and abstract of an Org file as document metadata, and
    # -- only writes metadata when a template asks for it. Pandoc also percent-decodes the template
    # -- path, and older versions (such as 2.19) end it at "#" or "?", so those are escaped --
    template_path = (
        str(ORG_TO_HTML_TEMPLATE).replace("%", "%25").replace("#", "%23").replace("?", "%3F")
    )
    extra_args = (
        [f"--template={template_path}"] if (source_format, target_format) == ("org", "html") else []
    )

    try:
        text: str = pypandoc.convert_file(
            filename, target_format, format=source_format, extra_args=extra_args, sandbox=True
        )
    except FileNotFoundError as err:
        msg = (
            f"Error converting the file to text. Ensure you have the pandoc package installed on"
            f" your system. Installation instructions are available at"
            f" https://pandoc.org/installing.html. The original exception text was:\n{err}"
        )
        raise FileNotFoundError(msg)
    except RuntimeError as err:
        err_str = str(err)
        if source_format == "epub" and (
            "Couldn't extract ePub file" in err_str
            or "No entry on path" in err_str
            or re.search(r"exitcode ['\"]?64['\"]?", err_str)
        ):
            raise UnprocessableEntityError(f"Invalid EPUB file: {err_str}")

        supported_source_formats, _ = pypandoc.get_pandoc_formats()

        if source_format == "rtf" and source_format not in supported_source_formats:
            additional_info = (
                "Support for RTF files is not available in the current pandoc installation. "
                "It was introduced in pandoc 2.14.2.\n"
                "Reference: https://pandoc.org/releases.html#pandoc-2.14.2-2021-08-21"
            )
        else:
            additional_info = ""

        msg = (
            f"{err}\n\n{additional_info}\n\n"
            f"Current version of pandoc: {pypandoc.get_pandoc_version()}\n"
            "Make sure you have the right version installed in your system. Please follow the"
            " pandoc installation instructions in README.md to install the right version."
        )
        raise RuntimeError(msg)

    return text


def convert_file_to_html_text_using_pandoc(
    source_format: str, filename: str | None = None, file: IO[bytes] | None = None
) -> str:
    """Converts a document to HTML raw text.

    Enables the doucment to be processed using `partition_html()`.
    """
    exactly_one(filename=filename, file=file)

    if file is not None:
        with tempfile.TemporaryDirectory() as temp_dir_path:
            tmp_file_path = os.path.join(temp_dir_path, f"tmp_file.{source_format}")
            with open(tmp_file_path, "wb") as tmp_file:
                shutil.copyfileobj(file, tmp_file, length=1024 * 1024)
            return convert_file_to_text(
                filename=tmp_file_path, source_format=source_format, target_format="html"
            )

    assert filename is not None
    return convert_file_to_text(
        filename=filename, source_format=source_format, target_format="html"
    )
