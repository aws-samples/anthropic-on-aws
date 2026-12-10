"""Checks that this machine and AWS account are ready for the CMA on Bedrock examples.

    export AWS_PROFILE=<a profile that assumes a role>  AWS_REGION=us-east-1
    export SESSION_ROLE_ARN=<stack output SessionRoleArn>  RUNTIME_ARN=<stack output RuntimeArn>
    python3 check_setup.py                  # add --self-hosted to check the Docker path as well

Each check prints PASS, FAIL or SKIPPED with the reason, and the script exits 1 if any check fails.
It only reads and lists. With --self-hosted it also assumes SELF_HOSTED_ROLE_ARN once, with a session
policy that denies every action, to show that you may assume it.
"""
import argparse
import json
import os
import re
import subprocess
import time
from importlib.metadata import PackageNotFoundError, version

try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
except ImportError:
    raise SystemExit("FAIL     boto3 is not installed. Run: pip install -r requirements.txt")

MIN_SDK = (2, 16, 0)  # the first anthropic release that reaches Claude Managed Agents on Bedrock
DEFAULT_MODEL = "us.anthropic.claude-sonnet-5-5"
TAG = {"Key": "ManagedAgentsExecutionRole", "Value": "enabled"}
# "Supported Regions and endpoints" in the CMA on Bedrock user guide, read 2026-12-06.
REGIONS = {"us-east-1", "us-east-2", "us-west-2", "ca-central-1", "sa-east-1", "eu-central-1", "eu-west-1",
           "eu-west-2", "eu-north-1", "ap-south-1", "ap-northeast-2", "ap-southeast-1", "ap-southeast-2",
           "ap-northeast-1"}
DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"}
PASS, FAIL, SKIPPED = "PASS", "FAIL", "SKIPPED"
results = []


def run(name, check, *args):
    """Runs one check, prints its line, and returns (status, value). A check explains; it never crashes."""
    try:
        status, reason, *value = check(*args)
    except Exception as e:  # noqa: BLE001
        status, reason, value = FAIL, f"unexpected error: {type(e).__name__}: {e}", []
    results.append(status)
    print(f"{status:<8} {name:<14} {reason}", flush=True)
    return status, (value[0] if value else None)


def code(error):
    return error.response.get("Error", {}).get("Code", "")


def arn_field(arn, index):
    parts = (arn or "").split(":", 5)
    return parts[index] if len(parts) == 6 else ""


def check_settings(region, self_hosted):
    if not region:
        return FAIL, "no Region. Set AWS_REGION, for example: export AWS_REGION=us-east-1"
    if region not in REGIONS:
        return FAIL, f"{region} is not a Region that offers CMA on Bedrock (see Supported Regions and endpoints)"
    names = ["SESSION_ROLE_ARN"] + ([] if self_hosted else ["RUNTIME_ARN"])
    names += ["SELF_HOSTED_ROLE_ARN"] if self_hosted else []
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        return FAIL, f"not set: {', '.join(missing)}. They are outputs of the account stack (0_quickstart/account-setup/README.md)"
    not_arns = [n for n in names + ["RUNTIME_ARN"] if os.environ.get(n) and not os.environ[n].startswith("arn:")]
    if not_arns:  # describe-stacks prints "None" for an output the stack doesn't have
        return FAIL, f"not an ARN: {', '.join(f'{n}={os.environ[n]}' for n in not_arns)}"
    runtime = os.environ.get("RUNTIME_ARN")
    if runtime and arn_field(runtime, 3) != region:
        return FAIL, f"RUNTIME_ARN is in {arn_field(runtime, 3) or '?'}, but your Region is {region}. Use one Region"
    found = sorted({n for n in names + ["RUNTIME_ARN"] if os.environ.get(n)})
    return PASS, f"Region {region}; {', '.join(found)} set"


def check_credentials(region):
    try:
        ident = boto3.client("sts", region_name=region).get_caller_identity()
    except NoCredentialsError:
        return FAIL, "no AWS credentials found. Set AWS_PROFILE to a profile that assumes a role"
    except (ClientError, BotoCoreError) as e:
        return FAIL, f"STS refused the credentials: {e}"
    arn = ident["Arn"]
    if ":assumed-role/" in arn:
        return PASS, f"an assumed role ({arn.split('/')[1]})", ident["Account"]
    kind = "the root user's" if arn.endswith(":root") else "an IAM user's" if ":user/" in arn else "not role"
    return FAIL, (f"these are {kind} credentials. The API accepts only IAM role sessions and returns 403 "
                  "otherwise. Use a profile that assumes a role (IAM Identity Center, or role_arn)")


def check_sdk():
    try:
        found = version("anthropic")
    except PackageNotFoundError:
        return FAIL, "the anthropic package is not installed. Run: pip install -r requirements.txt"
    numbers = tuple(int(n) for n in re.findall(r"\d+", found)[:3])
    if numbers < MIN_SDK:
        return FAIL, (f"anthropic {found} is older than 2.16.0, the first release that reaches CMA on Bedrock. "
                      "Run: pip install -r requirements.txt")
    from anthropic import AnthropicBedrock  # noqa: F401  (fails here if the install is broken)
    return PASS, f"anthropic {found} (2.16.0 or later needed)", True


def check_session_role(region, account):
    arn = os.environ["SESSION_ROLE_ARN"]
    if arn_field(arn, 4) != account:
        return FAIL, ("SESSION_ROLE_ARN is in another account than your credentials. The session role's trust "
                      "policy lets only sessions in its own account assume it")
    name = arn.rsplit("/", 1)[-1]
    try:
        tags = boto3.client("iam", region_name=region).get_role(RoleName=name)["Role"].get("Tags", [])
    except ClientError as e:
        if code(e) in DENIED:
            return SKIPPED, (f"couldn't check: your role may not call iam:GetRole. Ask whoever deployed the stack "
                             f"to confirm that {name} has the tag ManagedAgentsExecutionRole=enabled")
        if code(e) == "NoSuchEntity":
            return FAIL, f"the role {name} does not exist in this account"
        raise
    if TAG in tags:
        return PASS, f"{name} has the tag ManagedAgentsExecutionRole=enabled"
    return FAIL, (f"{name} lacks the tag ManagedAgentsExecutionRole=enabled, so the service refuses its "
                  f"sessions. Add it: aws iam tag-role --role-name {name} "
                  "--tags Key=ManagedAgentsExecutionRole,Value=enabled")


def check_runtime(region):
    arn = os.environ.get("RUNTIME_ARN")
    if not arn:
        return SKIPPED, "RUNTIME_ARN is not set, so only --self-hosted runs will work"
    resource = arn_field(arn, 5).split("/")
    if len(resource) < 2 or resource[0] != "runtime":
        return FAIL, "RUNTIME_ARN is not an AgentCore Runtime ARN (arn:aws:bedrock-agentcore:...:runtime/<id>)"
    runtime_id = resource[1]
    try:
        runtime = boto3.client("bedrock-agentcore-control", region_name=region).get_agent_runtime(
            agentRuntimeId=runtime_id)
    except ClientError as e:
        if code(e) in DENIED:
            return SKIPPED, ("couldn't check: your role may not call bedrock-agentcore:GetAgentRuntime. Ask "
                             "whoever deployed the stack, or run first_agent.py, whose first turn uses the runtime")
        if code(e) == "ResourceNotFoundException":
            return FAIL, f"there is no runtime {runtime_id} in {region}"
        raise
    status = runtime["status"]
    if status == "READY":
        return PASS, f"{runtime_id} is READY"
    hint = ("wait a few minutes after the stack deploy, then run this again" if status in ("CREATING", "UPDATING")
            else runtime.get("failureReason") or "see the stack's events")
    return FAIL, f"{runtime_id} is {status}: {hint}"


def check_model(region, model):
    if model.startswith("arn:"):
        return FAIL, "an inference profile ARN is refused. Use its ID, such as us.anthropic.claude-sonnet-5-5"
    match = re.fullmatch(r"(?:([a-z]{2,6}(?:-[a-z]+)?)\.)?anthropic\.claude\S+", model)
    if not match:
        return FAIL, (f"{model} is not a Bedrock model ID. Claude model names such as claude-sonnet-5-5 are "
                      "refused. Use an ID such as us.anthropic.claude-sonnet-5-5")
    geography = match.group(1)
    if not geography:
        return FAIL, (f"{model} has no geography prefix, so CMA refuses it. Add the prefix your Region offers, "
                      "such as us., eu. or global.")
    try:
        boto3.client("bedrock", region_name=region).get_inference_profile(inferenceProfileIdentifier=model)
    except ClientError as e:
        if code(e) in DENIED:
            return PASS, (f"{model} has the geography prefix {geography}. (couldn't confirm that {region} "
                          "offers it: your role may not call bedrock:GetInferenceProfile)")
        if code(e) in ("ResourceNotFoundException", "ValidationException"):
            return FAIL, f"{region} has no inference profile {model}. Pick a model ID that this Region offers"
        raise
    return PASS, f"{model}: geography {geography}, offered in {region}"


def check_api(region):
    from anthropic import AnthropicBedrock, APIConnectionError, APIStatusError
    client = AnthropicBedrock(aws_region=region, max_retries=1)
    try:
        raw = client.beta.agents.with_raw_response.list(limit=1)
    except APIStatusError as e:
        hint = {401: "Bedrock API keys are refused. Sign with IAM role credentials",
                403: "your role lacks the ClaudeManagedAgentsCaller policy, or the credentials aren't a role",
                404: "the Region or base URL is wrong"}.get(e.status_code, "see the message")
        request_id = e.response.headers.get("x-amzn-requestid")
        return FAIL, f"GET /agents returned {e.status_code}: {hint} (request {request_id}). {str(e.message)[:160]}"
    except APIConnectionError as e:
        return FAIL, f"could not reach bedrock.{region}.amazonaws.com: {e}"
    raw.parse()
    return PASS, f"GET /agents answered {raw.status_code} (request {raw.headers.get('x-amzn-requestid')})"


def check_docker_image(image):
    try:
        done = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return FAIL, "docker is not on your PATH. --self-hosted runs the tool runner in Docker"
    if done.returncode:
        last = (done.stderr.strip().splitlines() or ["no output"])[-1]
        return FAIL, f"no local image {image} ({last}). Build it as in the self-hosted guide, or pass --image"
    return PASS, f"local image {image} exists"


def check_assume_runner_role(region):
    arn = os.environ["SELF_HOSTED_ROLE_ARN"]
    deny_all = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "*", "Resource": "*"}]}
    try:
        boto3.client("sts", region_name=region).assume_role(
            RoleArn=arn, RoleSessionName="cma-check-setup", DurationSeconds=900, Policy=json.dumps(deny_all))
    except ClientError as e:
        if code(e) in DENIED:
            return FAIL, (f"you may not sts:AssumeRole on {arn.rsplit('/', 1)[-1]}. first_agent.py --self-hosted "
                          "assumes it to start the runner, and the caller policy doesn't grant that")
        raise
    return PASS, f"you may assume {arn.rsplit('/', 1)[-1]} (checked with a deny-all session policy)"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=os.environ.get("CMA_MODEL", DEFAULT_MODEL),
                        help="model ID your agents use (default: $CMA_MODEL or %(default)s)")
    parser.add_argument("--self-hosted", action="store_true", help="also check the Docker tool runner path")
    parser.add_argument("--image", default="cma-tool-runner-local", help="tool runner image for --self-hosted")
    args = parser.parse_args()
    region = (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
              or boto3.session.Session().region_name)
    print(f"CMA on Bedrock readiness check, {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}\n")

    def skip(why):
        return lambda: (SKIPPED, why)

    run("settings", check_settings, region, args.self_hosted)
    account = run("credentials", check_credentials, region)[1] if region else None
    if not region:
        run("credentials", skip("needs a Region"))
    sdk = run("sdk", check_sdk)[0]
    if account and os.environ.get("SESSION_ROLE_ARN"):
        run("session role", check_session_role, region, account)
    else:
        run("session role", skip("needs working credentials and SESSION_ROLE_ARN"))
    if account:
        run("runtime", check_runtime, region)
        run("model", check_model, region, args.model)
    else:
        run("runtime", skip("needs working credentials"))
        run("model", skip("needs working credentials"))
    if account and sdk == PASS:
        run("api", check_api, region)
    else:
        run("api", skip("needs working credentials and anthropic 2.16.0 or later"))
    if args.self_hosted:
        run("docker image", check_docker_image, args.image)
        if account and os.environ.get("SELF_HOSTED_ROLE_ARN"):
            run("runner role", check_assume_runner_role, region)
        else:
            run("runner role", skip("needs working credentials and SELF_HOSTED_ROLE_ARN"))

    counts = {s: results.count(s) for s in (PASS, FAIL, SKIPPED)}
    print(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIPPED]} skipped")
    if counts[FAIL]:
        raise SystemExit(1)
    flags = " --self-hosted" if args.self_hosted else ""
    if args.self_hosted and args.image != "cma-tool-runner-local":
        flags += f" --image {args.image}"
    print(f"Ready. Next: python3 0_quickstart/first-agent/first_agent.py{flags}")


if __name__ == "__main__":
    main()
