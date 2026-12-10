"""Typed math: arithmetic, percentages, unit conversions, and the parsing half of algebra (see algebra.py).

Nothing here guesses. The whole query has to parse as math, so a search that merely contains numbers
("24/7", "2x4 lumber", "555-1234") gives None and is searched as usual. Input never reaches eval():
text -> tokens -> a small nested-tuple tree -> exact Fractions where possible."""
from __future__ import annotations

import math
import re
from fractions import Fraction
from urllib.parse import quote


class NotMath(Exception):
    """Doesn't parse, has more than one reasonable reading, or is too big to compute."""


# ---------------------------------------------------------------------------- tokens and parser

CONSTS = {"pi": math.pi, "tau": math.tau, "e": math.e}
TRIG = {"sin", "cos", "tan"}
FUNCS = TRIG | {"asin", "acos", "atan", "sinh", "cosh", "tanh", "sqrt", "cbrt", "abs", "ln", "log", "exp",
                "floor", "ceil", "round", "gcd", "lcm", "min", "max", "ncr", "npr", "mean", "median", "sum", "factorial"}
_LISTS = ("mean", "median", "sum", "min", "max", "gcd", "lcm")
_TOK = re.compile(r"\s*(?:(\d+(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\.\d+|\d+)(?:e([+-]?\d+)(?![a-z0-9]))?|([a-z]+)|(.))", re.S)


def tokenize(s: str, variables: bool) -> list[tuple]:
    out, i = [], 0
    s = s.strip()
    while i < len(s):
        m = _TOK.match(s, i)
        if not m:
            break
        i = m.end()
        num, exp, word, ch = m.groups()
        if num:
            if exp and abs(int(exp)) > 400:
                raise NotMath("too big")
            out.append(("num", Fraction(num.replace(",", "")) * (Fraction(10) ** int(exp) if exp else 1)))
        elif word:
            if word in FUNCS or word in CONSTS or word in ("of", "mod", "deg"):
                out.append(("word", word))
            elif variables and len(word) <= 3 and "i" not in word:
                out += [("word", c) if c in CONSTS else ("var", c) for c in word]     # "xy" is x times y
            else:
                raise NotMath(word)
        elif ch in "+-*/^()!%,":
            out.append(("op", ch))
        else:
            raise NotMath(ch)
    return out


class Parser:
    """expr > term > unary > power > postfix > atom. Trees are ("num", v), ("var", x), ("const", name),
    ("neg", a), ("pct", a), ("deg", a), ("fact", a), (op, a, b) and ("call", name, args)."""

    def __init__(self, toks: list[tuple]):
        self.t, self.i, self.depth = toks, 0, 0

    def peek(self, *want) -> bool:
        return self.i < len(self.t) and self.t[self.i][0] in ("op", "word") and self.t[self.i][1] in want

    def take(self, *want) -> bool:
        if self.peek(*want):
            self.i += 1
            return True
        return False

    def need(self, w):
        if not self.take(w):
            raise NotMath(f"expected {w}")

    def parse(self) -> tuple:
        e = self.expr()
        if self.i != len(self.t):
            raise NotMath("trailing input")
        return e

    def expr(self):
        self.depth += 1
        if self.depth > 40:
            raise NotMath("too deep")
        a = self.term()
        while self.peek("+", "-"):
            op = self.t[self.i][1]
            self.i += 1
            b = self.term()
            # "240 + 15%" means 15% of the 240
            a = ("*", a, (op, ("num", Fraction(1)), b)) if b[0] == "pct" and a[0] != "pct" else (op, a, b)
        self.depth -= 1
        return a

    def starts_atom(self) -> bool:
        if self.i >= len(self.t):
            return False
        k, v = self.t[self.i]
        return k in ("num", "var") or v == "(" or (k == "word" and v not in ("of", "mod", "deg"))

    def term(self):
        a, divided = self.unary(), False
        while True:
            if self.take("*", "of"):
                a = ("*", a, self.unary())
            elif self.take("/"):
                a, divided = ("/", a, self.unary()), True
            elif self.take("mod"):
                a = ("mod", a, self.unary())
            elif self.starts_atom():
                # 6/2(1+2) and 1/2x are read both ways; 10 % 3 could be a remainder; "3 4" is nothing
                if divided or a[0] == "pct" or self.t[self.i][0] == "num":
                    raise NotMath("ambiguous")
                a = ("*", a, self.power())
            else:
                return a

    def unary(self):
        self.depth += 1
        if self.depth > 80:
            raise NotMath("too deep")
        try:
            if self.take("-"):
                return ("neg", self.unary())
            if self.take("+"):
                return self.unary()
            return self.power()
        finally:
            self.depth -= 1

    def power(self):
        a = self.postfix()
        if self.take("^"):
            return ("^", a, self.unary())
        return a

    def postfix(self):
        a = self.atom()
        while True:
            if self.take("!"):
                a = ("fact", a)
            elif self.take("%"):
                a = ("pct", a)
            elif self.take("deg"):
                a = ("deg", a)
            else:
                return a

    def atom(self):
        if self.i >= len(self.t):
            raise NotMath("incomplete")
        k, v = self.t[self.i]
        self.i += 1
        if k == "num":
            return ("num", v)
        if k == "var":
            return ("var", v)
        if v == "(":
            e = self.expr()
            self.need(")")
            return e
        if v in CONSTS:
            return ("const", v)
        if v in FUNCS:
            self.take("of")
            if self.take("("):
                args = [self.expr()]
                while self.take(","):
                    args.append(self.expr())
                self.need(")")
            else:                                   # "sqrt 16", "sin 30 deg", "mean of 3, 4, 5"
                args = [self.unary()]
                while v in _LISTS and self.take(","):
                    args.append(self.unary())
            return ("call", v, args)
        raise NotMath(str(v))


def parse(s: str, variables: bool = False) -> tuple:
    if len(s) > 300:
        raise NotMath("too long")
    return Parser(tokenize(s, variables)).parse()


# ---------------------------------------------------------------------------- evaluation

MAX_BITS = 20000


def _int(x) -> int:
    if isinstance(x, Fraction) and x.denominator == 1:
        return x.numerator
    raise NotMath("needs a whole number")


def _root(a: Fraction, n: int) -> Fraction | None:
    """The exact n-th root, if there is one."""
    if a < 0 or n > 64:
        return None
    parts = []
    for v in (a.numerator, a.denominator):
        r = math.isqrt(v) if n == 2 else None if v > 10 ** 300 else round(v ** (1 / n))
        if r is None or r ** n != v:
            return None
        parts.append(r)
    return Fraction(*parts)


def _pow(a, b):
    if isinstance(a, Fraction) and isinstance(b, Fraction):
        if b.denominator == 1:
            n = abs(b.numerator)
            if n * max(a.numerator.bit_length(), a.denominator.bit_length()) > MAX_BITS:
                raise NotMath("too big")
            return a ** b.numerator
        r = _root(a, b.denominator)                 # 8^(1/3) is exactly 2
        if r is not None:
            return _pow(r, Fraction(b.numerator))
    if a < 0:
        raise NotMath("not a real number")
    return float(a) ** float(b)


def _call(name: str, x: list):
    if name == "factorial":
        n = _int(x[0])
        if len(x) != 1 or not 0 <= n <= 2000:
            raise NotMath("factorial")
        return Fraction(math.factorial(n))
    if name in ("ncr", "npr"):
        if len(x) != 2:
            raise NotMath(name)
        n, k = map(_int, x)
        if not 0 <= k <= n <= 5000:
            raise NotMath(name)
        return Fraction((math.comb if name == "ncr" else math.perm)(n, k))
    if name in ("gcd", "lcm"):
        return Fraction(getattr(math, name)(*map(_int, x)))
    if name in ("min", "max"):
        return min(x) if name == "min" else max(x)
    if name == "sum":
        return sum(x)
    if name == "mean":
        return sum(x) / len(x)
    if name == "median":
        s, m = sorted(x), len(x) // 2
        return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2
    if name == "log" and len(x) == 2:               # log(value, base)
        r = math.log(x[0]) / math.log(x[1])
        n = round(r)
        exact = all(isinstance(v, Fraction) for v in x) and abs(n) < 1000 and x[1] ** n == x[0]
        return Fraction(n) if exact else r
    if len(x) != 1:
        raise NotMath(name)
    v = x[0]
    if name == "abs":
        return abs(v)
    if name in ("floor", "ceil", "round"):
        return Fraction(math.ceil(v) if name == "ceil" else math.floor(v if name == "floor" else v + Fraction(1, 2)))
    if name in ("sqrt", "cbrt"):
        if v < 0:
            raise NotMath("not a real number")
        n = 2 if name == "sqrt" else 3
        exact = _root(v, n) if isinstance(v, Fraction) else None
        return exact if exact is not None else float(v) ** (1 / n)
    if name == "log":
        return _call("log", [v, Fraction(10)])
    return (math.log if name == "ln" else getattr(math, name))(float(v))


def evaluate(t: tuple, env: dict | None = None, degrees: bool = False):
    """Fraction when exact, float otherwise."""
    def ev(t):
        k = t[0]
        if k == "num":
            return t[1]
        if k == "const":
            return CONSTS[t[1]]
        if k == "var":
            if env and t[1] in env:
                return env[t[1]]
            raise NotMath("unknown " + t[1])
        if k == "neg":
            return -ev(t[1])
        if k == "pct":
            return ev(t[1]) / 100
        if k == "deg":
            return float(ev(t[1])) * math.pi / 180
        if k == "fact":
            return _call("factorial", [ev(t[1])])
        if k == "call":
            x = [ev(a) for a in t[2]]
            if degrees and t[1] in TRIG:
                x = [float(a) * math.pi / 180 for a in x]
            return _call(t[1], x)
        a, b = ev(t[1]), ev(t[2])
        if k == "+":
            return a + b
        if k == "-":
            return a - b
        if k == "*":
            return a * b
        if k == "/":
            return a / b
        if k == "mod":
            return Fraction(_int(a) % _int(b))
        return _pow(a, b)
    try:
        v = ev(t)
    except (ZeroDivisionError, OverflowError, ValueError) as e:
        raise NotMath(str(e))
    if isinstance(v, int):
        v = Fraction(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise NotMath("not finite")
        if abs(v) < 1e-15:                          # sin(pi) is 0, not 1.2e-16
            v = 0.0
    return v


# ---------------------------------------------------------------------------- showing numbers and working

_SUP = str.maketrans("0123456789-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻")


def fmt(v, digits: int = 10) -> tuple[str, bool]:
    """(text, approximate?)"""
    v = Fraction(v) if isinstance(v, int) else v
    if v == 0:
        return "0", False
    if isinstance(v, Fraction):
        if v.denominator == 1 and abs(v.numerator) < 10 ** 21:
            return f"{v.numerator:,}".replace("-", "−"), False
        if max(abs(v.numerator), v.denominator) > 10 ** 290:      # too big for a float
            n = int(v)
            if n == 0:
                raise NotMath("too small")
            e = int(math.log10(abs(n)))             # works on big ints
            return f"{float(Fraction(n, 10 ** e)):.6g} × 10{str(e).translate(_SUP)}".replace("-", "−"), True
    f = float(v)
    if not 1e-6 <= abs(f) < 1e21:
        m, e = f"{f:.{min(digits, 7) - 1}e}".split("e")
        m = m.rstrip("0").rstrip(".") if "." in m else m
        approx = not (isinstance(v, Fraction) and Fraction(m) * Fraction(10) ** int(e) == v)
        return f"{m} × 10{str(int(e)).translate(_SUP)}".replace("-", "−"), approx
    places = max(0, digits - 1 - math.floor(math.log10(abs(f))))
    s = f"{f:,.{places}f}"
    s = s.rstrip("0").rstrip(".") if "." in s else s
    shown = Fraction(s.replace(",", ""))
    if isinstance(v, Fraction):
        exact = shown == v
    else:                                           # sin(30°) comes out as 0.49999999999999994: that is 0.5
        exact = abs(shown - Fraction(v)) < abs(Fraction(v)) / 10 ** 14 and len(s.partition(".")[2]) < 6
    return s.replace("-", "−"), not exact


_PREC = {"+": 1, "-": 1, "*": 2, "/": 2, "mod": 2, "neg": 3, "^": 4}


def show(t: tuple) -> str:
    """The calculation as it was read, so a misreading is visible."""
    def w(x, p, strict=False):
        s, q = show(x), _PREC.get(x[0], 9)
        return f"({s})" if q < p or (strict and q == p) else s
    k = t[0]
    if k == "num":
        return fmt(t[1], 15)[0]
    if k == "const":
        return {"pi": "π", "tau": "τ"}.get(t[1], t[1])
    if k == "var":
        return t[1]
    if k == "neg":
        return "−" + w(t[1], 3)
    if k in ("pct", "deg", "fact"):
        return w(t[1], 9) + {"pct": "%", "deg": "°", "fact": "!"}[k]
    if k == "call":
        if t[1] == "sqrt":
            return "√" + (show(t[2][0]) if t[2][0][0] == "num" else f"({show(t[2][0])})")
        return f"{t[1]}({', '.join(map(show, t[2]))})"
    p = _PREC[k]
    sym = {"+": " + ", "-": " − ", "*": " × ", "/": " ÷ ", "mod": " mod ", "^": "^"}[k]
    return w(t[1], p, k == "^") + sym + w(t[2], p, k in ("-", "/", "mod"))


# ---------------------------------------------------------------------------- plain words -> math

_SMALL = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                     "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_BIG = {"hundred": 100, "thousand": 1000, "million": 10 ** 6, "billion": 10 ** 9, "trillion": 10 ** 12}
_NUMWORD = "|".join(sorted([*_SMALL, *_TENS, *_BIG], key=len, reverse=True))
_NUMSEQ = re.compile(rf"\b(?:{_NUMWORD})(?:(?:\s+and\s+|[\s-]+)(?:{_NUMWORD}))*\b")


def number_words(s: str) -> str:
    """"two hundred and fifty" -> "250". A scale after digits too: "3 million" -> "(3*1000000)"."""
    def one(m):
        words = re.split(r"[\s-]+", m.group(0))
        if words[0] in _BIG:                        # "3 million": handled below
            return m.group(0)
        total = cur = 0
        prev = None
        for w in words:
            if w == "and":
                if prev not in _BIG:                # "two and three" is two numbers
                    return m.group(0)
                continue
            if w in _SMALL or w in _TENS:
                if not (prev is None or prev in _BIG or (prev in _TENS and 0 < _SMALL.get(w, 0) < 10)):
                    return m.group(0)               # "one two three"
                cur += _SMALL[w] if w in _SMALL else _TENS[w]
            elif w == "hundred":
                cur *= 100
            else:
                total, cur = total + (cur or 1) * _BIG[w], 0
            prev = w
        return str(total + cur)
    s = _NUMSEQ.sub(one, s)
    return re.sub(r"(\d[\d,.]*)\s+(hundred|thousand|million|billion|trillion)\b",
                  lambda m: f"({m.group(1)}*{_BIG[m.group(2)]})", s)


_LEAD = re.compile(r"^(?:(?:please|can you|could you)\s+)?(?:what(?:'s| is| are|s)|how much (?:is|are|does)|calculate|"
                   r"compute|evaluate|work out|find|solve|the (?:value|result) of|value of)\b\s*(?:the\b\s*)?")
_CHARS = str.maketrans({"×": "*", "·": "*", "∙": "*", "÷": "/", "−": "-", "–": "-", "—": "-", "π": " pi ", "τ": " tau ",
                        "√": " sqrt ", "∛": " cbrt ", "°": " deg ", "²": "^2", "³": "^3", "[": "(", "]": ")", "{": "(",
                        "}": ")", "’": "'", "½": "(1/2)", "¼": "(1/4)", "¾": "(3/4)", "⁄": "/"})
_WORDS = [
    (r"\*\*", "^"), (r"\bsquare(?:d)? root\b", "sqrt"), (r"\bcube(?:d)? root\b", "cbrt"), (r"\broot of\b", "sqrt of"),
    (r"\bto the power (?:of )?", "^"), (r"\braised to(?: the)?\b", "^"), (r"\bsquared\b", "^2"), (r"\bcubed\b", "^3"),
    (r"\bmultiplied by\b|\btimes\b", "*"), (r"\bdivided by\b", "/"), (r"\bplus\b|\badded to\b", "+"), (r"\bminus\b", "-"),
    (r"\bmodulo\b", "mod"), (r"\bpercent(?:age)?\b|\bper cent\b", "%"), (r"\bdegrees?\b", " deg "),
    (r"\bfactorial of (\d+)", r"(\1)!"), (r"(\d+) factorial\b", r"\1!"), (r"\baverage\b", "mean"),
    (r"\bnatural log(?:arithm)? of\b", "ln"), (r"\blog(?:arithm)? base ([\d.]+|e) of ([\d.]+)", r"log(\2, \1)"),
    (r"\blogarithm\b", "log"), (r"\barc(sin|cos|tan)\b", r"a\1"), (r"(\d+)\s+choose\s+(\d+)", r"ncr(\1, \2)"),
    (r"(?<=[\d)])\s*x\s*(?=[\d(])", "*"),
]


def normalize(q: str) -> str:
    s = number_words(q.lower().translate(_CHARS).strip())
    s = re.sub(r"\s*=\s*$", "", re.sub(r"[?\s]*$", "", s).rstrip("."))
    for _ in range(3):
        s = _LEAD.sub("", s, count=1).strip()
    for pat, rep in _WORDS:
        s = re.sub(pat, rep, s)
    if re.search(rf"\b(?:{'|'.join(_LISTS)})\b", s):
        s = re.sub(r",?\s+and\s+", ", ", s)
    return " ".join(s.split())


_N = r"(\$?[\d,]*\.?\d+)"
_PERCENT_FORMS = [      # (pattern, expression, unit put after the result)
    (rf"{_N} (?:is|as) (?:a |what )(?:%|a %)\s*of {_N}", r"\1/\2*100", "%"),
    (rf"(?:what )?% of {_N} is {_N}", r"\2/\1*100", "%"),
    (rf"{_N} is {_N}\s?% of what(?: number)?", r"\1/(\2/100)", ""),
    (rf"{_N} out of {_N}(?: as a| in)? %", r"\1/\2*100", "%"),
    (rf"% (?:change|increase|decrease) (?:from|between) {_N} (?:to|and) {_N}", r"(\2-\1)/\1*100", "%"),
    (rf"{_N}\s?% off(?: of)? {_N}", r"\2*(1-\1/100)", ""),
    (rf"{_N} (?:with|at|less) (?:a )?{_N}\s?%(?: off| discount)", r"\1*(1-\2/100)", ""),
    (rf"(?:a )?{_N}\s?% (?:tip|tax|sales tax) (?:on|for|of) (?:a )?{_N}(?: bill| meal)?", r"\1/100*\2", ""),
]

# things people type that look like sums but aren't
_NOT_SUMS = re.compile(
    r"^(?:\d{1,4}\s?[/-]\s?\d{1,2}\s?[/-]\s?\d{1,4}|\+?[\d()\s]*\d{3}-\d{3,4}(?:-\d{4})?|\d+-\d+(?:-\d+)*|\d+x\d+(?:x\d+)*|"
    r"9/11|7/11|24/7|50/50|20/20|4/20|1/6|7/4|80/20|60/40)$")


def wolfram(expr: str) -> dict:
    return {"title": "Check on Wolfram|Alpha", "domain": "wolframalpha.com",
            "url": "https://www.wolframalpha.com/input?i=" + quote(expr, safe="")}


def result(kind: str, text: str, working: str, approx: bool = False, note: str = "", check: str = "",
           sources: list | None = None) -> dict:
    return {"kind": kind, "text": text, "working": working, "approx": approx, "note": note,
            "sources": sources if sources is not None else [wolfram(check)] if check else []}


def money(v) -> tuple[str, bool]:
    cents = Fraction(math.floor(abs(Fraction(v)) * 100 + Fraction(1, 2)), 100)
    return ("−" if v < 0 else "") + f"${float(cents):,.2f}", cents != abs(Fraction(v))


def uses_plain_trig(t: tuple) -> bool:
    """sin(30): no degree sign and no pi, so it's unclear which was meant."""
    def parts(x):
        return x[2] if x[0] == "call" else [y for y in x[1:] if isinstance(y, tuple)]

    def has(x):
        return x[0] in ("deg", "const") or any(map(has, parts(x)))
    if t[0] == "call" and t[1] in TRIG and not has(t[2][0]) and t[2][0] != ("num", Fraction(0)):
        return True
    return any(map(uses_plain_trig, parts(t)))


def arithmetic(q: str) -> dict | None:
    bare = _LEAD.sub("", re.sub(r"[?=\s]+$", "", q.strip().lower())).strip()
    if _NOT_SUMS.match(bare) and not q.strip().endswith("="):
        return None
    s = normalize(q)
    unit = ""
    for pat, rep, u in _PERCENT_FORMS:
        if m := re.fullmatch(pat, s):
            s, unit = m.expand(rep), u
            break
    dollars = "$" in s
    s = re.sub(r"\$\s*(?=[\d.(])", "", s)
    if not re.search(r"\d|\bpi\b|\be\b", s):
        return None
    t = parse(s)
    if t[0] in ("num", "const", "pct", "deg") or (t[0] == "neg" and t[1][0] == "num"):
        return None                                 # just a number
    v = evaluate(t)
    note = ""
    if uses_plain_trig(t):
        note = f"Angles read as radians; in degrees it's {fmt(evaluate(t, degrees=True))[0]}."
    if dollars and not unit:
        text, approx = money(v)
    else:
        text, approx = fmt(v)
        if isinstance(v, Fraction) and approx and 1 < v.denominator <= 10000 and not unit:
            text, approx = f"{'−' if v < 0 else ''}{abs(v.numerator)}/{v.denominator} ≈ {text}", False
        text += unit
    return result("calc", text, show(t), approx, note, check=show(t))


# ---------------------------------------------------------------------------- unit conversions

F = Fraction
_IN, _LB, _GAL = F("0.0254"), F("0.45359237"), F("0.003785411784")
_UNITS: dict[str, tuple[str, Fraction, str]] = {}   # name -> (dimension, size in base units, label)


def _units(dim: str, *rows) -> None:
    for factor, label, *names in rows:
        for n in (label, *names):
            _UNITS[n.lower()] = (dim, F(factor), label)


_units("length", ("1e-9", "nm", "nanometer", "nanometre"), ("1e-6", "µm", "um", "micron", "micrometer", "micrometre"),
       ("0.001", "mm", "millimeter", "millimetre"), ("0.01", "cm", "centimeter", "centimetre"), (1, "m", "meter", "metre"),
       (1000, "km", "kilometer", "kilometre"), (_IN, "in", "inch", '"'), (12 * _IN, "ft", "foot", "feet", "'"),
       (36 * _IN, "yd", "yard"), (63360 * _IN, "mi", "mile"), (1852, "nmi", "nautical mile"),
       (149597870700, "au", "astronomical unit"), (9460730472580800, "ly", "light year", "lightyear", "light-year"))
_units("mass", ("1e-9", "µg", "ug", "mcg", "microgram"), ("1e-6", "mg", "milligram"), ("0.001", "g", "gram", "gramme"),
       (1, "kg", "kilogram", "kilo"), (1000, "t", "tonne", "metric ton"), (_LB / 16, "oz", "ounce"),
       (_LB, "lb", "pound"), (14 * _LB, "st", "stone"), (2000 * _LB, "US tons", "ton", "short ton", "us ton"),
       ("0.0002", "carats", "carat"), (_LB / 7000, "grains", "grain"))
_units("volume", ("1e-6", "mL", "milliliter", "millilitre", "cc"), ("0.001", "L", "liter", "litre"),
       (1, "m³", "m^3", "cubic meter", "cubic metre"), (_IN ** 3, "in³", "in^3", "cubic inch"),
       ((12 * _IN) ** 3, "ft³", "ft^3", "cubic foot", "cubic feet"), ((36 * _IN) ** 3, "yd³", "yd^3", "cubic yard"),
       (_GAL, "US gal", "gallon", "gal", "us gallon"), (_GAL / 4, "US qt", "quart", "qt"), (_GAL / 8, "US pt", "pint", "pt"),
       (_GAL / 16, "US cups", "cup"), (_GAL / 128, "US fl oz", "fl oz", "fluid ounce", "floz"),
       (_GAL / 256, "tbsp", "tablespoon"), (_GAL / 768, "tsp", "teaspoon"),
       ("0.00454609", "imperial gal", "imperial gallon", "uk gallon"))
_units("time", ("0.001", "ms", "millisecond"), (1, "s", "second", "sec"), (60, "min", "minute"), (3600, "h", "hour", "hr"),
       (86400, "days", "day"), (604800, "weeks", "week", "wk"))
# how long a month or year is in days depends on which one, so these convert only among themselves
_units("calendar", (1, "months", "month"), (12, "years", "year", "yr"), (120, "decades", "decade"),
       (1200, "centuries", "century"))
_units("area", (1, "m²", "m^2", "square meter", "square metre", "sqm", "sq m"),
       (10 ** 6, "km²", "km^2", "square kilometer", "square kilometre"), (_IN ** 2, "in²", "in^2", "square inch", "sq in"),
       ((12 * _IN) ** 2, "ft²", "ft^2", "square foot", "square feet", "sq ft", "sqft"),
       ((36 * _IN) ** 2, "yd²", "yd^2", "square yard", "sq yd"), ((63360 * _IN) ** 2, "mi²", "mi^2", "square mile", "sq mi"),
       (43560 * (12 * _IN) ** 2, "acres", "acre"), (10000, "ha", "hectare"))
_units("speed", (1, "m/s", "meters per second"), (F(5, 18), "km/h", "kph", "kmh", "kilometers per hour",
                                                  "kilometres per hour"),
       (63360 * _IN / 3600, "mph", "miles per hour", "mi/h"), (F(1852, 3600), "knots", "knot", "kt"),
       (12 * _IN, "ft/s", "fps", "feet per second"))
_units("data", (F(1, 8), "bits", "bit"), (1, "bytes", "byte"), (10 ** 3, "KB", "kilobyte"), (10 ** 6, "MB", "megabyte"),
       (10 ** 9, "GB", "gigabyte", "gig"), (10 ** 12, "TB", "terabyte"), (10 ** 15, "PB", "petabyte"),
       (2 ** 10, "KiB", "kibibyte"), (2 ** 20, "MiB", "mebibyte"), (2 ** 30, "GiB", "gibibyte"), (2 ** 40, "TiB", "tebibyte"))
_units("energy", (1, "J", "joule"), (1000, "kJ", "kilojoule"), ("4.184", "cal", "calorie"), (4184, "kcal", "kilocalorie"),
       (3600, "Wh", "watt hour", "watt-hour"), (3600000, "kWh", "kilowatt hour", "kilowatt-hour"),
       ("1055.05585262", "BTU"))
_units("pressure", (1, "Pa", "pascal"), (1000, "kPa", "kilopascal"), (100000, "bar"), (101325, "atm", "atmosphere"),
       (_LB * F("9.80665") / _IN ** 2, "psi"), (F(101325, 760), "mmHg", "torr"))
_units("power", (1, "W", "watt"), (1000, "kW", "kilowatt"), (550 * _LB * F("9.80665") * 12 * _IN, "hp", "horsepower"))

_TEMPS = {"c": "°C", "celsius": "°C", "centigrade": "°C", "f": "°F", "fahrenheit": "°F", "k": "K", "kelvin": "K"}
_NIST = {"title": "NIST: unit conversion", "domain": "nist.gov",
         "url": "https://www.nist.gov/pml/owm/metric-si/unit-conversion"}
_NOTES = {"US tons": "US (short) tons of 2,000 lb.", "MB": "Decimal units (1 GB = 1,000 MB).",
          "GB": "Decimal units (1 GB = 1,000 MB).", "TB": "Decimal units (1 TB = 1,000 GB)."}


def unit(name: str):
    n = " ".join(name.strip().strip(".").split())
    for c in (n, n[:-1] if n.endswith("s") else n, n[:-2] if n.endswith("es") else n):
        if c in _UNITS:
            return _UNITS[c]
    return None


def _value(s: str) -> Fraction | None:
    s = s.strip().replace(",", "")
    if s in ("a", "an"):
        return F(1)
    if m := re.fullmatch(r"(?:(\d+)\s+)?(\d+)\s*/\s*(\d+)", s):          # 2 1/2
        return int(m[1] or 0) + F(int(m[2]), int(m[3])) if int(m[3]) else None
    return F(s) if re.fullmatch(r"-?\d*\.?\d+", s) else None


_U = r"([a-zµ'\"²³/^ -]+?[23]?)"
_V = r"(\d+\s+\d+/\d+|-?[\d,]*\.?\d+(?:\s*/\s*\d+)?|a|an)"
_CONVERT = [                                        # (pattern, groups: value, from, to)
    (re.compile(rf"(?:convert\s+)?{_V}\s*{_U}\s+(?:to|in|into|as|equals how many|is how many)\s+{_U}"), (1, 2, 3)),
    (re.compile(rf"how many\s+{_U}\s+(?:are\s+)?(?:there\s+)?(?:in|make|per|make up|equals?|is)\s+{_V}\s*{_U}"), (2, 3, 1)),
]
_FEET_INCHES = re.compile(r"(?:convert )?(\d+)\s*(?:ft|feet|foot|')\s*(\d+(?:\.\d+)?)\s*(?:in|inch|inches|\")?\s+(?:to|in|into)\s+(.+)")


def convert(q: str) -> dict | None:
    s = q.lower().replace("°", " ").replace("”", '"').replace("′", "'").replace("″", '"').replace("’", "'").replace("−", "-")
    s = re.sub(r"\bdegrees?\b", " ", number_words(s))
    s = re.sub(r"^(?:what(?:'s| is)|how much is)\s+", "", " ".join(s.split()).rstrip("?= .").strip())
    shown = None
    if m := _FEET_INCHES.fullmatch(s):              # 5'10" in cm
        shown = f"{m[1]} ft {m[2]} in"
        s = f"{float(12 * F(m[1]) + F(m[2])):g} in to {m[3]}"
    for pat, (vi, fi, ti) in _CONVERT:
        m = pat.fullmatch(s)
        if not m or (v := _value(m[vi])) is None:
            continue
        a, b = m[fi].strip(), m[ti].strip()
        if a in _TEMPS and b in _TEMPS:
            fa, fb = _TEMPS[a], _TEMPS[b]
            c = v if fa == "°C" else (v - 32) * F(5, 9) if fa == "°F" else v - F("273.15")
            if c < F("-273.15") or fa == fb:
                return None
            text, approx = fmt(c if fb == "°C" else c * F(9, 5) + 32 if fb == "°F" else c + F("273.15"), 5)
            return result("convert", f"{text} {fb}", f"{fmt(v)[0]} {fa} in {fb}", approx, sources=[_NIST])
        ua, ub = unit(a), unit(b)
        if not ua or not ub:
            return None
        if {ua[0], ub[0]} == {"mass", "volume"}:    # "cups to ounces" means fluid ounces
            ua, ub = (_UNITS["fl oz"] if x[2] == "oz" else x for x in (ua, ub))
        if ua[0] != ub[0] or ua == ub:
            return None
        text, approx = fmt(v * ua[1] / ub[1], 7)
        note = _NOTES.get(ua[2]) or _NOTES.get(ub[2]) or ""
        return result("convert", f"{text} {ub[2]}", f"{shown or fmt(v)[0] + ' ' + ua[2]} in {ub[2]}", approx, note,
                      sources=[_NIST])
    return None


# ---------------------------------------------------------------------------- algebra requests (solved in algebra.py)

def variables(t) -> set[str]:
    if isinstance(t, list):
        return set().union(*map(variables, t))
    if not isinstance(t, tuple):
        return set()
    return {t[1]} if t[0] == "var" else variables(list(t[1:]))


def to_json(t):
    """Tree -> JSON for the worker: numbers as "a/b" strings."""
    if isinstance(t, (tuple, list)):
        return [to_json(x) for x in t]
    return str(t) if isinstance(t, Fraction) else t


_ASK = r"(?:what(?:'s| is) |find |calculate )?(?:the )?"
_DIFF = re.compile(_ASK + r"(?:derivative of|d/dx(?: of)?|differentiate)\s+(.+?)(?:\s+(?:with respect to|wrt)\s+([a-z]))?")
_INTEGRAL = re.compile(_ASK + r"(?:integral of|integrate|antiderivative of)\s+(.+?)(?:\s+d([a-z]))?"
                              r"(?:\s+from\s+(\S+)\s+to\s+(\S+))?(?:\s+d([a-z]))?")
_REWRITE = re.compile(r"(factor|factorise|factorize|expand|simplify)\s+(.+)")


def _main_var(t: tuple, named: str | None) -> str | None:
    vs = variables(t)
    return named or ("x" if "x" in vs or not vs else next(iter(vs)) if len(vs) == 1 else None)


def algebra_request(q: str) -> dict | None:
    """An equation, system, derivative, integral or factor/expand/simplify as JSON-ready trees; else None."""
    s = q.lower().translate(_CHARS).strip().rstrip("?. ")
    if m := _DIFF.fullmatch(s):
        t = parse(normalize(m[1]), True)
        v = _main_var(t, m[2])
        return {"op": "diff", "expr": to_json(t), "var": v, "working": f"d/d{v} of {show(t)}"} if v else None
    if m := _INTEGRAL.fullmatch(s):
        t = parse(normalize(m[1]), True)
        if not (v := _main_var(t, m[2] or m[5])):
            return None
        lim = [parse(normalize(x)) for x in (m[3], m[4])] if m[3] else None
        return {"op": "integrate", "expr": to_json(t), "var": v, "limits": lim and to_json(lim),
                "working": f"∫ {show(t)} d{v}" + (f" from {show(lim[0])} to {show(lim[1])}" if lim else "")}
    if m := _REWRITE.fullmatch(s):
        t = parse(normalize(m[2]), True)
        if t[0] in ("num", "var"):
            return None
        return {"op": "factor" if m[1].startswith("fac") else m[1], "expr": to_json(t), "working": show(t)}
    if "=" not in s:
        return None
    s = re.sub(r"^(?:solve|find [a-z](?: if| when| in)?|what is [a-z] (?:if|when|in))\b[:\s]*(?:the (?:equation|system)\s*)?", "", s)
    want = None
    if m := re.fullmatch(r"(?:for\s+([a-z])\s*[:,]?\s+)?(.+?)(?:,?\s+(?:solve\s+)?for\s+([a-z]))?", s):
        want, s = m[1] or m[3], m[2]
    eqs = []
    for part in re.split(r"\s+and\s+|[;,]\s*", s):
        sides = part.split("=")
        if len(sides) != 2 or not all(x.strip() for x in sides):
            return None
        eqs.append([parse(normalize(x), True) for x in sides])
    vs = variables([x for e in eqs for x in e])
    if not vs or len(eqs) > 4 or (want and (want not in vs or len(eqs) != 1)):
        return None
    targets = [want] if want else sorted(vs)
    if len(targets) != len(eqs):
        return None
    if len(eqs) == 1 and eqs[0][0][0] == "var" and eqs[0][1][0] in ("num", "const"):
        return None                                 # "x = 5" is already solved
    return {"op": "solve", "eqs": to_json(eqs), "vars": targets,
            "working": " and ".join(f"{show(a)} = {show(b)}" for a, b in eqs)}


def quick(q: str) -> dict | None:
    """Arithmetic or a unit conversion, if the whole query is one."""
    for f in (convert, arithmetic):
        try:
            if r := f(q):
                return r
        except (NotMath, ValueError, OverflowError, RecursionError, ZeroDivisionError):
            continue
    return None
