#!/usr/bin/env python3
"""MintGuard: a small agent that screens a free-mint announcement for
wallet-drainer red flags before you connect a wallet, instrumented with
Sentry Agent Tracing (manual gen_ai spans, sentry-sdk 3.x).

Two tool versions exist on purpose, so the traces can be compared:
  v1  naive tools: read_announcement dumps the whole post into history,
      parse_fee only understands English decimal points. On an Indonesian
      announcement ("biaya redeem 0,005 BNB") it raises, the agent retries
      once, then scores the mint without ever knowing the exit fee.
  v2  fixed tools: read_announcement returns a capped outline of the lines
      that matter, parse_fee understands Indonesian numbers (decimal comma,
      thousand dots). Same announcement, verdict becomes CAUTION because
      the redeem fee is finally visible.

Planner: if GEMINI_API_KEY is set, planner turns are real Gemini calls and
token usage comes from the API usageMetadata. Otherwise a deterministic
local planner runs and spans are honestly labelled
gen_ai.request.model=local-extractive-planner, gen_ai.usage.estimated=true
with ceil(chars/4) token estimates.

Tracing: set SENTRY_DSN to send traces to Sentry. Without a DSN, set
SENTRY_CAPTURE_FILE=path to capture envelopes to a local file instead
(used by the test suite to assert trace shape offline).
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.request

import sentry_sdk
from sentry_sdk import ai as sentry_ai
from sentry_sdk.transport import Transport

AGENT_NAME = "mintguard"
SYSTEM_PROMPT = (
    "You are MintGuard. Screen a free-mint announcement for wallet-drainer "
    "red flags. Use tools: read_announcement, parse_fee, score_risk. "
    "Never clear a mint if the redeem fee is unknown."
)


# ---------------------------------------------------------------- tools
def read_announcement(path: str, version: str) -> str:
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if version == "v1":
        return text  # naive: whole post enters conversation history
    keep = re.compile(
        r"(mint|fee|biaya|redeem|contract|kontrak|0x[0-9a-fA-F]{6,}|supply|"
        r"connect|wallet|approve|claim|gratis|free|deadline|tutup|gas|"
        r"liquidity|likuiditas|listing|jual|sell|whitelist|fcfs)",
        re.I,
    )
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and (ln.lstrip().startswith("#") or keep.search(ln))]
    return "\n".join(lines)[:1200]


def parse_fee(text: str, version: str) -> dict:
    """Extract the redeem/claim fee from announcement text."""
    m = re.search(r"(?:redeem|claim|biaya)[^\n]{0,40}?([0-9][0-9.,]*)\s*(BNB|ETH|SOL|USDT)",
                  text, re.I)
    if not m:
        raise ValueError("fee not found in announcement")
    raw, unit = m.group(1), m.group(2).upper()
    if version == "v1":
        # naive: English floats only; "0,005" blows up here
        value = float(raw)
    else:
        # Indonesian format: dots are thousand separators, comma is decimal
        value = float(raw.replace(".", "").replace(",", "."))
    return {"fee": value, "unit": unit, "raw": raw}


def score_risk(text: str, fee: dict | None) -> dict:
    flags = []
    low = text.lower()
    if "connect wallet" in low or "hubungkan wallet" in low:
        flags.append("asks to connect wallet on mint page")
    if "approve" in low:
        flags.append("mentions token approval")
    if not re.search(r"0x[0-9a-fA-F]{40}", text):
        flags.append("no full contract address published")
    if "liquidity" not in low and "likuiditas" not in low:
        flags.append("no liquidity / sell path mentioned")
    if fee is None:
        flags.append("redeem fee unknown")
    elif fee["fee"] > 0:
        flags.append(f"redeem fee is {fee['fee']} {fee['unit']} (mint is not free to exit)")
    verdict = "SAFE" if not flags else ("CAUTION" if len(flags) <= 3 else "AVOID")
    return {"verdict": verdict, "flags": flags, "fee": fee}


TOOLS = {"read_announcement": read_announcement, "parse_fee": parse_fee,
         "score_risk": score_risk}


# ---------------------------------------------------------------- planner
def est_tokens(s: str) -> int:
    return math.ceil(len(s) / 4)


class LocalPlanner:
    """Deterministic stand-in planner. Honest labelling in spans."""
    model = "local-extractive-planner"
    provider = "local"
    estimated = True

    def turn(self, history: list[str], step: int) -> tuple[str, int, int]:
        prompt = SYSTEM_PROMPT + "\n" + "\n".join(history)
        plans = [
            "CALL read_announcement",
            "CALL parse_fee",
            "CALL score_risk",
            "FINAL verdict from score_risk output",
        ]
        reply = plans[min(step, len(plans) - 1)]
        return reply, est_tokens(prompt), est_tokens(reply)


class GeminiPlanner:
    model = "gemini-2.5-flash"
    provider = "google"
    estimated = False

    def __init__(self, api_key: str):
        self.api_key = api_key

    def turn(self, history: list[str], step: int) -> tuple[str, int, int]:
        prompt = SYSTEM_PROMPT + "\n" + "\n".join(history) + (
            "\nReply with exactly one line: CALL read_announcement, "
            "CALL parse_fee, CALL score_risk, or FINAL.")
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
        req = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent",
            data=body, headers={"Content-Type": "application/json",
                                "x-goog-api-key": self.api_key})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.load(resp)
        usage = data.get("usageMetadata", {})
        reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        return (reply, usage.get("promptTokenCount", 0),
                usage.get("candidatesTokenCount", 0))


# ---------------------------------------------------------------- tracing
class FileTransport(Transport):
    def __init__(self, path: str):
        super().__init__()
        self.path = path

    def capture_envelope(self, envelope):
        with open(self.path, "ab") as f:
            envelope.serialize_into(f)
            f.write(b"\n")


def init_sentry(version: str) -> str:
    dsn = os.environ.get("SENTRY_DSN")
    capture = os.environ.get("SENTRY_CAPTURE_FILE")
    kwargs = dict(traces_sample_rate=1.0, release=f"mintguard@{version}",
                  environment="challenge-demo",
                  debug=bool(os.environ.get("SENTRY_DEBUG")))
    if dsn:
        sentry_sdk.init(dsn=dsn, **kwargs)
        return "sentry-cloud"
    if capture:
        # syntactically valid DSN so the SDK builds envelopes; transport
        # writes them to a file instead of the network
        sentry_sdk.init(dsn="https://public@o0.ingest.sentry.io/0",
                        transport=FileTransport(capture), **kwargs)
        return f"file:{capture}"
    sentry_sdk.init(dsn=None, **kwargs)
    return "disabled (set SENTRY_DSN or SENTRY_CAPTURE_FILE)"


def run(path: str, version: str, conversation_id: str) -> dict:
    sink = init_sentry(version)
    sentry_ai.set_conversation_id(conversation_id)
    planner = (GeminiPlanner(os.environ["GEMINI_API_KEY"])
               if os.environ.get("GEMINI_API_KEY") else LocalPlanner())

    history: list[str] = [f"Screen this mint announcement: {path}"]
    state: dict = {"text": None, "fee": None, "result": None}
    stats = {"model_calls": 0, "tool_calls": 0, "tool_errors": 0,
             "input_tokens": 0, "output_tokens": 0, "per_turn_input": []}
    started = time.perf_counter()

    def call_tool(name: str):
        stats["tool_calls"] += 1
        with sentry_sdk.start_span(
            name=f"execute_tool {name}",
            attributes={"sentry.op": "gen_ai.execute_tool",
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": name,
                        "gen_ai.agent.name": AGENT_NAME,
                        "gen_ai.conversation.id": conversation_id},
        ) as span:
            try:
                if name == "read_announcement":
                    out = read_announcement(path, version)
                    state["text"] = out
                elif name == "parse_fee":
                    out = parse_fee(state["text"], version)
                    state["fee"] = out
                elif name == "score_risk":
                    out = score_risk(state["text"], state["fee"])
                    state["result"] = out
                else:
                    raise ValueError(f"unknown tool {name}")
            except Exception as exc:
                stats["tool_errors"] += 1
                span.status = "error"
                span.set_attribute("error.type", type(exc).__name__)
                span.set_attribute("sentry.status.message", str(exc))
                sentry_sdk.capture_exception(exc)
                history.append(f"TOOL {name} ERROR {type(exc).__name__}: {exc}")
                return None
            span.set_attribute("gen_ai.tool.call.result", str(out)[:500])
            history.append(f"TOOL {name} RESULT: {out}")
            return out

    with sentry_sdk.start_span(
        name=f"invoke_agent {AGENT_NAME}", parent_span=None,
        attributes={"sentry.op": "gen_ai.invoke_agent",
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.agent.name": AGENT_NAME,
                    "gen_ai.conversation.id": conversation_id,
                    "mintguard.tools_version": version},
    ) as root:
        step = 0
        fee_attempts = 0
        while step < 8:
            with sentry_sdk.start_span(
                name=f"chat {planner.model}",
                attributes={"sentry.op": "gen_ai.chat",
                            "gen_ai.operation.name": "chat",
                            "gen_ai.provider.name": planner.provider,
                            "gen_ai.request.model": planner.model,
                            "gen_ai.agent.name": AGENT_NAME,
                            "gen_ai.conversation.id": conversation_id,
                            "gen_ai.usage.estimated": planner.estimated},
            ) as span:
                reply, in_tok, out_tok = planner.turn(history, step)
                span.set_attribute("gen_ai.usage.input_tokens", in_tok)
                span.set_attribute("gen_ai.usage.output_tokens", out_tok)
                span.set_attribute("gen_ai.usage.total_tokens", in_tok + out_tok)
                span.set_attribute("gen_ai.response.finish_reasons", json.dumps(["stop"]))
            stats["model_calls"] += 1
            stats["input_tokens"] += in_tok
            stats["output_tokens"] += out_tok
            stats["per_turn_input"].append(in_tok)
            history.append(f"PLANNER: {reply}")
            step += 1

            if reply.startswith("CALL "):
                name = reply.split()[1].strip()
                # local planner walks a fixed plan; after a parse_fee error
                # it retries once (that retry is the wasted model call the
                # trace exposes), then moves on to score_risk anyway
                if name == "parse_fee":
                    fee_attempts += 1
                call_tool(name)
                if isinstance(planner, LocalPlanner):
                    if name == "parse_fee" and state["fee"] is None and fee_attempts == 1:
                        # inject the retry turn into the fixed plan
                        with sentry_sdk.start_span(
                            name=f"chat {planner.model}",
                            attributes={"sentry.op": "gen_ai.chat",
                                        "gen_ai.operation.name": "chat",
                                        "gen_ai.provider.name": planner.provider,
                                        "gen_ai.request.model": planner.model,
                            "gen_ai.agent.name": AGENT_NAME,
                                        "gen_ai.conversation.id": conversation_id,
                                        "gen_ai.usage.estimated": True},
                        ) as span:
                            reply2, in2, out2 = planner.turn(history, 1)
                            span.set_attribute("gen_ai.usage.input_tokens", in2)
                            span.set_attribute("gen_ai.usage.output_tokens", out2)
                            span.set_attribute("gen_ai.usage.total_tokens", in2 + out2)
                        stats["model_calls"] += 1
                        stats["input_tokens"] += in2
                        stats["output_tokens"] += out2
                        stats["per_turn_input"].append(in2)
                        history.append(f"PLANNER (retry): {reply2}")
                        fee_attempts += 1
                        call_tool("parse_fee")
                continue
            break  # FINAL

        result = state["result"] or score_risk(state["text"] or "", state["fee"])
        root.set_attribute("mintguard.verdict", result["verdict"])
        root.set_attribute("mintguard.tool_errors", stats["tool_errors"])
        root.set_attribute("gen_ai.usage.input_tokens", stats["input_tokens"])
        root.set_attribute("gen_ai.usage.output_tokens", stats["output_tokens"])
        root.set_attribute("gen_ai.usage.total_tokens",
                           stats["input_tokens"] + stats["output_tokens"])

    sentry_sdk.flush(timeout=15)
    stats["total_tokens"] = stats["input_tokens"] + stats["output_tokens"]
    stats["latency_s"] = round(time.perf_counter() - started, 3)
    return {"version": version, "planner": planner.model,
            "tokens_estimated": planner.estimated, "trace_sink": sink,
            "conversation_id": conversation_id, "stats": stats,
            "result": result}


def main() -> int:
    ap = argparse.ArgumentParser(description="MintGuard agent")
    ap.add_argument("announcement", nargs="?", default="sample_announcement.txt")
    ap.add_argument("--version", choices=["v1", "v2"], default="v2")
    ap.add_argument("--conversation-id", default="mintguard-demo-20261227")
    args = ap.parse_args()
    out = run(args.announcement, args.version, args.conversation_id)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
