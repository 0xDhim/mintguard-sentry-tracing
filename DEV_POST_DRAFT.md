---
title: My agent screened a "free" mint without knowing the exit fee — Sentry traces showed why
published: false
tags: devchallenge, sentrychallenge
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

*Disclosure: AI tools helped build this agent and draft this post, which the challenge FAQ allows. Every number below comes from real runs of the linked code; where token counts are estimates rather than API-reported usage, I say so.*

## What I Built

Free mints are where wallets go to die. The announcement says "free", the page asks you to connect your wallet, the contract address is truncated, there is no sell path, and the redeem fee that makes exiting cost real money is buried in Indonesian boilerplate: **"Biaya redeem kupon: 0,005 BNB"**.

So I built **MintGuard**, a small agent that screens a free-mint announcement for drainer red flags before you connect anything. Single Python file, hand-written tool loop, three tools:

- `read_announcement(path)` — loads the announcement
- `parse_fee(text)` — extracts the redeem/claim fee
- `score_risk(text, fee)` — flags connect-wallet asks, unpublished contract, missing liquidity/sell path, unknown or non-zero exit fee, and emits SAFE / CAUTION / AVOID

Planner turns run on Gemini (`gemini-2.5-flash`) when `GEMINI_API_KEY` is set, with token usage from the API's `usageMetadata`. Offline, a deterministic local planner runs instead; its spans are honestly labelled `gen_ai.request.model = local-extractive-planner` and `gen_ai.usage.estimated = true`. The runs dissected below are the offline ones, so token counts are `ceil(chars/4)` estimates. The shape of the waste, which is the story, is identical either way.

The test announcement is synthetic but shaped like the real ones I see every week: 6,941 characters, mostly terms-and-conditions and FAQ boilerplate, with the four lines that matter (connect wallet, truncated contract `0x1234...abcd`, redeem fee `0,005 BNB`, no liquidity mention) scattered at the top.

## Demo

Working link (code + run instructions): [DEMO LINK — GitHub repo URL after push]
Clone it, set `SENTRY_DSN` to your own Sentry project DSN, and run the v1/v2 commands in the README to reproduce both traces. Terminal transcript of both runs is in `results/demo-transcript.txt`.

## Code

[CODE LINK — same GitHub repo] (`agent.py` is a single file; instrumentation below)

## How I Traced My Agent with Sentry

One environment variable and the Python SDK (`sentry-sdk` 3.1.0), free Developer plan, 100% sampling for this controlled experiment:

```python
import os, sentry_sdk
from sentry_sdk import ai as sentry_ai

sentry_sdk.init(
    dsn=os.environ["SENTRY_DSN"],
    traces_sample_rate=1.0,
    release="mintguard@v2",          # one release per tool version
    environment="challenge-demo",
)
sentry_ai.set_conversation_id(conversation_id)
```

The loop is hand-written, so I instrument manually with the GenAI span conventions. One agent run is one trace tree:

| Span | `sentry.op` | What it carries |
| --- | --- | --- |
| `invoke_agent mintguard` | `gen_ai.invoke_agent` | tools version, verdict, tool-error count, total tokens |
| `chat <model>` (one per planner turn) | `gen_ai.chat` | provider, model, conversation id, `gen_ai.usage.input/output/total_tokens`, finish reason |
| `execute_tool <name>` (one per tool call) | `gen_ai.execute_tool` | tool name, result (truncated), and on failure `status=error` + `error.type` |

```python
with sentry_sdk.start_span(
    name=f"execute_tool {name}",
    attributes={"sentry.op": "gen_ai.execute_tool",
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": name,
                "gen_ai.conversation.id": conversation_id},
) as span:
    try:
        out = run_tool(name)
    except Exception as exc:
        span.status = "error"
        span.set_attribute("error.type", type(exc).__name__)
        sentry_sdk.capture_exception(exc)
        raise
    span.set_attribute("gen_ai.tool.call.result", str(out)[:500])
```

Two details mattered. Each `gen_ai.chat` span closes before the next tool span starts, so model latency never absorbs tool time. And a failed tool is data, not a crash: the exception is captured, the span stays red, and the agent gets a retry turn — which, as the traces showed, is where the money leaks.

Offline, the same envelopes can be captured to a file with a custom transport (`SENTRY_CAPTURE_FILE`), and the test suite asserts the trace shape against the real SDK: v1 emits 1 `gen_ai.invoke_agent`, 5 `gen_ai.chat`, 4 `gen_ai.execute_tool` with 2 error spans; v2 emits 1 / 4 / 3 with 0 errors. That test is what let me trust the dashboard before I opened it.

## What the Traces Showed

### 1. How the agent performs

Same announcement, same verdict (AVOID), two versions of the tools:

|  | v1 (naive) | v2 (fixed) |
| --- | ---: | ---: |
| Input tokens (est.) | 7,491 | 1,310 |
| Total tokens (est.) | 7,518 | 1,333 |
| Model calls | 5 | 4 |
| Tool calls | 3 + 1 retry | 3 |
| Tool errors | 2 | 0 |
| Redeem fee | unknown | 0.005 BNB |

The per-turn `gen_ai.chat` input tokens tell the real story. In v1 they go **60 → 1,811 → 1,836 → 1,863 → 1,921**: after the first tool call, every planner turn re-sends almost the entire 6,941-character announcement, because `read_announcement` dumped the whole post, boilerplate and all, into history and nothing ever took it out. The agent was not reasoning more; it was re-reading the same terms and conditions four times. In v2 the same turns are **60 → 376 → 399 → 475**. At any per-token price, v1 pays about **5.7× the input cost** of v2 for the identical verdict.

### 2. What went wrong

Two bugs, both invisible in stdout (v1 printed a confident AVOID) and both obvious in the trace:

1. **Wasted tokens.** The `chat` spans balloon right after `execute_tool read_announcement`. One tool result was roughly 90% of every subsequent prompt.
2. **A broken tool call that could never succeed on retry.** `execute_tool parse_fee` is a red span, twice: `ValueError: could not convert string to float: '0,005'`. My parser only knew English decimal points, and Indonesian writes decimals with a comma and thousands with dots (`0,005 BNB`, `Rp1.000.000`). The failure cost a whole extra model call: the agent burned a fifth `chat` turn retrying a parse that was guaranteed to fail again, then scored the mint **without ever knowing the exit fee** — for a screening agent, the single most dangerous field to guess. A "free" mint whose redeem fee you cannot read is exactly how a wallet gets drained slowly.

### 3. How I fixed it

- `read_announcement` (v2) returns an outline: headings plus lines matching mint/fee/contract/wallet/liquidity patterns, capped at 1,200 characters. The boilerplate never enters history.
- `parse_fee` (v2) understands Indonesian numbers: dots are thousand separators, comma is the decimal mark. `0,005` parses to `0.005`.
- The error path stayed: if a tool still fails, the span goes red, the exception is captured, and the retry is visible as its own `chat` span instead of hiding inside one slow call.

Result: **input tokens −82.5%, total tokens −82.3%, one fewer model call, zero tool errors**, and the fee finally visible in the verdict: "redeem fee is 0.005 BNB (mint is not free to exit)". The fix was about 15 lines; finding it took one look at the trace waterfall, because the waste had a shape: a staircase of identical fat `chat` spans after one tool call.

## Traces and Screenshots

[SCREENSHOT 1 — Sentry Dashboards → AI Agents overview after v1+v2 runs: agent runs, tool calls, error count]
[SCREENSHOT 2 — trace waterfall v1: invoke_agent → chat ×5, execute_tool parse_fee red ×2]
[SCREENSHOT 3 — Conversations view, conversation mintguard-demo-20261227, v1 vs v2 side by side]

Runs sent to my Sentry project on 27 Dec 2026 under conversation `mintguard-demo-20261227`, releases `mintguard@v1` and `mintguard@v2`, so the before/after is separable by release in every view.

## Bonus

- **Broken tool calls:** the `parse_fee` decimal-comma failure, found via the red `gen_ai.execute_tool` spans, not via logs; stdout said AVOID either way.
- **Wasted tokens:** the re-sent announcement was the bulk of v1's token spend; the `gen_ai.usage.input_tokens` attribute per `chat` span made the staircase undeniable.
- **Conversations:** both runs share conversation id `mintguard-demo-20261227`, so the v1/v2 comparison sits in one Conversations thread.
- **Honest limit:** the dissected runs used the local planner with estimated tokens. With `GEMINI_API_KEY` set, the same spans carry API-reported usage; the tool-side waste ratio is a property of what enters history, not of the model, but the absolute numbers will move.
