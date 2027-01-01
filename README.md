# Discord Project Reporter

Send short, timestamped project updates and optional PNG screenshots to explicitly approved private Discord channels on a configurable UTC cadence (five minutes by default). A local Python process reads a protected SQLite spool and sends through a dedicated Discord bot. It has no inbound chat handler, AI service, account automation, screen capture or dependency on an existing assistant.

**What you supply** — A trusted project runner must generate each real status and screenshot. The reporter never reads your desktop, repository, assistant conversations or other project history. When there is no new, fresh sample it sends a short no-update notice. A running reporter does not prove that work is progressing.

## Install and test offline

Use Python 3.10+ on Linux or macOS with a private local filesystem. There are no runtime dependencies beyond the Python standard library, including SQLite and zlib. Installation uses setuptools. From a checkout, run the following in a shell.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
python -B -m unittest discover -s tests -v
```

For an offline source checkout you can use `python3 -m reporter` in place of `discord-project-reporter` without installing anything. Tests use temporary files, a synthetic image and mocked HTTPS.

### Try a disposable demo

These commands require no token and never send. The demo uses a separate private temporary spool and a synthetic numeric placeholder. Use a direct, symlink-free home path.

```sh
demo_home=$(python3 -c 'import tempfile, pathlib; print(pathlib.Path(tempfile.mkdtemp()).resolve())')
demo() { discord-project-reporter --home "$demo_home" "$@"; }
demo init
demo start demo --channel "$(python3 -c 'print("1"*18)')" --minutes 15 --confirm-private --screenshots
python3 examples/synthetic.py "$demo_home" | demo publish-status demo
demo run-once --dry-run   # disabled until global resume
demo resume
demo run-once --dry-run   # preview with PNG
demo status
demo stop
```

The example generates a small colored bar, never captures a screen and only writes `demo.png` in the supplied directory. A dry run reports readiness and image inclusion without printing content, making requests or claiming a slot. Keep demo and live homes separate.

## Authorize a live destination

1. Create a dedicated application and bot in the [Discord Developer Portal](https://discord.com/developers/applications). Install it only in your own intended server. Restrict its role and channel overrides to **View Channel**, **Send Messages** and, only for pictures, **Attach Files**. Avoid Administrator and broad server access. No Gateway connection, Message Content Intent, membership intent, history access or webhook is needed.
2. Review the actual private text channel's members and role overrides. Deny public visibility and restrict the bot to the approved channels. Copy the exact channel ID using Discord Developer Mode. The reporter trusts the owner's confirmation and cannot verify the channel audience. A channel becoming public is a reason to pause immediately.
3. Choose an owner-controlled service account and private local storage outside any checkout or shared drive. By default this is `~/.discord-project-reporter`. Use `--home /absolute/private/directory` **before** each command to change it. Keep that home stable across restarts. The SQLite file contains the local configuration, grants, latest inputs and delivery ledger.
4. Authorize each project separately. Set `CHANNEL_ID` locally to your verified channel. A project slug begins with a lowercase letter, followed by lowercase letters, digits or hyphens, 40 characters at most. It is visible in Discord.

```sh
discord-project-reporter init
discord-project-reporter start demo --channel "$CHANNEL_ID" --minutes 60 --confirm-private --screenshots
discord-project-reporter status
```

`init` refuses to overwrite existing state and starts globally paused with no destinations. `start` records consent to recurring posts for 5–10,080 minutes, measured from authorization, including time paused. Omit `--screenshots` for text only. Repeating `start` replaces that project's grant and clears its stored input. If delivery is already active, a new grant is immediately eligible. Pause before editing destinations. Only the local operator should run control commands.

### Configure routes in `.env` (VS Code Terminal)

Copy `.env.example` to `.env`, set the file to mode 0600, enter your own **bot** token and private channel IDs. Never share the token or commit `.env`. `DISCORD_CHANNEL_` followed by an uppercase project slug (underscores become hyphens) names each route. Blank routes are disabled. Set `DISCORD_REPORT_INTERVAL_MINUTES=15` (allowed: 5, 10, 15, 30 or 60; defaults to 5) to change the posting schedule. Restart a running reporter after editing the interval; route reauthorization is not necessary if destinations are unchanged. Producer freshness and seven-day retention are independent of the reporting interval. The file is parsed literally, not executed as a shell script. Every user needs their own bot and channel permissions.

```sh
cp .env.example .env  # first-time setup only; do not overwrite an existing .env
chmod 600 .env
# Edit .env in VS Code before continuing.
python3 -B -m reporter init  # first time only
python3 -B -m reporter --env-file .env configure --minutes 10080 --confirm-private --screenshots
python3 -B -m reporter status
python3 -B -m reporter resume
python3 -B -m reporter --env-file .env run-once --dry-run
python3 -B -m reporter --env-file .env loop
```

`configure` atomically replaces the entire route list, resets samples and grants, and pauses delivery until explicitly resumed. Grants expire after at most seven days; re-authorize intentionally. The delivery process checks that the exact route list in its loaded file matches its approved database routes. Stop the foreground loop before changing `.env`, then repeat `configure`, inspect `status`, and resume. Use `--home` consistently before subcommands to select a private spool on another drive. The reporter cannot grant Discord permissions or receive or answer chat; an authorized producer must provide each factual report.

### Feed the reporter

A producer should pass one UTF-8 JSON object on standard input. For example, after a real check, substitute the measured summary and observation time.

```sh
printf '{"observed_at":"%s","summary":"Synthetic example check completed."}\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" | discord-project-reporter publish-status demo
```

- Supply `observed_at` as UTC in `YYYY-MM-DDTHH:MM:SSZ` and a printable, single-line `summary` of up to 850 characters. Use factual deltas, blockers and next steps. Input is limited to 8 KiB. Unknown or duplicate fields, including destinations, filenames and URLs as separate fields, are rejected. No shell operations are derived from content.
- For a picture, capture **only the approved project's view**. Crop out desktops, credentials, personal notifications, hidden windows and unrelated work. Flatten transparent pixels and inspect what will be shared. Save a private regular file named `demo.png` for project `demo`, directly in the reporter home. Write a new mode-0600 temporary file there, finish writing, then atomically replace the target. Avoid symlinks and hard links. Include the actual UTC `captured_at` in the same JSON object, at or before observation time. Omit the field entirely for text-only updates.
- Images must be non-interlaced 8-bit RGB or RGBA PNG, at most 4 MiB, 8,192 pixels per edge and 12 megapixels. The reader checks structure, checksums and bounded decompression, removes optional metadata and rejects unsupported formats. Pixel contents and project provenance cannot be verified. An invalid fresh image rejects that submission. Fix it or submit the text alone. Images stale at ingestion are omitted unless explicitly identified as historical. A fresh image already accepted with a still-eligible status is labelled historical if it crosses the five-minute threshold before delivery.
- To include real older QA evidence, explicitly use `historical_capture_at` instead of `captured_at`, with the original actual UTC capture time (five minutes to less than seven days before ingestion). The report labels the attachment as a historical QA screenshot; it never implies a new capture. Use only inspected project evidence authorized for the destination. Never substitute an old image into a fresh capture field.
- Only the latest accepted sample is retained. Future, pre-grant, five-minute-old and out-of-order observations are refused at intake. An accepted observation not already delivered or uncertain may wait until the next posting slot, strictly less than the configured interval old at delivery. The original observation timestamp remains unchanged; the sample is never reposted as new evidence. Image age and the source file's modification time are checked independently at intake. The captured timestamp is checked again before reservation. The producer can remove its PNG after acceptance. A paused grant can receive new data locally.
- Run a trusted producer each configured interval, preferably within five minutes before the next UTC boundary. It can call the CLI with a fixed project argument and pass JSON on stdin. Keep the bot credential out of the producer environment. Never give untrusted projects shell or filesystem access as the reporter user. Processes sharing its OS identity are trusted administrators. Isolate producers behind your own authenticated, validating adapter if they are remote or untrusted. No network ingestion service is included.

### Run, pause and stop

Give only the delivery process a **bot** token via the `DISCORD_BOT_TOKEN` environment variable, ideally injected by a local secret manager or supervisor. Never use a user token, commit credentials, paste them into a command line or put secrets in a summary or screenshot. The reporter only loads a dotenv file when explicitly passed with `--env-file`. Keep the system clock synchronized.

```sh
discord-project-reporter resume
discord-project-reporter run-once --dry-run
# In the dedicated process with the bot secret in its environment
discord-project-reporter loop
```

Use a supervised foreground loop on an always-on machine, or invoke `run-once` periodically with the same home. The loop checks every five seconds. Starting mid-window can produce an immediate post, followed by another at the next boundary. Use a second terminal for controls.

```sh
discord-project-reporter pause demo
discord-project-reporter resume demo
discord-project-reporter pause        # suspend all delivery
discord-project-reporter resume       # preserves individual pauses
discord-project-reporter status
discord-project-reporter stop demo    # revoke and forget one project
discord-project-reporter stop         # revoke all grants and end the loop
```

Stopping the process with Ctrl-C leaves persisted grants intact. Global `stop` requires new grants and another global `resume`, followed by restarting the loop. Pause or stop cannot recall an already reserved request. Disable the bot's channel permissions or rotate its token for emergency revocation.

## Delivery guarantees and limits

- Each configured UTC interval gets one durable reservation per project and channel. Missed windows are skipped. No previous sample is repeated as new evidence. An active grant with no eligible undelivered observation emits a no-update notice each window until paused, expired or stopped.
- The [Discord Create Message API](https://docs.discord.com/developers/resources/message#create-message) gets a deterministic nonce, enforced nonce checking, disabled mention parsing and suppressed link previews. HTTPS uses a fixed host, no redirects, and a ten-second socket timeout. A successful response must contain the expected channel and a message ID. Discord's nonce check covers only a short interval. Keep the same database to preserve local deduplication.
- A crash can leave a `pending` reservation. A timeout, server error, redirect or invalid receipt is `uncertain`. Neither is automatically retried. Inspect the destination manually. Losing an update is possible. Explicit rejections skip that slot. [HTTP 429](https://docs.discord.com/developers/topics/rate-limits) starts a shared cooldown using the longer valid retry hint, or 60 seconds if absent. At most one retry is allowed in the same slot after cooldown. Use the loop to handle it automatically. A one-shot command exits 1 on a delivery problem or cooldown and 2 on configuration or input errors.
- `status` shows private grant metadata and the latest delivery outcome, never the summary, picture or token. The slot number is Unix time divided by 300 and rounded down. Do not publish this output or the spool. HTTP exceptions and response bodies are excluded from logs.

## Retention and privacy

The home must be owner-only (0700), with owner-only files (0600). The database is local plaintext. Use encrypted storage if required. Live ticks purge stale samples and expired sample data, clear stale image blobs and prune delivery metadata at the seven-day window boundary (at most seven days, using the UTC slot start). The live loop also removes seven-day-old owner-only project PNG files directly in the dedicated spool (never symlinks or files elsewhere). Run `discord-project-reporter prune` with the same `--home` and schedule `--env-file` for offline retention maintenance (without schedule details it conservatively retains unconsumed observations for at most the maximum supported interval, 60 minutes); it posts nothing and needs no token. Use a dedicated spool, not an existing project folder. Stopped or offline processes cannot perform cleanup unless a local operator invokes `prune`. Expired grants remain visible until replaced or revoked. Stopping clears corresponding grant and sample rows. Source files outside the dedicated spool, backups, filesystem remnants and Discord posts have independent retention. Manage them separately. SQLite deletion cannot guarantee physical erasure.

This independent utility does not alter other integrations, subscribe to messages, operate approval prompts or grant permissions elsewhere. MIT licensed. See [LICENSE](LICENSE).

## Optional outbound chat mirror

This is a **separate opt-in text relay** for replies already emitted by a trusted chat producer. It does not scrape ChatGPT, read Discord messages, run an AI responder, impersonate the owner, or modify project-report grants. The producer (for example an authorized Dot task with access to its own chat replies) must supply the exact visible reply and stable source ID. Do not feed private system instructions, credentials, hidden approval tokens, other people's messages, or unapproved attachments. Nothing from past conversations is imported.

1. In your private Discord text channel, deny **View Channel** to `@everyone` and restrict individual/role access to the audience you intend. Give your reporter bot **View Channel** and **Send Messages** for that channel. Administrators may still have access; confirm the audience yourself. The reporter checks the channel's explicit `@everyone` denial and ID before enabling and again before each send. A `403` means access is not available; do not bypass channel permissions.
2. Add the separate optional setting to your **private** `.env` (do not commit the file):

   ```dotenv
   DISCORD_CHAT_MIRROR_CHANNEL=YOUR_PRIVATE_CHANNEL_ID
   ```

   `DISCORD_BOT_TOKEN` remains the same existing bot token. This setting is **not** a project route; reporting cadence and the existing channels are unaffected.
3. Explicitly opt in for up to seven days. Replace the home path with the same owner-only spool you already use:

   ```sh
   python3 -B -m reporter --home /path/to/private-spool --env-file .env \
     chat-mirror-enable --minutes 10080 --confirm-private
   ```

4. Your authorized producer can submit one newly delivered visible reply through standard input. This synthetic example uses the current UTC time. The stable source ID must come from the original chat provider (keep the same ID for retries; do not synthesize a new ID for the same message):

   ```sh
   python3 -c 'import datetime,json; print(json.dumps({"source_id":"synthetic-example-1","created_at":datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),"text":"Synthetic test reply"}))' | \
     python3 -B -m reporter --home /path/to/private-spool --env-file .env chat-mirror-send
   ```

   Text is labeled as a chat mirror, split within Discord's length limit, and sent with mentions and link embeds suppressed. The reporter persists only source/content digests, timestamps, per-part reservations and delivery receipts in its owner-only `chat-mirror.sqlite3`, not chat text. An ambiguous network outcome is never resent automatically; a definite rate limit permits a bounded retry of the same input. Replayed, edited or other-destination messages cannot be sent as new replies. The provider/producer remains responsible for reading only authorized future messages, respecting stop/pause/disconnect, and never forwarding sensitive or attachment-only content. Actual media attachments and approval buttons are deliberately not mirrored.

5. Inspect, stop or prune the separate relay without changing normal project reports:

   ```sh
   python3 -B -m reporter --home /path/to/private-spool chat-mirror-status
   python3 -B -m reporter --home /path/to/private-spool chat-mirror-disable
   python3 -B -m reporter --home /path/to/private-spool chat-mirror-prune
   ```

   Delivery records are retained no more than seven days by the existing reporter loop or explicit prune. Re-enable with `chat-mirror-enable` only after renewing owner consent and confirming the same private audience. A new or expired grant will never backfill old messages. The independent mirror stays disabled until enabled; a normal project pause is independent of the mirror, so use `chat-mirror-disable` to stop it explicitly. The relay is a delivery primitive, not a scheduling or ChatGPT API: a trusted producer must invoke it for each new reply, and delivery is subject to that producer's cadence and connectivity.

### Optional private owner-only conversation

This transport is separate from project reports and the optional chat mirror.
It does not run an AI or impersonate a user. An authorized external consumer
polls owner-authored text in one explicitly private guild channel, writes a
reply per source message, and may forward independently verified owner messages
from another authorized chat with clear attribution. The consumer must perform
its own authorization and sensitive-content checks. It must never treat bot,
viewer, or webhook messages as commands.

Configure the four `DISCORD_CHAT_*` IDs from `.env.example`: the text channel,
guild, guild owner's user ID, and dedicated bot's user ID. The bot needs View
Channel, Read Message History, Send Messages, and Message Content access. The
channel must explicitly deny @everyone View Channel. Administrators may still
see it; check the full audience yourself. Do not use your personal Discord token.

```sh
python3 -m reporter --home "$HOME/.discord-project-reporter" --env-file .env chat-owner-enable --minutes 10080 --confirm-private
python3 -m reporter --home "$HOME/.discord-project-reporter" chat-owner-status
python3 -m reporter --home "$HOME/.discord-project-reporter" --env-file .env chat-owner-poll
```

The poll returns only new messages authored by that exact owner, including
source ID and text. It never generates or sends a reply. It does not backfill
messages from before activation. The consumer can reply with separate bubbles:

```json
{"source_id":"<real Discord owner message ID>","bubbles":["First response","Second response"]}
```

Pass that JSON on stdin to `chat-owner-reply` with the same `--home` and
`--env-file`. Each bubble is a Discord reply to the real message, with mentions
disabled. The optional `chat-owner-forward` accepts
`{"source_id":"<stable new external source ID>","created_at":"<UTC whole-second ISO timestamp>","text":"<verified owner text>","label":"Owner"}`
and sends a clearly attributed plain bubble, not a reply to a Discord message.
Never supply credentials or hidden approval information. A forwarded bot message
cannot trigger a conversation reply.

The private SQLite grant expires within seven days. Receipt and digest records
are kept for seven days, not message bodies; prune with `chat-owner-prune`.
Identities and private channel permission are checked before every read/send.
A pending or ambiguous send is not replayed; a definite rate-limit may be
retried once with identical content. `chat-owner-disable` immediately disables
this grant without affecting project reports. The legacy chat mirror remains
a separate opt-in command and can stay disabled. Polling cadence and reply
generation depend on the authorized external consumer, not this transport.

If the owner explicitly requests an answer to a verified forwarded conversation
message, use `chat-owner-answer-forwarded` with the original external
`source_id` and `bubbles` JSON. It checks the local confirmed receipt and
bot identity, replies to that exact forwarded message with plain, unprefixed
text, and never advances the native Discord owner-message cursor. The consuming
assistant should reuse the actual answer from the authorized source conversation
where appropriate and never repeat side effects or treat bot messages as triggers.

### ChatGPT decision reminders (optional)

With the private owner conversation and notices enabled, a trusted producer
can call `chat-owner-decision` with the same home and env file. Pass only
`{"source_id":"card-123","created_at":"2027-01-01T09:00:00Z"}` on stdin.
Use the original visible request ID and timestamp, not the user’s response.
Only opt in for new approval or choice requests from the verified assistant;
skip resolved, withdrawn and historical requests. This CLI does not read ChatGPT.
It sends one fixed reminder per source, sharing the ordinary notice ledger.
Never send prompt text, options, links, codes or actions. Decisions stay in
ChatGPT. This is not a Discord approval button or a second polling service.

### Ordinary proactive notices (optional)

The owner can separately opt in to new ordinary proactive notifications from a
trusted producer, within the same verified private owner conversation. This
does not enable the legacy mirror or a second reader. It does not forward prior
messages, approvals, credentials, private account details or project reports.
It never generates AI responses, watches ChatGPT itself, or sends a notification
unless the trusted producer supplies it. Activate only with explicit owner consent:

```sh
python3 -m reporter --home /path/to/private-spool --env-file .env chat-owner-notice-enable --confirm-private
python3 -m reporter --home /path/to/private-spool chat-owner-notice-status
```

Pass one new verified source, with actual creation timestamp and plain bubbles,
to `chat-owner-notice` with the same home and env file:

```json
{"source_id":"<stable visible notification ID>","created_at":"<UTC whole-second timestamp>","bubbles":["New ordinary notification"]}
```

No attribution header or reply reference is attached. The existing conversation
grant and separate notice opt-in both must be active. Durable source digests and
receipt reservations prevent duplicates, including unclear delivery outcomes.
The trusted producer must distinguish ordinary proactive text from replies, and keep
sensitive/account or setup content and other channels out. Disable just notices with
`chat-owner-notice-disable`; disabling or replacing the conversation grant
also disables notices. No additional responder or polling task is created.

### Private follow-ups and screenshots

This is a delivery command, not a ChatGPT scraper. After explicit owner consent, a trusted producer can call
`chat-owner-followup --confirm-private [--png /absolute/reviewed.png ...]` with the same home and environment file as owner chat.
It requires the active private owner and notice grants. Use the **visible reply's own ID**, not the question ID.
Supply JSON on stdin: `{"source_id":"reply-example","created_at":"2026-12-31T02:00:00Z","text":"A follow-up","sha256":[]}`.
For each PNG include its original SHA-256 in order. Review the actual visible pixels first; never submit secrets,
approval prompts, unrelated files or a folder. Up to 20 owner-owned PNGs (4 MiB each, same format rules as project screenshots).
Image-only replies use empty text. The command strips ancillary metadata and sends one image per message, without a header.
Only send once per visible reply. Repeating an identical payload skips delivered parts; changed payloads conflict.
Stop on uncertain delivery; do not invent another source ID. Retain source-to-image associations at the producer
until confirmed, not in the repository. This does not change project schedules or enable transcript scraping.

Private chat sends blank-line-separated paragraphs as individual Discord messages.
Single line breaks, lists and blank lines inside fenced code stay together within
the message length limit. Only owner messages carry attribution. Delivery is
tracked per part. Discord may visually group consecutive messages from the bot.

All private chat routes allow up to 40 parts per source. Above that, the
CLI returns a nonzero exit with `too_many_parts` and sends nothing. Keep the
source pending and alert the owner; never advance the cursor or mint a new
source ID to work around a conflict.
