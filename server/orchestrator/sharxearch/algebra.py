"""Equations and basic calculus with SymPy, in a short-lived child process: a problem SymPy can't finish is
killed after a few seconds instead of stalling the search server. The child gets a parsed tree (calc.py)
as JSON, never text to evaluate. Every answer is checked (solutions substituted back, antiderivatives
differentiated) before it is returned."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from . import calc

TIMEOUT = 8.0


async def solve(q: str) -> dict | None:
    try:
        req = calc.algebra_request(q)
    except (calc.NotMath, ValueError, RecursionError):
        return None
    out = await run(req) if req else None
    if not out or not out.get("text"):
        return None
    return calc.result("algebra", out["text"], req["working"], note=out.get("note", ""), check=q)


async def run(req: dict) -> dict | None:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sharxearch.algebra", cwd=str(Path(__file__).resolve().parent.parent),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data, _ = await asyncio.wait_for(proc.communicate(json.dumps(req).encode()), TIMEOUT)
        return json.loads(data) if data else None
    except (asyncio.TimeoutError, ValueError):
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


# ---------------------------------------------------------------------------- the child process

def worker(req: dict) -> dict | None:
    import sympy as sp

    symbols = {}
    fn = {"ln": sp.log, "ceil": sp.ceiling, "min": sp.Min, "max": sp.Max, "ncr": sp.binomial, "abs": sp.Abs,
          **{n: getattr(sp, n) for n in ("sin", "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh", "exp",
                                         "sqrt", "cbrt", "floor", "gcd", "lcm", "factorial")}}

    def build(t):
        k = t[0]
        if k == "num":
            return sp.Rational(t[1])
        if k == "const":
            return {"pi": sp.pi, "tau": 2 * sp.pi, "e": sp.E}[t[1]]
        if k == "var":
            return symbols.setdefault(t[1], sp.Symbol(t[1], real=True))
        if k == "neg":
            return -build(t[1])
        if k == "pct":
            return build(t[1]) / 100
        if k == "deg":
            return build(t[1]) * sp.pi / 180
        if k == "fact":
            return sp.factorial(build(t[1]))
        if k == "call":
            a = [build(x) for x in t[2]]
            return sp.log(a[0], a[1] if len(a) > 1 else 10) if t[1] == "log" else fn[t[1]](*a)
        a, b = build(t[1]), build(t[2])
        if k == "^":
            if b.is_number and abs(b) > 200:
                raise ValueError("too big")
            return a ** b
        return sp.Mod(a, b) if k == "mod" else {"+": a + b, "-": a - b, "*": a * b}[k] if k != "/" else a / b

    def text(e) -> str:
        s = sp.sstr(e).replace("**", "^").replace("log(", "ln(").replace("*", "·").replace("sqrt(", "√(")
        return s.replace("pi", "π").replace("-", "−")

    def value(e) -> str:
        e = sp.simplify(e)
        if e.is_Integer:
            return calc.fmt(int(e))[0]
        num, approx = calc.fmt(float(e), 7)
        s = text(e)
        return f"{s} {'≈' if approx else '='} {num}" if len(s) <= 40 else f"≈ {num}"

    def solve_one(x, e) -> dict | None:
        if sp.simplify(e) == 0:
            return {"text": f"True for every {x}"}
        sols = sp.solve(e, x)
        if e.free_symbols - {x}:                    # "solve for r": a formula, not a number
            ok = 0 < len(sols) <= 2 and all(sp.simplify(e.subs(x, s)) == 0 for s in sols)
            return {"text": " or ".join(f"{x} = {text(s)}" for s in sols)} if ok else None
        poly = sp.Poly(e, x) if e.is_polynomial(x) else None
        if not sols:
            return {"text": "No real solution"} if poly and poly.count_roots() == 0 else None
        if len(sols) > 6 or not all(s.is_number and s.is_real and abs(sp.N(e.subs(x, s), 30)) < 1e-12 for s in sols):
            return None
        if poly and len(set(sols)) != len(sp.Poly(sp.sqf_part(e), x).real_roots()):
            return None                             # a root was missed
        note = "" if poly or (len(sols) == 1 and not e.has(sp.sin, sp.cos, sp.tan)) else "There may be other solutions."
        return {"text": " or ".join(f"{x} = {value(s)}" for s in sorted(sols, key=float)), "note": note}

    if req["op"] == "solve":
        eqs = [build(a) - build(b) for a, b in req["eqs"]]
        vs = [symbols[v] for v in req["vars"]]
        if len(vs) == 1:
            return solve_one(vs[0], eqs[0])
        sols = [s for s in sp.solve(eqs, vs, dict=True)
                if len(s) == len(vs) and all(v.is_number and v.is_real for v in s.values())]
        if not 0 < len(sols) <= 3 or any(abs(sp.N(e.subs(s), 30)) > 1e-12 for s in sols for e in eqs):
            return None
        return {"text": " or ".join(", ".join(f"{v} = {value(s[v])}" for v in vs) for s in sols)}

    e = build(req["expr"])
    if req["op"] == "diff":
        return {"text": text(sp.simplify(sp.diff(e, sp.Symbol(req["var"], real=True))))}
    if req["op"] == "integrate":
        x = sp.Symbol(req["var"], real=True)
        if req.get("limits"):
            a, b = (build(t) for t in req["limits"])
            r = sp.integrate(e, (x, a, b))
            check = sp.Integral(e, (x, a, b)).evalf()
            if r.has(sp.Integral) or not r.is_finite or abs(sp.N(r) - check) > 1e-8 * max(1, abs(check)):
                return None
            return {"text": value(r)}
        r = sp.integrate(e, x)
        return None if r.has(sp.Integral) or sp.simplify(sp.diff(r, x) - e) != 0 else {"text": text(r) + " + C"}
    r = {"factor": sp.factor, "expand": sp.expand, "simplify": sp.simplify}[req["op"]](e)
    return None if sp.simplify(r - e) != 0 else {"text": value(r) if r.is_number else text(r)}


if __name__ == "__main__":
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (int(TIMEOUT), int(TIMEOUT)))
        resource.setrlimit(resource.RLIMIT_AS, (600 * 2 ** 20, 600 * 2 ** 20))
    except ImportError:                             # not on Windows
        pass
    try:
        print(json.dumps(worker(json.loads(sys.stdin.read()))))
    except Exception:                               # whatever SymPy trips over, the answer is "no answer"
        print("null")
