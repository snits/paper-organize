# Remote access

`paper-organize-mcp` lets Claude (Duet, or any claude.ai chat) fetch papers that its own sandbox cannot download. It is a systemd user service on loopback, published by Tailscale Funnel and authenticated by a static bearer token. It has two tools:

- `fetch_paper(url, name?)` downloads a PDF from an allowed source, names it the way the CLI does, saves it, and returns its metadata and the first pages of text (up to 60,000 characters).
- `read_paper(name, start_page, max_chars, start_char)` returns more pages of a paper `fetch_paper` saved. Passing back `next_page` and `next_char` reads on without gaps, even inside a page too long for `max_chars`. It opens only papers in the connector's own `index.json`, never a path, so the rest of your library stays private.

Papers land in `PAPER_MCP_DIR`, which defaults to `$PAPERS_DIR/from-claude`. The server writes nowhere else. Downloads go to `.incoming/` inside it, are named, then moved into place without overwriting anything. The same file fetched twice is kept once.

## Install

Create the token once. This refuses to overwrite an existing file, which would silently rotate it. Replace `<host>` with this machine's Funnel name (`tailscale status --json | jq -r .Self.DNSName`, without the trailing dot):

    (
      umask 077
      mkdir -p ~/.config/paper-organize
      set -o noclobber
      {
        printf 'PAPER_MCP_REMOTE_TOKEN=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')"
        printf 'PAPER_MCP_PUBLIC_HOST=%s\n' '<host>'
      } > ~/.config/paper-organize/remote.env
    )

This token is separate from any other remote server's: rotating one leaves the others alone.

List the sources fetches may use. The server reads this file at start, so restart it after a change:

    cp deploy/mcp.toml.example ~/.config/paper-organize/mcp.toml

Each `[[source]]` has a `host`, a `kind` and an optional `author`:

- `kind = "arxiv"`: the arXiv id comes from the `/abs/` or `/pdf/` link, with its version kept. The PDF comes from `<host>/pdf/<id>`, and the title, authors and year come from the arXiv API. If the API fails or takes over 15 s, the title and authors come from the PDF's own fields and the year from the id.
- `kind = "generic"`: the title comes from the `name` argument, else the PDF's own title field, else the Content-Disposition or link file name. `author` is used when the PDF names no author. The year comes from the PDF's dates or title, else the fetch date. Unlike the CLI, the server looks up no DOI or arXiv id found in the text, because it may belong to a cited paper.

A host must match exactly, and every redirect must land on a listed host too. A refusal names the host it refused, so it can be added. With no file, or no sources, every fetch is refused.

Install the server from the main checkout after merging, with its `[mcp]` extra:

    uv tool install --force --no-cache '/home/jsnitsel/devel/paper-organize[mcp]'

Install the service. The unit gets the papers directory itself, because a user service does not see your shell's `PAPERS_DIR`, and the directory must exist before the service starts:

    dir="${PAPERS_DIR:-$HOME/Papers}/from-claude"
    mkdir -p "$dir"
    sed "s#@PAPER_MCP_DIR@#$dir#" deploy/paper-organize-mcp.service > ~/.config/systemd/user/paper-organize-mcp.service
    systemctl --user daemon-reload
    systemctl --user enable --now paper-organize-mcp

It listens on `127.0.0.1:8791` at `/mcp`.

## Publish

Publishing puts the server on the public internet. Mount it under a path on port 443, which can sit beside other servers there:

    tailscale funnel --bg --set-path=/papers 8791

The connector URL is then `https://<host>/papers/mcp`. Funnel removes `/papers` before forwarding, so the server still sees `/mcp`. Use port 443: claude.ai did not connect to the same server on port 8443.

The checks below must go through Funnel's public address. On a machine in your tailnet, `<host>` resolves to the tailnet address and skips Funnel, so look the public one up and pin it:

    host='<host>'
    url="https://$host/papers/mcp"
    ip=$(dig +short "$host" @1.1.1.1 | tail -n 1)
    check() { curl -s -o /dev/null -w '%{http_code}\n' --resolve "$host:443:$ip" "$@"; }

Check that requests without the token are refused. Each line should print `401`:

    check -X POST "$url"
    check -X POST -H 'Authorization: Bearer wrong' "$url"
    check -X POST "$url?token=$(sed -n 's/^PAPER_MCP_REMOTE_TOKEN=//p' ~/.config/paper-organize/remote.env)"
    check "${url%/mcp}/.well-known/oauth-protected-resource"

The token-in-query line puts the real token on that one command line, to prove the server ignores it there.

Then check that the client range cannot be forged. The server reads the client address from the rightmost `X-Forwarded-For` entry, which is safe only if Funnel adds or replaces that entry itself. Send a forged one with a wrong token, and see which address the server logged:

    check -X POST -H 'Authorization: Bearer wrong' -H 'X-Forwarded-For: 160.79.104.1' "$url"
    journalctl --user -u paper-organize-mcp -n 1

The `wrong token from` line should show this machine's own public address. If it shows `160.79.104.1`, Funnel passed the forged entry through, and only the token protects the server. If it shows a `100.` tailnet address, the request skipped Funnel.

## Connect

Copy the token in your own terminal, so it never enters a Claude session:

    sed -n 's/^PAPER_MCP_REMOTE_TOKEN=//p' ~/.config/paper-organize/remote.env | wl-copy -n

On claude.ai: Customize > Connectors > Add custom connector. Enter the connector URL from Publish, then Continue, then No sign-in. Add a header `authorization` with value `Bearer <token>`, including the word Bearer and the space. Auth settings cannot be edited later; remove and re-add the connector to change them.

## Operate

- Logs: `journalctl --user -u paper-organize-mcp -f`. Each fetch logs its URL, final URL, connected address, bytes and result. The token is never logged.
- `outside the allowed range` with a valid token means Anthropic may have changed its egress range. Compare with https://platform.claude.com/docs/en/api/ip-addresses, then set `PAPER_MCP_ALLOWED_RANGE` in `remote.env`. `wrong token` lines are usually scanners.
- Requests whose `Host` is not `PAPER_MCP_PUBLIC_HOST` (with or without a port) or loopback are rejected. Browser-style requests with an `Origin` header are accepted only from `https://claude.ai`. Set `PAPER_MCP_ALLOWED_ORIGINS` (comma-separated) in `remote.env` if the logs show claude.ai calling from another origin.
- Fetches run one at a time, at most 30 an hour. Each download is capped at 50 MiB, with a 10 s connect timeout and a 120 s deadline, and must start with `%PDF-`; a login, paywall or bot-check page is refused.
- Fetches reach only public addresses. Loopback, private ranges, link-local, the tailnet (100.64.0.0/10) and multicast are refused, both when the host resolves and when the connection is made.
- After any upgrade, repeat the `uv tool install` step and run `systemctl --user restart paper-organize-mcp`: a running service keeps the old code.
- Rotate the token: edit `remote.env`, restart the service, then remove and re-add the connector.
- Whatever `fetch_paper` saved can reach Anthropic's cloud through `read_paper`. Nothing else in your papers directory can.
- Stop public access at once: `tailscale funnel reset`. This removes every Funnel on the machine, other servers' included, so publish those again afterwards. `tailscale funnel status` shows what is published.

The URL is scanned continuously. Requests without the token get 401 on every path.

## Settings

All in `~/.config/paper-organize/remote.env`, except `PAPER_MCP_DIR`, which the unit sets:

| Variable | Default | Meaning |
|---|---|---|
| `PAPER_MCP_REMOTE_TOKEN` | required, 32+ characters | Bearer token |
| `PAPER_MCP_PUBLIC_HOST` | required | Funnel host name, accepted in `Host` |
| `PAPER_MCP_PORT` | `8791` | Loopback port |
| `PAPER_MCP_ALLOWED_RANGE` | `160.79.104.0/21` | Client range, read from the rightmost `X-Forwarded-For` |
| `PAPER_MCP_ALLOWED_ORIGINS` | `https://claude.ai` | Accepted `Origin` values |
| `PAPER_MCP_SOURCES` | `~/.config/paper-organize/mcp.toml` | Allowed sources |
| `PAPER_MCP_DIR` | `$PAPERS_DIR/from-claude` | Where papers and `index.json` live |
