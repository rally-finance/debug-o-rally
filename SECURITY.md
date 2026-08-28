# Security policy

## Reporting a vulnerability

Use GitHub private vulnerability reporting for sensitive security reports. Do not open a public issue containing credentials, private incident data, or exploit details. If private reporting is unavailable, contact the repository maintainers before sharing sensitive material.

## Security model

Debug-o-Rally is a local operator tool. The launcher binds to `127.0.0.1`, while a webhook relay forwards only Linear events to `/linear-webhook`. The `/runs` endpoints have no application-level authentication and must not be exposed directly to the internet.

Linear webhooks require a valid HMAC signature and a recent timestamp. There is no unsigned development mode.

Issue content is untrusted input. Codex runs in a read-only filesystem sandbox, but any MCP servers come from the operator's Codex configuration and may have capabilities outside that sandbox. Configure only read-only MCP tools suitable for unattended investigation.

Run transcripts may include issue details, source paths, logs, and tool output. They are ignored by Git and should be protected according to the sensitivity of the investigated systems.
