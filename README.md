# MintGuard — screen free-mint announcements for wallet-drainer red flags

[![tests](https://github.com/Dhims97/mintguard-sentry-tracing/actions/workflows/tests.yml/badge.svg)](https://github.com/Dhims97/mintguard-sentry-tracing/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Free-mint posts are a common wallet-drainer lure: connect first, read the
contract later, discover the redeem fee last. MintGuard reads the
announcement before you connect anything and reports the red flags it
finds. It never connects a wallet and never asks for a seed phrase.

MintGuard screens a "free mint" announcement for wallet-drainer red flags
(connect-wallet asks, unpublished contract, no sell path, hidden redeem
fee) before you connect a wallet. It is a single Python file with a
hand-written tool loop (`read_announcement`, `parse_fee`, `score_risk`),
instrumented with Sentry Agent Tracing via manual `gen_ai` spans
(`sentry-sdk` 3.1.0).

Two tool versions ship on purpose so their traces can be compared:

- `v1` naive: `read_announcement` dumps the whole 6,941-character post
  into history; `parse_fee` only understands English decimal points and
  raises on the Indonesian `0,005 BNB`.
- `v2` fixed: outline extraction capped at 1,200 chars; Indonesian number
  parsing (decimal comma, thousand dots).

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# offline, capture trace envelopes to a file (what the tests assert on)
SENTRY_CAPTURE_FILE=results/capture-v1.bin .venv/bin/python agent.py --version v1
SENTRY_CAPTURE_FILE=results/capture-v2.bin .venv/bin/python agent.py --version v2

# real traces in Sentry (free Developer plan includes Agent Tracing)
SENTRY_DSN=<your project DSN> .venv/bin/python agent.py --version v1
SENTRY_DSN=<your project DSN> .venv/bin/python agent.py --version v2

# optional: real Gemini planner turns with API-reported token usage
GEMINI_API_KEY=<key> SENTRY_DSN=<dsn> .venv/bin/python agent.py --version v2
```

Without `GEMINI_API_KEY` a deterministic local planner runs; its spans are
labelled `gen_ai.request.model=local-extractive-planner` and
`gen_ai.usage.estimated=true`, token counts are `ceil(chars/4)` estimates.

## Measured result (local planner, `sample_announcement.txt`)

|  | v1 naive | v2 fixed |
| --- | ---: | ---: |
| Input tokens (est.) | 7,491 | 1,310 |
| Total tokens (est.) | 7,518 | 1,333 |
| Model calls | 5 | 4 |
| Tool calls | 4 | 3 |
| Tool errors | 2 | 0 |
| Redeem fee found | unknown | 0.005 BNB |

Input tokens −82.5%, total −82.3%, one fewer model call, zero tool errors.
Raw outputs: `results/run-v1.json`, `results/run-v2.json`,
`results/demo-transcript.txt`.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v   # 5 tests
```

The trace-shape tests run the real SDK against a file transport and assert
the emitted spans: v1 = 1 `gen_ai.invoke_agent`, 5 `gen_ai.chat`,
4 `gen_ai.execute_tool`, 2 error spans; v2 = 1 / 4 / 3 / 0.

## Contributing

New red-flag patterns and fee formats are welcome. See
[CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
