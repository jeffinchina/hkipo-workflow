"""Exact, reviewed issuer spellings for rendered copies of mobile submissions.

Add only verified whole-name mistakes. Never infer a different issuer from a
shared syllable, edit distance, or the stock that happened to trigger the mail.
"""
from collections import Counter
import re


# HKEX prospectus cover, 07682 保濟元和(TCM)有限公司, 2026-12-08.
# https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1208/2026120800018_c.pdf
# Preserve the script of 濟/济. Only the mistaken first character changes.
_CORRECTIONS = {
    '宝济元和': ('保济元和', '07682'),
    '寶濟元和': ('保濟元和', '07682'),
    '寶济元和': ('保济元和', '07682'),
    '宝濟元和': ('保濟元和', '07682'),
}

# Skip direct quotations, literal text, links and handles. A Chinese name can
# touch a verb or another Chinese word, so a word-boundary test would miss it.
_TOKENS = re.compile(
    r'(?i:(?:https?://|www\.|mailto:)[^\s<>，。！？、；“”‘’]+)'
    r'|“[^“”\r\n]*”|‘[^‘’\r\n]*’|「[^「」\r\n]*」|『[^『』\r\n]*』'
    r'|"[^"\r\n]*"|`[^`\r\n]*`|[@＠][\w.-]+'
    r'|(?P<name>' + '|'.join(map(re.escape, _CORRECTIONS)) + ')')
_LITERAL_BEFORE = re.compile(
    r'(?:误写|错写|误作|误称|写作|写成|写错|打成|打错|错别字|错误名称|原文|笔误|误植|錯寫|誤寫|寫成|筆誤)'
    r'(?:为|成|了|的是)?[ \t：:]*$')
_LITERAL_AFTER = re.compile(
    r'^(?:[\w.\-]*@|[\u4e00-\u9fff]{1,10}(?:有限公司|有限责任公司|股份公司)'
    r'|[ \t，,：:]*(?:是(?:错字|错误|笔误|误写)|应(?:该)?(?:写作|改为|为)|写错|打错|→|=>))')
_CODE = r'(?:HK[.:]?)?(\d{4,5})(?:\.HK)?'
_BEFORE_CODE = re.compile(r'(?<!\d)' + _CODE + r'[)）\]】]?[ \t]*$', re.I)
_AFTER_CODE = re.compile(r'^[ \t]*[(（\[【]' + _CODE + r'[)）\]】]', re.I)
_COMPARISON = re.compile(r'[ \t，,]*(?:和|跟|与|與|还是|不是|而非|而是|不等于|≠|/|、)[ \t]*')


def _matches(text):
    if not any(alias in text for alias in _CORRECTIONS):
        return
    for match in _TOKENS.finditer(text):
        alias = match['name']
        if not alias:
            continue
        correct, code = _CORRECTIONS[alias]
        before = text[max(0, match.start() - 32):match.start()]
        after = text[match.end():match.end() + 32]
        if _LITERAL_BEFORE.search(before) or _LITERAL_AFTER.match(after):
            continue
        # An explicit contrast between two spellings is not a typo to erase.
        if any(_COMPARISON.fullmatch(context) for context in
               (before.rpartition(correct)[2] if correct in before else '',
                after.partition(correct)[0] if correct in after else '')):
            continue
        if any(m and m[1].zfill(5) != code for m in (_BEFORE_CODE.search(before), _AFTER_CODE.match(after))):
            continue
        yield match, correct, code


def correct_company_names(text: str) -> str:
    """Correct verified names only, leaving every other character intact."""
    parts = []
    start = 0
    for match, correct, _ in _matches(text):
        parts.extend((text[start:match.start()], correct))
        start = match.end()
    parts.append(text[start:])
    return ''.join(parts)


def company_name_changes(text: str) -> list[dict]:
    """Summarize edits in first appearance order without copying author prose."""
    counts = Counter((match['name'], correct, code) for match, correct, code in _matches(text))
    return [{'from': alias, 'to': correct, 'count': count, 'stock_code': code}
            for (alias, correct, code), count in counts.items()]
