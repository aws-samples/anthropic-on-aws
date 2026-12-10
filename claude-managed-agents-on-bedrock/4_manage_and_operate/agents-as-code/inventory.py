"""What exists, per Amazon Bedrock project: agents (active and archived), versions, sessions by status and age,
memory stores, and the encryption configuration. Read-only.

    python inventory.py                                  # every project in the Region
    python inventory.py --project default --json inventory.json
    python inventory.py --show-names                     # real project names and IDs, every agent's name

By default the output is safe to paste or commit: projects other than "default" show as project-1, project-2,
agents whose names don't start with cma-examples- show as "(other)", and account IDs, project IDs and KMS key
IDs in error messages are replaced. --show-names prints them as they are.
"""
import argparse
import collections
import datetime
import json
import re
import sys

import boto3

import cma_admin

AGES = [("under 1 h", 3600), ("1 h to 1 day", 86400), ("1 to 7 days", 7 * 86400), ("over 7 days", None)]


def age_bucket(created, now):
    seconds = (now - created).total_seconds()
    return next(label for label, limit in AGES if limit is None or seconds < limit)


def projects(only):
    if only:
        return [{"id": p, "name": p, "status": "?"} for p in only]
    try:
        found = boto3.client("bedrock", region_name=cma_admin.REGION).list_projects()["projectSummaries"]
        return [{"id": p["id"], "name": p["name"], "status": p["status"]} for p in found]
    except Exception as e:  # bedrock:ListProjects isn't in the caller policy
        print(f"can't list projects ({type(e).__name__}); showing the default project only", file=sys.stderr)
        return [{"id": "default", "name": "default", "status": "?"}]


def inventory(project):
    c = cma_admin.client(project["id"])
    now = datetime.datetime.now(datetime.timezone.utc)
    out = {"project": project}
    try:
        # include_archived is in the SDK but not in the Bedrock API reference. Without it, archived
        # agents and stores don't appear at all.
        agents = list(c.beta.agents.list(limit=100, include_archived=True))
        names = {a.id: a.name for a in agents}
        out["agents"] = {
            "active": sum(a.archived_at is None for a in agents), "archived": sum(a.archived_at is not None for a in agents),
            # Versions are numbered from 1, so the latest version is also how many there are.
            "active_list": [{"name": a.name, "id": a.id, "versions": a.version, "updated_at": a.updated_at.isoformat()}
                            for a in sorted(agents, key=lambda a: a.updated_at, reverse=True) if a.archived_at is None],
        }
        sessions = list(c.beta.sessions.list(limit=100, include_archived=True))
        by_status = collections.Counter(s.status for s in sessions)
        by_age = collections.Counter((s.status, age_bucket(s.created_at, now)) for s in sessions)
        live = [s for s in sessions if s.status != "terminated"]
        out["sessions"] = {
            "by_status": dict(by_status),
            "by_status_and_age": {f"{st} / {age}": n for (st, age), n in sorted(by_age.items())},
            "oldest_not_terminated": min((s.created_at for s in live), default=None),
            "live_list": [{"id": s.id, "status": s.status, "agent": names.get(s.agent.id, s.agent.id),
                           "agent_version": s.agent.version, "age": age_bucket(s.created_at, now), "title": s.title}
                          for s in sorted(live, key=lambda s: s.created_at)],
        }
        stores = list(c.beta.memory_stores.list(limit=100, include_archived=True))
        out["memory_stores"] = {"active": sum(m.archived_at is None for m in stores),
                                "archived": sum(m.archived_at is not None for m in stores),
                                "names": sorted(m.name for m in stores if m.archived_at is None)}
        enc = cma_admin.bedrock_get(c, "/v1/bedrock/encryption_configuration")
        out["encryption"] = {"kms_key_arn": enc.get("kmsKeyArn"), "role_arn": enc.get("roleArn"),
                             "meaning": "AWS owned key" if not enc.get("kmsKeyArn") else "customer managed key"}
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:200]} (request {cma_admin.request_id()})"
    return out


def hide_names(result):
    """Replaces project names and IDs, other people's agent names, and IDs in error text."""
    def scrub(text):
        text = cma_admin.redact(text)
        text = re.sub(r"key/[0-9a-f-]{36}", "key/EXAMPLE-KEY-ID", text)
        return re.sub(r"proj_[A-Za-z0-9]+", "proj_EXAMPLE", text)
    others = 0
    for inv in result:
        p = inv["project"]
        if p["id"] != "default":
            others += 1
            p["id"] = p["name"] = f"project-{others}"
        if "error" in inv:
            inv["error"] = scrub(inv["error"])
        for row in inv.get("agents", {}).get("active_list", []):
            if not row["name"].startswith("cma-examples-"):
                row["name"] = "(other)"
        for row in inv.get("sessions", {}).get("live_list", []):
            if not row["agent"].startswith("cma-examples-"):
                row["agent"], row["title"] = "(other)", None
        enc = inv.get("encryption") or {}
        for key in ("kms_key_arn", "role_arn"):
            if enc.get(key):
                enc[key] = scrub(enc[key])
    return result


def show(inv):
    p = inv["project"]
    print(f"\nproject {p['name']} ({p['id']}, {p['status']})")
    if "error" in inv:
        print(f"  {inv['error']}")
        if "agents" not in inv:
            return
    a, s, m = inv.get("agents", {}), inv.get("sessions", {}), inv.get("memory_stores", {})
    print(f"  agents          {a.get('active', 0)} active, {a.get('archived', 0)} archived")
    print("  sessions        " + (", ".join(f"{n} {st}" for st, n in sorted(s.get("by_status", {}).items())) or "none"))
    for key, n in s.get("by_status_and_age", {}).items():
        print(f"                    {n:4d}  {key}")
    print(f"  memory stores   {m.get('active', 0)} active, {m.get('archived', 0)} archived")
    if "encryption" in inv:
        print(f"  encryption      {inv['encryption']['meaning']}")
    for row in a.get("active_list", [])[:15]:
        print(f"    agent   {row['name'][:40]:40} {row['id']}  {row['versions']} version(s)")
    for row in s.get("live_list", [])[:15]:
        print(f"    session {row['id']}  {row['status']:8} {row['age']:13} {row['agent'][:30]} v{row['agent_version']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--project", action="append", help="project ID or ARN; repeat for more (default: all)")
    parser.add_argument("--json", help="also write the inventory to this file")
    parser.add_argument("--show-names", action="store_true",
                        help="print real project names and IDs and every agent's name (default: hidden)")
    args = parser.parse_args()
    cma_admin.header()
    result = [inventory(p) for p in projects(args.project)]
    if not args.show_names:
        result = hide_names(result)
    for inv in result:
        show(inv)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(result, f, indent=2, default=str)
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
