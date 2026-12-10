"""What AWS itself records about a session: model prices, CloudWatch token metrics, CloudTrail records,
and the tool runner's log. Each function returns plain dicts and never raises for a missing permission:
it returns {"error": ...} so the report can say which source it could not read."""
import json
import re
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from cma_trace import parse_time

METRICS = ("InputTokenCount", "OutputTokenCount", "CacheReadInputTokenCount", "CacheWriteInputTokenCount",
           "Invocations", "InvocationClientErrors", "InvocationServerErrors", "InvocationThrottles")


def _err(e):
    return {"error": f"{type(e).__name__}: {e}"}


def window(data, pad_minutes=1):
    """The session's time window, padded and rounded to whole minutes."""
    times = [e["processed_at"] for evs in data["events"].values() for e in evs] + [data["session"]["created_at"]]
    start = min(parse_time(t) for t in times).replace(second=0, microsecond=0) - timedelta(minutes=pad_minutes)
    end = max(parse_time(t) for t in times).replace(second=0, microsecond=0) + timedelta(minutes=pad_minutes + 1)
    return start, end


# ---------- prices (AWS Price List API) ----------

def price_name(model_id):
    """'us.anthropic.claude-sonnet-5-5' -> 'Claude Sonnet 5.5', the Price List API's model name."""
    m = re.fullmatch(r"(?:[a-z]+\.)?anthropic\.claude-([a-z]+)-(\d+)(?:-(\d))?", model_id or "")
    if not m:
        return None
    return f"Claude {m.group(1).title()} {m.group(2)}" + (f".{m.group(3)}" if m.group(3) else "")


def prices_for(models, region):
    """{model_id: USD per million tokens} for each model, from the AWS Price List API (on-demand, in REGION).
    A `global.` profile uses the global rates; other geography profiles use the standard rates. The
    long-context rates are not used."""
    pricing = boto3.client("pricing", region_name="us-east-1")  # the Price List API's own endpoint
    out = {}
    for model in models:
        name = price_name(model)
        if not name:
            continue
        tier = "global_standard" if model.startswith("global.") else "standard"
        try:
            rows = []
            for page in pricing.get_paginator("get_products").paginate(
                    ServiceCode="AmazonBedrockFoundationModels",
                    Filters=[{"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                             {"Type": "TERM_MATCH", "Field": "model", "Value": name}]):
                rows += [json.loads(r) for r in page["PriceList"]]
        except (ClientError, BotoCoreError) as e:
            return _err(e)
        rates = {}
        for r in rows:
            usage = re.search(r"_([a-z0-9_]+)-Units$", r["product"]["attributes"].get("usagetype", ""))
            dim = next(iter(next(iter(r["terms"]["OnDemand"].values()))["priceDimensions"].values()))
            if usage:
                rates[usage.group(1)] = float(dim["pricePerUnit"]["USD"])
        keys = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens",
                "cache_write_5m": "cache_write_tokens", "cache_write_1h": "cache_write_tokens_1h"}
        found = {k: rates.get(f"{v}_{tier}") for k, v in keys.items()}
        if None not in found.values():
            out[model] = found
    return out


# ---------- CloudWatch metrics ----------

def metrics(data, region):
    """Sum of each AWS/Bedrock token metric by model, for the session's project and time window.
    The metrics have no session dimension: anything else in the project in that window is counted too."""
    project = data["session"]["resource_arn"].split("project/")[1].split("/")[0]
    start, end = window(data, pad_minutes=0)  # the one-minute buckets that hold the session's events
    cw = boto3.client("cloudwatch", region_name=region)
    try:
        models = sorted({d["Value"] for m in cw.list_metrics(
            Namespace="AWS/Bedrock", MetricName="Invocations",
            Dimensions=[{"Name": "ProjectId", "Value": project}])["Metrics"]
            for d in m["Dimensions"] if d["Name"] == "ModelId"})
        queries, keys = [], {}
        for i, (model, metric) in enumerate((m, n) for m in models for n in METRICS):
            keys[f"q{i}"] = (model, metric)
            queries.append({"Id": f"q{i}", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": "AWS/Bedrock", "MetricName": metric,
                           "Dimensions": [{"Name": "ProjectId", "Value": project}, {"Name": "ModelId", "Value": model}]},
                "Period": 60, "Stat": "Sum"}})
        out = {}
        for i in range(0, len(queries), 500):
            res = cw.get_metric_data(MetricDataQueries=queries[i:i + 500], StartTime=start, EndTime=end)
            for r in res["MetricDataResults"]:
                model, metric = keys[r["Id"]]
                if r["Values"]:
                    out.setdefault(model, {})[metric] = int(sum(r["Values"]))
    except (ClientError, BotoCoreError) as e:
        return _err(e)
    return {"project": project, "start": start.isoformat(), "end": end.isoformat(), "by_model": out}


# ---------- CloudTrail ----------

def _lookup(ct, attribute, value, start, end):
    events, kwargs = [], {"LookupAttributes": [{"AttributeKey": attribute, "AttributeValue": value}],
                          "StartTime": start, "EndTime": end}
    while True:
        page = ct.lookup_events(**kwargs)
        events += [json.loads(e["CloudTrailEvent"]) for e in page["Events"]]
        if not page.get("NextToken"):
            return events
        kwargs["NextToken"] = page["NextToken"]
        time.sleep(0.5)  # LookupEvents allows 2 requests a second


def cloudtrail(data, region):
    """The session's records in CloudTrail Event history (management events only):
    model calls made as the session role, the service assuming that role, the tool runner's
    connection, and your own create and delete calls."""
    sid, arn = data["session"]["id"], data["session"]["resource_arn"]
    start, _ = window(data, pad_minutes=2)
    end = datetime.now(timezone.utc)
    ct = boto3.client("cloudtrail", region_name=region)
    try:
        # Model calls: the service assumes the session role with the session ID as the role session
        # name. Seen on every call in our runs, but not documented as stable.
        as_role = _lookup(ct, "Username", sid, start, end)
        time.sleep(0.5)
        assumed = _lookup(ct, "ResourceName", sid, start, end)
        api = []
        for name in ("CreateAnthropicSession", "CreateAnthropicSessionConnection", "UpdateAnthropicSession",
                     "ArchiveAnthropicSession", "DeleteAnthropicSession"):
            time.sleep(0.5)
            api += [e for e in _lookup(ct, "EventName", name, start, end)
                    if any(r.get("ARN") == arn for r in e.get("resources") or [])]
    except (ClientError, BotoCoreError) as e:
        return _err(e)
    # Each model call leaves two records: an AwsApiCall that names the inference profile and the
    # Region that served it, and an AwsServiceEvent that names only the foundation model.
    calls = [{"time": e["eventTime"], "event": e["eventName"], "model": e["requestParameters"]["modelId"],
              "served_in": (e.get("additionalEventData") or {}).get("inferenceRegion"), "event_id": e["eventID"]}
             for e in as_role if (e.get("requestParameters") or {}).get("modelId")]
    other = sorted({e["eventName"] for e in as_role if not (e.get("requestParameters") or {}).get("modelId")})
    who = lambda e: e["userIdentity"].get("arn", "").split(":", 5)[-1]  # noqa: E731
    return {
        "model_calls": sorted(calls, key=lambda c: c["time"]),
        "records_as_session_role": len(as_role), "other_event_names": other,
        "assume_role": [{"time": e["eventTime"], "by": (e["userIdentity"].get("invokedBy") or who(e)),
                         "role": (e.get("requestParameters") or {}).get("roleArn", "").split(":", 5)[-1]}
                        for e in assumed if e["eventName"] == "AssumeRole"],
        "api_calls": sorted([{"time": e["eventTime"], "event": e["eventName"], "by": who(e),
                              "request_id": e.get("requestID")} for e in api], key=lambda c: c["time"]),
    }


# ---------- tool runner log ----------

def runner_log(data, region):
    """The tool runner's log lines for this session, from the runtime's log group. On AgentCore each
    session has its own stream, `runtime-logs-<session id>`."""
    env = data["session"].get("environment_id") or ""
    if ":runtime/" not in env:
        return {"error": "self-hosted session: the tool runner logs to its own terminal, not to CloudWatch"}
    runtime = env.split(":runtime/")[1].split("/")[0]
    endpoint = env.split("/runtime-endpoint/")[1] if "/runtime-endpoint/" in env else "DEFAULT"
    group, stream = f"/aws/bedrock-agentcore/runtimes/{runtime}-{endpoint}", f"runtime-logs-{data['session']['id']}"
    logs = boto3.client("logs", region_name=region)
    lines, kwargs = [], {"logGroupName": group, "logStreamName": stream, "startFromHead": True}
    try:
        while True:
            page = logs.get_log_events(**kwargs)
            for e in page["events"]:
                try:
                    lines.append(json.loads(e["message"]))
                except ValueError:
                    lines.append({"timestamp": e["timestamp"], "fields": {"message": e["message"]}})
            if page["nextForwardToken"] == kwargs.get("nextToken"):
                break
            kwargs["nextToken"] = page["nextForwardToken"]
    except (ClientError, BotoCoreError) as e:
        return {**_err(e), "log_group": group, "log_stream": stream}
    return {"log_group": group, "log_stream": stream, "lines": lines}


def join_runner_log(tree, log):
    """Adds the time the tool runner started each tool call to its span. Returns how many matched."""
    started = {l["fields"].get("tool_use_id"): l["timestamp"] for l in log.get("lines", [])
               if l.get("fields", {}).get("message") == "running tool call"}
    matched = 0
    for s in tree:
        call = s["attributes"].get("gen_ai.tool.call.id")
        if call in started:
            matched += 1
            s["attributes"]["cma.runner.started_at"] = started[call]
            s["attributes"]["cma.runner.dispatch_ms"] = round(
                (parse_time(started[call]) - parse_time(s["start_time"])).total_seconds() * 1000, 1)
    return matched
