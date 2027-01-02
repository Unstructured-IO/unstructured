# pyright: reportPrivateUsage=false

"""Unit-test suite for the `unstructured.chunking.dispatch` module."""

from __future__ import annotations

from typing import Any, Iterable, Optional

import pytest

from unstructured.chunking import add_chunking_strategy, register_chunking_strategy
from unstructured.chunking.basic import chunk_elements
from unstructured.chunking.dispatch import _ChunkerSpec, chunk, reconstruct_table_from_chunks
from unstructured.documents.elements import (
    CompositeElement,
    Element,
    ElementMetadata,
    Table,
    TableChunk,
    Text,
)


class Describe_reconstruct_table_from_chunks:
    @pytest.mark.parametrize("missing_html", [None, ""])
    def it_reconstructs_chunked_table_text_when_a_continuation_loses_its_html(
        self, missing_html: Optional[str]
    ):
        values = ["a" * 50, "b" * 50, "c" * 50]
        rows = "".join(f"<tr><td>{value}</td></tr>" for value in values)
        html = f"<table><thead><tr><th>ID</th></tr></thead><tbody>{rows}</tbody></table>"
        source = Table("ID " + " ".join(values), metadata=ElementMetadata(text_as_html=html))
        chunks = chunk_elements([source], max_characters=60, repeat_table_headers=True)
        assert [part.text for part in chunks] == [f"ID {value}" for value in values]
        chunks[1].metadata.text_as_html = missing_html

        (table,) = reconstruct_table_from_chunks(chunks)

        assert table.text == source.text
        assert table.metadata.text_as_html is None
        assert chunks[1].metadata.text_as_html == missing_html

    @pytest.mark.parametrize(
        ("middle_text", "carried_rows", "expected_middle"),
        [
            ("Header A Body 2", 1, "Body 2"),
            ("Header AB Body 2", 1, "Header AB Body 2"),
            ("Header A Body 2", 0, "Header A Body 2"),
            ("Header A Body 2", 2, "Header A Body 2"),
        ],
    )
    def it_strips_only_a_confirmed_header_from_an_unparseable_continuation(
        self, middle_text: str, carried_rows: int, expected_middle: str
    ):
        def make_chunk(index: int, text: str, html: str, count: int) -> TableChunk:
            return TableChunk(
                text,
                metadata=ElementMetadata(
                    table_id="table-1",
                    chunk_index=index,
                    num_carried_over_header_rows=count,
                    text_as_html=html,
                ),
            )

        html = "<table><tr><th>Header A</th></tr><tr><td>Body {}</td></tr></table>"
        chunks = [
            make_chunk(0, "Header A Body 1", html.format(1), 0),
            make_chunk(1, middle_text, "invalid html", carried_rows),
            make_chunk(2, "Header A Body 3", html.format(3), 1),
        ]

        (table,) = reconstruct_table_from_chunks(chunks)

        assert table.text == f"Header A Body 1 {expected_middle} Body 3"
        assert table.metadata.text_as_html is None
        assert chunks[1].text == middle_text

        # Without a parseable continuation to confirm the header, preserve the original text.
        (unconfirmed,) = reconstruct_table_from_chunks(chunks[:2])
        assert unconfirmed.text == f"Header A Body 1 {middle_text}"

    @pytest.mark.parametrize("invalid_index", [0, 1])
    def it_keeps_the_full_text_when_a_chunk_has_invalid_html(self, invalid_index: int):
        chunks = [
            TableChunk(
                text,
                metadata=ElementMetadata(
                    table_id="table-1",
                    chunk_index=index,
                    text_as_html=f"<table><tr><td>{text}</td></tr></table>",
                ),
            )
            for index, text in enumerate(["first", "second"])
        ]
        chunks[invalid_index].metadata.text_as_html = "not valid html"

        (table,) = reconstruct_table_from_chunks(chunks)

        assert table.text == "first second"
        assert table.metadata.text_as_html is None
        assert chunks[invalid_index].metadata.text_as_html == "not valid html"

    def it_reconstructs_a_table_with_a_standalone_caption_chunk_and_repeated_headers(self):
        caption = "X" * 58
        values = ["a" * 45, "b" * 45, "c" * 45]
        rows = "".join(f"<tr><td>{value}</td></tr>" for value in values)
        html = (
            f"<table><caption>{caption}</caption>"
            f"<thead><tr><th>ID</th></tr></thead><tbody>{rows}</tbody></table>"
        )
        source_text = f"{caption} ID " + " ".join(values)
        chunks = chunk_elements(
            [Table(source_text, metadata=ElementMetadata(text_as_html=html))],
            max_characters=60,
            repeat_table_headers=True,
        )
        assert chunks[0].text == caption
        assert [c.metadata.num_carried_over_header_rows for c in chunks] == [0, 0, 1, 1]

        (reconstructed,) = reconstruct_table_from_chunks(chunks)

        assert reconstructed.text == source_text
        assert reconstructed.metadata.text_as_html is not None
        assert reconstructed.metadata.text_as_html.startswith(
            f"<table><caption>{caption}</caption><thead><tr><th>ID</th></tr></thead>"
        )

        # -- losing HTML on a middle continuation still strips the confirmed repeated header --
        chunks[2].metadata.text_as_html = "invalid html"
        (fallback,) = reconstruct_table_from_chunks(chunks)
        assert fallback.text == source_text
        assert fallback.metadata.text_as_html is None


class Describe_add_chunking_strategy:
    """Unit-test suite for `unstructured.chunking.add_chunking_strategy()` decorator."""

    def it_dispatches_the_partitioned_elements_to_the_indicated_chunker(self):
        decorated_partitioner = add_chunking_strategy(partition_this)

        chunks = decorated_partitioner(chunking_strategy="basic")

        assert chunks == [CompositeElement("Lorem ipsum.\n\nSit amet.")]

    def but_it_skips_dispatch_when_no_chunking_strategy_is_specified(self):
        decorated_partitioner = add_chunking_strategy(partition_this)

        elements = decorated_partitioner()

        assert elements == [Text("Lorem ipsum."), Text("Sit amet.")]


class Describe_chunk:
    """Unit-test suite for `unstructured.chunking.dispatch.chunk()` function."""

    @pytest.mark.parametrize("strategy", ["basic", "by_title"])
    def it_preserves_the_callers_ancestry_when_rechunking(self, strategy: str):
        class Original(Text):
            def __deepcopy__(self, memo):
                raise AssertionError("Rechunking copied a discarded ancestor")

        source = Original("A paragraph.", metadata=ElementMetadata(page_number=3))
        (first,) = chunk([source], strategy)
        ancestry = first.metadata.orig_elements
        assert ancestry is not None
        assert ancestry[0] is source
        expected = first.to_dict()
        del expected["metadata"]["orig_elements"]

        (second,) = chunk([first], strategy)

        assert first.metadata.orig_elements is ancestry
        assert ancestry == [source]
        stored = ElementMetadata.from_dict(second.to_dict()["metadata"]).orig_elements
        assert stored is not None
        assert [element.to_dict() for element in stored] == [expected]

    def it_dispatches_to_the_chunker_registered_for_the_chunking_strategy(self):
        register_chunking_strategy("by_something_else", chunk_by_something_else)
        kwargs = {
            "max_characters": 750,
            # -- unused kwargs shouldn't cause a problem; in general `kwargs` will contain all
            # -- keyword arguments used in the partitioning call.
            "foo": "bar",
        }

        chunks = chunk([Text("Lorem"), Text("Ipsum")], "by_something_else", **kwargs)

        assert chunks == [
            CompositeElement("chunked 2 elements with `(max_characters=750, whizbang=None)`")
        ]

    def it_raises_when_the_requested_chunking_strategy_is_not_registered(self):
        with pytest.raises(
            ValueError,
            match="unrecognized chunking strategy 'foobar'",
        ):
            chunk(elements=[], chunking_strategy="foobar")


class Describe_ChunkerSpec:
    """Unit-test suite for `unstructured.chunking.dispatch._ChunkerSpec` objects."""

    def it_provides_access_to_the_chunking_function(self):
        spec = _ChunkerSpec(chunk_by_something_else)
        assert spec.chunker is chunk_by_something_else

    def it_knows_which_keyword_args_the_chunking_function_can_accept(self):
        spec = _ChunkerSpec(chunk_by_something_else)
        assert spec.kw_arg_names == ("max_characters", "whizbang")


# -- MODULE-LEVEL FIXTURES -----------------------------------------------------------------------


def chunk_by_something_else(
    elements: Iterable[Element],
    max_characters: Optional[int] = None,
    whizbang: Optional[float] = None,
) -> list[Element]:
    """A "fake" minimal chunker suitable for use in tests."""
    els = list(elements)
    return [
        CompositeElement(
            f"chunked {len(els)} elements with"
            f" `(max_characters={max_characters}, whizbang={whizbang})`"
        )
    ]


def partition_this(**kwargs: Any) -> list[Element]:
    """A fake partitioner."""
    return [Text("Lorem ipsum."), Text("Sit amet.")]
