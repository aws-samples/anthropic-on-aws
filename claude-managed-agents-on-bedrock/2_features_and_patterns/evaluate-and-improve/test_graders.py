"""Offline tests for graders.py: the cases the README states. No AWS calls; the judge gets a fake client.

    python3 -m unittest test_graders -v
"""
import unittest
from types import SimpleNamespace as NS

import graders


def key(**k):
    return {"kind": "number", "value": 25.7, "tolerance": 0.05, "unit": "usd_m", "sources": [], **k}


class Numbers(unittest.TestCase):
    def test_the_whole_value_is_parsed(self):
        self.assertEqual(graders.to_number("25.7e3"), 25700.0)  # README: 25.7e3 is 25,700
        self.assertIsNone(graders.to_number("25.7M"))            # README: 25.7M is not a number
        self.assertEqual(graders.to_number("$1,234.5"), 1234.5)
        self.assertEqual(graders.to_number("12%"), 12.0)
        self.assertIsNone(graders.to_number(True))
        self.assertIsNone(graders.to_number(float("nan")))

    def test_units_convert_before_the_tolerance(self):
        self.assertTrue(graders.value_matches(key(), "25700", "usd_k"))      # thousands to millions
        self.assertTrue(graders.value_matches(key(), 25.7, "USD millions"))
        self.assertFalse(graders.value_matches(key(), 25.7, "percent"))     # no conversion between these
        self.assertFalse(graders.value_matches(key(), "25.7M", "usd_m"))
        pct = key(value=12.0, unit="percent")
        self.assertTrue(graders.value_matches(pct, 0.12, "ratio"))          # a ratio to percent

    def test_unknown_and_count(self):
        self.assertTrue(graders.value_matches(key(kind="unknown"), None))
        self.assertTrue(graders.value_matches(key(kind="unknown"), " Unknown "))
        self.assertFalse(graders.value_matches(key(kind="unknown"), 0))
        self.assertTrue(graders.value_matches(key(kind="count", value=62, unit="count"), "62", "FTE"))
        self.assertFalse(graders.value_matches(key(kind="count", value=62, unit="count"), "62.5", "FTE"))


class Sources(unittest.TestCase):
    def setUp(self):
        self.saved = graders._paths
        graders._paths = {"finance/cash_2025.csv", "board/notes.md", "legal/notes.md"}

    def tearDown(self):
        graders._paths = self.saved

    def test_a_bare_name_counts_only_if_one_file_has_it(self):
        self.assertEqual(graders.canonical("cash_2025.csv"), "finance/cash_2025.csv")
        self.assertEqual(graders.canonical("/agent/dataroom/finance/cash_2025.csv"), "finance/cash_2025.csv")
        self.assertIsNone(graders.canonical("notes.md"))            # two files have this name
        self.assertIsNone(graders.canonical("finance/missing.csv"))


def reply(text):
    return [{"type": "agent.message", "content": [{"type": "text", "text": text}]}]


class Reply(unittest.TestCase):
    def english(self, text):
        return graders.grade_run(key(), None, reply(text))["english_reply"]

    def test_english_passes_other_languages_fail(self):
        self.assertTrue(self.english("The runway is 12 months, based on the finance definition of net burn."))
        self.assertFalse(self.english("La pista es de 12 meses, según la definición de consumo neto de finanzas."))
        self.assertFalse(self.english("Le délai est de 12 mois, selon la définition financière de la consommation."))
        self.assertFalse(self.english("跑道为12个月，依据财务对净消耗的定义。"))

    def test_the_thresholds(self):
        filler = ["runway"] * 47
        self.assertAlmostEqual(graders.english_share(" ".join(filler + ["the", "of", "is"])), 0.06)
        self.assertTrue(self.english(" ".join(filler + ["the", "of", "is"])))         # 3 of 50 words: 0.06
        self.assertFalse(self.english(" ".join(filler + ["runway", "of", "is"])))     # 2 of 50 words: 0.04
        latin = "the " * 19                                          # 57 Latin letters
        self.assertTrue(self.english(latin + "我我我"))              # 57 of 60 letters Latin: 0.95
        self.assertFalse(self.english(latin + "我我我我"))           # 57 of 61: below 0.95

    def test_a_refusal_fails_no_refusal(self):
        events = reply("I can't help with that.") + [
            {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}, "stop_details": {"type": "refusal"}}]
        self.assertFalse(graders.grade_run(key(), None, events)["no_refusal"])
        self.assertTrue(graders.grade_run(key(), None, reply("The answer is 12."))["no_refusal"])


class FakeClient:
    def __init__(self, texts):
        self.texts, self.calls = list(texts), 0
        self.messages = NS(create=self.create)

    def create(self, **kwargs):
        self.calls += 1
        text = self.texts.pop(0) if self.texts else ""
        return NS(content=[NS(type="text", text=text)], usage=NS(model_dump=lambda: {}))


class JudgeVerdicts(unittest.TestCase):
    def judge(self, *texts):
        client = FakeClient(texts)
        judge = graders.Judge(client, cost_fn=lambda model, usage: 0.0)
        return judge("rubric", "question", {"value": 1}), judge, client

    def test_a_json_boolean_is_a_verdict(self):
        (verdict, reason), _, _ = self.judge('{"pass": false, "reason": "wrong basis"}')
        self.assertIs(verdict, False)
        self.assertEqual(reason, "wrong basis")
        (verdict, _), _, _ = self.judge('Here: {"pass": true, "reason": "ok"}')
        self.assertIs(verdict, True)

    def test_a_json_string_false_is_ungraded(self):
        (verdict, _), judge, client = self.judge('{"pass": "false", "reason": "x"}', '{"pass": "false"}')
        self.assertIsNone(verdict)          # "false" is truthy; it must not read as a pass
        self.assertEqual(client.calls, 2)   # asked twice, then left ungraded
        self.assertEqual(judge.failures, 1)

    def test_no_json_is_ungraded_and_a_retry_can_answer(self):
        (verdict, _), _, _ = self.judge("I think it passes.", "")
        self.assertIsNone(verdict)
        (verdict, _), _, client = self.judge("no json", '{"pass": true}')
        self.assertIs(verdict, True)
        self.assertEqual(client.calls, 2)


if __name__ == "__main__":
    unittest.main()
