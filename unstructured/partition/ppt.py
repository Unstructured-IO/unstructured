from __future__ import annotations

import os
import shutil
import tempfile
from typing import IO, Any, Optional

from unstructured.documents.elements import Element
from unstructured.file_utils.model import FileType
from unstructured.partition.common.common import (
    convert_office_doc,
    exactly_one,
    rewind_if_spooled,
)
from unstructured.partition.common.metadata import get_last_modified_date
from unstructured.partition.pptx import partition_pptx
from unstructured.telemetry import partition_runtime_telemetry


@partition_runtime_telemetry("ppt")
def partition_ppt(
    filename: Optional[str] = None,
    file: Optional[IO[bytes]] = None,
    metadata_filename: Optional[str] = None,
    metadata_last_modified: Optional[str] = None,
    **kwargs: Any,
) -> list[Element]:
    """Partitions Microsoft PowerPoint Documents in .ppt format into their document elements.

    Parameters
    ----------
    filename
        A string defining the target filename path.
    file
        A file-like object using "rb" mode --> open(filename, "rb").
    metadata_last_modified
        The last modified date for the document.

    Note that all arguments valid on `partition_pptx()` are also valid here and will be passed
    along to the `partition_pptx()` function.
    """
    # -- Verify that only one of the arguments was provided
    exactly_one(filename=filename, file=file)

    last_modified = get_last_modified_date(filename) if filename else None

    with tempfile.TemporaryDirectory() as tmpdir:
        if filename:
            # -- Verify filename.
            if not os.path.exists(filename):
                raise ValueError(f"The file {filename} does not exist.")
            source_file_path = filename
        else:
            assert file
            # -- Create filename.
            source_file_path = os.path.join(tmpdir, "tmp_file")
            with open(source_file_path, "wb") as tmp_file:
                shutil.copyfileobj(rewind_if_spooled(file), tmp_file, length=1024 * 1024)

        _, filename_no_path = os.path.split(os.path.abspath(source_file_path))
        base_filename, _ = os.path.splitext(filename_no_path)

        convert_office_doc(
            source_file_path,
            tmpdir,
            target_format="pptx",
            target_filter="Impress MS PowerPoint 2007 XML",
        )
        pptx_filename = os.path.join(tmpdir, f"{base_filename}.pptx")

        # -- Pass the converted file as a stream so the temporary conversion directory and
        # -- filename do not leak into element or chunk `orig_elements` metadata.
        with open(pptx_filename, "rb") as pptx_file:
            elements = partition_pptx(
                file=pptx_file,
                metadata_filename=metadata_filename or filename,
                metadata_file_type=FileType.PPT,
                metadata_last_modified=metadata_last_modified or last_modified,
                **kwargs,
            )

    return elements
