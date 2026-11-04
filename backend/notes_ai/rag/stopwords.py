"""Query-side stopwords for the lexical branch.

The index uses the language-neutral `simple` config (no stemming, no stopwords), and query terms
are OR-ed. Without this, function words in a question ("how", "the", "do I") match nearly every
chunk and drown the content words. Only the query is filtered; if nothing is left, the original
terms are used.
"""

import re

_WORD_RE = re.compile(r"\w+", re.UNICODE)

_WORDS = """
    a about above after again all am an and any are as at be because been before being below
    between both but by can could did do does doing down during each few for from further had
    has have having he her here hers him his how i if in into is it its itself just me more most
    my myself no nor not now of off on once only or other our ours out over own same she should
    so some such than that the their theirs them then there these they this those through to too
    under until up very was we were what when where which while who whom why will with would you
    your yours note notes any anything something
    der die das den dem des ein eine einen einem einer und oder aber ist sind war waren wie was
    wo wer ich du er sie es wir ihr mein meine mit für von zu im in am an auf aus bei nicht noch
    и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только её
    мне было вот от меня ещё нет о из ему когда даже ну ли если уже или ни быть был до вас
    нибудь опять уж вам ведь там потом себя ничего ей может они тут где есть надо ней для мы
    el la los las un una unos unas y o de del en que por para con como es son mi mis tu
    le les des du et ou est sont je tu il elle nous vous ils elles mon ma mes pour avec dans sur
"""
STOPWORDS = frozenset(_WORDS.split())


def content_terms(query: str) -> str:
    words = _WORD_RE.findall(query)
    kept = [w for w in words if w.casefold() not in STOPWORDS]
    return " ".join(kept or words)
