"""Writes sales.csv: 1,500 synthetic orders from a fixed seed, so every run makes the same bytes.

    python3 make_sales.py [path]
"""
import csv
import datetime
import random
import sys

PRICES = {"bracket": "3.20", "flange": "15.60", "gasket": "8.75", "hinge": "4.50", "pulley": "27.25", "valve": "12.00"}
REGIONS = ["east", "north", "south", "west"]


def orders(seed=20261206, count=1500):
    rng = random.Random(seed)
    for number in range(1, count + 1):
        product = rng.choice(sorted(PRICES))
        yield {"order_id": f"SO-{number:05d}",
               "order_date": (datetime.date(2026, 1, 1) + datetime.timedelta(days=rng.randrange(365))).isoformat(),
               "region": rng.choice(REGIONS), "customer_id": f"C{rng.randrange(1, 301):03d}", "product": product,
               "units": rng.randint(1, 20), "unit_price": PRICES[product],
               "discount_pct": rng.choice([0, 0, 0, 5, 10, 15]), "returned": int(rng.random() < 0.07)}


if __name__ == "__main__":
    with open(sys.argv[1] if len(sys.argv) > 1 else "sales.csv", "w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(next(orders(count=1))), lineterminator="\n")
        writer.writeheader()
        writer.writerows(orders())
