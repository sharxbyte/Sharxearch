"""From server/orchestrator:  python -m unittest discover -s tests   (no network, no model)"""
import asyncio
import unittest

from sharxearch import answers, pages
from sharxearch.answers import Source


def html(body: str, head: str = "") -> bytes:
    return f"<html><head><title>T</title>{head}</head><body>{body}{'<p>Plenty of ordinary text here.</p>' * 20}</body></html>".encode()


def src(site, kind="web", read=True, quote=""):
    return Source({"kind": kind, "url": f"https://{site}/", "domain": site, "score": 1}, "x" * 100, kind in answers.STRONG, read, site, quote)


class FakeModel:
    """Answers each structured request with the next canned reply."""
    model = expand_model = answer_model = "fake"

    def __init__(self, *replies):
        self.replies = list(replies)

    async def _chat_json(self, *a, **kw):
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Pages(unittest.TestCase):
    def test_question_without_answers(self):
        ld = '<script type="application/ld+json">{"@type":"QAPage","mainEntity":{"@type":"Question","answerCount":%s}}</script>'
        none, some = (pages.parse(html("<h1>Why?</h1>", ld % n)) for n in (0, 3))
        r = {"url": "https://x.com/q", "kind": "web", "snippet": ""}
        self.assertTrue(pages.unanswered(r, none))
        self.assertFalse(pages.unanswered(r, some))

    def test_thread_with_only_the_question(self):
        r = {"url": "https://forum.x.com/t", "kind": "forum", "snippet": ""}
        self.assertTrue(pages.unanswered(r, pages.parse(html('<div class="postbody">help</div>'))))
        self.assertFalse(pages.unanswered(r, pages.parse(html('<div class="postbody">help</div>' * 2))))

    def test_article_is_not_a_question(self):
        ld = '<script type="application/ld+json">{"@type":"FAQPage","mainEntity":[{"@type":"Question","name":"a?"}]}</script>'
        self.assertFalse(pages.unanswered({"url": "https://x.com/", "kind": "web", "snippet": "0 comments"}, pages.parse(html("", ld))))

    def test_snippet_counts(self):
        for kind, snippet, want in (("stackexchange", "[a] bob // score: 2", True), ("stackexchange", "bob // is answered // score: 2", False),
                                    ("reddit", "posted 3y ago, 0 comments", True), ("reddit", "10 comments", False)):
            self.assertEqual(pages.unanswered({"url": "https://x/", "kind": kind, "snippet": snippet}, None), want)

    def test_dead_and_blocked(self):
        self.assertEqual(pages.parse(b"<title>Page not found</title><p>sorry</p>").state, "dead")
        self.assertEqual(pages.parse(b"<title>Just a moment...</title><p>checking</p>").state, "unread")

    def test_local_addresses_refused(self):
        for u in ("http://127.0.0.1/", "http://localhost/", "http://192.168.1.1/", "http://100.101.102.103/", "http://[::1]/", "http://2130706433/",
                  "http://0x7f.1/", "http://box.ts.net/", "http://example.com:8443/", "file:///etc/passwd", "http://[::ffff:127.0.0.1]/"):
            for vpn in (True, False):
                self.assertFalse(asyncio.run(pages.allowed(u, vpn)), u)


class Rules(unittest.TestCase):
    def test_quotes_must_be_on_the_page(self):
        page = "Mount Everest is 8,848.86 metres (29,031.7 ft) tall. It’s the highest mountain."
        self.assertTrue(answers.quoted("Mount Everest is 8848.86 metres (29,031.7 ft) tall", page))
        self.assertTrue(answers.quoted("It's the highest mountain", page))
        self.assertFalse(answers.quoted("Mount Everest is 8,850 metres tall", page))
        self.assertFalse(answers.quoted("tall", page))

    def test_reworded_quotes_become_the_real_sentence(self):
        page = "Intro here. The official height of Everest, agreed in 2020, is 8,848.86 m above sea level. More text."
        self.assertEqual(answers.real_quote("The official height of Everest is 8,848.86 m", page),
                         "The official height of Everest, agreed in 2020, is 8,848.86 m above sea level.")
        self.assertIsNone(answers.real_quote("The official height of Everest is 8,850 m", page))

    def test_figures(self):
        q = ["it is 8,848.86 m high", "about 8,849 m"]
        self.assertTrue(answers.figures_match("8,849 m", q, 2))
        self.assertFalse(answers.figures_match("8,850 m", q, 2))
        self.assertTrue(answers.figures_match("8,848.86 m", q, 2))
        self.assertFalse(answers.figures_match("sank in 1913", ["it sank in 1912", "sank in 1912"], 2))

    def test_enough(self):
        web, gov = [src(f"{i}.com") for i in range(4)], src("a.gov", "expert")
        forum = [src(f"f{i}.com", "forum") for i in range(4)]
        self.assertTrue(answers.enough([web[0], gov], []))
        self.assertTrue(answers.enough(web[:3], []))
        self.assertFalse(answers.enough(web[:2], []))
        self.assertFalse(answers.enough(forum, []))
        self.assertFalse(answers.enough(web, [gov]))
        self.assertFalse(answers.enough([src("a.gov", "expert", False), src("b.gov", "expert", False)], []))

    def test_when_to_answer(self):
        for q in ("how tall is mount everest", "capital of australia", "can dogs eat grapes?"):
            self.assertTrue(answers.wants_answer(q), q)
        for q in ("what is the best laptop", "mount everest", "should i quit my job", "facebook"):
            self.assertFalse(answers.wants_answer(q), q)


class WordProblems(unittest.TestCase):
    def solve(self, q, steps, answer, unit="", math=True):
        steps = [{"name": n, "expression": e} for n, e in steps]
        m = FakeModel({"math": math, "steps": steps, "unit": unit}, {"work": "", "solvable": True, "answer": answer})
        is_math, r = asyncio.run(answers.word_problem(m, q))
        return is_math, r and r["text"]

    def test_agreeing_solutions(self):
        q = "a $40 shirt is 25% off then taxed at 8%, how much is it"
        self.assertEqual(self.solve(q, [("sale", "40 * 0.75"), ("total", "sale * 1.08")], 32.4, "$"), (True, "$32.40"))
        self.assertEqual(self.solve("60 miles in 1.5 hours, how fast", [("d", "60"), ("s", "d / 1.5")], 40, "mph"), (True, "40 mph"))

    def test_disagreeing_solutions(self):
        self.assertEqual(self.solve("60 miles in 1.5 hours, how fast", [("s", "60 / 1.5")], 90), (True, None))

    def test_number_from_nowhere(self):
        self.assertEqual(self.solve("drive to seattle at 60 mph for how long", [("t", "540 / 60")], 9), (False, None))


class FromSources(unittest.TestCase):
    q = "how tall is mount everest"
    quote = "Mount Everest is 8,849 metres tall"

    def run_with(self, quotes, agree, disagree=(), verdict=True, answer="Mount Everest is 8,849 metres tall"):
        sources = [src(s, k) for s, k in (("a.gov", "expert"), ("b.com", "web"), ("c.com", "web"))]
        for s in sources:
            s.text = f"Welcome. {self.quote}, says {s.site}. " * 3
        m = FakeModel({"simple": True, "claims": [{"page": i, "answer": "8,849 m", "quote": q} for i, q in enumerate(quotes)]},
                      {"answer": answer, "agree": list(agree), "disagree": list(disagree)},
                      {"problem": "", "answers_question": True, "supported": True, "accurate": verdict})
        return asyncio.run(answers.from_sources(m, self.q, sources, ["tall", "mount", "everest"]))

    def test_agreement(self):
        r = self.run_with([self.quote] * 3, [0, 1, 2])
        self.assertEqual(r["text"], "Sources suggest that Mount Everest is 8,849 metres tall.")
        self.assertEqual(r["sources"][0]["domain"], "a.gov")

    def test_refusals(self):
        self.assertIsNone(self.run_with(["made up quote about Everest"] * 3, [0, 1, 2]))
        self.assertIsNone(self.run_with([self.quote] * 3, [1, 2], [0]))
        self.assertIsNone(self.run_with([self.quote] * 3, [0, 1, 2], verdict=False))
        self.assertIsNone(self.run_with([self.quote] * 3, [0, 1, 2], answer="Mount Everest is 8,900 metres tall"))


if __name__ == "__main__":
    unittest.main()
