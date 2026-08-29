# Debug-o-Rally

Debug-o-Rally is a local, configurable incident-investigation runner for Linear and Codex. A signed Linear webhook starts a read-only Codex investigation when an issue has the `debug:auto` label, stores the transcript locally, and optionally posts the final diagnosis back to Linear.

The project is sponsored by Rally Europe B.V., but it is not tied to Rally's application stack. Operators provide their own target repository, prompt template, and optional MCP server requirements.

### Why this exists

The webhook-to-agent loop is not new — Linear can already assign issues to hosted agents like Codex, Cursor, and Devin. Debug-o-Rally exists for teams that want that first-pass triage initiated from their own environment and under their own configuration: it runs on the operator's machine, keeps Codex's local filesystem access read-only, and posts only the final diagnosis back to Linear. Repository access, runtime artifacts, and MCP credentials remain under the operator's control; prompts and any context supplied to Codex are processed according to the operator's OpenAI account and data controls. The project is small enough to audit in full, records the verbatim prompt sent to Codex, and scopes investigations to the local repository and MCP servers the operator has already configured.

## Security model

Debug-o-Rally is designed to run on an operator's machine and binds to `127.0.0.1`. The `/runs` endpoints have no application-level authentication and must not be exposed directly to the internet.

Incoming webhook bodies must carry a valid Linear HMAC signature and a timestamp no more than 60 seconds old by default. Issue titles and descriptions are treated as untrusted evidence. Codex uses a read-only filesystem sandbox, but operators remain responsible for ensuring configured MCP servers are also safe for unattended, read-only use.

Run transcripts can contain sensitive issue text, source paths, logs, and tool output. They are stored under `runs/` and ignored by Git.

See [SECURITY.md](SECURITY.md) for the complete security boundary.

## Requirements

- Python 3.12 or newer
- Codex CLI, installed and authenticated
- Hookdeck CLI, installed and authenticated, for local webhook forwarding
- A Linear webhook signing secret
- A Linear API key if final diagnoses should be posted as comments

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Configure `.env`:

```dotenv
LINEAR_API_KEY=
LINEAR_WEBHOOK_SECRET=your_webhook_signing_secret
LINEAR_TIMESTAMP_TOLERANCE_SECONDS=60
MAX_WEBHOOK_BODY_BYTES=1048576
CODEX_TIMEOUT_SECONDS=600
MCP_PREFLIGHT_TIMEOUT_SECONDS=60
CODEX_REQUIRED_MCP_SERVERS=
OUTPUT_DIR=./runs
TARGET_REPO_DIR=.
PROMPT_TEMPLATE_PATH=./prompt.example.md
PORT=8787
```

`LINEAR_WEBHOOK_SECRET` is required. The service refuses to start without it or without a readable, valid prompt template. `LINEAR_API_KEY` is optional; when omitted, investigations run and save locally without posting a Linear comment.

`CODEX_REQUIRED_MCP_SERVERS` is an optional comma-separated list. When configured, Debug-o-Rally asks Codex to verify those servers with lightweight read-only operations before investigating. It does not enable or approve MCP servers; it respects the operator's Codex configuration.

## Run locally

The one-command launcher creates the virtual environment when necessary, installs changed dependencies, starts the app on loopback, starts Hookdeck, and opens the local run monitor:

```bash
./run.sh
```

Manual startup:

```bash
source .venv/bin/activate
uvicorn app:app --host 127.0.0.1 --port 8787 --reload
```

Health check:

```bash
curl http://127.0.0.1:8787/healthz
```

## Configure Linear and Hookdeck

Start local forwarding:

```bash
hookdeck listen 8787 linear --path /linear-webhook
```

Create a Linear issue-event webhook using the public Hookdeck source URL. Copy the signing secret from Linear into `LINEAR_WEBHOOK_SECRET`. Signature verification cannot be disabled.

The service ignores non-issue events and issues without a `debug:auto` label. It deduplicates repeated `Linear-Delivery` IDs and starts at most one investigation for each Linear issue.

## Send the sample webhook

With the app running, send a freshly timestamped and correctly signed copy of the sample payload:

```bash
python scripts/send_sample_webhook.py
```

The helper loads `.env`, refreshes `webhookTimestamp`, signs the exact JSON bytes, and posts them to the local endpoint. Override the defaults with `--url` or `--payload`.

A successful request returns quickly:

```json
{"ok":true,"started":true,"issue":"INC-123","run_id":"...","output_path":"runs/INC-123-...md"}
```

## Observe runs

List recent in-memory runs:

```bash
curl http://127.0.0.1:8787/runs
```

Inspect one run, including recent stdout and stderr tails:

```bash
curl http://127.0.0.1:8787/runs/<run_id>
```

Statuses are `queued`, `running`, `succeeded`, `failed`, `timed_out`, or `interrupted`. Run metadata is persisted to `runs/index.json` so issue and delivery idempotency survives restarts.

The Markdown run file records the exact rendered prompt, its SHA256, lifecycle events, Codex output, and the final response. Linear comments contain only the final diagnosis or a short failure status, never the full transcript.

## Customize the investigation prompt

Copy `prompt.example.md` to an ignored or otherwise private location and set `PROMPT_TEMPLATE_PATH` to it. Relative paths resolve from the Debug-o-Rally repository directory.

Templates use Python `string.Template` placeholders:

- `${TARGET_REPO_DIR}`
- `${ISSUE_ID}`
- `${ISSUE_IDENTIFIER}`
- `${ISSUE_TITLE}`
- `${ISSUE_DESCRIPTION}`
- `${ISSUE_PRIORITY}`
- `${ISSUE_LABELS}`
- `${ISSUE_URL}`

Use `$$` for a literal dollar sign. Unknown or malformed placeholders cause startup or rendering to fail clearly. Template files are data only and cannot execute Python code.

Keep the untrusted-input boundary around issue fields and retain explicit read-only constraints when customizing the prompt.

## Testing

```bash
python -m unittest discover -s tests -v
python -m pip check
```

## Troubleshooting

- Startup fails for `LINEAR_WEBHOOK_SECRET`: copy the signing secret from the Linear webhook settings into `.env`.
- Webhooks return `401`: confirm the signing secret matches and the system clock is accurate.
- No run starts: confirm the issue has a `debug:auto` label.
- `codex: command not found`: install Codex CLI or add it to the launcher's `PATH`.
- MCP preflight fails: authenticate and configure every server listed in `CODEX_REQUIRED_MCP_SERVERS`, or remove servers that are not required.
- `Target repo dir does not exist`: set `TARGET_REPO_DIR` to a local repository directory.
- Linear comments are skipped: configure `LINEAR_API_KEY` and confirm it can comment on the issue.

## License and attribution

Debug-o-Rally is available under the [MIT License](LICENSE). Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

Debug-o-Rally is an open-source project sponsored by Rally Europe B.V. Linear, Hookdeck, OpenAI, and Codex are trademarks of their respective owners. Their mention does not imply endorsement.
