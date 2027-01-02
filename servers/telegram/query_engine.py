"""Free-language query planning, Hebrew morphological matching, and repost deduplication.

Fits into MCPX as the zero-dependency NLP and ranking engine in `servers/telegram/`,
compensating for Telegram's literal prefix-only search via anchor selection, bounded
Hebrew proclitic/ktiv-male normalization, multi-concept scoring, and repost grouping.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import hashlib
import math
import re
from typing import Any
import unicodedata

from models import TelegramMessage

# Hebrew niqqud / cantillation marks (\u0591-\u05C7).
_HEBREW_NIQQUD_RE = re.compile(r"[\u0591-\u05c7]")
_QUOTED_PHRASE_RE = re.compile(r'"([^"]+)"')
_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0590-\u05ff\u0600-\u06ff\u0400-\u04ff'\"״׳_-]+")
_HEBREW_CHAR_RE = re.compile(r"[\u05d0-\u05ea]")
_PUNCT_QUOTES_RE = re.compile(r"['\"״׳]")
_URL_STRIP_RE = re.compile(r"https?://\S+|t\.me/\S+", re.IGNORECASE)
_EMOJI_STRIP_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]")
_TRAILING_HANDLE_RE = re.compile(r"(?:^|\s)(?:@[A-Za-z][A-Za-z0-9_]{3,31}|👇+|🔗+|📡+)\s*$")

_HEBREW_FINAL_FOLD = str.maketrans("ךםןףץ", "כמנפצ")

# Explicit allow-list of real Hebrew proclitics (never strips arbitrary verb prefixes like הת).
_PREFIXES_3 = (
    "ובה",
    "ולה",
    "ומה",
    "וכה",
    "ושב",
    "ושה",
    "ושל",
    "ושמ",
    "שבה",
    "שלה",
    "שמה",
    "כשב",
    "כשה",
    "כשל",
    "וכש",
)
_PREFIXES_2 = (
    "וה",
    "וב",
    "ול",
    "וכ",
    "ומ",
    "וש",
    "שה",
    "שב",
    "של",
    "שכ",
    "שמ",
    "מה",
    "בה",
    "לה",
    "כה",
    "כש",
)
_PREFIXES_1 = ("ו", "ה", "ב", "ל", "כ", "מ", "ש")
_SUFFIXES_2 = ("ים", "ות", "ית", "יי")

HEBREW_STOPWORDS = frozenset(
    {
        "של",
        "את",
        "על",
        "עם",
        "אל",
        "מן",
        "כי",
        "גם",
        "לא",
        "כן",
        "או",
        "אבל",
        "אך",
        "אם",
        "לו",
        "לה",
        "הם",
        "הן",
        "הוא",
        "היא",
        "אני",
        "אנחנו",
        "אתה",
        "אתם",
        "זה",
        "זאת",
        "אלה",
        "אלו",
        "אשר",
        "כפי",
        "בין",
        "לפי",
        "נגד",
        "בעד",
        "בתוך",
        "מתוך",
        "לפני",
        "אחרי",
        "תחת",
        "מעל",
        "כל",
        "כמה",
        "יותר",
        "פחות",
        "מאוד",
        "רק",
        "עוד",
        "כבר",
        "אז",
        "כך",
        "היה",
        "היתה",
        "היו",
        "יהיה",
        "להיות",
        "יש",
        "אין",
        "מה",
        "מי",
        "איך",
        "למה",
        "מדוע",
        "מתי",
        "איפה",
        "האם",
        "לגבי",
        "אודות",
        "בנושא",
        "בעניין",
        "עלפי",
    }
)

ENGLISH_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "he",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "she",
        "that",
        "the",
        "their",
        "they",
        "this",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "about",
        "into",
        "over",
        "after",
        "before",
        "between",
        "regarding",
    }
)


def normalize_for_search(text: str) -> str:
    """Normalize NFKC, strip Hebrew niqqud, fold Latin case, and collapse whitespace."""
    norm = unicodedata.normalize("NFKC", text or "")
    norm = _HEBREW_NIQQUD_RE.sub("", norm)
    norm = norm.lower()
    return " ".join(norm.split())


def contains_hebrew(text: str) -> bool:
    return bool(_HEBREW_CHAR_RE.search(text or ""))


def fold_final_hebrew(token: str) -> str:
    """Fold final Hebrew letters (ךםןףץ -> כמנפצ) for stem comparisons."""
    return token.translate(_HEBREW_FINAL_FOLD)


def _clean_token_punct(token: str) -> str:
    return _PUNCT_QUOTES_RE.sub("", token).strip("-_")


def strip_hebrew_prefixes(token: str) -> set[str]:
    """Return token and valid proclitic-stripped Hebrew stems (stem len >= 3)."""
    cleaned = _clean_token_punct(token)
    if not cleaned:
        return set()
    folded = fold_final_hebrew(cleaned)
    forms: set[str] = {cleaned, folded}
    if not contains_hebrew(cleaned):
        return forms

    for prefix_group in (_PREFIXES_3, _PREFIXES_2, _PREFIXES_1):
        for prefix in prefix_group:
            if cleaned.startswith(prefix) and len(cleaned) - len(prefix) >= 3:
                stem = cleaned[len(prefix) :]
                forms.add(stem)
                forms.add(fold_final_hebrew(stem))
    return forms


def hebrew_suffix_stems(stem: str) -> set[str]:
    """Strip common plural/construct Hebrew suffixes when remaining root len >= 3."""
    results: set[str] = set()
    if len(stem) >= 5 and contains_hebrew(stem):
        for suffix in _SUFFIXES_2:
            if stem.endswith(suffix) and len(stem) - len(suffix) >= 3:
                base = stem[: -len(suffix)]
                results.add(base)
                results.add(fold_final_hebrew(base))
    elif len(stem) >= 5 and stem.isascii() and stem.isalpha():
        if stem.endswith("ies") and len(stem) > 5:
            results.add(stem[:-3] + "y")
        elif stem.endswith("es") and len(stem) > 4:
            results.add(stem[:-2])
        elif stem.endswith("s") and not stem.endswith("ss"):
            results.add(stem[:-1])
        if stem.endswith("ing") and len(stem) > 6:
            results.add(stem[:-3])
        if stem.endswith("ed") and len(stem) > 5:
            results.add(stem[:-2])
    return results


def ktiv_skeleton(stem: str) -> str | None:
    """Drop internal matres lectionis (`ו`/`י`) on Hebrew stems >= 4 chars for ktiv male/haser tolerance."""
    if len(stem) < 4 or not contains_hebrew(stem):
        return None
    inner = stem[1:-1].replace("ו", "").replace("י", "")
    skel = fold_final_hebrew(stem[0] + inner + stem[-1])
    if len(skel) < 3 or skel == fold_final_hebrew(stem):
        return None
    return skel


class TokenIndex:
    """Precomputed normalized token/stem sets for fast tiered matching on a message."""

    def __init__(self, text: str) -> None:
        self.normalized = normalize_for_search(text)
        self.exact: set[str] = set()
        self.stems: set[str] = set()
        self.suffix_stems: set[str] = set()
        self.skeletons: set[str] = set()

        for match in _TOKEN_RE.finditer(self.normalized):
            raw_tok = match.group(0).strip("'\"״׳-_")
            if not raw_tok:
                continue
            self.exact.add(raw_tok)
            no_punct = _clean_token_punct(raw_tok)
            if no_punct:
                self.exact.add(no_punct)
                self.exact.add(fold_final_hebrew(no_punct))

            prefix_forms = strip_hebrew_prefixes(raw_tok)
            self.stems.update(prefix_forms)
            for form in prefix_forms:
                self.suffix_stems.update(hebrew_suffix_stems(form))
                skel = ktiv_skeleton(form)
                if skel:
                    self.skeletons.add(skel)
                for suf in hebrew_suffix_stems(form):
                    suf_skel = ktiv_skeleton(suf)
                    if suf_skel:
                        self.skeletons.add(suf_skel)


def extract_concepts(
    query: str,
    filter_terms: Sequence[str] | None = None,
) -> list[str]:
    """Extract ordered, deduplicated concept terms/phrases from natural-language query."""
    norm_query = normalize_for_search(query)
    concepts: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        cleaned = term.strip(" '\",.;:!?()[]{}")
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        concepts.append(cleaned)

    quoted_spans: list[tuple[int, int]] = []
    for match in _QUOTED_PHRASE_RE.finditer(norm_query):
        phrase = match.group(1).strip()
        if phrase:
            _add(phrase)
            quoted_spans.append(match.span())

    # Collect non-quoted tokens.
    remainder = norm_query
    if quoted_spans:
        parts: list[str] = []
        last = 0
        for start, end in quoted_spans:
            parts.append(norm_query[last:start])
            last = end
        parts.append(norm_query[last:])
        remainder = " ".join(parts)

    raw_tokens: list[str] = []
    for match in _TOKEN_RE.finditer(remainder):
        tok = match.group(0).strip("-_")
        if len(tok) < 2 and not tok.isdigit():
            continue
        raw_tokens.append(tok)

    filtered_tokens = [
        tok
        for tok in raw_tokens
        if _clean_token_punct(tok) not in HEBREW_STOPWORDS and tok not in ENGLISH_STOPWORDS
    ]
    chosen = filtered_tokens if filtered_tokens else raw_tokens
    for tok in chosen:
        _add(tok)

    if filter_terms:
        for extra in filter_terms:
            norm_extra = normalize_for_search(str(extra))
            if norm_extra:
                _add(norm_extra)

    return concepts


def _base_hebrew_stem(word: str) -> str:
    """Return likely core noun/stem by stripping at most one leading proclitic if stem >= 3."""
    cleaned = _clean_token_punct(word)
    if len(cleaned) >= 4 and contains_hebrew(cleaned):
        for prefix in _PREFIXES_2 + _PREFIXES_1:
            if cleaned.startswith(prefix) and len(cleaned) - len(prefix) >= 3:
                return cleaned[len(prefix) :]
    return cleaned


def _anchor_priority(term: str) -> tuple[int, int, int]:
    """Score a concept for specificity as a Telegram search anchor (higher is better)."""
    is_quoted = 1 if " " in term else 0
    has_acronym_quote = 1 if ('"' in term or "״" in term or "'" in term or "׳" in term) else 0
    is_numeric = 1 if term.isdigit() else 0
    base_len = len(_clean_token_punct(term))
    return (is_quoted, has_acronym_quote, -is_numeric, base_len)


def plan_server_anchors(
    query: str,
    *,
    anchor_queries: Sequence[str] | None = None,
    filter_terms: Sequence[str] | None = None,
    expand_hebrew: bool = True,
    max_queries: int = 4,
) -> tuple[list[str], list[str]]:
    """Select bounded Telegram search anchors plus full concept terms for local reranking."""
    concepts = extract_concepts(query, filter_terms=filter_terms)

    if anchor_queries:
        cleaned_explicit: list[str] = []
        seen: set[str] = set()
        for item in anchor_queries:
            norm = normalize_for_search(str(item))
            if norm and norm not in seen:
                seen.add(norm)
                cleaned_explicit.append(norm)
            if len(cleaned_explicit) >= max_queries:
                break
        if not concepts:
            concepts = list(cleaned_explicit)
        return cleaned_explicit, concepts

    if not concepts:
        return [], []

    sharpest = max(concepts, key=_anchor_priority)
    anchors: list[str] = []
    seen_anchors: set[str] = set()

    def _push(q: str) -> None:
        cleaned = q.strip()
        if cleaned and cleaned not in seen_anchors and len(anchors) < max_queries:
            seen_anchors.add(cleaned)
            anchors.append(cleaned)

    if " " in sharpest:
        _push(sharpest)
    elif expand_hebrew and contains_hebrew(sharpest):
        has_acronym = any(ch in sharpest for ch in ('"', "״", "'", "׳"))
        stripped = _clean_token_punct(sharpest)
        if has_acronym:
            _push(sharpest)
            _push(stripped)
            _push(f"ל{sharpest}")
            _push(f"ב{sharpest}")
        else:
            stem = _base_hebrew_stem(sharpest)
            _push(stem)
            _push(f"ה{stem}")
            _push(f"ב{stem}")
            _push(f"ל{stem}")
    else:
        _push(sharpest)
        for other in sorted(concepts, key=_anchor_priority, reverse=True):
            if other != sharpest and len(anchors) < 2:
                _push(other)

    return anchors, concepts


def _match_concept_tier(concept: str, index: TokenIndex) -> tuple[float, str] | None:
    """Return `(weight, match_kind)` for a single concept against a message index."""
    if " " in concept:
        clean_phrase = _clean_token_punct(concept)
        if concept in index.normalized or (clean_phrase and clean_phrase in _clean_token_punct(index.normalized)):
            return (3.0, "phrase")
        sub_terms = [t for t in concept.split() if len(t) >= 2]
        if sub_terms and all(_match_concept_tier(t, index) is not None for t in sub_terms):
            return (2.2, "phrase_terms")
        return None

    clean_c = _clean_token_punct(concept)
    folded_c = fold_final_hebrew(clean_c)
    if concept in index.exact or clean_c in index.exact or folded_c in index.exact:
        return (3.0, "exact")

    c_stems = strip_hebrew_prefixes(concept)
    if c_stems & index.stems or c_stems & index.exact:
        return (2.4, "stem")

    c_suffixes = set(c_stems)
    for st in c_stems:
        c_suffixes.update(hebrew_suffix_stems(st))
    if (c_suffixes & index.suffix_stems) or (c_suffixes & index.stems) or (c_stems & index.suffix_stems):
        return (1.8, "inflection")

    # ASCII prefix fallback (e.g. "sanction" matching "sanctions" / "sanctioned").
    if clean_c.isascii() and len(clean_c) >= 4:
        for tok in index.exact:
            if tok.isascii() and (tok.startswith(clean_c) or clean_c.startswith(tok)) and len(tok) >= 4:
                return (1.8, "prefix")

    c_skels: set[str] = set()
    for st in c_suffixes:
        sk = ktiv_skeleton(st)
        if sk:
            c_skels.add(sk)
    if c_skels & index.skeletons:
        return (1.4, "ktiv")

    return None


def _parse_msg_timestamp(date_str: str) -> float:
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def score_and_rank_messages(
    messages: Sequence[TelegramMessage],
    concept_terms: Sequence[str],
    *,
    require_any_match: bool = True,
) -> list[TelegramMessage]:
    """Score messages on concept coverage + morphological tiers + provenance tie-breakers."""
    if not concept_terms:
        return list(messages)

    now_ts = datetime.now(timezone.utc).timestamp()
    scored: list[tuple[float, float, TelegramMessage]] = []

    for msg in messages:
        # Include forward source title / chat title lightly via searchable text if needed?
        # Keep matching primarily on message text + media filename so hits reflect post content.
        searchable = msg.text or ""
        if msg.media and msg.media.filename:
            searchable = f"{searchable} {msg.media.filename}".strip()
        index = TokenIndex(searchable)

        matched: list[dict[str, str]] = []
        missing: list[str] = []
        base_score = 0.0

        for term in concept_terms:
            hit = _match_concept_tier(term, index)
            if hit is not None:
                weight, tier = hit
                base_score += weight
                matched.append({"term": term, "tier": tier})
            else:
                missing.append(term)

        if require_any_match and not matched:
            continue

        coverage_mult = 1.0 + 0.65 * max(0, len(matched) - 1)
        total_score = base_score * coverage_mult

        # Mild provenance / signal tie-breakers that never override concept coverage.
        if msg.forward_origin is None:
            total_score += 0.25
        if msg.views and msg.views > 0:
            total_score += min(0.4, 0.04 * math.log1p(msg.views))
        ts = _parse_msg_timestamp(msg.date)
        if ts > 0:
            age_days = max(0.0, (now_ts - ts) / 86400.0)
            total_score += max(0.0, 0.25 / (1.0 + age_days / 7.0))

        msg.match_info = {
            "score": round(total_score, 2),
            "matched_count": len(matched),
            "total_concepts": len(concept_terms),
            "matched_terms": matched,
            "missing_terms": missing,
        }
        scored.append((total_score, ts, msg))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored]


def _repost_keys(msg: TelegramMessage) -> list[str]:
    keys: list[str] = []
    if msg.forward_origin is not None:
        if msg.forward_origin.from_chat_id and msg.forward_origin.original_post_id:
            keys.append(f"fwd_id:{msg.forward_origin.from_chat_id}:{msg.forward_origin.original_post_id}")
        if msg.forward_origin.from_username and msg.forward_origin.original_post_id:
            keys.append(
                f"fwd_user:{msg.forward_origin.from_username.lower()}:{msg.forward_origin.original_post_id}"
            )
    else:
        if msg.chat.chat_id is not None and msg.message_id > 0:
            keys.append(f"fwd_id:{msg.chat.chat_id}:{msg.message_id}")
        if msg.chat.username and msg.message_id > 0:
            keys.append(f"fwd_user:{msg.chat.username.lower()}:{msg.message_id}")

    text = _URL_STRIP_RE.sub("", msg.text or "")
    text = _EMOJI_STRIP_RE.sub("", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    while lines and _TRAILING_HANDLE_RE.search(lines[-1]) and len(lines[-1]) <= 40:
        lines.pop()
    normalized = " ".join(normalize_for_search(" ".join(lines)).split())
    if len(normalized) >= 40:
        digest = hashlib.sha1(normalized[:180].encode("utf-8")).hexdigest()[:16]
        keys.append(f"txt:{digest}")
    return keys


def _chat_label(msg: TelegramMessage) -> str:
    if msg.chat.username:
        return f"@{msg.chat.username}"
    if msg.chat.title:
        return msg.chat.title
    return str(msg.chat.chat_id or "unknown")


def dedupe_reposts(
    messages: Sequence[TelegramMessage],
    *,
    max_aliases: int = 10,
) -> list[TelegramMessage]:
    """Collapse forwards and copy-paste reposts into the primary/earliest message."""
    groups: dict[int, list[TelegramMessage]] = {}
    first_index: dict[int, int] = {}
    key_to_gid: dict[str, int] = {}
    passthrough: list[tuple[int, TelegramMessage]] = []
    next_gid = 0

    for idx, msg in enumerate(messages):
        keys = _repost_keys(msg)
        if not keys:
            passthrough.append((idx, msg))
            continue

        matched_gids = sorted({key_to_gid[k] for k in keys if k in key_to_gid})
        if not matched_gids:
            gid = next_gid
            next_gid += 1
            groups[gid] = [msg]
            first_index[gid] = idx
        else:
            gid = matched_gids[0]
            groups[gid].append(msg)
            for other_gid in matched_gids[1:]:
                groups[gid].extend(groups.pop(other_gid))
                first_index[gid] = min(first_index[gid], first_index.pop(other_gid))
                for k, v in list(key_to_gid.items()):
                    if v == other_gid:
                        key_to_gid[k] = gid
        for k in keys:
            key_to_gid[k] = gid

    rebuilt: list[tuple[int, TelegramMessage]] = list(passthrough)
    for gid, items in groups.items():
        if len(items) == 1:
            rebuilt.append((first_index[gid], items[0]))
            continue

        # Prefer non-forwarded original post, then highest concept match count, then earliest post.
        def _primary_rank(m: TelegramMessage) -> tuple[int, int, float]:
            is_original = 1 if m.forward_origin is None else 0
            matched_cnt = int((m.match_info or {}).get("matched_count", 0))
            neg_ts = -_parse_msg_timestamp(m.date)
            return (is_original, matched_cnt, neg_ts)

        ordered = sorted(items, key=_primary_rank, reverse=True)
        winner = ordered[0]
        winner_label = _chat_label(winner)
        others: list[str] = []
        seen_labels = {winner_label}
        for other in ordered[1:]:
            label = _chat_label(other)
            if label not in seen_labels:
                seen_labels.add(label)
                others.append(label)
        winner.duplicate_count = len(items) - 1
        winner.also_posted_in = others[:max_aliases]
        rebuilt.append((first_index[gid], winner))

    rebuilt.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in rebuilt]
