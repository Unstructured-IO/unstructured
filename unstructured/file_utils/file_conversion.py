from __future__ import annotations

import os
import re
import shutil
import tempfile
from typing import IO

from unstructured.errors import UnprocessableEntityError
from unstructured.partition.common.common import exactly_one
from unstructured.utils import requires_dependencies

# -- pandoc writes a list item that starts with "☒" or "☐" (such as an Org "[X]" item) as a
# -- checkbox inside a `<label>`, and `partition_html()` skips `<label>` content --
_PANDOC_TASK_LIST_ITEM_RE = re.compile(
    r'<label><input type="checkbox"( checked="")? />(.*?)</label>', re.DOTALL
)


def _restore_task_list_items(html_text: str) -> str:
    """Write each pandoc task-list checkbox back as its "☒" or "☐" text."""
    return _PANDOC_TASK_LIST_ITEM_RE.sub(
        lambda m: f"{'☒' if m.group(1) else '☐'} {m.group(2)}", html_text
    )


@requires_dependencies(["pypandoc"])
def convert_file_to_text(filename: str, source_format: str, target_format: str) -> str:
    """Uses pandoc to convert the source document to a raw text string."""
    import pypandoc

    try:
        text: str = pypandoc.convert_file(
            filename, target_format, format=source_format, sandbox=True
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
            return _restore_task_list_items(
                convert_file_to_text(
                    filename=tmp_file_path, source_format=source_format, target_format="html"
                )
            )

    assert filename is not None
    return _restore_task_list_items(
        convert_file_to_text(filename=filename, source_format=source_format, target_format="html")
    )
