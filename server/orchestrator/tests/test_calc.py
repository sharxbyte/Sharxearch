"""From server/orchestrator:  python -m unittest discover -s tests"""
import asyncio
import unittest

from sharxearch import algebra, calc

CALC = {
    "2+2": "4", "what is 15% of 240": "36", "what's 15 percent of 240?": "36", "240 + 15%": "276",
    "20% off 59.99": "47.992", "20% off $59.99": "$47.99", "square root of 144": "12", "sqrt(2)": "1.414213562",
    "√16 + 2²": "8", "2^10": "1,024", "-2^2": "−4", "2^3^2": "512", "5!": "120", "5 factorial": "120",
    "12 times 12": "144", "what is 7 x 8": "56", "144/12": "12", "1/3 + 1/4": "7/12 ≈ 0.5833333333",
    "what percent of 80 is 20": "25%", "20 is what percent of 80": "25%", "percent increase from 40 to 50": "25%",
    "log base 2 of 8": "3", "log(1000)": "3", "ln(e)": "1", "sin(30 degrees)": "0.5", "sin(pi)": "0", "cos 60°": "0.5",
    "average of 3, 4 and 8": "5", "1,234 * 2": "2,468", "0.1 + 0.2": "0.3", "5 choose 2": "10", "8^(1/3)": "2",
    "twenty five times four": "100", "3 million / 4": "750,000", "17 mod 5": "2", "2(3+4)": "14", "10 - 12": "−2",
    "18% tip on $54.30": "$9.77", "9.99 * 3 =": "29.97", "two hundred and fifty divided by 5": "50",
    "what is 3 squared plus 4 squared": "25", "15 is 20% of what": "75", "1e3 * 2": "2,000", "what is 18 plus 6": "24",
    "2^1000": "1.07151 × 10³⁰¹",
}
CONVERT = {
    "5 miles to km": "8.04672 km", "72 f to c": "22.222 °C", "100 c in f": "212 °F", "how many ounces in 3 pounds": "48 oz",
    "how many feet in a mile": "5,280 ft", "5'10\" in cm": "177.8 cm", "5 ft 10 in to cm": "177.8 cm",
    "2 1/2 cups to ml": "591.4706 mL", "how many ounces are in a cup": "8 US fl oz",
    "convert 1 acre to square feet": "43,560 ft²", "60 mph to kph": "96.56064 km/h", "3 gallons in liters": "11.35624 L",
    "how many seconds in a day": "86,400 s", "how many months in 3 years": "36 months", "1 tb in gb": "1,000 GB",
    "-40 f to c": "−40 °C", "10 kg to lbs": "22.04623 lb",
}
NOT_MATH = ["24/7", "9/11", "what is 9/11", "2x4", "1920x1080", "555-1234", "2024-2025", "12/25/2026", "iphone 17 pro", "c++",
            "42", "windows 11", "2x4 lumber price", "6/2(1+2)", "e", "pi", "the 100", "7 up", "10 % 3", "3 cups flour to grams",
            "how many days in a year", "5 miles", "1/0", "9^9^9^9", "99999!", "sqrt(-1)", "area 51", "catch 22", "x", "fps",
            "in", "ford f 150 to tow", "blink-182", "1-800-555-1234", "python 3.13 release", "how tall is mount everest",
            "5 m in m", "a in b", "(" * 200, "-" * 250 + "1", "sum", "mean", "max", "log", "1 2 3", ""]
ALGEBRA = {
    "solve 2x + 3 = 7": "x = 2", "x^2 - 5x + 6 = 0": "x = 2 or x = 3", "x^2 + 1 = 0": "No real solution",
    "x^2 - 2x + 1 = 0": "x = 1", "3x = 10": "x = 10/3 ≈ 3.333333", "solve x + y = 10 and x - y = 2": "x = 6, y = 4",
    "2x+3=7, solve for x": "x = 2", "derivative of x^3": "3·x^2", "integral of x^2 from 0 to 3": "9",
    "integrate 2x": "x^2 + C", "factor x^2 - 9": "(x − 3)·(x + 3)", "expand (x+1)^2": "x^2 + 2·x + 1",
}
NOT_ALGEBRA = ["x = 5", "e = mc^2", "a = b", "utm_source=google", "factor analysis", "expand the house",
               "integrate google maps with excel", "simplify your life", "find the derivative of the yen",
               "dark matter = energy", "x^5 - x + 1 = sin(x)"]


class Calc(unittest.TestCase):
    def test_answers(self):
        for q, want in {**CALC, **CONVERT}.items():
            with self.subTest(q):
                r = calc.quick(q)
                self.assertIsNotNone(r, "no answer")
                self.assertEqual(r["text"], want)
                self.assertTrue(r["sources"])

    def test_leaves_searches_alone(self):
        for q in NOT_MATH:
            with self.subTest(q[:40]):
                self.assertIsNone(calc.quick(q))

    def test_algebra(self):
        for q, want in ALGEBRA.items():
            with self.subTest(q):
                self.assertIsNone(calc.quick(q))
                r = asyncio.run(algebra.solve(q))
                self.assertEqual(r and r["text"], want)

    def test_not_algebra(self):
        for q in NOT_ALGEBRA:
            with self.subTest(q):
                self.assertIsNone(asyncio.run(algebra.solve(q)))

    def test_plain_trig_says_which(self):
        self.assertIn("in degrees it's 0.5", calc.quick("sin(30)")["note"])


if __name__ == "__main__":
    unittest.main()
