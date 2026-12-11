# Common

Code shared by every section.

## Get the tool runner

The samples run their tools with the tool runner that the Amazon Bedrock service team publishes in the
[user guide](https://docs.aws.amazon.com/bedrock/latest/userguide/samples/claude-managed-agents-tool-runner.zip).
This repository doesn't carry a copy. Download it once, from the repository root:

```bash
./common/get_tool_runner.sh
```

The script downloads the zip, checks each binary against the sha256 values in `bin/BUILD-INFO`, and unpacks the
bundle into `common/tool_runner/`. That folder is ignored by git. It holds the runner binaries (`bin/`), the account
stack `cma-account.yaml`, `cma-env.py`, `gateway.yaml` and the reference `image/Dockerfile`.

Run it again with `--force` to replace the folder with the current bundle.
