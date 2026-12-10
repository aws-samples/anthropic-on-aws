"""Amazon Bedrock on-demand prices for Claude models, in USD per million tokens, and what a usage costs.

This file is the one source of prices for these examples. It imports nothing and other examples copy it as is.

Every row says where its numbers came from and when they were read. They are estimates: check them
against https://aws.amazon.com/bedrock/pricing/ or the AWS Price List API for your Region before you rely
on them, and update the row and its date when prices change. Your AWS bill is the authority; discounts,
private pricing and taxes are not here.

To read a row again (us-east-1 shown):
    aws pricing get-products --region us-east-1 --service-code AmazonBedrockFoundationModels \
      --filters Type=TERM_MATCH,Field=servicename,Value="Claude Sonnet 5.5 (Amazon Bedrock Edition)" \
                Type=TERM_MATCH,Field=regionCode,Value=us-east-1

`us.` model IDs are geographic cross-Region inference profiles, billed at the Price List's "Standard" rows.
`global.` model IDs are billed at the "Standard, Global" rows, 10% lower.
"""

_PRICE_LIST = "AWS Price List API, AmazonBedrockFoundationModels, us-east-1, effective 2026-11-01, read 2026-12-06"

# Per million tokens: input, output, 5-minute cache write, 1-hour cache write, cache read.
PRICES = {
    "us.anthropic.claude-opus-5-5": {
        "input": 4.40, "output": 22.00, "cache_write_5m": 5.50, "cache_write_1h": 8.80, "cache_read": 0.22,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_standard"},
    "global.anthropic.claude-opus-5-5": {
        "input": 4.00, "output": 20.00, "cache_write_5m": 5.00, "cache_write_1h": 8.00, "cache_read": 0.20,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_global_standard"},
    "us.anthropic.claude-sonnet-5-5": {
        "input": 2.20, "output": 11.00, "cache_write_5m": 2.75, "cache_write_1h": 4.40, "cache_read": 0.11,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_standard"},
    "global.anthropic.claude-sonnet-5-5": {
        "input": 2.00, "output": 10.00, "cache_write_5m": 2.50, "cache_write_1h": 4.00, "cache_read": 0.10,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_global_standard"},
    "us.anthropic.claude-haiku-5-5": {
        "input": 0.11, "output": 0.55, "cache_write_5m": 0.1375, "cache_write_1h": 0.22, "cache_read": 0.011,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_standard"},
    "global.anthropic.claude-haiku-5-5": {
        "input": 0.10, "output": 0.50, "cache_write_5m": 0.125, "cache_write_1h": 0.20, "cache_read": 0.01,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_global_standard"},
}

# Claude Haiku 5.5 charges more for a request whose prompt (input + cache reads + cache writes) is over
# 100,000 tokens. Sonnet 5.5 and Opus 5.5 have no such tier.
LONG_CONTEXT = {
    "us.anthropic.claude-haiku-5-5": {
        "above_prompt_tokens": 100_000,
        "input": 0.55, "output": 2.75, "cache_write_5m": 0.6875, "cache_write_1h": 1.10, "cache_read": 0.055,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_long_ctx_standard"},
    "global.anthropic.claude-haiku-5-5": {
        "above_prompt_tokens": 100_000,
        "input": 0.50, "output": 2.50, "cache_write_5m": 0.625, "cache_write_1h": 1.00, "cache_read": 0.05,
        "source": f"{_PRICE_LIST}, usage types USE1_*_tokens_long_ctx_global_standard"},
}


def _get(usage, name, default=0):
    """A usage field from an SDK object or a plain dict."""
    value = usage.get(name, default) if isinstance(usage, dict) else getattr(usage, name, default)
    return default if value is None else value


def rates(model, prompt_tokens=0):
    """The price row for a Bedrock model ID, such as us.anthropic.claude-sonnet-5-5."""
    if model not in PRICES:
        raise KeyError(f"no price for {model}; add a row to prices.py from the Amazon Bedrock pricing page")
    long = LONG_CONTEXT.get(model)
    return long if long and prompt_tokens > long["above_prompt_tokens"] else PRICES[model]


def request_cost(model, usage):
    """Estimated USD for one model request, from a span.model_request_end event's `model_usage`.

    That event gives cache writes as one number, so they are priced as 5-minute writes, the TTL CMA sessions
    used in our runs (a session's `usage` splits them by TTL; session_cost uses that split).
    """
    inp, out = _get(usage, "input_tokens"), _get(usage, "output_tokens")
    read, write = _get(usage, "cache_read_input_tokens"), _get(usage, "cache_creation_input_tokens")
    r = rates(model, inp + read + write)
    return (inp * r["input"] + out * r["output"] + write * r["cache_write_5m"] + read * r["cache_read"]) / 1e6


def session_cost(model, usage):
    """Estimated USD for a whole session, from its `usage` field.

    Haiku's long-context tier applies per request, which a session total can't show, so this uses the
    standard rates. Summing request_cost over the session's span events is exact for it.
    """
    cc = _get(usage, "cache_creation", {}) or {}
    r = rates(model)
    return (_get(usage, "input_tokens") * r["input"] + _get(usage, "output_tokens") * r["output"]
            + _get(cc, "ephemeral_5m_input_tokens") * r["cache_write_5m"]
            + _get(cc, "ephemeral_1h_input_tokens") * r["cache_write_1h"]
            + _get(usage, "cache_read_input_tokens") * r["cache_read"]) / 1e6


if __name__ == "__main__":
    for model, row in {**PRICES, **{f"{m} (prompt > 100k)": r for m, r in LONG_CONTEXT.items()}}.items():
        print(f"{model:44} in {row['input']:<6} out {row['output']:<6} write5m {row['cache_write_5m']:<7} "
              f"write1h {row['cache_write_1h']:<5} read {row['cache_read']:<6}  [{row['source']}]")
