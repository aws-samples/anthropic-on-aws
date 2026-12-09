"""Agents as code: make a CMA agent match a JSON file in git, and record what each version released.

    export AWS_PROFILE=<caller role> AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn> RUNTIME_ARN=<stack output RuntimeArn>
    python apply.py agents/cma-examples-agents-as-code-triage.json            # create, update, or nothing to do
    python apply.py --from-release releases/default/cma-examples-agents-as-code-triage/agent_...-v1.json   # roll back to v1's content

It finds the agent by name. It creates the agent if there is none. Otherwise it reads the live agent and
compares it field by field with the file (not only the config hash in its metadata, which an update by
someone else leaves in place). It updates the agent if anything differs, says what, and makes no write call
if nothing does. It writes only an agent whose ID this checkout's creation ledger (created.jsonl, git-ignored)
records for that project. Metadata and release manifests are no proof of ownership: another checkout writes the
same metadata keys, and manifests are committed, so every clone has them. To manage an agent you didn't create
here, name it: --adopt agent_... (it must be the agent the name resolves to). The adoption goes into the ledger,
marked "adopted", so later applies need no flag; cleanup.py leaves adopted agents alone. For each new version it writes
releases/<project>/<name>/<agent ID>-v<N>.json: the things a version number alone does not pin (the role, the
runtime image, the skills' content, the git commit).
Manifests replace account IDs with 111122223333, so they can go in a public repo (--keep-account-ids keeps
them). Applying a manifest again takes the role from SESSION_ROLE_ARN, as the definition file does.

What the file controls, and how an update clears what the file leaves out:
- name, description, model, system, tools, skills, mcp_servers and metadata must be in the file. tools,
  skills and mcp_servers are replaced whole, so [] clears them. "" or null clears description or system.
- metadata: the file's keys exactly. A key on the live agent that the file doesn't have is deleted
  (the API takes metadata as a patch, so apply.py sends null for it). apply.py adds config_sha256 and
  applied_version, the version it wrote, so a version written by anyone else shows up as drift.
- multiagent is optional. Leaving it out means none: a live multiagent setting is cleared (sent as null).
- Settings the service fills in that the file doesn't set, such as the model's effort and speed, are not
  compared. Set them in the file (model as {"id": ..., "effort": {...}}) to manage them.
- execution_identity (the role) is compared and reported, never changed: a role-only update makes no new
  version (see README).
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

import anthropic
import boto3

import cma_admin

FIELDS = ["name", "description", "model", "system", "tools", "skills", "mcp_servers", "metadata"]
OPTIONAL = ["multiagent", "execution_identity"]
MANAGED_KEYS = ("config_sha256", "applied_version")  # metadata keys apply.py writes itself
HERE = os.path.dirname(os.path.abspath(__file__))


def load_definition(path):
    """Reads a definition file and fills in ${VARS} from the environment."""
    with open(path) as f:
        text = os.path.expandvars(f.read())
    unset = sorted(set(re.findall(r"\$\{(\w+)\}", text)))
    if unset:
        raise SystemExit(f"{path}: set these environment variables first: {', '.join(unset)}")
    definition = json.loads(text)
    missing = [k for k in FIELDS if k not in definition]
    unknown = [k for k in definition if k not in FIELDS + OPTIONAL]
    if missing or unknown:
        # Every versioned field must be in the file: an update changes only the fields it sends, so a
        # field left out of the file would keep whatever value the agent has.
        raise SystemExit(f"{path}: missing fields {missing}, unknown fields {unknown}")
    if any(k in definition["metadata"] for k in MANAGED_KEYS):
        raise SystemExit(f"{path}: metadata keys {MANAGED_KEYS} are written by apply.py; remove them from the file")
    return definition


def config_hash(definition):
    """SHA-256 of what a version pins: everything but the role (a role-only update makes no new version)."""
    versioned = {k: v for k, v in definition.items() if k != "execution_identity"}
    versioned["metadata"] = {k: v for k, v in definition["metadata"].items() if k not in MANAGED_KEYS}
    return hashlib.sha256(json.dumps(versioned, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def expand_tool(tool):
    """A tool entry as GET /agents/{id} returns it: the toolset's default_config is enabled unless the file says
    otherwise, and each configs entry gets its type, enabled and permission_policy from the default."""
    if tool.get("type") != "agent_toolset_20260401":
        return tool
    default = {"enabled": True, **tool.get("default_config", {})}
    configs = [{"type": c["name"], "enabled": default["enabled"],
                **({"permission_policy": default["permission_policy"]} if "permission_policy" in default else {}), **c}
               for c in tool.get("configs", [])]
    return {**tool, "default_config": default, "configs": configs}


def differs(want, have, path):
    """The paths where the live value doesn't match the file's. Keys the file leaves out aren't compared;
    lists must have the same length."""
    if want in ("", None) and have in ("", None, [], {}):
        return []
    if isinstance(want, dict):
        if not isinstance(have, dict):
            return [path]
        return [p for k, v in want.items() for p in differs(v, have.get(k), f"{path}.{k}")]
    if isinstance(want, list):
        if not isinstance(have, list) or len(want) != len(have):
            return [f"{path} ({len(want)} in the file, {len(have) if isinstance(have, list) else have!r} live)"]
        return [p for i, (w, h) in enumerate(zip(want, have)) for p in differs(w, h, f"{path}[{i}]")]
    return [] if want == have else [path]


def drift(agent, definition, digest):
    """What differs between the live agent and the file, as a list of field paths. Empty means they match."""
    live = agent.model_dump(mode="json")
    model = definition["model"]
    out = []
    for field in ("name", "description", "system", "skills", "mcp_servers"):
        out += differs(definition[field], live.get(field), field)
    out += differs(model if isinstance(model, dict) else {"id": model}, live.get("model"), "model")
    out += differs([expand_tool(t) for t in definition["tools"]], live.get("tools"), "tools")
    if definition.get("multiagent") is None:
        out += ["multiagent (live has one, the file has none)"] if live.get("multiagent") else []
    else:
        out += differs(definition["multiagent"], live.get("multiagent"), "multiagent")
    meta = {k: v for k, v in (live.get("metadata") or {}).items() if k not in MANAGED_KEYS}
    out += [f"metadata.{k}" for k in sorted(set(meta) | set(definition["metadata"]))
            if meta.get(k) != definition["metadata"].get(k)]
    stamp = (live.get("metadata") or {})
    if stamp.get("config_sha256") != digest:
        out.append("metadata.config_sha256")
    if stamp.get("applied_version") not in (None, str(agent.version)):
        out.append(f"version {agent.version} was written outside apply.py (apply.py wrote "
                   f"version {stamp['applied_version']})")
    return out


def outside_changes(c, agent, stamp):
    """(apply.py's version, the fields changed since it), when versions were written outside apply.py."""
    try:
        prev = c.beta.agents.retrieve(agent.id, version=int(stamp))
    except Exception as e:
        return None, [f"(couldn't read version {stamp}: {type(e).__name__})"]
    p, l = prev.model_dump(mode="json"), agent.model_dump(mode="json")
    out = [f for f in ("name", "description", "system", "tools", "skills", "mcp_servers", "multiagent") if p.get(f) != l.get(f)]
    out += [f"model.{k} {p['model'].get(k)!r} -> {l['model'].get(k)!r}"
            for k in sorted(set(p["model"]) | set(l["model"])) if p["model"].get(k) != l["model"].get(k)]
    pm, lm = ({k: v for k, v in (x.get("metadata") or {}).items() if k not in MANAGED_KEYS} for x in (p, l))
    out += [f"metadata.{k}" for k in sorted(set(pm) | set(lm)) if pm.get(k) != lm.get(k)]
    return prev, out


def owned(agent):
    """This checkout's ledger line for the agent in its project (created or adopted here), or None.

    Only the local, git-ignored ledger counts. A committed manifest under releases/ arrives in every clone, so it
    proves nothing about who may change the agent."""
    project = cma_admin.project_of(agent.resource_arn)
    if os.path.exists(cma_admin.LEDGER):
        with open(cma_admin.LEDGER) as f:
            for line in f:
                e = json.loads(line) if line.strip() else {}
                if e.get("type") == "agent" and e.get("id") == agent.id and e.get("project", "default") == project:
                    return e
    return None


def find_agent(c, name):
    matches = [a for a in c.beta.agents.list(limit=100) if a.name == name]
    if len(matches) > 1:
        # Creates aren't idempotent. Two agents with one name usually means a create was retried.
        raise SystemExit(f"{len(matches)} active agents are named {name}: {[a.id for a in matches]}. "
                         "Archive the extra ones, then run again.")
    return c.beta.agents.retrieve(matches[0].id) if matches else None


def runtime_info(runtime_arn):
    """The runtime's image URI, and its digest if the URI names one. For a tag, the digest the tag points to
    when this manifest is written: that is not proof of what the runtime pulled, because a tag can move."""
    if not runtime_arn:
        return None
    info = {"arn": runtime_arn}
    try:
        rt = boto3.client("bedrock-agentcore-control", region_name=cma_admin.REGION).get_agent_runtime(
            agentRuntimeId=runtime_arn.rsplit("/", 1)[1])
        uri = rt["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"]
        info.update(container_uri=uri, runtime_version=rt["agentRuntimeVersion"])
        path, _, digest = uri.split("/", 1)[1].partition("@")
        repo, _, tag = path.partition(":")
        if digest:  # repo@sha256:... or repo:tag@sha256:...: the runtime is deployed by digest
            info["image_digest"] = digest
            info["image_digest_source"] = "the runtime's container URI"
        else:
            image = boto3.client("ecr", region_name=cma_admin.REGION).describe_images(
                repositoryName=repo, imageIds=[{"imageTag": tag or "latest"}])["imageDetails"][0]
            info["tag_target_when_written"] = image["imageDigest"]
            info["tag_note"] = (f"the digest tag {tag or 'latest'!r} pointed to when this manifest was written. "
                                "Not verified as the image the runtime runs: deploy the runtime by digest to pin it.")
    except Exception as e:  # the caller policy doesn't grant these reads; the manifest says so
        info["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    return info


def skills_info(definition, runtime):
    out = []
    for entry in definition["skills"]:
        if entry["type"] == "sandbox_path":
            # The skill files live in the runtime image, so the image digest is what pins them.
            runtime = runtime or {}
            out.append({"entry": entry, "pinned_by": "the runtime image",
                        "image_digest": runtime.get("image_digest"),
                        "tag_target_when_written": runtime.get("tag_target_when_written")})
        elif entry["type"] == "s3_mount":
            bucket, _, prefix = entry["s3_uri"][5:].partition("/")
            try:
                lines = []
                for page in boto3.client("s3").get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
                    lines += [f"{o['Key']}\t{o['ETag']}\t{o['Size']}" for o in page.get("Contents", [])]
                out.append({"entry": entry, "pinned_by": "sha256 of the S3 listing (key, ETag, size)",
                            "objects": len(lines), "sha256": hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()})
            except Exception as e:
                out.append({"entry": entry, "error": f"{type(e).__name__}: {str(e)[:200]}"})
    return out


def git_source(path):
    def git(*args):
        r = subprocess.run(["git", *args], cwd=os.path.dirname(os.path.abspath(path)), capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    commit = git("rev-parse", "HEAD")
    return {"file": os.path.relpath(path, HERE), "file_sha256": hashlib.sha256(open(path, "rb").read()).hexdigest(),
            "git_commit": commit, "git_dirty": bool(git("status", "--porcelain", "--", os.path.abspath(path))) if commit else None}


def manifest_path(agent):
    """releases/<project>/<name>/<agent ID>-v<N>.json: the same name in dev and prod projects, or an agent
    created again after an archive, gets its own file."""
    return os.path.join(HERE, "releases", cma_admin.project_of(agent.resource_arn), agent.name,
                        f"{agent.id}-v{agent.version}.json")


def manifest_matches(path, agent, digest):
    """True if the manifest at path is this agent's, at this version, with this config."""
    try:
        with open(path) as f:
            m = json.load(f)
    except (OSError, ValueError):
        return False
    return (m.get("agent", {}).get("id") == agent.id and m["agent"].get("version") == agent.version
            and m["agent"].get("resource_arn") in (agent.resource_arn, cma_admin.redact(agent.resource_arn))
            and m.get("config_sha256") == digest)


def from_release(path):
    """(definition, source) from a manifest, checked against its hash. The role comes from SESSION_ROLE_ARN,
    because the manifest's copy may have its account ID redacted (the role isn't in the hash)."""
    with open(path) as f:
        release = json.load(f)
    definition = release["definition"]
    if config_hash(definition) != release["config_sha256"]:
        raise SystemExit(f"{path}: its definition doesn't match its config_sha256")
    role = os.environ.get("SESSION_ROLE_ARN")
    if not role:
        raise SystemExit("set SESSION_ROLE_ARN: the role isn't taken from the manifest")
    definition = {**definition, "execution_identity": {"type": "aws_role", "role_arn": role}}
    return definition, {**release["source"], "rolled_back_from": os.path.relpath(path, HERE)}


def write_manifest(agent, definition, digest, source, request_id, keep_account_ids=False):
    runtime = runtime_info(os.environ.get("RUNTIME_ARN"))
    caller = boto3.client("sts").get_caller_identity()["Arn"]
    manifest = {
        "agent": {"name": agent.name, "id": agent.id, "version": agent.version, "resource_arn": agent.resource_arn,
                  "project": cma_admin.project_of(agent.resource_arn)},
        "config_sha256": digest,
        "model": definition["model"],
        "role_arn": agent.execution_identity.role_arn,
        "role_note": "Not pinned by the version: a session pinned to this version runs as the agent's current role.",
        "runtime": runtime,
        "skills": skills_info(definition, runtime),
        "source": source,
        "client": {"anthropic": anthropic.__version__},
        "version_written_at": agent.updated_at.isoformat(),
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        # The role name only: an assumed role's session name is often a person's alias.
        "applied_by_role": caller.split("/")[1] if ":assumed-role/" in caller else caller.rsplit(":", 1)[1],
        "request_id": request_id,
        "definition": definition,
    }
    path = manifest_path(agent)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = json.dumps(manifest, indent=2) + "\n"
    with open(path, "w") as f:
        f.write(text if keep_account_ids else cma_admin.redact(text))
    return os.path.relpath(path, HERE)


def apply(definition, source, project=None, say=print, adopt=None, keep_account_ids=False):
    """Makes the agent match the definition. Returns (agent, what happened, manifest path or None)."""
    c = cma_admin.client(project)
    once = cma_admin.no_retries(c)
    digest = config_hash(definition)
    body = {k: v for k, v in definition.items() if k in FIELDS + ["multiagent"]}
    agent = find_agent(c, definition["name"])

    if agent is None:
        body["metadata"] = {**definition["metadata"], "config_sha256": digest, "applied_version": "1"}
        agent = once.beta.agents.create(**body, execution_identity=definition["execution_identity"])
        cma_admin.record_created("agent", agent, definition["name"])
        action = "created"
    else:
        record = owned(agent)
        if record is None and adopt != agent.id:
            raise SystemExit(f"{agent.name} is {agent.id}, which this checkout's created.jsonl has no line for in project "
                             f"{cma_admin.project_of(agent.resource_arn)}. "
                             f"It may be someone else's: left unchanged. To manage it anyway: --adopt {agent.id}. "
                             "Or give your agent another name.")
        if record is None:
            cma_admin.record_created("agent", agent, agent.name, adopted=True)
            say(f"{agent.name}: adopted {agent.id} (--adopt), recorded in {os.path.relpath(cma_admin.LEDGER)}")
        changed = drift(agent, definition, digest)
        stamp = (agent.metadata or {}).get("applied_version")
        prev = None
        if stamp not in (None, str(agent.version)):
            prev, outside = outside_changes(c, agent, stamp)
            say(f"{agent.name}: changed outside apply.py since its version {stamp}: {', '.join(outside) or 'nothing'}")
        if not changed:
            action = "unchanged"
        else:
            say(f"{agent.name}: live agent differs from the file in: {', '.join(changed)}")
            old = agent.version
            model = definition["model"]
            restore = prev is not None and isinstance(model, str) and prev.model.id == model
            if restore:
                # The file leaves effort and speed to the service, and an update that omits them keeps the live
                # values. Put back the ones apply.py's version had.
                pm, lm = prev.model.model_dump(mode="json"), agent.model.model_dump(mode="json")
                body["model"] = {"id": model, **{k: pm[k] for k in ("effort", "speed") if pm.get(k) != lm.get(k) and pm.get(k)}}
            stale = [k for k in (agent.metadata or {}) if k not in definition["metadata"] and k not in MANAGED_KEYS]
            body["metadata"] = {**definition["metadata"], **{k: None for k in stale},  # a patch: null deletes a key
                                "config_sha256": digest, "applied_version": str(old + 1)}
            if "multiagent" not in definition and agent.multiagent is not None:
                body["multiagent"] = None  # left out of the file means none
            # Sending the version we read makes the update fail if someone else changed the agent meanwhile.
            agent = once.beta.agents.update(agent.id, version=old, **body)
            action = "updated" if agent.version != old else "updated, no new version"
            left = drift(agent, definition, digest)
            if restore:
                left += [x for x in outside_changes(c, agent, stamp)[1] if x.startswith("model.")]
            if left:
                raise SystemExit(f"{agent.name}: still differs after the update to version {agent.version}: {', '.join(left)}")
    request_id = cma_admin.request_id()

    role = definition.get("execution_identity", {}).get("role_arn")
    if role and agent.execution_identity.role_arn != role:
        say(f"warning: the agent runs as {agent.execution_identity.role_arn}, the file names {role}. "
            "apply.py doesn't change roles: a role-only update makes no new version (see README).")

    wrote = None
    if action != "unchanged" or not manifest_matches(manifest_path(agent), agent, digest):
        wrote = write_manifest(agent, definition, digest, source, request_id, keep_account_ids)
    say(f"{agent.name}: {action}, {agent.id} version {agent.version}, config {digest[:12]}"
        + (f", wrote {wrote}" if wrote else "") + (f", request {request_id}" if action != "unchanged" else ""))
    return agent, action, wrote


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("definition", nargs="?", help="agents/<name>.json")
    parser.add_argument("--from-release", help="a releases/<project>/<name>/<agent ID>-v<N>.json manifest: apply its definition again")
    parser.add_argument("--project", help="Amazon Bedrock project ID or ARN (default: the default project)")
    parser.add_argument("--adopt", metavar="AGENT_ID",
                        help="manage this existing agent, which this checkout has no record of (it must be the agent "
                             "the definition's name resolves to)")
    parser.add_argument("--keep-account-ids", action="store_true",
                        help="write real account IDs into the manifest (default: 111122223333, for a public repo)")
    args = parser.parse_args()
    if bool(args.definition) == bool(args.from_release):
        parser.error("give either a definition file or --from-release")
    if args.from_release:
        definition, source = from_release(args.from_release)
    else:
        definition = load_definition(args.definition)
        source = git_source(args.definition)
    cma_admin.header(definition["model"])
    apply(definition, source, args.project, adopt=args.adopt, keep_account_ids=args.keep_account_ids)


if __name__ == "__main__":
    sys.exit(main())
