# 0.1 Your first agent

Create an agent with Claude Managed Agents for Amazon Bedrock and chat with it from your laptop. The agent's tools run in a container on your laptop, so the only thing you deploy is the session IAM role, caller IAM role, and tool runner IAM role. 

## Focus of this folder: 

| Code | What you learn | 
|---|---|
| [infrastructure](infra/) | The three IAM roles a Claude Managed Agents for Amazon Bedrock session needs (see [IAM](#iam)) | 
| [local_runner](local_runner.py) | Shared by every sample here: signs Claude Managed Agents for Amazon Bedrock calls as the caller role, and runs the session's tool runner in a local container | 
| [1.1 Hello agent](1_1_hello_agent/) | The core objects: agent, session, events and the tool runner | 
| [1.2 Native tools](1_2_native_tools/) | Claude Managed Agents for Amazon Bedrock's built-in tools, which run in the **tool runner**, and how to turn them on and off | 
| [1.3 Custom tools](1_3_custom_tools/) | A tool that runs in **your own code**: Claude pauses, your script answers, Claude continues | 
| [1.4 Approvals](1_4_approvals/) | A person allows or denies each bash call before it runs | 
| [1.5 Skills](1_5_skills/) | A folder of instructions and scripts that Claude finds and follows on its own | 

To run the samples, do [Get Started](#get-started).

## How it works 

![Architecture: your terminal creates an agent, Claude Managed Agents for Amazon Bedrock sends the tool call to the container, the container runs it locally and returns the result, and Claude replies](../../images/architecture_local.png)

Claude Managed Agents for Amazon Bedrock runs the agent loop in its sandbox: it holds the conversation and calls Claude. It doesn't run the tools. Each session has a **tool runner**, a small program that connects to Claude Managed Agents for Amazon Bedrock and runs internal and external tools. Here it runs in a container on your laptop. [Section 1](../../1_host_tool_runner/) runs it in AWS.

### How the code calls Claude Managed Agents for Amazon Bedrock

Every call uses the [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python). `anthropic.AnthropicBedrock` sends `client.beta.agents` and `client.beta.sessions` calls to `https://bedrock.<region>.amazonaws.com/anthropic` and signs them with SigV4. Give it role credentials; Claude Managed Agents for Amazon Bedrock doesn't accept IAM user credentials. The one Bedrock-only route, `POST /sessions/{id}/bedrock/attachment`, has no SDK method, so [`attachment()`](../../common/cma_helpers.py#L66) calls it with the client's `post()`. The SDK returns events as typed objects, so a handler reads `event.input`, not `event["input"]`.

## 1.1 Hello agent -- Learn about the `session`

[`hello.py`](1_1_hello_agent/hello.py) makes only four calls. The work behind them is in two helpers: [`local_runner.py`](local_runner.py), which handles this section's roles and the local container, and [`common/cma_helpers.py`](../../common/cma_helpers.py), the helpers on top of the SDK that every section shares.

- **A run lasts up to 1 hour.** The script assumes the caller and tool runner roles once, at start, and their credentials expire after 1 hour (the STS default).
- **The container sees only its workspace.** `workspace/<session id>/` on your disk is `/mnt/workspace` in the container, and the files stay after the session is deleted. The container runs as your user ID, so you can open or delete them freely. Its network is your laptop's, including your VPN.

| `hello.py` calls | Defined in | What it does | SDK calls |
|---|---|---|---|
| `cma_client()` | [`local_runner.py` L44](local_runner.py#L44) | Assumes the caller role and returns an `anthropic.AnthropicBedrock` client, which signs every request as it (SigV4) | none |
| `ensure_agent(client, name, **config)` | [`common/cma_helpers.py` L52](../../common/cma_helpers.py#L52) | Creates the **agent**: a saved configuration of model, system prompt, tools and session role (`execution_identity`). It hashes the configuration into the name, so a rerun with the same configuration reuses the agent and any change makes a new one | `client.beta.agents.list`, `.create` |
| `local_session(client, agent)` | [`local_runner.py` L112](local_runner.py#L112) | Creates a **session**, starts its tool runner, and on exit deletes both | `client.beta.sessions.create`, `attachment()`, `client.beta.sessions.delete` |
| `run_turn(client, sid, text)` | [`common/cma_helpers.py` L116](../../common/cma_helpers.py#L116) | Sends one message and prints the session's **events** until Claude is done | `client.beta.sessions.events.stream`, `.send` |


Within a session, all the conversation history are kept in agent state. 

1. **Create the session** ([L116](local_runner.py#L116)). The environment `<project ARN>/anthropic-self-hosted` tells Claude Managed Agents for Amazon Bedrock to run the agent loop and call Claude, but to send tool calls to a tool runner that you start.
2. **Get the activation** ([L120](local_runner.py#L120), [`attachment()`](../../common/cma_helpers.py#L66)). `POST /sessions/{id}/bedrock/attachment` returns the JSON the tool runner needs to join this session, including a one-time `attachment_token`.
3. **Start the tool runner** ([`start_runner`](local_runner.py#L58)). It assumes the tool runner role, narrowed to this one session ([L71](local_runner.py#L71)), and runs `cma-tool-runner self-hosted` in a container with `workspace/<session id>/` mounted as `/mnt/workspace` ([L81](local_runner.py#L81)). It writes the activation to the container's stdin ([L90](local_runner.py#L90)) and waits until the log says `connected to the relay` ([L100](local_runner.py#L100)). The tool runner dials **out** to Claude Managed Agents for Amazon Bedrock, so nothing connects in to your laptop.
4. **Hand the session to `hello.py`**, which runs its turns.
5. **Clean up** ([L123](local_runner.py#L123), [`delete_session()`](../../common/cma_helpers.py#L79)), even on an error or Ctrl-C. A running session can't be deleted, so it sends `user.interrupt` and tries again. Then it removes the container.




## 1.2 Native tools 

`{"type": "agent_toolset_20260401"}` gives the agent Claude Managed Agents for Amazon Bedrock's built-in tools. Claude decides which one to call, and the tool runner runs it in `/mnt/workspace`.

| Tool | What it does | Where it works |
|---|---|---|
| `bash` | Run a shell command | Bash command in `/mnt/workspace` in the tool runner docker container. |
| `read` | Read a file | `/mnt/workspace`, and the read-only folders in `capability` directories. |
| `write` | Create or overwrite a file | `/mnt/workspace` only |
| `edit` | Replace a string in a file | `/mnt/workspace` only |
| `glob` | Find files by pattern, such as `**/*.md` | `/mnt/workspace`, and `capability_directories`. Takes a relative pattern and a `path` to search under; absolute patterns are rejected |
| `grep` | Search file contents with a regex | `/mnt/workspace`, and `capability_directories` |

The workspace is the `/mnt/workspace` directory that `local_runner.py` sends when it asks for the activation ([L120](local_runner.py#L120)). `capability` directories is a list in the activation. It is empty for a self-hosted session, and `local_runner.py` adds its mounted folders to it (see [1.5](#15-skills)). A file tool that names a path outside these folders fails. 

`web_fetch` and `web_search` are part of the toolset but aren't offered on Bedrock in this preview. Naming them in `configs` returns a 400. For web search, add an AgentCore Gateway with the managed web search connector.

Turn tools on or off with `default_config` (applies to every tool) and `configs` (per-tool overrides). Both are fields of the toolset entry in the agent's `tools` list. In [`native_tools.py`](1_2_native_tools/native_tools.py), edit `ALL_TOOLS` ([L19](1_2_native_tools/native_tools.py#L19)) or `READ_ONLY` ([L20](1_2_native_tools/native_tools.py#L20)); the agent gets one of them at [L37](1_2_native_tools/native_tools.py#L37). `READ_ONLY` is:

```python
{"type": "agent_toolset_20260401",
 "default_config": {"enabled": False, "permission_policy": {"type": "always_allow"}},  # every tool off...
 "configs": [{"name": "read", "enabled": True},                                       # ...except these
             {"name": "glob", "enabled": True},
             {"name": "grep", "enabled": True}]}
```

Each tool also has a `permission_policy`: `always_allow` runs it straight away, and `always_ask` waits for your approval (see [1.4](#14-approvals)). The samples set `always_allow` explicitly.

**Expected:** the prompt asks for six steps, one per tool: write `notes/todo.md`, edit it, find `.md` files, search them, read the file, count its lines with bash. With all tools, Claude does all six and `notes/todo.md` says `call alice`. With `--read-only`, Claude can only look, and says it has no tool for writing, editing or bash.

## 1.3 Custom tools

A custom tool is defined as:
- a JSON schema (e.g. [`ORDER_TOOL`, L19](1_3_custom_tools/custom_tools.py#L19), and  
- a python function in your script ([`get_order_status`, L30](1_3_custom_tools/custom_tools.py#L30), passed to `run_turn` as `on_custom_tool` at [L46](1_3_custom_tools/custom_tools.py#L46)). 

When Claude picks the tool, the session pauses, **your script** runs the function, and Claude Managed Agents for Amazon Bedrock continues with the result. So it can call your own systems with your own credentials, and Claude Managed Agents for Amazon Bedrock never sees them. There is nothing to build or deploy.


## 1.4 Approvals

[`approvals.py`](1_4_approvals/approvals.py) keeps every built-in tool on `always_allow` except bash:

```python
"configs": [{"name": "bash", "permission_policy": {"type": "always_ask"}}]
```

1. Claude calls bash. The session goes idle with `requires_action` before the command runs, as in 1.3.
2. Your script answers with `user.tool_confirmation` and the call's `tool_use_id`: `"result": "allow"`, or `"result": "deny"` with a `deny_message`.
3. An allowed command runs in the tool runner. A denied one never reaches it, and Claude reads your `deny_message` as the reason. Say what you want instead, or Claude may try another way.

The session waits until every pending call has an answer. Send each `user.tool_confirmation` in its own `POST /sessions/{id}/events`; the API rejects more than one per request.

## 1.5 Skills

The skills in [`1_5_skills/skills/`](1_5_skills/skills/) are mounted read-only into the tool runner container at `/opt/skills`, and given to the agent with:
```python
SKILLS = [{"type": "sandbox_path", "path": "/opt/skills"}]  # on the agent: where to look, one subfolder per skill
MOUNTS = {os.path.join(HERE, "skills"): "/opt/skills"}      # on the container: mount 1_5_skills/skills/ there, read-only
```
See [`skills.py` L21–L22](1_5_skills/skills.py#L21-L22) for the example. `SKILLS` is set on the agent at [L31](1_5_skills/skills.py#L31), and `MOUNTS` is passed to `local_session` at [L33](1_5_skills/skills.py#L33).

A skill is a folder with a `SKILL.md` and anything it needs, such as a script and data. The sample's skill is [`1_5_skills/skills/order-report/`](1_5_skills/skills/order-report/).

> [!WARNING]
> **To verify.** The file tools work only in the workspace and `capability_directories` (see [1.2](#12-native-tools)). `local_runner.py` adds every mounted folder to that list ([L89](local_runner.py#L89)), so Claude can read `/opt/skills`. Only `sandbox_path` skills work in the preview, so the skill must be in the tool runner's file system: mounted here, or copied into the image on AgentCore Runtime (see [1.1.2](../../1_host_tool_runner/1_1_agentcore_runtime/1_1_2_custom_image/)). An agent can name up to 20 paths. A skill can only use what the container has. This one has bash, coreutils and Python.



## Get Started

### Prerequisites

| You need | Check |
|---|---|
| `uv` | `uv --version` |
| Docker, Finch or Podman, running. Set `CONTAINER_TOOL` in [`sample.env`](sample.env) if it isn't Docker. The tool runner has native builds for Apple silicon (arm64) and Intel (x86-64) | `docker info` |
| Authenticated to AWS account | `aws sts get-caller-identity` |
| Node.js 18 or later, for the CDK stack in [`infra/`](infra/). | `node --version` |
| The tool runner, downloaded once. The samples start it from `common/tool_runner/bin/` | From the repository root, run `./common/get_tool_runner.sh` |

### Step 1: Deploy the IAM roles

```bash
(cd infra && npm install && npx cdk deploy)   # review the IAM changes, then answer y
```
The stack outputs are `CallerRoleArn`, `SessionRoleArn` and `ToolRunnerRoleArn`.

### Step 2: Run the samples

```bash
uv run 1_1_hello_agent/hello.py "Run uname -m and pwd, then write hello to note.txt"
uv run 1_1_hello_agent/hello.py                        # interactive; empty line to quit
uv run 1_2_native_tools/native_tools.py                # all built-in tools
uv run 1_2_native_tools/native_tools.py --read-only    # only read, glob, grep
uv run 1_3_custom_tools/custom_tools.py
uv run 1_4_approvals/approvals.py                      # answer y/n; --auto to skip the prompt
uv run 1_5_skills/skills.py
```

Lines such as `span.model_request_start`, `agent.thinking`, `session.status_running`, `session.thread_status_idle` and `session.usage` also appear; they are left out above. The tool runner's own log is in `logs/<session id>.log`.

### Step 3: Clean up

```bash
uv run cleanup.py              # archive the cma-first-agent-* agents; remove leftover containers
(cd infra && npx cdk destroy) # delete the three roles
```

Run `cleanup.py` before `cdk destroy`, because it signs in as the caller role. `workspace/` and `logs/` stay on your disk; delete them when you no longer need them.
