# Discord Bot

`discord_bot/` is a Discord music bot that plays musiql tracks into a voice
channel. It logs in to the musiql API as a dedicated musiql user, resolves
searches through the API, and streams each track's presigned S3 URL through
ffmpeg into Discord voice.

## What it does

Slash commands (server-only):

| Command | Effect |
|---|---|
| `/play <query>` | Join your voice channel and play the results now: the first track starts (interrupting whatever is playing) and the rest go to the front of the queue |
| `/queue <query>` | Add the results to the end of the queue |
| `/search <query>` | List matches. Pick one from the menu, then **Play now**, **Queue**, **Add to / Remove from library**, **More like this** (GraphAMP recommendations for it) or **Play all**. Only the person who searched can use the buttons; they stop working after 10 minutes unused |
| `/skip` `/pause` `/resume` `/stop` | Playback control (`/stop` clears the queue and stays in the channel) |
| `/nowplaying` `/upnext` | Show the current track, and the next 15 queued tracks |
| `/shuffle` | Shuffle the queue |
| `/autoplay [enabled]` | Turn autoplay on or off for this server (toggles without `enabled`) |
| `/leave` | Disconnect from voice |

`/play` and `/queue` need you to be in a voice channel; `/search` doesn't.
Natural-language searches can take a while; the reply shows the search's
progress while it runs.

When a track starts, the bot posts a "Now playing" message (prefixed
"Autoplay ·" for recommendations) in the channel the last command came from,
with **Skip**, **Pause/Resume** and **Add to library** buttons. It deletes the
previous one, so there is only one at a time.

You can also @mention the bot in chat:

| Message | Effect |
|---|---|
| `@musiql daft punk around the world` (or `play ...`) | Like `/play` |
| `@musiql queue <query>` | Like `/queue` |
| `@musiql search <query>` or `@musiql ?<query>` | Like `/search` |
| `@musiql skip` / `pause` / `resume` / `stop` / `leave` | Playback control |
| `@musiql` alone, or `help` | Short help |

Queries use musiql's search grammar, the same one the web player uses, including
natural-language queries (see `docs/nl-search.md`). `@library` refers to the
bot account's library.

**Autoplay:** when the queue runs out, the bot keeps playing GraphAMP
recommendations from the bot account's
GraphAMP model. That model is trained from the bot account's listening history.

## 1. Discord Developer Portal

1. https://discord.com/developers/applications → **New Application**.
2. **Bot** tab → **Reset Token** → copy it. That is `DISCORD_BOT_TOKEN`.
   Leave all three **Privileged Gateway Intents** off. The bot doesn't need them:
   it only reads messages that @mention it, and Discord sends those with their content.
   Turn off **Public Bot** unless others should be able to invite it.
3. **General Information** → copy the **Application ID**. That is `CLIENT_ID` below.
4. Invite it with scopes `bot applications.commands` and these permissions:

   | Permission | Bit | Value |
   |---|---|---|
   | View Channels | 1<<10 | 1024 |
   | Send Messages | 1<<11 | 2048 |
   | Embed Links | 1<<14 | 16384 |
   | Read Message History | 1<<16 | 65536 |
   | Connect | 1<<20 | 1048576 |
   | Speak | 1<<21 | 2097152 |
   | **Total** | | **3230720** |

   Read Message History is needed to reply to @mentions.

   ```
   https://discord.com/oauth2/authorize?client_id=CLIENT_ID&scope=bot+applications.commands&permissions=3230720
   ```

5. For instant slash-command updates while iterating, set `DISCORD_GUILD_ID`
   (in Discord, turn on Developer Mode, then right-click the server → **Copy Server ID**).
   Without it, commands are synced globally and can take up to an hour to appear.

## 2. musiql account for the bot

Give the bot its own user so its library, history and recommendations are
separate from yours. `/create/user` needs no login. Use standard access (2):

```bash
API=https://musiql.example.com   # your MUSIQL_API_URL
curl -s -X POST $API/create/user -H 'Content-Type: application/json' \
  -d '{"username":"discord-bot","password":"<strong password>","access_level":2}'
```

For autoplay, also create a GraphAMP model for that user:

```bash
TOKEN=$(curl -s -X POST $API/login/user -H 'Content-Type: application/json' \
  -d '{"username":"discord-bot","password":"<strong password>"}' | jq -r .token)
curl -s -X POST $API/create/model -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"model_type":"gamp"}'
```

Without a model, autoplay has nothing to recommend. Either create one or set `AUTOPLAY=false`.

## 3. Configuration

The bot reads these environment variables (and `.env` if one is present). They are
defined in `discord_bot/config.py`.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `DISCORD_BOT_TOKEN` | yes | | Bot token from the Developer Portal |
| `MUSIQL_API_URL` | yes | | musiql API base URL, e.g. `http://musiql.musiql.svc:8000` in-cluster |
| `MUSIQL_USERNAME` | yes | | Bot's musiql account |
| `MUSIQL_PASSWORD` | yes | | Bot's musiql password |
| `DISCORD_GUILD_ID` | no | unset (global sync) | Sync slash commands to this one server only (instant) |
| `SEARCH_RESULTS_SHOWN` | no | `10` | Tracks listed per `/search` |
| `NL_TIMEOUT_S` | no | `120` | Seconds before a natural-language search gives up |
| `AUTOPLAY` | no | `true` | Default autoplay state when the queue runs out |
| `IDLE_DISCONNECT_S` | no | `300` | Leave voice after this many seconds with nothing playing |

## 4. Networking

The bot only makes outbound connections. It needs no Service, Ingress or open ports.

- **Discord**: HTTPS/WSS to `discord.com` / `gateway.discord.gg` (TCP 443), and
  **UDP** to Discord voice servers (high ports, roughly 50000–65535). If anything
  egress-filters UDP, voice connects and then stays silent.
- **musiql API**: `MUSIQL_API_URL`. The in-cluster Service DNS is fine.
- **S3 public endpoint**: playback URLs are presigned by the musiql server
  for `AWS_PUBLIC_ENDPOINT_URL` (falling back to `AWS_ENDPOINT_URL`). The
  signature covers the host, so the URL can't be rewritten. The bot pod's ffmpeg
  must be able to resolve and reach that exact host. If the public hostname
  doesn't resolve or hairpin from inside the cluster, fix it with split DNS, a CoreDNS
  rewrite, or `hostAliases` on the pod. Rewriting the URL won't work.

## 5. Build and deploy (k3s)

```bash
docker build -f Dockerfile.discord_bot -t <registry>/musiql-discord-bot:<tag> .
docker push <registry>/musiql-discord-bot:<tag>
```

The image is python:3.12-slim with ffmpeg and libopus0, runs as non-root
`appuser`, and contains only `discord_bot/`.

**Run exactly one replica.** Each pod opens its own gateway session for the
same token. Two pods would both receive every event, answer every command
twice, and fight over voice connections. Queue state is per-process too. Use `strategy: Recreate` so a rollout never
overlaps two pods.

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: musiql-discord-bot
  namespace: musiql
type: Opaque
stringData:
  DISCORD_BOT_TOKEN: "<bot token>"
  MUSIQL_USERNAME: "discord-bot"
  MUSIQL_PASSWORD: "<strong password>"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: musiql-discord-bot
  namespace: musiql
spec:
  replicas: 1            # must be exactly 1
  strategy:
    type: Recreate       # never two gateway sessions at once
  selector:
    matchLabels: { app: musiql-discord-bot }
  template:
    metadata:
      labels: { app: musiql-discord-bot }
    spec:
      containers:
        - name: bot
          image: <registry>/musiql-discord-bot:<tag>
          envFrom:
            - secretRef: { name: musiql-discord-bot }
          env:
            - { name: MUSIQL_API_URL, value: "http://musiql.musiql.svc:8000" }
            # - { name: DISCORD_GUILD_ID, value: "123456789012345678" }
          resources:
            # ~50-100m CPU per guild actively playing (one ffmpeg each)
            requests: { cpu: 100m, memory: 128Mi }
            limits:   { memory: 512Mi }
      # Only if the S3 public host doesn't resolve in-cluster:
      # hostAliases:
      #   - ip: "10.0.0.10"
      #     hostnames: ["s3.example.com"]
```

There are no probes. The bot serves no HTTP. If the gateway connection dies,
discord.py reconnects by itself, and a crash restarts the pod.

## 6. Running locally

```bash
uv sync
# .env with DISCORD_BOT_TOKEN, MUSIQL_API_URL, MUSIQL_USERNAME, MUSIQL_PASSWORD
# (+ DISCORD_GUILD_ID for instant command sync)
uv run musiql-discord
```

Local runs need `ffmpeg` and libopus on the host (`apt install ffmpeg libopus0`).
Don't run a local bot with the same token as the prod pod. Both would handle
every command. Use a separate dev application.
