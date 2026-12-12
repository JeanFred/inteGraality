# Security Policy

## Supported Versions

Only the latest version (HEAD) is supported.

## Security model

inteGraality is a read/write bot and web service operating on public wiki pages.
It reads dashboard configuration from wiki pages editable by any Wikidata editor,
runs SPARQL queries against public endpoints, and writes results back using a
dedicated bot account.

The service does not handle user accounts, passwords, or personal data.
Access to trigger a dashboard update via the web interface is not restricted.

## Reporting a Vulnerability

To report a security issue or vulnerability, submit a [private vulnerability report via GitHub](https://github.com/JeanFred/inteGraality/security/advisories/new).
