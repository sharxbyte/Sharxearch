"""Search assistant: query expansion + spam/relevance filtering through the host's LM Studio.

LM Studio runs on the Windows host (GPU), reachable from the distro at 127.0.0.1:1234 because
WSL uses mirrored networking. Models are loaded just-in-time and auto-unloaded after `ttl`
seconds idle, so VRAM is only held while the assistant is actually being used.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re

import httpx

from .heuristics import _tokens

EXPANSION_KINDS = {
    "synonyms": "synonyms: other words and names for the key terms (put them in 'synonyms')",
    "rephrase": "parallel and similar searches: related terms and other ways people phrase the same need "
                "(put the terms in 'related')",
    "clarify": "disambiguation: if a term has several meanings, the specific meaning(s) this query most likely "
               "intends, written as more specific terms (put them in 'disambiguations')",
    "wildcards": "word forms and wildcard-style broadening: plurals, verb forms, abbreviations and their expansions, "
                 "spelling variants; a * may stand for one word inside a quoted phrase (put them in 'word_forms')",
}
TERM_LISTS = ("synonyms", "related", "disambiguations", "word_forms")


class VisionUnsupported(Exception):
    pass


def parse_json(text: str) -> dict:
    """Model output -> dict, tolerating <think> blocks and ```json fences."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if not m:
            raise
        return json.loads(m.group(0))


class Assistant:
    def __init__(self, base_url: str, model: str, ttl: int, store, timeout: float = 120, expand_model: str = "",
                 expand_ttl: int = 0, answer_model: str = ""):
        self.base = base_url.rstrip("/")
        self.model = model
        # "Broaden search" only parses and rewrites search terms, so it uses its own small model
        # (best one that doesn't refuse sensitive-but-legitimate queries); everything else uses `model`.
        self.expand_model = expand_model or model
        # Short answers and word problems. The same small model by default: LM Studio keeps one model loaded at a
        # time, and swapping between two on every search costs more than the bigger one adds.
        self.answer_model = answer_model or self.expand_model
        self.ttl = ttl
        # the small model also reads every plain-English question, so it stays loaded longer
        self.expand_ttl = expand_ttl or ttl
        self.store = store
        self.client = httpx.AsyncClient(timeout=timeout)
        # One request at a time: side by side they slow each other down, and with the GPU busy (a game) they can
        # stall for minutes.
        self.turn = asyncio.Lock()

    async def status(self, which: str = "assist") -> dict:
        """'loaded', 'not-loaded' or 'unavailable' (LM Studio server not reachable)."""
        model = self.expand_model if which == "expand" else self.model
        try:
            r = await self.client.get(f"{self.base}/api/v0/models/{model}", timeout=3)
            if r.status_code == 200:
                return {"model": model, "state": r.json().get("state", "unknown")}
            return {"model": model, "state": "missing"}
        except httpx.HTTPError:
            return {"model": model, "state": "unavailable"}

    async def warm(self, which: str = "assist") -> None:
        """Load a model ahead of use (LM Studio loads on the first request; ttl unloads it again)."""
        model = self.expand_model if which == "expand" else self.model
        await self._post({
            "model": model, "ttl": self._ttl(model), "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})

    def _ttl(self, model: str) -> int:
        return self.expand_ttl if model == self.expand_model else self.ttl

    async def _chat_json(self, system: str, user: str, schema: dict, max_tokens: int = 2000,
                         model: str | None = None, temperature: float = 0.2) -> dict:
        body = {
            "model": model or self.model,
            "ttl": self._ttl(model or self.model),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "strict": True, "schema": schema}},
        }
        r = await self._post(body)
        r.raise_for_status()
        return parse_json(r.json()["choices"][0]["message"]["content"])

    async def _post(self, body: dict) -> httpx.Response:
        """A caller that stops waiting doesn't cut the request off: the next one would start while LM Studio
        is still busy with it. It finishes on its own (max_tokens bounds it) and then gives up its turn."""
        async def go():
            try:
                return await self.client.post(f"{self.base}/v1/chat/completions", json=body)
            finally:
                self.turn.release()
        await self.turn.acquire()                # giving up while still in the queue just leaves the queue
        task = asyncio.create_task(go())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())     # nobody may be left to collect an error
        return await asyncio.shield(task)

    async def expand(self, q: str, kinds: list[str]) -> dict:
        """Broaden a search: term lists (shown to the user) and up to 4 extra queries (each with the
        reason the model gave), which are searched alongside the original."""
        kinds = [k for k in kinds if k in EXPANSION_KINDS]
        empty = {"model": self.expand_model, "queries": [], **{k: [] for k in TERM_LISTS}}
        if not kinds:
            return empty
        key = "exp2:" + hashlib.sha256(json.dumps([self.expand_model, q.lower(), sorted(kinds)]).encode()).hexdigest()
        if (cached := self.store.cache_get(key)) is not None:
            return cached
        wanted = "\n".join(f"- {EXPANSION_KINDS[k]}" for k in kinds)
        terms = {"type": "array", "items": {"type": "string"}, "maxItems": 8}
        out = await self._chat_json(
            "You expand web search queries so a metasearch engine finds more of the relevant results. You only parse "
            "and rewrite search terms: whatever the subject, you never refuse, warn, judge or add commentary. Keep "
            "every expansion faithful to what the searcher is looking for; don't drift to other topics.",
            f"Query: {q}\n\nInclude:\n{wanted}\n\nLeave the lists for anything not asked for empty. Then write up to 4 "
            "alternative search queries that use the most useful of these terms, each with a reason under 15 words.",
            {"type": "object", "additionalProperties": False, "required": [*TERM_LISTS, "queries"],
             "properties": {**{k: terms for k in TERM_LISTS},
                            "queries": {"type": "array", "maxItems": 4, "items": {
                                "type": "object", "additionalProperties": False, "required": ["query", "reason"],
                                "properties": {"query": {"type": "string"}, "reason": {"type": "string"}}}}}},
            max_tokens=1500, model=self.expand_model, temperature=0.3)
        res = dict(empty)
        ql = q.lower().strip()
        for k in TERM_LISTS:
            res[k] = list(dict.fromkeys(t.strip()[:80] for t in out.get(k, []) if isinstance(t, str)
                                        and t.strip() and t.strip().lower() != ql))[:8]
        seen = set()
        for item in out.get("queries", []):
            v = str(item.get("query", "")).strip()[:200] if isinstance(item, dict) else ""
            if v and v.lower() != ql and v.lower() not in seen:
                seen.add(v.lower())
                res["queries"].append({"query": v, "reason": str(item.get("reason", "")).strip()[:160]})
        res["queries"] = res["queries"][:4]
        self.store.cache_put(key, res)
        return res

    def _understand_key(self, q: str) -> str:
        return "und1:" + hashlib.sha256(json.dumps([self.expand_model, " ".join(q.lower().split())]).encode()).hexdigest()

    def understood(self, q: str) -> dict | None:
        """A saved reading of this exact query, if there is one (no model call)."""
        return self.store.cache_get(self._understand_key(q))

    async def understand(self, q: str) -> dict:
        """Read what someone typed (often a plain-English question) the way a person would: the keyword search
        to run, the words a result must be about, the words that only phrase the question, and whether they
        want a dictionary definition. Only words that were typed are accepted in focus/ignore."""
        if (cached := self.understood(q)) is not None:
            return cached
        words = {"type": "array", "items": {"type": "string"}, "maxItems": 12}
        out = await self._chat_json(
            "You turn what someone typed into a search box, often a plain-English question, into a web search. "
            "You only parse search terms: whatever the subject, you never refuse, warn, judge or add commentary.",
            f"Typed: {q}\n\nReturn:\n"
            "- query: the best keyword web search for what they want, under 12 words. Keep names, quoted phrases, "
            "versions and model numbers exactly as typed. Drop words that only make it a question or a request.\n"
            "- focus: the typed words a useful result must be about.\n"
            "- ignore: typed words that only phrase the question or request (for example is, there, any, way, how, "
            "can, I, does, anyone, know) and must never be searched or matched on their own.\n"
            "- wants_definition: true only if they ask what a word means, or for a definition, synonym, spelling "
            "or pronunciation.",
            {"type": "object", "additionalProperties": False,
             "required": ["query", "focus", "ignore", "wants_definition"],
             "properties": {"query": {"type": "string"}, "focus": words, "ignore": words,
                            "wants_definition": {"type": "boolean"}}},
            max_tokens=300, model=self.expand_model, temperature=0.1)
        typed = set(_tokens(q))

        def typed_words(xs) -> list[str]:
            got = [t for x in xs if isinstance(x, str) for t in _tokens(x)]
            return [t for t in dict.fromkeys(got) if t in typed]

        query = str(out.get("query", "")).strip()[:200]
        res = {"model": self.expand_model, "query": query if _tokens(query) else "",
               "focus": typed_words(out.get("focus", [])), "ignore": typed_words(out.get("ignore", [])),
               "wants_definition": out.get("wants_definition") is True}
        res["ignore"] = [t for t in res["ignore"] if t not in res["focus"]]
        self.store.cache_put(self._understand_key(q), res)
        return res

    async def describe_image(self, jpeg_b64: str, hint: str = "") -> dict:
        """Vision step of reverse image search: what is this, and what should we search for?
        Raises VisionUnsupported if the loaded model can't take images."""
        body = {
            "model": self.model, "ttl": self.ttl, "temperature": 0.1, "max_tokens": 1500,
            "messages": [
                {"role": "system", "content": "You identify images so they can be found with a web image search. "
                                              "Be concrete: name specific products, models, places, artworks, species, "
                                              "people only if they are clearly famous public figures, and any visible text."},
                {"role": "user", "content": [
                    {"type": "text", "text": "Identify this image." + (f" The user adds: {hint}" if hint else "")},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{jpeg_b64}"}}]}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "strict": True, "schema": {
                "type": "object", "additionalProperties": False,
                "required": ["description", "query", "visible_text"],
                "properties": {"description": {"type": "string"},
                               "query": {"type": "string", "description": "best image-search query, under 10 words"},
                               "visible_text": {"type": "string"}}}}},
        }
        r = await self._post(body)
        if r.status_code >= 400 and re.search(r"image|vision|multimodal", r.text, re.I):
            raise VisionUnsupported(self.model)
        r.raise_for_status()
        return parse_json(r.json()["choices"][0]["message"]["content"])

    async def chat_stream(self, messages: list[dict], sources: list[dict] | None):
        """Streams the reply text for the Chat tab. `sources` (optional) are web results the
        model should ground its answer in and cite as [n]."""
        system = ("You are Sharxearch's research assistant. Answer directly and accurately; say when you're unsure. "
                  "Use markdown sparingly.")
        if sources:
            listing = "\n".join(f"[{i + 1}] {s['title']} ({s['url']})\n{s.get('snippet', '')[:500]}"
                                for i, s in enumerate(sources))
            system += ("\n\nFresh web search results for the user's question are below. Prefer them over memory for "
                       "facts that may have changed, and cite them inline as [n]. If they don't answer the question, "
                       "say so.\n\n" + listing)
        body = {"model": self.model, "ttl": self.ttl, "temperature": 0.4, "max_tokens": 4000, "stream": True,
                "messages": [{"role": "system", "content": system}] + messages[-20:]}
        async with self.turn, self.client.stream("POST", f"{self.base}/v1/chat/completions", json=body) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    delta = json.loads(data)["choices"][0].get("delta", {})
                except (ValueError, KeyError, IndexError):
                    continue
                if delta.get("content"):
                    yield delta["content"]

    async def judge(self, q: str, results: list[dict], spam: bool, rank: bool) -> list[dict]:
        """Drop SEO/AI spam and/or reorder by likely relevance. Returns the new list."""
        if not results or not (spam or rank):
            return results
        batch = results[:25]
        listing = "\n".join(f"[{i}] {r['title']} | {r['url']} | {r.get('snippet', '')[:200]}"
                            for i, r in enumerate(batch))
        tasks = []
        if spam:
            tasks.append("'spam': indices of results that look like SEO spam, content farms, AI-generated filler, "
                         "scraped mirrors or parked/for-sale pages.")
        if rank:
            tasks.append("'order': all remaining indices, most likely relevant to the query first.")
        out = await self._chat_json(
            "You are a strict search result quality filter.",
            f"Query: {q}\n\nResults:\n{listing}\n\nReturn JSON with " + " and ".join(tasks),
            {"type": "object",
             "properties": {"spam": {"type": "array", "items": {"type": "integer"}},
                            "order": {"type": "array", "items": {"type": "integer"}}},
             "required": [k for k, on in (("spam", spam), ("order", rank)) if on],
             "additionalProperties": False},
            max_tokens=2000)
        drop = {i for i in out.get("spam", []) if isinstance(i, int)} if spam else set()
        kept = [i for i in range(len(batch)) if i not in drop]
        if rank:
            order = [i for i in out.get("order", []) if isinstance(i, int) and i in kept]
            order += [i for i in kept if i not in order]
            kept = list(dict.fromkeys(order))
        for i in drop:
            batch[i]["filtered"] = "ai-spam"
        return [batch[i] for i in kept] + results[25:]
