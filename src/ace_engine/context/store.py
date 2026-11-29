"""Find the facts that apply to one person, one place, one moment and one question.

Retrieval has two stages, both transparent:

1. Hard filters decide what is allowed: review status, tier, expiry, vertical,
   topic, subject, season and geography. A fact that fails a filter is never
   served, however relevant its words look.
2. Ranking orders what is left: BM25 text relevance first, then local
   specificity, review depth, season match and language availability.

The store is in memory. The interface is what matters: back it with a search
engine or a vector index in production without changing callers.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from ..countries import COUNTRIES
from ..models import GeoPoint
from ..text import terms
from .schema import ContextFact, ReviewStatus, Tier


@dataclass(frozen=True)
class ContextQuery:
    text: str | None = None
    topic: str | None = None
    vertical: str | None = None
    subject: str | None = None
    location: GeoPoint | None = None
    country: str | None = None
    admin_area: str | None = None
    month: int | None = None
    language: str | None = None
    prefer_kind: str | None = None  # "action" when the person asks what to do
    min_review: ReviewStatus = ReviewStatus.SOURCED
    include_verified: bool = False  # True only for callers entitled to the verified tier
    include_expired: bool = False
    today: date | None = None
    limit: int = 5


@dataclass(frozen=True)
class ScoredFact:
    fact: ContextFact
    score: float
    relevance: float = 0.0  # BM25 component alone, 0 when the query has no text


# Words for a phone number, which every fact that gives a country's lines answers, and words for an emergency, which
# its national emergency lines answer, in English, Swahili, French and Portuguese, whatever language its pack is in.
NUMBER_WORDS = "number numbers phone hotline helpline nambari namba simu numero numeros numéro numéros número números"
EMERGENCY_WORDS = "emergency urgence urgences emergencia emergência emergencias police policia polícia ambulance ambulancia"


@dataclass
class _Index:
    """A small BM25 index over each fact's searchable text."""

    k1: float = 1.4
    b: float = 0.75
    docs: dict[str, Counter[str]] = field(default_factory=dict)
    lengths: dict[str, int] = field(default_factory=dict)
    df: Counter[str] = field(default_factory=Counter)

    def add(self, fact: ContextFact) -> None:
        tf = Counter(terms(fact.search_text()))
        # keywords and subjects are what people actually type: weight them up
        for kw in (*fact.keywords, *fact.subjects):
            for t in terms(kw):
                tf[t] += 2
        # A fact that gives emergency lines answers a request for a number, so emergency numbers in Kenya finds the
        # national lines and not the M-PESA fraud line, whose text says numbers more often.
        if fact.topic == "emergency_contacts":
            for t in terms(NUMBER_WORDS):
                tf[t] += 2
            if any("emergency" in c.queues for c in fact.contacts):
                for t in terms(EMERGENCY_WORDS):
                    tf[t] += 2
        self.docs[fact.id] = tf
        self.lengths[fact.id] = sum(tf.values())
        self.df.update(tf.keys())

    def score(self, fact_id: str, query_terms: list[str]) -> float:
        tf = self.docs.get(fact_id)
        if not tf or not query_terms:
            return 0.0
        n = len(self.docs)
        avg = sum(self.lengths.values()) / max(1, n)
        length = self.lengths[fact_id]
        total = 0.0
        for t in set(query_terms):
            f = tf.get(t, 0)
            if not f:
                continue
            idf = math.log(1 + (n - self.df[t] + 0.5) / (self.df[t] + 0.5))
            total += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * length / avg))
        return total


# Words that ask how or when, not about what: on their own they never make a fact the answer to a question
_GENERIC = frozenset({
    "best", "good", "better", "right", "time", "way", "ways", "plant", "grow", "farm", "crop", "field", "need", "want",
    "know", "use", "make", "get", "thing", "much", "many", "often", "day", "week", "month", "year", "season", "start",
    "stop", "work", "tell", "find", "give", "take", "keep", "should", "would", "could", "can", "also", "still", "now",
    "today", "tomorrow", "soon", "long", "early", "late", "new", "old", "big", "small", "first", "last", "next",
    # a reply about ACE's own answer, never a topic: that is not what I asked, wrong answer, try again
    "ask", "asked", "asking", "answer", "answered", "question", "wrong", "correct", "mean", "meant", "said", "say",
    "try", "again", "huh", "okay", "thank", "thanks", "jibu", "swali", "uliza", "nimeuliza", "réponse", "reponse",
    "demandé", "demande", "faux", "resposta", "pergunta", "perguntei", "errado", "errada",
    # how to, not what: take care of tomatoes, get rid of rats in my house
    "care", "rid", "help", "do", "doing", "done", "cause", "causes", "caused", "happen", "happens",
    "happened", "works", "enter", "entered", "come", "came", "coming", "see", "look", "looking",
    "protection", "ulinzi", "proteção", "protecao", "treat", "treatment", "traiter", "traitement", "tratar",
    "tratamento", "kutibu", "prevent", "prévenir", "prevenir", "kuzuia", "avoid", "éviter", "evitar", "nini", "gani",
    "attack", "attacks", "attacked", "attacking", "kill", "kills", "killed", "killing", "shamba", "shambani", "every",
    "each", "always", "usually", "sometimes", "all",
    "jinsi", "namna", "vipi", "kufanya", "nifanye", "tufanye", "kuhusu", "tafadhali", "comment", "como",
    # who, or how many, never what: a pregnant woman, form one, one more question
    "one", "two", "three", "form", "more", "less", "other", "kind", "type", "woman", "women", "man", "men", "person",
    "people", "mother", "father", "wife", "husband", "lady", "mama"})
_GENERIC = _GENERIC | frozenset(c.name.casefold() for c in COUNTRIES.values())  # a country is never the subject
_GENERIC = _GENERIC | frozenset(t for w in _GENERIC for t in terms(w, drop_stopwords=False))  # as the index stems them

# Words that frame a question without naming its subject: what causes aflatoxin is about aflatoxin
_FRAME = frozenset(t for w in (
    "cause", "causes", "caused", "happen", "happens", "happened",
    # Swahili words of person, place and tense that ACE's facts seldom hold: nimeona viwavijeshi shambani kwangu
    "kwangu", "kwetu", "kwake", "kwao", "yangu", "wangu", "langu", "changu", "zangu", "vyangu", "yetu", "wetu",
    "nimeona", "tumeona", "ameona", "wameona", "nikiona", "tukiona", "wameingia", "ameingia", "imeingia",
    "zimeingia", "kitu", "vitu", "kwanza", "hapa", "leo", "jana", "nipande", "tupande", "nifanye", "tufanye",
    "nini", "gani", "vipi", "sana", "tafadhali", "naomba", "nisaidie", "hivi", "huku", "kufanya", "jinsi", "namna")
    for t in terms(w, drop_stopwords=False))

def _content(text: str) -> set[str]:
    """Query terms that can carry a topic: three letters or more, and not a bare number."""
    return {t for t in terms(text) if len(t) >= 3 and not t.isdigit()}


class ContextStore:
    def on_topic(self, fact_id: str, text: str, places: frozenset[str] = frozenset(), strict: bool = False) -> bool:
        """The relevance test (2.4): is this fact about what the question asks, or does it only share a word?

        A question is off topic for a fact when the fact matches at most one of its content words and the question
        has a word that no fact in the store contains at all. Where can I donate blood matches bleeding in
        pregnancy on blood alone, and donate appears in no fact, so ACE asks the person to say more instead of
        answering about bleeding. A question whose every word ACE knows, or that matches a fact on two words or
        more, is answered as before.

        From 2.5 a match needs at least one word that says what the question is about. A fact that shares only
        generic words with a question (best, time, plant, grow, season) is never its answer: what is the best time to
        plant coffee shares only plant and time with the maize armyworm and banana wilt facts. A place name the
        caller's country knows (Homa Bay, Kiambu) still matches but is never the unknown subject. With strict, used
        for the second and third candidates, a fact must share two telling words."""
        tf = self._index.docs.get(fact_id)
        content = _content(text)
        if tf is None or not content:
            return True
        matched = {t for t in content if tf.get(t)}
        telling = matched - _GENERIC
        if matched and not telling:
            return False  # every word the fact shares is generic: plant tea, plant yam, best time
        if strict:
            return len(telling) >= 2  # a fact further down the list must share two telling words
        if len({t for t in content - _GENERIC - _FRAME - places if self._index.df[t]}) >= 2 and len(telling) < 2:
            return False  # a question about two things is not answered by a fact that shares one: my SIM card
        if len(content) < 2:
            return True
        # a place name is never the unknown subject, though it still matches: homa is fever, and part of Homa Bay
        unknown = {t for t in content if self._index.df[t] == 0} - places - _FRAME
        return not unknown or len(telling) >= 2

    def known(self, term: str) -> bool:
        """True when some fact contains this indexed term."""
        return self._index.df[term] > 0

    def shared(self, fact_id: str, text: str) -> set[str]:
        """The telling words a question shares with a fact, as the index stems them: armyworm in fall armyworm in my
        sorghum field, for the maize armyworm facts."""
        tf = self._index.docs.get(fact_id) or {}
        return {t for t in _content(text) if tf.get(t)} - _GENERIC

    def __init__(self) -> None:
        self._facts: dict[str, ContextFact] = {}
        self._index = _Index()

    def add(self, fact: ContextFact) -> None:
        if fact.id in self._facts:
            raise ValueError(f"Duplicate fact id: {fact.id}")
        self._facts[fact.id] = fact
        self._index.add(fact)

    def extend(self, facts: list[ContextFact] | tuple[ContextFact, ...]) -> None:
        for f in facts:
            self.add(f)

    def __len__(self) -> int:
        return len(self._facts)

    def __iter__(self):
        return iter(self._facts.values())

    def get(self, fact_id: str) -> ContextFact | None:
        return self._facts.get(fact_id)

    def topics(self, vertical: str | None = None) -> list[tuple[str, str]]:
        """Distinct (vertical, topic) pairs, for building menus."""
        pairs = {(f.vertical, f.topic) for f in self._facts.values()
                 if vertical is None or f.vertical == vertical}
        return sorted(pairs)

    def allowed(self, f: ContextFact, q: ContextQuery) -> bool:
        if f.tier is Tier.VERIFIED and not q.include_verified:
            return False
        if f.review_status.rank < q.min_review.rank:
            return False
        if not q.include_expired and f.is_expired(q.today):
            return False
        if q.vertical and f.vertical != q.vertical:
            return False
        if q.topic and f.topic != q.topic:
            return False
        if q.subject and f.subjects and q.subject.lower() not in f.subjects:
            return False
        if not f.applies_in_month(q.month):
            return False
        return f.scope.contains(q.location, q.country, q.admin_area)

    def query(self, q: ContextQuery) -> list[ScoredFact]:
        query_terms = terms(q.text) if q.text else []
        candidates = [f for f in self._facts.values() if self.allowed(f, q)]
        scored: list[ScoredFact] = []
        for f in candidates:
            rel = self._index.score(f.id, query_terms)
            if query_terms and rel <= 0:
                continue
            scored.append(ScoredFact(f, 0.0, rel))
        if not scored:
            return []
        top_rel = max(s.relevance for s in scored) or 1.0
        results = []
        for s in scored:
            f = s.fact
            norm = s.relevance / top_rel if query_terms else 0.0
            if query_terms and norm < 0.35:  # far weaker than the best match: off topic
                continue
            score = 4.0 * norm + 0.3 * f.review_status.rank + 0.4 * f.scope.specificity
            if f.months and q.month in f.months:
                score += 0.3
            if q.subject and f.subjects:
                score += 0.5
            if q.language and q.language in f.languages:
                score += 0.2
            if q.prefer_kind and f.kind == q.prefer_kind:
                score += 1.0
            results.append(ScoredFact(f, round(score, 4), round(s.relevance, 4)))
        results.sort(key=lambda s: (-s.score, s.fact.id))
        return results[: q.limit]
