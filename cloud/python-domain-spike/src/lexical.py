"""Use the accepted Japanese word segmentation without external inference."""
from __future__ import annotations

import unicodedata

_STOP = frozenset({"したい", "する", "ため", "こと", "よう", "できる", "ない", "もの", "という", "たい"})


def query_from_segments(segments) -> str:
    terms = []
    seen = set()
    for word, is_word in segments:
        if (
            not is_word or not isinstance(word, str) or len(word) < 2 or word in _STOP
            or not all(unicodedata.category(char)[0] in {"L", "N"} for char in word)
            or word in seen
        ):
            continue
        seen.add(word)
        terms.append('"' + word + '"')
    if not terms:
        raise ValueError("query has no lexical terms")
    return " OR ".join(terms)


def japanese_lexical_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip() or len(query) > 512:
        raise ValueError("invalid search query")
    # Lazy imports keep CPython route tests independent of the deployed FFI.
    from js import Intl, Object
    from pyodide.ffi import to_js
    segmenter = Intl.Segmenter.new(
        "ja", to_js({"granularity": "word"}, dict_converter=Object.fromEntries),
    )
    return query_from_segments((str(item.segment), bool(item.isWordLike)) for item in segmenter.segment(query))
