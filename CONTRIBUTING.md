# Contributing to MintGuard

Thanks for helping people avoid wallet drainers. Small, focused changes are
welcome.

## Good first contributions

- A new red-flag pattern from a real free-mint announcement (redact wallet
  addresses and personal data before sharing).
- A fee format the parser misses, with a failing test first.
- A clearer risk explanation in the report output.

## Before you open a pull request

1. Run the tests: `python3 -m unittest discover -s tests -v`
2. Keep the tool loop readable. MintGuard is one Python file on purpose.
3. Never commit a real Sentry DSN, API key, seed phrase, or private key.
4. Describe what changed and how you verified it.

## Reporting a missed drainer pattern

Open an issue with the announcement text (redacted), what MintGuard reported,
and what it should have reported. Do not connect a wallet to test a suspicious
mint.
