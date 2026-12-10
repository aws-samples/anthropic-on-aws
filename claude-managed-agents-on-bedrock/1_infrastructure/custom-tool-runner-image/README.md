# Custom tool runner image: python3, pandas and git

The tool runner image you build from the bundle has bash and Debian basics only: no `python3`, `git` or data libraries.
This example adds `python3`, a venv with pandas and `git`, keeps the image's CA bundle intact, and runs a data task on
the result. Its `Dockerfile` builds on your bundle image and doesn't copy the bundle's own (AWS Intellectual Property License).

## Prerequisites

- The [account setup](../../0_quickstart/account-setup/README.md): `AWS_PROFILE` for an IAM role, `AWS_REGION` and
  `SESSION_ROLE_ARN`. Self-hosted also needs `CreateSelfHostedRole=true`, `SELF_HOSTED_ROLE_ARN` and `sts:AssumeRole`
  on it. AgentCore needs `RUNTIME_ARN`.
- Docker and the bundle's tool runner image, passed as `BASE`: `cma-tool-runner` from the account setup's
  [Step 3](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-account-setup.html#claude-managed-agents-bedrock-account-setup-step-3-create-the-repository-and-push-the-image),
  or `cma-tool-runner-local` from the self-hosted guide's
  [Build the image](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-self-hosted.html#claude-managed-agents-bedrock-self-hosted-build-the-image).
- One arm64 build (Apple silicon, ARM64 Linux) serves both environments. On x86-64, self-hosted runs need an x86-64
  base. AgentCore is ARM64 only: `docker buildx build --platform linux/arm64 --load` runs `apt-get` and `pip` under
  QEMU emulation, which Docker Desktop includes.
- `pip install -r requirements.txt` (`anthropic[bedrock]==2.17.0`, which brings boto3).

## Run

```bash
docker build --build-arg BASE=cma-tool-runner -t cma-tool-runner-python .
./check_image.sh cma-tool-runner-python cma-tool-runner      # no AWS calls; reaches github.com and pypi.org; exits 1 on a FAIL
python3 run.py --self-hosted --image cma-tool-runner-python  # tools in Docker on this machine; exits 0 if all five checks pass
python3 run.py --self-hosted --image cma-tool-runner         # optional: the same task on the stock image
```

For AgentCore Runtime, push the image under a tag of its own and redeploy the account stack with that `ImageUri`
([Set it up with CloudFormation](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-account-setup.html#claude-managed-agents-bedrock-account-setup-set-it-up-with-cloudformation)),
from the bundle's folder (it holds `cma-account.yaml`):

```bash
STACK=claude-managed-agents          # your account stack's name
output() { aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
# 1. Push under a tag of its own. The script stops if the tag exists, and prints the tag, digest and ImageUri.
/path/to/custom-tool-runner-image/push_image.sh cma-tool-runner-python "$STACK"
IMAGE_URI=<the ImageUri it printed>
# 2. Make a change set. Pass every parameter at its current value, and the stack's tags: what you omit resets.
aws cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0].[Parameters,Tags]'
aws cloudformation deploy --stack-name "$STACK" --template-file cma-account.yaml \
  --capabilities CAPABILITY_NAMED_IAM --no-execute-changeset --tags <each stack tag as Key=Value> \
  --parameter-overrides ImageUri="$IMAGE_URI" <every other parameter as Name=its current value>
# 3. Review it: one row, Modify on Runtime, Replacement False. Anything else: delete the change set and stop.
aws cloudformation describe-change-set --stack-name "$STACK" --change-set-name <the ARN it printed> \
  --query 'Changes[].ResourceChange.[Action,LogicalResourceId,ResourceType,Replacement]' --output table
# 4. Run it and wait (about 3 minutes here), then run the task.
aws cloudformation execute-change-set --stack-name "$STACK" --change-set-name <the ARN it printed>
aws cloudformation wait stack-update-complete --stack-name "$STACK"
export RUNTIME_ARN=$(output RuntimeArn)
cd /path/to/custom-tool-runner-image && python3 run.py
```

Copy the values from the `describe-stacks` output, and use the `cma-account.yaml` the stack runs (`aws cloudformation get-template`
shows it). An omitted parameter returns to its template default, which can rename the session role and the runtime or
remove `CmaSelfHostedToolRunnerRole`, and without `--tags` our change set removed the stack's tag from all six
resources. To roll back, repeat steps 2 to 4 with the old tag (`ImageUri=$(output RepositoryUri):v1`).

## Expected output

```text
$ ./check_image.sh cma-tool-runner-python cma-tool-runner
image sha256:fe3525... arm64, 610MB (base 163MB)
CA bundle sha256: base 65618e54eb6b171c..., image 65618e54eb6b171c...
PASS CA bundle unchanged from the base
$ python3 run.py --self-hosted --image cma-tool-runner-python
   6.3s  tool result Python 3.11.2 pandas 3.1.2 git version 2.39.5
PASS the answer matches: got ANSWER region=west revenue=12149.65 customers=91; want west 12149.65 91
$ python3 run.py --self-hosted --image cma-tool-runner      # the stock image
   6.2s  tool result (error) exit status 127 /bin/bash: line 2: python3: command not found
  11.5s  session idle (end_turn)
FAIL the answer matches: got no ANSWER line; want west 12149.65 91
```

Run on 2026-12-07 in us-east-1 with `us.anthropic.claude-sonnet-5-5` and `anthropic[bedrock]==2.17.0`. The stock
image's turn still ended with `end_turn`, so a clean stop reason doesn't mean the task worked. On AgentCore Runtime the
first session after the update got the new image, and its first tool call took 20.8 s (self-hosted: 0.6 s).

## Cost

Model tokens at the Sonnet 5.5 `us.` prices in [prices.py](../../4_manage_and_operate/cost-control/prices.py): $0.024 for
the self-hosted run, $0.025 and $0.017 on the runtime, $0.015 on the stock image. ECR storage for the new tag is 137 MB
compressed (base: 36 MB). AgentCore's vCPU-hour and GB-hour rates don't change.

## Clean up

- `run.py` deletes its session in `finally` and stops the runner's container. It can't delete the agent
  `cma-examples-custom-tool-runner-image`. Archive it: `client.beta.agents.archive(<agent id>)`. Local image:
  `docker rmi cma-tool-runner-python`.
- ECR image: `./delete_image.sh <tag> <digest> "$STACK"`, with what `push_image.sh` printed. It removes that tag only,
  and stops if the tag moved or the stack's runtime runs the tag or the image. A push that moves the tag in the second
  before the untag still loses it (the script then exits 1); `imageTagMutability` `IMMUTABLE` on the repository rules
  that out. ECR deletes an image with its last tag ([BatchDeleteImage](https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_BatchDeleteImage.html)).

## How it works

- `FROM ${BASE}` keeps the bundle's tool runner binary, entrypoint, user (65534) and CA bundle. The `Dockerfile` adds
  `python3`, `python3-venv` and `git` with `--no-install-recommends`, and a venv in `/opt/venv` (from
  `image-requirements.txt`) first on `PATH`, because Debian's `python3` is externally managed and `pip` can't install into it.
- The CA trap (observed 2026-12-07 on the bundle's `bookworm-20261104-slim` base): `python3-venv` pulls in Debian's
  `ca-certificates` (through `python3-pip-whl`), which replaces the
  bundle's `/etc/ssl/certs/ca-certificates.crt` and adds 296 links to Debian's roots (the stock image has 135
  certificates and 0 links). After each `apt-get` line, `RUN find /etc/ssl/certs -type l -delete` and
  `COPY --from=base` restore the base's bundle. `check_image.sh` proves it.
- The data: Bedrock has no files API and the stack's runtime has no S3 bucket, so the message carries `make_sales.py`
  (29 lines, fixed seed) instead of `sales.csv`. The agent runs it and compares its file's sha256 with the one
  `run.py` computed from `sales.csv`. For your own data, mount a folder into the self-hosted container and name it in
  a `sandbox_path` resource, as in [migrate-from-claude-platform](../../0_quickstart/migrate-from-claude-platform/), or
  on AgentCore Runtime use [S3 folders and files](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-managed-agents-bedrock-s3-folders-and-files.html)
  (`s3_object`, `s3_mount`; they need the stack's `S3Bucket`).
- The runtime's image lives in the stack, not in the agent. Record the tag and digest with each release.

## Limits

- Not run: a session already running when the runtime's image changes; start times beyond the two runtime runs; an
  x86-64 build; a caller with only the `ClaudeManagedAgentsCaller` policy (these runs used an administrator role).
- `run.py` calls the attachment route with `client.post(..., options={"qualifiers": ...})`, which depends on SDK internals.
