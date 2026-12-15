"""Tokenize material text and extract distinct query terms."""
from collections.abc import Iterator
from hashlib import sha256
from io import BytesIO
import re

import jieba


# Jieba's default cache can outlive its dictionary. Fingerprint and parse
# the same immutable bytes, even if the installed file later changes.
_TOKENIZER = jieba.Tokenizer()
with _TOKENIZER.get_dict_file() as _dictionary:
    _DICTIONARY_BYTES = _dictionary.read()
DICTIONARY_DIGEST = sha256(_DICTIONARY_BYTES).hexdigest()


def _cut_for_search(text: str) -> Iterator[str]:
    if not _TOKENIZER.initialized:
        with _TOKENIZER.lock:
            if not _TOKENIZER.initialized:
                _TOKENIZER.FREQ, _TOKENIZER.total = _TOKENIZER.gen_pfdict(BytesIO(_DICTIONARY_BYTES))
                _TOKENIZER.initialized = True
    return _TOKENIZER.cut_for_search(text)


_HAN = re.compile(
    r"[\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U0002ee5f\U0002f800-\U0002fa1f\U00030000-\U000323af]"
)
_HAN_RUN = re.compile(f"({_HAN.pattern}+)")
_QUOTES = ("《》", "〈〉", "「」", "『』", "“”", "‘’", '""', "''")
_QUOTED = [
    re.compile(re.escape(pair[0]) + "([^" + re.escape(pair[1]) + "]*)" + re.escape(pair[1]))
    for pair in _QUOTES
]
_DECIMAL = re.compile(r"\d+")
# Numeric syntax protects whole adjacent digit runs.
_JOIN = r"(?:[.,:：，．／/‐‑‒–—―~～－−至到-])"
_LEFT_NUMBER = re.compile(r"\d\s*" + _JOIN + r"\s*\Z")
_RIGHT_NUMBER = re.compile(r"\s*" + _JOIN + r"\s*\d")
_LEFT_MARK = re.compile(r"(?:第|[+\-−＋－±#＃$€£¥￥@])\s*\Z")
_LEFT_ID = re.compile(r"[a-z][a-z0-9]*[._/-]?\Z")
_RIGHT_ID = re.compile(r"[._/-]?[a-z]")
_UNIT = re.compile(
    r"\s*(?:[%％‰‱°℃℉]|年|月|日|号|號|时|時|点|點|分|秒|周|週|天|季|岁|歲|"
    r"小时|小時|分钟|分鐘|毫秒|世纪|世紀|倍|元|万|萬|亿|億|次|个|個|页|頁|"
    r"(?:公|千|毫|厘|分|微|纳|奈)?(?:米|克|升|秒|赫兹|赫茲|瓦|帕|伏|安|欧姆|歐姆)|"
    r"公斤|公里|英寸|英呎|英尺|英里|磅|吨|噸|摄氏度|攝氏度|华氏度|華氏度|度|"
    r"(?:[kmgtnuμµc]?(?:hz|g|m|s|l|b|w|v|a|pa)|[kmgt]ib|kg|lb|ft|in|min|hr|h)"
    r"(?![a-z]))"
)


def _filter_terms(folded_query: str, original_terms: list[str]) -> list[str]:
    if not _HAN.search(folded_query):
        return original_terms
    words = re.findall(r"\w", folded_query)
    if len(words) <= 3 and all(_HAN.fullmatch(ch) for ch in words):
        return original_terms

    protected = set()
    for quote in _QUOTED:
        for interior in quote.findall(folded_query):
            protected.update(_HAN.findall(interior))
            protected.update(_DECIMAL.findall(interior))
    for match in _DECIMAL.finditer(folded_query):
        left = folded_query[:match.start()]
        right = folded_query[match.end():]
        if (_LEFT_NUMBER.search(left) or _RIGHT_NUMBER.match(right)
                or _LEFT_MARK.search(left) or _LEFT_ID.search(left)
                or _RIGHT_ID.match(right) or _UNIT.match(right)):
            protected.add(match.group())

    kept = [
        term for term in original_terms
        if term in protected or (not _HAN.fullmatch(term) and not term.isdecimal())
    ]
    return kept or original_terms


def iter_terms(folded_text: str) -> Iterator[str]:
    """Preserve occurrences, including overlapping search terms, before query filtering."""
    for span in re.findall(r"\w+", folded_text):
        for part in _HAN_RUN.split(span):
            if _HAN_RUN.fullmatch(part):
                yield from (term for term in _cut_for_search(part) if term)
            elif part:
                yield part


def query_terms(folded_query: str) -> list[str]:
    terms = list(dict.fromkeys(iter_terms(folded_query)))
    return _filter_terms(folded_query, terms or [folded_query])
