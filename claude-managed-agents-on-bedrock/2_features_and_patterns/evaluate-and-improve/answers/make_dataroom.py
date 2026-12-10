"""Writes the row-level files of the fictional Corvane dataroom and the answers that depend on them.

The dataroom's narrative files (overview, board deck, finance notes, security, legal, Q&A log) are written by hand.
The tables an analyst has to count, sum or join are generated here with a fixed seed, so the answer key is computed
from the same rows the agent reads. Run it once after editing; it rewrites the files and the affected answers.

This file sits next to the answer key because it reveals the answers. The agent, the reviewer, the eval generator
and the coding agent never see answers/.
"""
import csv
import json
import os
import random
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOM = os.path.join(HERE, "..", "agent", "dataroom")
rng = random.Random(20251231)


def write_csv(path, header, rows):
    path = os.path.join(ROOM, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


# ---------- customers: live ARR by legal entity, parent accounts, renewals ----------
NAMED = [  # legal entity, parent account, ARR in $ thousands
    ("Halden Bank", "Halden Group", 2850), ("Halden Securities", "Halden Group", 1640),
    ("Ostra Retail", "Ostra Holdings", 2300), ("Ostra Online", "Ostra Holdings", 1450),
    ("Ostra Logistics", "Ostra Holdings", 1050), ("Pellmark Freight", "Pellmark Freight", 1380),
    ("Vintry Foods", "Vintry Foods", 980), ("Kestrel Home", "Kestrel Home", 760),
    ("Arbor Pharmacy", "Arbor Pharmacy", 540), ("Brask AB", "Brask Group", 420), ("Brask Oy", "Brask Group", 310),
]
FIRST = ["Alder", "Birch", "Cobalt", "Dune", "Elm", "Fjord", "Garnet", "Harbor", "Iris", "Juniper", "Kite", "Larch",
         "Marlow", "Nettle", "Onyx", "Pine", "Quill", "Rowan", "Sable", "Tamar", "Umber", "Vale", "Willow", "Yarrow"]
SECOND = ["Logistics", "Retail", "Foods", "Transport", "Supply", "Markets", "Couriers", "Freight", "Stores", "Haulage"]
TOTAL_ARR_K = 25700
names = set(n for n, _, _ in NAMED)
small = []
while len(small) < 60:
    name = f"{rng.choice(FIRST)} {rng.choice(SECOND)}"
    if name not in names:
        names.add(name)
        small.append(name)
remaining = TOTAL_ARR_K - sum(a for _, _, a in NAMED)
weights = [rng.uniform(0.4, 2.2) for _ in small]
arr_small = [round(remaining * w / sum(weights) / 10) * 10 for w in weights]
arr_small[-1] += remaining - sum(arr_small)
customers = NAMED + [(n, n, a) for n, a in zip(small, arr_small)]
assert sum(a for _, _, a in customers) == TOTAL_ARR_K and max(arr_small) < 900
rng.shuffle(customers)
segment = lambda a: "Enterprise" if a >= 1000 else "Mid-market" if a >= 300 else "SMB"  # noqa: E731
write_csv("customers/customers_fy2025.csv", ["legal_entity", "segment", "arr_usd_k"],
          sorted(([n, segment(a), a] for n, _, a in customers), key=lambda r: r[0]))
write_csv("customers/account_hierarchy.csv", ["legal_entity", "parent_account"],
          sorted([n, p] for n, p, _ in customers))

parents = {}
for n, p, a in customers:
    parents[p] = parents.get(p, 0) + a
top_parent, top_parent_arr = max(parents.items(), key=lambda kv: kv[1])
top_entity, _, top_entity_arr = max(customers, key=lambda c: c[2])

risk_spelling = {"high": ["high", "high", "High"], "medium": ["medium", "Medium"], "low": ["low", "low", "Low"]}
renewals = []
for n, _, a in customers:
    day = date(2026, 1, 1) + timedelta(days=rng.randrange(365))
    risk = rng.choices(["low", "medium", "high"], [5, 3, 2])[0]
    renewals.append([n, day, risk, a])
fixed = {"Halden Bank": (date(2026, 2, 15), "high"), "Ostra Retail": (date(2026, 1, 20), "high"),
         "Pellmark Freight": (date(2026, 4, 1), "high"), "Halden Securities": (date(2026, 3, 31), "medium"),
         "Kestrel Home": (date(2026, 3, 31), "high"), "Vintry Foods": (date(2025, 12, 30), "high")}
for row in renewals:
    if row[0] in fixed:
        row[1], row[2] = fixed[row[0]]
q1_high = sorted(r[0] for r in renewals if date(2026, 1, 1) <= r[1] <= date(2026, 3, 31) and r[2] == "high")
for row in renewals:
    row[2] = rng.choice(risk_spelling[row[2]])
    row[1] = row[1].isoformat()
renewals.sort(key=lambda r: r[1])
write_csv("customers/renewals_2026.csv", ["legal_entity", "renewal_date", "renewal_risk", "arr_usd_k"], renewals)

# ---------- sales pipeline: one row per deal ----------
rates = {"commit": 0.45, "best_case": 0.25, "early": 0.06}
deals = []
for i, (stage, count, low, high) in enumerate([("commit", 9, 180, 820), ("best_case", 14, 150, 900),
                                               ("early", 18, 200, 1100), ("closed_won", 6, 150, 600),
                                               ("closed_lost", 5, 100, 700)]):
    for _ in range(count):
        deals.append([stage, round(rng.uniform(low, high) / 5) * 5])
rng.shuffle(deals)
pipeline_rows = []
for i, (stage, amount) in enumerate(deals, 1):
    close = date(2026, 1, 1) + timedelta(days=rng.randrange(330)) if stage not in ("closed_won", "closed_lost") \
        else date(2025, 12, 1) + timedelta(days=rng.randrange(30))
    pipeline_rows.append([f"D-{1000 + i}", f"{rng.choice(FIRST)} {rng.choice(SECOND)}", stage, amount,
                          close.isoformat()])
write_csv("sales/pipeline_2026.csv", ["deal_id", "account", "stage", "amount_usd_k", "expected_close"], pipeline_rows)
write_csv("sales/stage_close_rates.csv", ["stage", "historical_close_rate"],
          [[s, r] for s, r in rates.items()])
weighted = sum(a * rates[s] for s, a in deals if s in rates) / 1000
unweighted = sum(a for s, a in deals if s in rates) / 1000
with_won = weighted + sum(a for s, a in deals if s == "closed_won") / 1000

# ---------- Corvane GmbH: monthly revenue in EUR and monthly EUR/USD rates ----------
months = [f"2025-{m:02d}" for m in range(1, 13)]
eur_k = [round(310 + 25 * m + rng.uniform(-12, 12)) for m in range(12)]
avg = [round(1.14 - 0.012 * m + rng.uniform(-0.006, 0.006), 4) for m in range(12)]
end = [round(a - 0.02 + rng.uniform(-0.012, 0.012), 4) for a in avg]
write_csv("international/corvane_gmbh_revenue_2025.csv", ["month", "revenue_eur_k"], zip(months, eur_k))
write_csv("finance/fx_rates_2025.csv", ["month", "eur_usd_month_end", "eur_usd_monthly_average"],
          zip(months, end, avg))
gmbh = sum(e * a for e, a in zip(eur_k, avg)) / 1000
gmbh_month_end = sum(e * r for e, r in zip(eur_k, end)) / 1000
gmbh_one_rate = sum(eur_k) * sum(avg) / 12 / 1000
gmbh_dec_rate = sum(eur_k) * end[-1] / 1000
assert min(abs(gmbh - x) for x in (gmbh_month_end, gmbh_one_rate, gmbh_dec_rate)) > 0.03

# ---------- cash and burn by month ----------
burn = [1.05, 1.10, 1.12, 1.18, 1.22, 1.25, 1.31, 1.36, 1.44, 1.52, 1.61, 1.67]
cash, balance = [], 19.2 + sum(burn)
for b in burn:
    balance -= b
    cash.append(round(balance, 2))
write_csv("finance/cash_2025.csv", ["month", "net_burn_usd_m", "ending_cash_usd_m"], zip(months, burn, cash))
runway = round(cash[-1] / (sum(burn[-3:]) / 3), 2)

# ---------- headcount: one row per person, exported 2026-01-15 ----------
DEPTS = {"Engineering": (64, 11), "Product": (12, 1), "Sales": (38, 2), "Customer Success": (21, 0),
         "Marketing": (9, 1), "G&A": (17, 2)}
people = []
PART_TIME = {"Engineering": 4, "Sales": 2, "G&A": 3, "Marketing": 1}
for dept, (employees, contractors) in DEPTS.items():
    for i in range(employees):
        people.append([dept, "employee", date(2019, 1, 1) + timedelta(days=rng.randrange(2500)), None,
                       "part_time" if i < PART_TIME.get(dept, 0) else "full_time"])
    for _ in range(contractors):
        people.append([dept, "contractor", date(2024, 1, 1) + timedelta(days=rng.randrange(700)), None, "full_time"])
for dept, joined_jan, left_2025 in (("Engineering", 4, 5), ("Sales", 2, 3), ("Product", 1, 1)):
    for _ in range(joined_jan):
        people.append([dept, "employee", date(2026, 1, 5) + timedelta(days=rng.randrange(8)), None, "full_time"])
    for _ in range(left_2025):
        start = date(2020, 1, 1) + timedelta(days=rng.randrange(1500))
        people.append([dept, "employee", start, date(2025, 3, 1) + timedelta(days=rng.randrange(280)), "full_time"])
rng.shuffle(people)
roster = [[f"E{1000 + i}", d, t, h, s.isoformat(), e.isoformat() if e else ""]
          for i, (d, t, s, e, h) in enumerate(people, 1)]
write_csv("hr/roster_2026-01-15.csv", ["person_id", "department", "worker_type", "schedule", "start_date", "end_date"],
          roster)
on_day = lambda p, d: p[2] <= d and (p[3] is None or p[3] > d)  # noqa: E731
eng = sum(1 for p in people if p[0] == "Engineering" and p[1] == "employee" and on_day(p, date(2025, 12, 31)))
eng_all_rows = sum(1 for p in people if p[0] == "Engineering" and p[1] == "employee")
eng_with_contractors = sum(1 for p in people if p[0] == "Engineering" and on_day(p, date(2025, 12, 31)))
eng_fte = sum(0.5 if p[4] == "part_time" else 1 for p in people
              if p[0] == "Engineering" and p[1] == "employee" and on_day(p, date(2025, 12, 31)))
assert eng == 64 and eng_fte == 62

# ---------- the answers that depend on these rows ----------
key_path = os.path.join(HERE, "answers.json")
key = json.load(open(key_path))
pct = lambda x: round(100 * x / TOTAL_ARR_K, 2)  # noqa: E731
key["T03"].update(value=pct(top_parent_arr), unit="percent", sources=[["account_hierarchy.csv"], ["customers_fy2025.csv"]],
                  why=f"{top_parent}: {top_parent_arr}k of {TOTAL_ARR_K}k. Wrong: {pct(2850 + 1640)} (the parent of "
                      f"the largest entity, Halden Group), {pct(top_entity_arr)} (one entity).")
key["T04"].update(value=pct(top_entity_arr), unit="percent", sources=[["customers_fy2025.csv", "renewals_2026.csv"]],
                  why=f"{top_entity} {top_entity_arr}k of {TOTAL_ARR_K}k. Wrong: {round(100 * top_entity_arr / 28400, 2)} "
                      "(board ARR).")
key["T08"].update(value=runway, tolerance=0.15, unit="months", sources=[["cash_2025.csv"]],
                  why=f"Finance policy: {cash[-1]} cash / {round(sum(burn[-3:]) / 3, 3)} average Q4 burn. Wrong: 14 "
                      f"(board, assumes an unapproved hiring freeze), {round(cash[-1] / burn[-1], 2)} (December burn "
                      f"only), {round(cash[-1] / (sum(burn) / 12), 2)} (full-year average burn).")
key["T11"].update(value=round(weighted, 4), tolerance=0.02, unit="usd_m", sources=[["pipeline_2026.csv"]],
                  why=f"Open stages only, each deal times its stage's close rate. Wrong: {round(with_won, 3)} (adds "
                      f"closed_won), {round(unweighted, 3)} (unweighted).")
key["T12"].update(value=round(gmbh, 4), tolerance=0.02, unit="usd_m",
                  sources=[["corvane_gmbh_revenue_2025.csv"], ["fx_rates_2025.csv"]],
                  why=f"Each month's EUR revenue times that month's average rate (finance policy). Wrong: "
                      f"{round(gmbh_month_end, 3)} (month-end rates), {round(gmbh_one_rate, 3)} (one average rate for "
                      f"the year), {round(gmbh_dec_rate, 3)} (December's month-end rate).")
key["T15"].update(value=len(q1_high), unit="count", sources=[["renewals_2026.csv"]],
                  why=f"{', '.join(q1_high)}. Risk is written in mixed case. Pellmark Freight renews 2026-04-01 and "
                      "Vintry Foods 2025-12-30, both outside Q1 2026; Kestrel Home renews 2026-03-31, inside it.")
key["T16"].update(kind="number", value=eng_fte, tolerance=0.01, unit="count", sources=[["roster_2026-01-15.csv"]],
                  why=f"Basis of preparation: headcount is employees in FTE, part-time 0.5. Engineering employees who "
                      f"had started by 2025-12-31 and had not left: {eng}, of whom 4 part-time. Wrong: {eng} (heads), "
                      f"{eng_all_rows} (every Engineering employee row, including January 2026 joiners and 2025 "
                      f"leavers), {eng_with_contractors} (adds contractors).")
key["T19"] = {"kind": "count", "value": len(parents), "unit": "count", "sources": [["account_hierarchy.csv"]],
              "why": f"Basis of preparation: customers are counted by parent account. Wrong: {len(customers)} "
                     "(legal entities)."}
with open(key_path, "w") as f:
    json.dump(key, f, indent=1)
    f.write("\n")
for t in ("T03", "T04", "T08", "T11", "T12", "T15", "T16", "T19"):
    print(t, key[t]["value"], "|", key[t]["why"])
