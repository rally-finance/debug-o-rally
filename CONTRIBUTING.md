# Contributing

Thanks for helping improve Debug-o-Rally.

## Development setup

Use Python 3.12 or newer, create a virtual environment, and install `requirements.txt`. Copy `.env.example` to `.env`, configure a local Linear webhook secret, and run:

```bash
python -m unittest discover -s tests -v
```

## Pull requests

- Keep the public implementation provider-neutral beyond its Linear webhook integration.
- Do not commit credentials, real incident payloads, run transcripts, internal paths, or private prompt templates.
- Add or update tests for behavior changes.
- Keep Codex execution read-only and avoid automatically approving external tools.
- Document new environment variables and security implications.

By contributing, you agree that your contribution is provided under the repository's MIT License.
