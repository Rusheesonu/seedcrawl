import math

import pytest

from seedcrawl import frontier
from seedcrawl.config import W_INLINK
from seedcrawl.llm import ToolResult
from seedcrawl.priority import TermExpansion, TermExpansionError, expand_terms, priority, text_match
from tests.test_frontier import make_job


class FakeCaller:
    def __init__(self, terms, usd=0.0004):
        self.result = ToolResult({"terms": terms}, usd)
        self.calls = []

    async def tool_call(self, *, system, prompt, tool, max_tokens):
        self.calls.append(prompt)
        return self.result


def test_text_match_full_when_quarter_present():
    terms = ["coffee", "roaster", "single origin"]
    assert text_match(terms, "Small batch coffee roaster, single origin beans") == 1.0


def test_text_match_unrelated_is_zero():
    assert text_match(["coffee", "roaster"], "Plumbing supplies and pipes") == 0.0


def test_text_match_empty_inputs():
    assert text_match([], "coffee") == 0.0
    assert text_match(["coffee"], "") == 0.0


def test_text_match_whole_words_only_and_case_insensitive():
    assert text_match(["tea"], "We love STEAM engines") == 0.0
    assert text_match(["tea"], "We love TEA") == 1.0


def test_text_match_phrase_counts_double():
    terms = ["a", "b", "c", "d", "e", "f", "g", "single origin"]
    # weighted total 9; one word hit is 1 / 2.25, one phrase hit is 2 / 2.25
    assert text_match(terms, "a") == pytest.approx(1 / 2.25)
    assert text_match(terms, "single origin") == pytest.approx(2 / 2.25)


def test_priority_ordering():
    assert priority(1, 1, 7, 0) > priority(1, 1, 0, 0) > priority(0, 0, 0, 4)


def test_priority_formula():
    expected = 0.45 * 0.5 + 0.25 * 0.4 + 0.20 * (math.log2(4) / 3) - 0.10 * (2 / 4)
    assert priority(0.5, 0.4, 3, 2) == pytest.approx(expected)


async def test_expand_terms_cleans_and_dedupes():
    caller = FakeCaller(["Coffee ", "roaster", "coffee", "", "  ", "Single Origin"])
    expansion = await expand_terms("coffee roasters", caller)
    assert expansion == TermExpansion(["coffee", "roaster", "single origin"], 0.0004)
    assert "coffee roasters" in caller.calls[0]


async def test_expand_terms_trims_to_forty():
    caller = FakeCaller([f"term{i}" for i in range(60)])
    assert len((await expand_terms("x", caller)).terms) == 40


def inlink_delta(n):
    f = lambda k: min(1, math.log2(1 + k) / 3)
    return W_INLINK * (f(n + 1) - f(n))


def add_home(conn, domain, prio):
    frontier.claim_domain(conn, "j1", domain, 1, None, None, prio)
    frontier.enqueue(conn, "j1", f"https://{domain}/", domain, "home", prio)


def home_priority(conn, domain):
    return conn.execute(
        "SELECT priority FROM frontier WHERE domain = %s AND kind = 'home'", (domain,)
    ).fetchone()[0]


def test_inlink_raises_queued_home_priority_by_exact_delta(conn):
    make_job(conn)
    add_home(conn, "a.com", 0.3)
    frontier.add_relevant_inlink(conn, "j1", "a.com")
    assert home_priority(conn, "a.com") == pytest.approx(0.3 + inlink_delta(0))
    frontier.add_relevant_inlink(conn, "j1", "a.com")
    assert home_priority(conn, "a.com") == pytest.approx(0.3 + inlink_delta(0) + inlink_delta(1))
    domain_priority, inlinks = conn.execute(
        "SELECT priority, inlinks_relevant FROM domains WHERE domain = 'a.com'"
    ).fetchone()
    assert inlinks == 2
    assert domain_priority == pytest.approx(home_priority(conn, "a.com"))


def test_inlink_leaves_leased_row_untouched(conn):
    make_job(conn)
    add_home(conn, "a.com", 0.3)
    frontier.lease(conn, "w")
    frontier.add_relevant_inlink(conn, "j1", "a.com")
    assert home_priority(conn, "a.com") == 0.3
    assert conn.execute("SELECT inlinks_relevant FROM domains").fetchone()[0] == 1


def test_inlink_in_fifo_job_only_counts(conn):
    make_job(conn, mode="fifo")
    add_home(conn, "a.com", 0.3)
    frontier.add_relevant_inlink(conn, "j1", "a.com")
    assert home_priority(conn, "a.com") == 0
    assert conn.execute("SELECT inlinks_relevant FROM domains").fetchone()[0] == 1


def test_text_match_terms_with_punctuation():
    assert text_match(["c++"], "I write c++ daily") == 1.0
    assert text_match(["c#"], "senior C# developer") == 1.0
    assert text_match(["java"], "I write javascript") == 0.0


def test_text_match_phrase_across_newline():
    assert text_match(["single origin"], "single\n  origin beans") == 1.0


@pytest.mark.parametrize("payload", [{"terms": "coffee"}, {"terms": None}, {}, {"terms": []}, {"terms": [1, " "]}])
async def test_expand_terms_rejects_unusable_result(payload):
    caller = FakeCaller([])
    caller.result = ToolResult(payload, 0.0)
    with pytest.raises(ValueError, match="no usable terms"):
        await expand_terms("x", caller)


async def test_expand_terms_failure_carries_the_cost_of_the_call():
    caller = FakeCaller([])
    caller.result = ToolResult({"terms": []}, 0.0007)
    with pytest.raises(TermExpansionError) as failure:
        await expand_terms("x", caller)
    assert failure.value.usd == 0.0007
