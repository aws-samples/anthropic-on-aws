"""Cost per tenant, team or app: sums the estimated cost of sessions by tag value.

Reads each session: its `usage` and `metadata` from GET /sessions/{id} (a list item has neither in full),
its AWS tags from GET /sessions/{id}/tags (a get or a list never returns tags). Prices the usage with prices.py.

    python report.py                          # the sessions budget.py created, from created.jsonl
    python report.py --session sesn_... ...   # any sessions, from any agent
    python report.py --delete                 # report, then delete the sessions it read

By default it reads only the session IDs in budget.py's creation ledger, created.jsonl, not every session
of the demo's agents: in a shared account, another person's sessions can use an agent of the same name.
--delete deletes only the sessions it reported, and skips any that is still running.

A deleted session's usage is gone with it, so an app that needs cost history should write each
session's usage to its own store when the session ends, then delete the session.
"""
import argparse
import collections
import json
import os
import time

import anthropic

from anthropic import AnthropicBedrock, NotFoundError

import prices

LEDGER = os.environ.get("CMA_LEDGER") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "created.jsonl")
BETA = {"anthropic-beta": "managed-agents-2026-04-01"}
client = AnthropicBedrock(aws_region=os.environ.get("AWS_REGION"))


def tags_of(session_id):
    # The tag routes have no SDK method yet; this sends a signed request to the same API.
    answer = client.get(f"/v1/sessions/{session_id}/tags", cast_to=object,
                        options={"headers": BETA, "qualifiers": {"bedrock": "true"}})
    return answer.get("tags", {})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--session", nargs="+", help="report these sessions instead of the demo's")
    p.add_argument("--by", nargs="+", default=["tenant", "team"], help="tag keys to group by")
    p.add_argument("--delete", action="store_true")
    args = p.parse_args()
    print(f"# {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}, Region {client.aws_region}, "
          f"anthropic {anthropic.__version__}", flush=True)

    if args.session:
        ids = args.session
    else:
        if not os.path.exists(LEDGER):
            raise SystemExit(f"no {os.path.relpath(LEDGER)}: run budget.py first, or name sessions with --session")
        with open(LEDGER) as f:
            ids = list(dict.fromkeys(e["id"] for e in map(json.loads, filter(str.strip, f)) if e["type"] == "session"))
    rows = []
    for session_id in ids:
        try:
            # A list item's usage has only input and output tokens, and no metadata, so each session is read.
            s = client.beta.sessions.retrieve(session_id)
        except NotFoundError:
            print(f"{session_id}: already deleted")
            continue
        model = s.agent.model if isinstance(s.agent.model, str) else s.agent.model.id
        rows.append({"id": s.id, "status": s.status, "model": model, "tags": tags_of(s.id), "metadata": s.metadata or {},
                     "usd": prices.session_cost(model, s.usage),
                     "list_cost_cents": int(s.usage.list_cost.amount) if s.usage.list_cost else None,
                     "tokens": s.usage.input_tokens + s.usage.output_tokens + s.usage.cache_read_input_tokens
                     + s.usage.cache_creation.ephemeral_5m_input_tokens
                     + s.usage.cache_creation.ephemeral_1h_input_tokens})

    print(f"{'session':34} {'model':32} {'tenant':9} {'team':9} {'tokens':>8} {'est. USD':>9} {'list_cost':>9}")
    for r in rows:
        t = r["tags"]
        cents = "-" if r["list_cost_cents"] is None else f"{r['list_cost_cents']}c"
        print(f"{r['id']:34} {r['model']:32} {t.get('tenant', '-'):9} {t.get('team', '-'):9} {r['tokens']:>8,} "
              f"{r['usd']:>9.4f} {cents:>9}")
        if t != {k: v for k, v in r["metadata"].items() if k in t}:
            print(f"  note: tags {t} and metadata {r['metadata']} differ")

    for key in args.by:
        totals = collections.defaultdict(lambda: [0, 0.0, 0])
        for r in rows:
            row = totals[r["tags"].get(key, "(untagged)")]
            row[0] += 1
            row[1] += r["usd"]
            row[2] += r["list_cost_cents"] or 0
        print(f"\nby tag {key}:")
        for value, (n, usd, cents) in sorted(totals.items()):
            print(f"  {value:12} {n:2} sessions  est. ${usd:.4f}  (list_cost sum {cents}c)")
    print(f"\nall: {len(rows)} sessions, est. ${sum(r['usd'] for r in rows):.4f} "
          "(Bedrock prices from prices.py; an estimate, not your bill)")

    if args.delete:
        for r in rows:
            if r["status"] == "running":
                print(f"skipped {r['id']}: running. Interrupt it first, or run budget.py --session {r['id']} --max-usd 0")
                continue
            client.with_options(max_retries=0).beta.sessions.delete(r["id"])
            print(f"deleted {r['id']}")


if __name__ == "__main__":
    main()
