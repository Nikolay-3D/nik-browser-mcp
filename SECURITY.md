# Security

Nik-Browser controls a real local browser and can attach local files to websites. Treat access to this MCP like access to your keyboard, browser profile and explicitly allowed folders.

## Never publish these directories

- `.venv`
- `browser-runtime`
- `browser-profile`
- `screenshots`

`browser-profile` may contain cookies, active sessions, browsing history and saved site data.

## Safe configuration

- Keep `MCP_BROWSER_CDP_URL` on `127.0.0.1` or `localhost`.
- Keep `MCP_BROWSER_ALLOWED_ROOTS` as narrow as possible.
- Review the destination site and selected files before setting `confirm_external_upload=true`.
- Do not upload `.env`, credentials, private keys or password databases.
- Prefer a separate browser account when experimenting with an untrusted model.

The server blocks common secret filenames and token formats, but no automatic scanner can find every secret.

## Reporting a vulnerability

Open a GitHub issue without including real credentials, cookies, tokens or private files. Describe how to reproduce the problem using dummy data.
