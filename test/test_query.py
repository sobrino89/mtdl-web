import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import FULL_EXTRACT
from fastapi.testclient import TestClient
from test_app import Internet, settings_for
from test_downloads import MediaServer, running_app

from mtdl_web.app import create_app
from mtdl_web.filmlist.parser import open_filmlist
from mtdl_web.filmlist.store import FilmStore, match_expression
from mtdl_web.models import Film, Scope
from mtdl_web.query import Query, parse
from mtdl_web.text import index_text, search_text


def test_the_examples_of_the_mediathekviewweb_help() -> None:
    assert parse("!ard !wdr #tatort >80") == Query(
        channels=(("ard",), ("wdr",)), topics=(("tatort",),), min_seconds=4800
    )
    assert parse("!zdfinfo #weltall #universum >30") == Query(
        channels=(("zdfinfo",),), topics=(("weltall",), ("universum",)), min_seconds=1800
    )
    assert parse("!tagesschau24 <10") == Query(channels=(("tagesschau24",),), max_seconds=600)
    assert parse("!ARD !NDR #sturm,der,liebe #rote,rosen") == Query(
        channels=(("ard",), ("ndr",)), topics=(("sturm", "der", "liebe"), ("rote", "rosen"))
    )
    assert parse("+Schokolade *Berlin Nachrichten") == Query(
        words=("nachrichten",), titles=(("schokolade",),), descriptions=(("berlin",),)
    )


def test_what_the_parser_leaves_out() -> None:
    assert parse("Das Gipfeltreffen") == Query(words=("das", "gipfeltreffen"))
    # empty selectors, commas alone and bounds without a number fall away
    assert parse("  ! # + * ,, > <abc >1,5 <inf") == Query(min_seconds=90)
    assert parse(">1e400 <-5").min_seconds is None and parse("<-5").max_seconds is None
    assert parse(">99999999").min_seconds == 100_000 * 60
    assert Query().empty and parse("!!").empty is False and not parse(">0").empty


def test_phrases() -> None:
    assert parse('mord "Rote Rosen" #"Rote Rosen" #tatort !"zdf"') == Query(
        words=("mord", '"rote rosen"'), topics=(('"rote rosen"',), ("tatort",)), channels=(('"zdf"',),)
    )
    assert parse("„rote rosen“ mord") == Query(words=('"rote rosen"', "mord"))  # as phones type it
    assert parse('mord "rote ros') == Query(words=("mord", '"rote ros"'))  # still typing
    # quotes inside a word start no phrase, empty ones fall away
    assert parse('5" film" "" " "') == Query(words=('5"', 'film"'))


def test_exclusions() -> None:
    assert parse('#tatort -Münster mord -"Klare Sprache" >80') == Query(
        words=("mord",),
        topics=(("tatort",),),
        min_seconds=4800,
        excluded=(("words", ("münster",)), ("words", ('"klare sprache"',))),
    )
    assert parse('!zdf -!ZDFinfo -#sturm,der,liebe -+"Folge 1" -*berlin') == Query(
        channels=(("zdf",),),
        excluded=(
            ("channels", ("zdfinfo",)),
            ("topics", ("sturm", "der", "liebe")),
            ("titles", ('"folge 1"',)),
            ("descriptions", ("berlin",)),
        ),
    )
    assert parse(">20 ->80 -<1,5 ->abc") == Query(min_seconds=1200, excluded_seconds=((">", 4800), ("<", 90)))
    assert parse("->80 ->60 ->90 -<5 -<10").excluded_seconds == ((">", 3600), ("<", 600))
    # a hyphen inside a word, after a quote or on its own excludes nothing, neither do empty quotes
    assert parse('ku-damm nord - süd -"" -" "') == Query(words=("ku-damm", "nord", "süd"))
    assert parse('das "titanic"-rätsel') == Query(words=("das", '"titanic"', "-rätsel"))


def _tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", search_text(text))


def _has(texts: tuple[str, ...], words: tuple[str, ...]) -> bool:
    """Every word starts a word of one of the texts; a phrase stands as it is in one of them."""
    starts = re.findall(r"[^\W_]+", index_text(" ".join(texts)))

    def has(word: str) -> bool:
        wanted = _tokens(word)
        if word.startswith('"'):
            return any(t[i : i + len(wanted)] == wanted for t in map(_tokens, texts) for i in range(len(t)))
        return all(any(s.startswith(w) for s in starts) for w in wanted)

    return all(has(word) for word in words)


def _oracle(films: list[Film], text: str) -> set[int]:
    """The syntax in plain Python, to cross-check FTS5 and SQL."""
    q = parse(text)
    hits = set()
    for f in films:
        places = {
            "words": (f.topic, f.title),
            "channels": (f.channel,),
            "topics": (f.topic,),
            "titles": (f.title,),
            "descriptions": (f.description,),
        }
        if q.words and not _has(places["titles" if q.topics else "words"], q.words):
            continue
        fields = (
            ("channels", q.channels),
            ("topics", q.topics),
            ("titles", q.titles),
            ("descriptions", q.descriptions),
        )
        if not all(any(_has(places[field], g) for g in groups) for field, groups in fields if groups):
            continue
        if q.min_seconds is not None and (f.duration is None or f.duration < q.min_seconds):
            continue
        if q.max_seconds is not None and (f.duration is None or f.duration > q.max_seconds):
            continue
        if any(_has(places[field], words) for field, words in q.excluded):
            continue
        if f.duration is not None and any(
            f.duration >= seconds if bound == ">" else f.duration <= seconds for bound, seconds in q.excluded_seconds
        ):
            continue
        hits.add(f.id)
    return hits


@pytest.fixture
def store(tmp_path: Path) -> Iterator[FilmStore]:
    with FilmStore(tmp_path / "films.sqlite", index_description=True) as s, open_filmlist(FULL_EXTRACT) as reader:
        s.import_full(reader)
        yield s


QUERIES = [
    "#das,gipfeltreffen",
    "#gipfeltreffen !mdr",
    "#gipfeltreffen !ard !br",
    "!mdr das beste",
    "#werwölfe +folge,3",
    "#werwolfe +folge !br >20",
    "!3sat <5",
    "!arte.de",
    "!zdf",
    "*sträter",
    "gipfeltreffen >25 <31",
    "#phoenix #37,grad",
    "!nonsense",
    "das gipfeltreffen -dass",
    'das gipfeltreffen -"das gipfeltreffen"',
    'gipfeltreffen -"gipfeltreffen das"',
    "-gipfeltreffen",
    "!mdr -gipfeltreffen",
    "#gipfeltreffen -das -phoenix",
    'werwölfe -"folge 1"',
    '-"die größten rätsel der geschichte" werwölfe',
    '#das,gipfeltreffen -"jetzt wird\'s deep" -gesüßte',
    "gipfeltreffen -!mdr -!3sat",
    "!zdf -!zdfinfo",
    'gipfeltreffen -!"zdf"',
    "-!arte.de",
    "gipfeltreffen -#das,gipfeltreffen -!phoenix",
    'gipfeltreffen -#"das gipfeltreffen"',
    '-#"die größten rätsel der geschichte" werwölfe -folge',
    "gipfeltreffen -+gipfeltreffen",
    'werwölfe -+"folge 1" -+spezial',
    "#gipfeltreffen -*sträter",
    'gipfeltreffen -*"torsten sträter" -+best,of',
    "-*sträter -*könig -!zdf",
    '"das gipfeltreffen"',
    '"gipfeltreffen das"',
    '"folge 1" werwölfe',
    '"rätsel der geschichte" "die größten"',
    '#"das gipfeltreffen" "best of"',
    '#"das gipfeltreffen" #werwölfe +"folge 1" +trailer',
    '!"zdf" !"3sat" gipfeltreffen',
    '*"torsten sträter" -"das gipfeltreffen"',
    "gipfeltreffen ->30",
    "gipfeltreffen >25 -<27 ->31",
    "-<20 ->25 ->30 -!mdr",
]


@pytest.mark.parametrize("text", QUERIES)
def test_local_search_agrees_with_plain_python(store: FilmStore, extract_films: list[Film], text: str) -> None:
    result = store.search(text, limit=1000)
    assert {f.id for f in result.films} == _oracle(extract_films, text), text
    assert result.total == len(result.films)


def test_selectors_on_the_reference_case(store: FilmStore) -> None:
    assert store.search("das gipfeltreffen").total == 35  # unchanged without selectors
    topic = store.search("#das,gipfeltreffen", limit=100).films
    assert len(topic) == 25 and {f.topic for f in topic} == {"Das Gipfeltreffen"}
    numbered = store.search("#das,gipfeltreffen +folge", limit=100).films
    assert numbered == [f for f in topic if _has((f.title,), ("folge",))]
    assert {f.channel for f in store.search("!arte", limit=100).films} == {"ARTE.DE", "ARTE.FR"}
    assert {f.channel for f in store.search("!arte.de", limit=100).films} == {"ARTE.DE"}
    assert store.search("!nonsense").total == 0


def test_what_exclusions_leave_out(store: FilmStore) -> None:
    def titles(query: str, scope: Scope = "topic_title") -> set[str]:
        return {f.title for f in store.search(query, scope=scope, limit=1000).films}

    gone = titles("werwölfe") - titles('werwölfe -"folge 1"')
    assert gone and all(t.startswith("Folge 1:") for t in gone)  # whole words: "Folge 10" stays
    # the index holds "größten" and "wird's" several times over; the phrase still matches
    assert titles("größten") and not titles('größten -"größten rätsel"')
    assert titles("deep") - titles('deep -"wird\'s deep"') == {"Jetzt wird's deep (42)"}
    # exclusions look where the search looks
    assert not titles("#gipfeltreffen -gipfeltreffen") and titles("+folge -werwölfe", "title")
    assert len(titles("gipfeltreffen -sträter", "all")) < len(titles("gipfeltreffen -sträter"))


def test_phrases_are_whole_words_in_a_row(store: FilmStore) -> None:
    def titles(query: str, **options: Any) -> set[str]:
        return {f.title for f in store.search(query, limit=1000, **options).films}

    first = titles('"folge 1" werwölfe')
    assert first and all(t.startswith("Folge 1:") for t in first)  # not "Folge 10"
    assert titles('"das gipfeltreffen"') and not titles('"gipfeltreffen das gipfeltreffen"')
    assert titles('"wird\'s deep"') == {"Jetzt wird's deep (42)"} and titles('"größten rätsel"')
    assert (
        {f.channel for f in store.search('!"zdf"', limit=1000).films}
        == {"ZDF"}
        < {f.channel for f in store.search("!zdf", limit=1000).films}
    )
    assert store.search('"-" "," !"-" !"zdf"').total == store.search('!"zdf"').total  # nothing to look for
    assert not titles('"torsten sträter"') and titles('"torsten sträter"', scope="all")


def test_durations_can_be_left_out(store: FilmStore, extract_films: list[Film]) -> None:
    unknown = {f.id for f in extract_films if f.duration is None}
    assert store.search("->0").total == len(unknown)  # a film of unknown length is not "80 minutes or more"
    for bound in (">30", "<30"):
        assert store.search(bound).total + store.search(f"-{bound}").total == len(extract_films)


def test_channels_and_topics_can_be_left_out(store: FilmStore) -> None:
    def seen(query: str) -> tuple[set[str], set[str]]:
        films = store.search(query, limit=1000).films
        return {f.channel for f in films}, {f.topic for f in films}

    everything = seen("")
    assert {"ZDF", "ZDFinfo"} <= seen("!zdf")[0]
    assert seen("-!zdf")[0] == everything[0] - seen("!zdf")[0]  # as "!zdf", so without ZDFinfo too
    assert "ZDFinfo" in seen('!zdf -!"zdf"')[0] and "ZDF" not in seen('!zdf -!"zdf"')[0]
    assert seen('-#"das gipfeltreffen"')[1] == everything[1] - {"Das Gipfeltreffen"}
    assert store.search("gipfeltreffen -#das,gipfeltreffen").total < store.search("gipfeltreffen").total
    # an unknown channel or nothing to look for excludes nothing, not everything
    assert store.search('-!nonsense -!"nonsense" -!,, -!"-" -#,, -#"-"').total == 220
    # only the topic counts: a title that names it stays
    assert any("Gipfeltreffen" in f.title for f in store.search("-#gipfeltreffen", limit=1000).films)


def test_titles_and_descriptions_can_be_left_out(store: FilmStore) -> None:
    show = store.search("#das,gipfeltreffen", limit=1000).films
    # the topic does not count for the title, nor the title for the description
    assert store.search("#das,gipfeltreffen -+gipfeltreffen", limit=1000).films == [
        f for f in show if "gipfeltreffen" not in f.title.lower()
    ]
    without = store.search("#das,gipfeltreffen -*sträter", limit=1000).films
    assert without == [f for f in show if "sträter" not in f.description.lower()] and 0 < len(without) < len(show)
    assert store.search('#das,gipfeltreffen -*"sträter torsten"').total == len(show)  # the order counts


@pytest.mark.parametrize("text", ["*sträter", "-*sträter", '-*"torsten sträter"'])
def test_descriptions_need_their_index(tmp_path: Path, text: str) -> None:
    with FilmStore(tmp_path / "films.sqlite", index_description=False) as store:
        with pytest.raises(ValueError):
            store.search(text)
        assert store.search("-!ard -#a -+b -c").total == 0  # the other exclusions work without


def test_the_api_and_subscriptions_understand_the_syntax(tmp_path: Path, extract_films: list[Film]) -> None:
    text = "!mdr #das,gipfeltreffen >20"
    expected = _oracle(extract_films, text)
    with running_app(tmp_path, MediaServer()) as api:
        found = api.get("/api/v1/search", params={"q": text, "limit": 1000}).json()
        assert {int(f["id"]) for f in found["films"]} == expected and found["total"] == len(expected)
        draft = {"name": "Gipfeltreffen", "query": text, "conditions": []}
        preview = api.post("/api/v1/subscriptions/preview", json=draft).json()
        assert len(preview["items"]) == len(expected)


def test_query_words_are_folded_like_the_index() -> None:
    istanbul = chr(0x130) + "stanbul"  # "İ".lower() is "i" plus a combining dot
    assert match_expression(istanbul) == '{topic title} : ("istanbul"*)'
    assert match_expression("Ko" + chr(0x308) + "ln") == match_expression("Köln") == '{topic title} : ("köln"*)'


def test_subscriptions_check_their_query_before_anything_is_saved(tmp_path: Path) -> None:
    internet = Internet()
    app = create_app(
        settings_for(tmp_path, index_description=False),
        transport=httpx.MockTransport(internet.handler),
        background=False,
    )
    with TestClient(app) as api:
        for query in ("#tatort *münster", "#tatort -*münster"):
            draft: dict[str, object] = {"name": "Tatort Münster", "query": query, "conditions": []}
            for answer in (
                api.post("/api/v1/subscriptions/preview", json=draft),
                api.post("/api/v1/subscriptions", json={**draft, "skip_existing": True}),
                api.get("/api/v1/search", params={"q": query}),
            ):
                assert (answer.status_code, answer.json()["detail"]["code"]) == (400, "description_search_unavailable")
        assert api.get("/api/v1/subscriptions").json() == []  # nothing half saved
