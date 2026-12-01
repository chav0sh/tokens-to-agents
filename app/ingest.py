"""Chapter 9: one real document through the whole indexing pipeline, printing what each stage produces.

The document is travel-policy.pdf: two pages printed from travel-policy.html with Edge, with a running header
and footer, a table across the page break and a form code wrapped at its hyphen. No model call, no key.

    uv run python app/ingest.py

To rebuild the PDF after editing the HTML (Edge, headless; Chrome takes the same flags):
    msedge --headless --no-pdf-header-footer --print-to-pdf=travel-policy.pdf travel-policy.html
"""

import functools
import re
from pathlib import Path

from fastembed import TextEmbedding
from pypdf import PdfReader
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

PDF = Path(__file__).parent / "travel-policy.pdf"
DOC = "Travel and expenses policy"
MAX_TOKENS = 200  # the small end of "a few hundred": one section of this document is longer, so it must be cut
QUESTION = "Can I book business class on an overnight flight?"
# "3. Air travel": a number, then a title with no full stop. The first version, r"^\d+\. [A-Z]", also matched
# "140. A receipt must show ...", the line after a form code the layout had wrapped as "FIN-" / "140".
HEADING = re.compile(r"^\d{1,2}\. [A-Z][^.]*$")


@functools.cache
def embedder() -> TextEmbedding:
    return TextEmbedding("BAAI/bge-small-en-v1.5")  # the same model as the docs assistant


def count_tokens(text: str) -> int:
    """Tokens as the embedding model counts them; its input limit is 512."""
    return embedder().token_count(text)


# --- 1. Load: one string per page, exactly as the PDF library returns it. ---


def load() -> list[str]:
    return [page.extract_text() for page in PdfReader(PDF).pages]


# --- 2. Clean: drop the header and footer, rejoin the lines the page layout wrapped. ---


def clean(pages: list[str]) -> list[tuple[int, str]]:
    """(page number, line) pairs without the lines repeated on every page."""

    def shape(line: str) -> str:
        return re.sub(r"\d+", "#", line)  # "Page 1 of 2" and "Page 2 of 2" have the same shape

    lines_per_page = [page.splitlines() for page in pages]
    on_every_page = set.intersection(*({shape(line) for line in lines} for lines in lines_per_page))
    return [
        (number, line.strip())
        for number, lines in enumerate(lines_per_page, start=1)
        for line in lines
        if shape(line) not in on_every_page
    ]


def join_lines(lines: list[str]) -> str:
    """Wrapped lines back into running text. A line ending in "-" was a word or code cut by the layout."""
    text = ""
    for line in lines:
        # shortcut: every trailing hyphen is treated as a wrap; a real hyphenated word at a line end would merge.
        text += line if text.endswith("-") or not text else " " + line
    return text


# --- 3. Split: by section first; a section over MAX_TOKENS is cut between sentences. ---


def sections(lines: list[tuple[int, str]]) -> list[dict]:
    found = []
    for page, line in lines:
        if HEADING.match(line):
            found.append({"section": line, "page": page, "lines": []})
        elif found:  # lines before the first heading are the title and the version line
            found[-1]["lines"].append(line)
    return [{"section": s["section"], "page": s["page"], "text": join_lines(s["lines"])} for s in found]


def split(section: dict, overlap: int) -> list[str]:
    """The section whole if it fits; otherwise packs of sentences, each repeating `overlap` sentences."""
    if count_tokens(section["text"]) <= MAX_TOKENS:
        return [section["text"]]
    sentences = re.split(r"(?<=[.;:])\s+(?=[A-Z])", section["text"])
    chunks, current = [], []
    for sentence in sentences:
        if current and count_tokens(" ".join([*current, sentence])) > MAX_TOKENS:
            chunks.append(" ".join(current))
            current = current[len(current) - overlap :] if overlap else []
        current.append(sentence)
    chunks.append(" ".join(current))
    return chunks


# --- 4. Label: what the answer cites and the search filters on, and the title inside the text. ---


def label(overlap: int) -> list[dict]:
    chunks = []
    for section in sections(clean(load())):
        for text in split(section, overlap):
            chunks.append(
                {
                    "id": len(chunks) + 1,
                    "doc": DOC,
                    "version": 3,
                    "section": section["section"],
                    "page": section["page"],
                    "text": f"{DOC}, {section['section']}: {text}",
                }
            )
    return chunks


# --- 5 and 6. Embed and store: one Qdrant point per chunk, then one search. ---


def index(chunks: list[dict]) -> QdrantClient:
    qdrant = QdrantClient(":memory:")
    qdrant.create_collection("travel", vectors_config=VectorParams(size=384, distance=Distance.COSINE))
    vectors = [[float(x) for x in v] for v in embedder().embed([c["text"] for c in chunks])]
    qdrant.upsert(
        "travel", points=[PointStruct(id=c["id"], vector=v, payload=c) for c, v in zip(chunks, vectors, strict=True)]
    )
    return qdrant


def search(qdrant: QdrantClient, question: str) -> list[tuple[int, float, str]]:
    vector = [float(x) for x in next(iter(embedder().embed([question])))]
    hits = qdrant.query_points("travel", query=vector, limit=3).points
    return [(int(hit.id), round(hit.score, 2), (hit.payload or {})["text"]) for hit in hits]


def body(chunk: dict) -> str:
    return chunk["text"].split(": ", 1)[1]  # the text without the "doc, section: " label in front


def main() -> None:
    pages = load()
    print(f"1. LOAD  {len(pages)} pages of text. Where page 1 meets page 2, as the PDF library returns it:")
    print("   " + "\n   ".join(pages[0].splitlines()[-2:] + pages[1].splitlines()[:3]))

    lines = clean(pages)
    found = sections(lines)
    hotels, claims = found[3]["text"], found[5]["text"]
    print(f"\n2. CLEAN  {sum(len(p.splitlines()) for p in pages) - len(lines)} lines dropped (on every page);")
    print("   wrapped lines rejoined. The table, now running text:")
    print("   …" + hotels[hotels.index("City") : hotels.index("Any other")] + "…")
    print("   The form code the layout cut in two:  …" + claims[claims.index("Claims") : claims.index(". A")] + ".")

    print(f"\n3. SPLIT  by section; a section over {MAX_TOKENS} tokens is cut between sentences.")
    for section in found:
        print(f"   {section['section']:26} {count_tokens(section['text']):3} tokens")
    for overlap in (0, 1):
        air = [c for c in label(overlap) if c["section"] == "3. Air travel"]
        print(f"   Section 3 with an overlap of {overlap} sentence:")
        for chunk in air:
            text = body(chunk)
            print(f"     chunk {chunk['id']}, {count_tokens(text)} tokens: {text[:60]} … {text[-60:]}")

    chunks = label(overlap=1)
    print("\n4. LABEL  chunk 4 as stored, its payload:")
    print("   " + str({**chunks[3], "text": chunks[3]["text"][:80] + " …"}))

    print(f"\n5. EMBED  {len(chunks)} chunks, each one vector of 384 numbers. Chunk 4 starts:")
    print("   ", [round(float(x), 3) for x in next(iter(embedder().embed([chunks[3]["text"]])))[:4]])

    print(f"\n6. STORE AND SEARCH  “{QUESTION}”, top 3:")
    for overlap in (0, 1):
        print(f"   Overlap of {overlap} sentence:")
        for chunk_id, score, text in search(index(label(overlap)), QUESTION):
            print(f"     chunk {chunk_id}  {score:.2f}  {body({'text': text})[:70]} …")


if __name__ == "__main__":
    main()
