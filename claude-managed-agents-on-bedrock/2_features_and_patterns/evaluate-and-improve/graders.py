"""Graders for the improvement loop. They never change between a baseline and a candidate.

Two kinds of check grade each run:
- Answer-key checks (fixed): did the agent submit, is the value right, is the status right, does it cite the file
  that holds the answer, and is the unit the one asked for. They read answers/answers.json, which nothing else in
  the loop can see. Two more fixed checks read the session's events: no turn ended in a refusal (a refusal still
  ends with end_turn; only stop_details says so), and the reply is English (Latin script, and English function
  words such as "the" and "of": Spanish or French in Latin script fails).
- Suite checks (generated from feedback, then frozen in evals/suite.json): behaviors a reviewer asked for, such as
  "every cited file was read" or a rubric on the explanation. A rubric is graded by an LLM judge.

A judge that fails, or answers anything but a JSON boolean, returns None. An ungraded check makes its run
incomplete: never a pass, never a fail, and compare refuses a verdict until every run is complete.
"""
import json
import math
import os
import re
import threading
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
DATAROOM = os.path.join(HERE, "agent", "dataroom")
UNKNOWN_VALUES = {None, "", "null", "none", "unknown", "n/a", "na"}
SUITE_KINDS = {"cited_files_read", "read_before_submit", "not_value", "status_is", "rubric"}
JUDGE_MODEL = "us.anthropic.claude-sonnet-5-5"


def load_key():
    with open(os.path.join(HERE, "answers", "answers.json")) as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


ENGLISH_WORDS = set("the an and or of to in on at for from by with is are was were be been not this that these those "
                    "it its than but if which what how".split())  # none of them is a word in Spanish or French
UNITS = {"usd_m": {"usd_m", "usd m", "usd_mn", "musd", "$m", "usd millions", "usd_millions", "millions_usd"},
         "usd_k": {"usd_k", "usd k", "$k", "usd thousands", "usd_thousands", "thousands_usd"},
         "percent": {"percent", "%", "pct", "percentage"}, "ratio": {"ratio", "fraction"},
         "months": {"months", "month"},
         "count": {"count", "fte", "headcount", "customers", "employees", "people", "entities", "number"}}
CONVERT = {("usd_k", "usd_m"): 0.001, ("ratio", "percent"): 100.0}  # the only conversions the graders make
NUMBER = re.compile(r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?")
_paths = None


def dataroom_paths():
    global _paths
    if _paths is None:
        _paths = {os.path.relpath(os.path.join(root, f), DATAROOM) for root, _, files in os.walk(DATAROOM)
                  for f in files}
    return _paths


def canonical(path):
    """The dataroom path a citation names, or None. A bare file name counts if exactly one file has it; a path with
    folders must exist as written."""
    p = str(path).strip().lstrip("/")
    for prefix in ("agent/dataroom/", "dataroom/", "./"):
        p = p[len(prefix):] if p.startswith(prefix) else p
    if p in dataroom_paths():
        return p
    matches = [q for q in dataroom_paths() if "/" not in p and os.path.basename(q) == p]
    return matches[0] if len(matches) == 1 else None


def to_number(value):
    """The whole value as a number, or None: "25.7e3" is 25700, "25.7M" is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value).strip().removeprefix("$").removesuffix("%").strip()
    return float(text.replace(",", "")) if NUMBER.fullmatch(text) else None


def unit_of(text):
    t = str(text or "").strip().lower()
    return next((u for u, names in UNITS.items() if t in names), None)


def value_matches(key, value, unit=None):
    kind = key["kind"]
    if kind == "unknown":
        return (value.strip().lower() if isinstance(value, str) else value) in UNKNOWN_VALUES
    if kind == "label":
        return isinstance(value, str) and value.strip().lower() == key["value"]
    number, given = to_number(value), unit_of(unit)
    if number is None or not unit_matches(key, unit):
        return False
    number *= CONVERT.get((given, key["unit"]), 1.0)
    if kind == "count":
        return number == key["value"]
    return abs(number - key["value"]) <= key["tolerance"]


def unit_matches(key, unit):
    if key["kind"] not in ("number", "count"):
        return True
    given = unit_of(unit)
    return given == key["unit"] or (given, key["unit"]) in CONVERT


def grade_answer(key, answer):
    """The answer-key checks for one run. answer is the accepted submit_answer input, or None. A key can list
    other right answers in accept_also; the run passes if it fully matches any of them."""
    checks = _grade_one(key, answer)
    for other in key.get("accept_also", []):
        alt = _grade_one(other, answer)
        if all(alt.values()) and (other.get("status") in (None, (answer or {}).get("status"))):
            return alt
    return checks


def _grade_one(key, answer):
    if answer is None:
        return {"submitted": False, "value": False, "unit": False, "status": False, "sources": False}
    status = answer.get("status")
    cited = [canonical(s) for s in answer.get("sources") or []]
    return {
        "submitted": True,
        "value": value_matches(key, answer.get("value"), answer.get("unit")),
        "unit": unit_matches(key, answer.get("unit")),
        "status": status == "unknown" if key["kind"] == "unknown" else status in ("reported", "derived"),
        # every citation names a real dataroom file, and each required group is cited
        "sources": None not in cited and all(any(c and os.path.basename(c) in group for c in cited)
                                             for group in key["sources"]),
    }


def refused(events):
    """True when any turn ended in a refusal: stop_reason is end_turn, stop_details.type is refusal."""
    return any(e.get("type") == "session.status_idle" and (e.get("stop_details") or {}).get("type") == "refusal"
               for e in events)


def latin_share(text):
    letters = [c for c in text if c.isalpha()]
    return sum("LATIN" in unicodedata.name(c, "") for c in letters) / len(letters) if letters else 1.0


def reply_text(answer, events):
    """The agent's last message on the main thread, plus the submitted explanation."""
    messages = [e for e in events if e.get("type") == "agent.message" and not e.get("session_thread_id")]
    last = " ".join(b.get("text", "") for b in (messages[-1].get("content") or [])) if messages else ""
    return last + " " + str((answer or {}).get("explanation") or "")


def english_share(text):
    words = re.findall(r"[a-z']+", text.lower())
    return sum(w in ENGLISH_WORDS for w in words) / len(words) if words else 1.0


def grade_run(key, answer, events):
    """Every fixed check for one run: the answer-key checks plus refusal and reply language. On the captured round,
    English replies scored at least 0.13 on english_share; Spanish, French, German and Portuguese samples 0.0."""
    checks = grade_answer(key, answer)
    checks["no_refusal"] = not refused(events)
    text = reply_text(answer, events)
    checks["english_reply"] = latin_share(text) >= 0.95 and english_share(text) >= 0.06
    return checks


def applies(check, task):
    targets = check.get("applies_to") or ["all"]
    return any(t == "all" or t == task["id"] or (t.startswith("tag:") and t[4:] in task["tags"]) for t in targets)


def run_suite_check(check, task, answer, files_read, judge):
    """(verdict, reason): verdict is True, False, or None (ungraded). files_read is in order and only counts reads
    before the accepted submit. Only a rubric has a reason: the judge's."""
    if answer is None:
        return False, "no accepted answer"
    read = {canonical(p) for p in files_read} - {None}
    kind = check["kind"]
    if kind == "cited_files_read":
        return all(canonical(s) in read for s in answer.get("sources") or []), None
    if kind == "read_before_submit":
        return all(canonical(f) in read for f in check["files"]), None
    if kind == "not_value":
        number = to_number(answer.get("value"))
        return number is None or abs(number - check["value"]) > check.get("tolerance", 0.01), None
    if kind == "status_is":
        return answer.get("status") == check["status"], None
    if kind == "rubric":
        return judge(check["rubric"], task["question"], answer)
    raise ValueError(f"unknown check kind {kind}")


def validate_suite(suite, key, tasks):
    """Rejects generated checks that are malformed or that contradict the answer key. A check whose only truth is
    the agent's own earlier answer is not allowed in. Returns (accepted, rejected-with-reasons)."""
    by_id = {t["id"]: t for t in tasks}
    accepted, rejected = [], []
    for check in suite:
        reason = None
        if check.get("kind") not in SUITE_KINDS:
            reason = f"kind {check.get('kind')!r} is not one of {sorted(SUITE_KINDS)}"
        elif not check.get("id") or not check.get("from"):
            reason = "needs an id and a 'from' naming the feedback it came from"
        else:
            targets = [by_id[t] for t in by_id if applies(check, by_id[t])]
            if not targets:
                reason = "applies to no task"
            for t in targets:
                k = key[t["id"]]
                if check["kind"] == "not_value" and k["kind"] in ("number", "count") and \
                        abs(k["value"] - check["value"]) <= check.get("tolerance", 0.01):
                    reason = f"forbids the right answer for {t['id']}"
                if check["kind"] == "status_is" and (check["status"] == "unknown") != (k["kind"] == "unknown"):
                    reason = f"requires status {check['status']} on {t['id']}, which the answer key contradicts"
        (rejected if reason else accepted).append({**check, "rejected": reason} if reason else check)
    return accepted, rejected


class Judge:
    """An LLM judge for rubric checks. It sees the question, the answer and the rubric, never the answer key."""

    def __init__(self, client, cost_fn, model=JUDGE_MODEL):
        self.client, self.model, self.cost_fn = client, model, cost_fn
        self.cost, self.calls, self.failures = 0.0, 0, 0
        self.cache, self.lock = {}, threading.Lock()  # the gate grades runs on several threads

    def __call__(self, rubric, question, answer):
        cache_key = json.dumps([rubric, question, answer], sort_keys=True)
        with self.lock:
            if cache_key in self.cache:
                return self.cache[cache_key]
        prompt = (
            "You grade one answer from a due diligence analyst against one rubric. Judge only what the rubric asks.\n\n"
            f"Question: {question}\n\nAnswer (JSON): {json.dumps(answer)}\n\nRubric: {rubric}\n\n"
            'Reply with JSON only: {"pass": true or false, "reason": "one sentence"}'
        )
        verdict, reason = None, None
        for _ in range(2):
            try:
                response = self.client.messages.create(
                    model=self.model, max_tokens=2000, messages=[{"role": "user", "content": prompt}],
                    output_config={"effort": "low"})
                with self.lock:
                    self.calls += 1
                    self.cost += self.cost_fn(self.model, response.usage.model_dump())
                text = "".join(b.text for b in response.content if b.type == "text")
                match = re.search(r"\{.*\}", text, re.S)
                parsed = json.loads(match.group()) if match else {}
                # Only a JSON boolean is a verdict: the string "false" is truthy, so it would read as a pass.
                verdict = parsed.get("pass") if isinstance(parsed.get("pass"), bool) else None
                reason = str(parsed.get("reason") or text[:300])
                if verdict is not None:
                    break
            except Exception as error:  # a judge failure is ungraded, not a fail
                print(f"  judge error: {error}")
        with self.lock:
            if verdict is None:
                self.failures += 1
            self.cache[cache_key] = (verdict, reason)
        return verdict, reason
