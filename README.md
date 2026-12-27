# Karatuben

Karatuben uses yt-dlp to retrieve media from HTTP(S) URLs queued in the database, then normalizes it. Only queue content you own or have permission to download, and honor each source's access rules. For YouTube, the container runs the [bgutil PO token provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) locally; yt-dlp requests tokens from it automatically when needed. A PO token does not guarantee access or bypass IP-based login restrictions. Unsupported or access-denied URLs are retried up to the configured limit, then marked failed.

## YouTube PO tokens

The Docker image installs the bgutil yt-dlp plugin and starts its HTTP server alongside the worker. The server listens on `127.0.0.1:4416` inside the container and is not exposed as a host port. `POT_PROVIDER_URL` can override the endpoint if running the provider separately. yt-dlp must be version `2025.05.22` or newer.

## Worker input and output

Each queued row must have a unique `youtubeid` (used as the job ID). The worker builds the YouTube watch URL from that ID, downloads to `DOWNLOAD_FOLDER`, normalizes to `OUTPUT_FOLDER/<id>.mp4`, and removes the downloaded source after successful processing.

If YouTube requires an authenticated session, export cookies on the host from a browser where you are signed in. With yt-dlp installed on the host, run this while Chrome is closed:

```sh
yt-dlp --cookies-from-browser chrome --cookies youtube-cookies.txt "https://www.youtube.com/watch?v=VIDEO_ID"
```

Replace `VIDEO_ID` with one of your queued YouTube IDs. The command exports a Netscape-format cookie file. Protect it like a password. Mount it into the container read-only and set `YT_COOKIES_FILE` to its path inside the container:

```yaml
services:
  karatuben:
    environment:
      YT_COOKIES_FILE: /run/secrets/youtube-cookies.txt
    volumes:
      - /secure/path/youtube-cookies.txt:/run/secrets/youtube-cookies.txt:ro
```

Treat the cookie file like a password: keep it out of source control, restrict access to it, and replace it if exposed. Cookies can expire, and YouTube may still deny a request.

The worker claims one due row at a time with a database row lock. After a YouTube download error, it restarts the VPN and retries the download once immediately; if that retry fails, the job is scheduled using capped exponential backoff. Invalid IDs and exhausted attempts are marked `failed`. Set `MAX_ATTEMPTS`, `RETRY_BASE_SECONDS`, and `TIME_SLEEP` to tune retries and polling.

The worker rotates `karatuben.log` at midnight and retains three daily log backups.

## Gluetun control API

When the worker restarts Gluetun after a download failure (and at startup), it uses HTTP Basic Auth if `GLUETUN_API_USER` and `GLUETUN_API_PASSWORD` are set. Configure a matching Gluetun role and mount the TOML file at `/gluetun/auth/config.toml`:

```toml
[[roles]]
name = "karatuben"
routes = ["GET /v1/vpn/status", "PUT /v1/vpn/status"]
auth = "basic"
username = "karatuben"
password = "use-a-long-unique-password"
```

Set the same credentials in Karatuben's environment. Use `http://gluetun:8000` for `KARATUBEVPN_API_URL` when the containers share a Docker network; use `127.0.0.1` only when they share a network namespace. Keep the control API private and do not commit the credentials or TOML file.

Rows with `downloaded = 0` are eligible for processing. A `processing` claim older than one hour is recovered after a worker crash. New queue rows should set `downloaded=0` and provide a safe YouTube ID matching `[A-Za-z0-9_-]{1,100}`. The worker creates its inbox, output, and log directories on startup.
