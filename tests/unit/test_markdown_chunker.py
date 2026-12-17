import pytest

from astrbot.core.knowledge_base.chunking.fixed_size import FixedSizeChunker
from astrbot.core.knowledge_base.chunking.markdown import MarkdownChunker
from astrbot.core.knowledge_base.chunking.recursive import RecursiveCharacterChunker


@pytest.mark.asyncio
async def test_fixed_size_chunker_does_not_emit_trailing_overlap_only_chunk():
    chunker = FixedSizeChunker(chunk_size=5, chunk_overlap=3)

    assert await chunker.chunk("abcde") == ["abcde"]
    assert await chunker.chunk("abcdefgh") == ["abcde", "cdefg", "efgh"]


@pytest.mark.asyncio
async def test_markdown_chunker_preserves_heading_context():
    text = """# Guide

Intro.

## Setup

Install it.

## Usage

Run it.
"""

    chunks = await MarkdownChunker(chunk_size=80).chunk(text)

    assert any("# Guide\nIntro." in chunk for chunk in chunks)
    assert any("Guide\n\n## Setup" in chunk for chunk in chunks)
    assert any("Guide\n\n## Usage" in chunk for chunk in chunks)


@pytest.mark.asyncio
async def test_markdown_chunker_ignores_headings_inside_fenced_code():
    text = """# Real

```python
# Not a heading
print("hello")
```

## Next

Body.
"""

    chunks = await MarkdownChunker(chunk_size=120).chunk(text)

    assert not any("Not a heading\n\n# Not a heading" in chunk for chunk in chunks)
    assert any("Real\n\n## Next" in chunk for chunk in chunks)


@pytest.mark.asyncio
async def test_markdown_chunker_does_not_partially_match_deeper_headings():
    chunker = MarkdownChunker(max_heading_depth=2)

    sections = chunker._parse_sections("# Top\n\n## Sub\n\n### Deep\n\ndetails\n")

    assert len(sections) == 2
    assert "### Deep" in sections[-1].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunker", "kwargs"),
    [
        (MarkdownChunker(), {"chunk_size": 10, "chunk_overlap": 10}),
        (RecursiveCharacterChunker(), {"chunk_size": 10, "chunk_overlap": 10}),
    ],
)
async def test_chunkers_reject_overlap_that_cannot_fit(chunker, kwargs):
    with pytest.raises(ValueError, match="chunk_overlap must be less than chunk_size"):
        await chunker.chunk("some text", **kwargs)


@pytest.mark.asyncio
async def test_recursive_chunker_bounds_overlap_to_next_split_budget():
    chunker = RecursiveCharacterChunker(chunk_size=20, chunk_overlap=15)

    chunks = await chunker.chunk("a" * 10 + "\n\n" + "b" * 18)

    assert all(len(chunk) <= 20 for chunk in chunks)


@pytest.mark.asyncio
async def test_markdown_chunker_keeps_long_heading_context_within_chunk_size():
    chunk_size = 256
    text = f"# {'Parent ' * 60}\n\n## Details\n\n{'content ' * 200}"

    chunks = await MarkdownChunker(chunk_size=chunk_size).chunk(text)

    assert chunks
    assert all(len(chunk) <= chunk_size for chunk in chunks)
