# wechat-ilink-muse-bridge

[![CI](https://github.com/Qinyz910/wechat-ilink-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Qinyz910/wechat-ilink-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Qinyz910/wechat-ilink-muse-bridge)](https://github.com/Qinyz910/wechat-ilink-muse-bridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

**Bring Muse (Meta's personal AI assistant) into WeChat.**

Built on Tencent's official iLink / ClawBot protocol (`ilinkai.weixin.qq.com`).
After a one-time QR-code authorization, your Muse can chat with you inside
WeChat in real time: you message, it replies in seconds — and it can also
push you proactive notifications (deliveries, server alerts, reminders...),
giving you a dual channel of app + WeChat.

The core client (`ilink.py` thin facade + `ilink_core/` package) has zero extra
runtime dependencies beyond the Python 3.10+ standard library and `cryptography`
(for encrypted CDN media). The repo also ships two production-grade long-polling
drivers sharing the same durable queue and alert engine (`ilink_core/engine.py`):
a standalone two-thread `daemon.py`, and the zero-`jq` Muse hook wrapper.

<p align="center">
  <img src="docs/demo-chat-1.jpg" alt="Real usage: daily chat and video sending" width="300">
  <img src="docs/demo-chat-2.jpg" alt="Real usage: class push and daily digest" width="300">
  <br><em>Real usage screenshots: daily pushes, everyday chat, video sending (sensitive details redacted)</em>
</p>

## Community adaptations

- [wechat-ilink-grokbot-bridge](https://github.com/JiahaoZhang2001/wechat-ilink-grokbot-bridge) (JiahaoZhang2001) — a Grok Bot adaptation: `ilink.py` untouched, only a driver layer added, waking Grok Bot with signed webhooks

## Quick deploy inside Muse

Send this sentence to your Muse:

```
Use wechat-ilink-muse-bridge to connect WeChat to you: https://github.com/Qinyz910/wechat-ilink-muse-bridge
```

It will deploy everything itself by following [`AGENTS.md`](AGENTS.md) in the
repo root — you only need to pick up WeChat once, at the QR-scan step.

After login it will ask you to **send the bot a first message within 10
minutes** to bind the owner: the first sender becomes the Owner and
receives a four-part welcome (the fourth asks about subscribing to
release reminders); if nobody messages in time, it reminds
you again and reopens the binding window.

One day-to-day flow worth knowing once deployed: **approving a new
sender**. A message from someone outside the allowlist (say, your own
second WeChat account) is ignored, but the sender's id is recorded in
`data/unknown_senders.json` — the approval queue. To let them in, just
say so in your main chat with Muse: it lists the pending ids with
their sighting counts for your confirmation, then adds the approved one
to `owner.json`, effective from the next poll. Approvals can only come
from the main chat, never from inside a WeChat conversation — that lock
keeps a stranger from talking their way onto the allowlist.

## Features

- **Official protocol, QR-code login** — no reverse engineering, no
  personal-account hacks; everything runs over Tencent's official iLink channel
- **Real-time long polling** — the server holds each `getupdates` request for
  up to 35s and returns the instant a message arrives, so latency is seconds
  (every project in this space does long polling; this repo's parameters and
  backoff strategy are copy-ready)
- **Rapid-fire message merging** — when a user fires off several messages,
  iLink splits them into multiple responses. This repo does a **pre-send
  re-check**: after composing a reply but before actually sending it, it
  glances at the queue once more; anything new gets merged in and answered
  in context — one reply per burst. **None of the SDKs we surveyed do this**;
  bots that answer message-by-message feel mechanical and reply to stale
  context
- **Send images, files & videos** — `getuploadurl` → AES-128-ECB encryption → CDN
  upload → `sendmessage` with a media item. Images, files and videos are
  supported, in reply mode and proactive mode. The protocol has traps
  (two enum/encoding mismatches); they are documented in code comments
- **"Typing…" indicator** — lights up while a reply is being composed
  (`getconfig` for a `typing_ticket` + `sendtyping` to toggle it, ticket
  cached for 9 minutes), so the user can see the bot is alive
- **Proactive push** — undocumented, but `sendmessage` with a cached
  `context_token` can message the user first (with a no-token fallback
  retry if the cached token is stale)
- **Resumable media downloads** — images/files arrive via an encrypted CDN;
  interrupted downloads resume with HTTP Range + exponential-backoff retries
  (on a weak network, restarting a whole image often dies at 90%)
- **No duplicate sends** — a failed send is never blindly retried (the server
  occasionally accepts a message but drops the receipt; a blind retry means
  the user gets two copies)
- **Inbound dedupe** — the server occasionally redelivers the same message;
  poll filters by `message_id` (last 500 persisted to disk), so one message
  never gets two replies
- **Owner allowlist** — only senders listed in `owner.json` can wake the
  bot (enforced in code; several accounts of the same human are fine).
  Anyone else is dropped at poll time — never queued, never waking the
  agent — and their id lands in an approval queue for manual review.
  With no allowlist configured, everyone is denied by default
- **Closed-loop alerting** — bad news *and* good news: token expiry is
  reported once, then hourly; poll failures alert only after 10 continuous
  minutes (no crying wolf over jitter); recovery gets announced; a worker
  stuck for 10+ minutes has its queue recycled and flagged
- **health self-check** — `ilink.py health` shows login age, a live token
  probe, queue backlog and the last poll error in one command, with
  exit codes 0/1/2 for monitoring
- **Token expiry nags once** — on expiry a marker file is written and the
  user is asked to re-scan exactly once
- **Quoted-message restoration** — when you quote a message and ask about
  it in WeChat, the bot sees the quoted original (text or file): poll
  keeps the server's quote reference and a local id-to-original cache
  (30 days / 10k entries, including the bot's own messages). Messages
  from before the cache existed can't be recovered afterwards — the
  server offers no fetch-by-id endpoint
- **Subscription update reminders + one-sentence install** —
  `version-check` queries the upstream latest Release; owners opt in by
  replying "subscribe", notifications go only to subscribed owners once
  per version, and replying "install update" installs the new release
  in the background (verify everything first, then swap, roll back on
  failure, state files untouched)
- **Liveness watchdog** — the hook touches a heartbeat every run;
  `ilink.py watchdog` flags staleness after 30 minutes, a 15-minute
  cron reports the first sighting and the recovery, repeat staleness
  stays silent; a maintenance flag silences it while the bridge is
  intentionally stopped
- **Ops commands** — `rollback` (restore from the newest .bak-*
  backup), `stats` (offline snapshot, no server calls), `preflight`
  (pre-login environment check), `smoke-test` (end-to-end self-check),
  `prune-media` (media retention cleanup), `rotate-chatlog` (monthly
  chatlog archiving); see the cheat sheet below
- **Human-like replies, polished** — replies read like a human texting:
  long sentences are broken into short ones, conclusion first, then
  detail, in plain words with no template phrasing; content that
  naturally segments goes out as 2–3 short bubbles (a reaction, the
  substance, a question), never splitting one sentence across bubbles;
  emotions don't flip abruptly and conversations resume naturally
  after a gap; each reply gets a self-check on tone, length, word
  choice, structure, and emotional directness. Complex technical
  content may keep longer sentences — the short-sentence default never
  overrides accuracy. See the delivery clause in `AGENTS.md`

## Markdown rendering in outbound messages

Text messages the bot sends are rendered as Markdown by the WeChat
client — no need to convert to plain text first (verified in three
rounds of live tests on the Android WeChat client, 2026-10-25):

Renders: multi-level headings, bold, italic (`*...*` and `_..._` both
work, `***...***` is bold italic), inline code, code blocks (with a
language label, a copy button and syntax highlighting), unordered /
ordered / nested lists, links, tables, strikethrough, blockquotes,
horizontal rules.

Does not render: task lists (degrade to bullets with literal `[ ]` /
`[x]`), image syntax (only the alt text survives, no image — use
`send-image` / `proactive-image` to send pictures), formulas (the `$`
delimiters are stripped and the content shows as-is, not as math).

Italic is hard to notice in Chinese text; it was confirmed with English.
Results above are from the Android WeChat client — other clients /
versions may differ.

## How it differs from similar projects

There are already plenty of iLink projects on GitHub: SDKs
([corespeed-io/wechatbot](https://github.com/corespeed-io/wechatbot),
[epiral/weixin-bot](https://github.com/epiral/weixin-bot)) meant to be used
as libraries, and Claude Code bridges
([crazynomad/weixin-claude-bot](https://github.com/crazynomad/weixin-claude-bot))
that turn WeChat into a remote control for a coding tool.

This repo connects **Muse the personal assistant itself** — an assistant with
long-term memory, goals and reminders that reports back proactively — not a
coding CLI or a bare LLM API. So the focus is not library design, but **the
pitfalls a real assistant hits when it lives on WeChat**: burst merging,
duplicate-send prevention, nag-once token expiry, and an at-least-once
queue that may redeliver but never silently loses a message. Steal away.

## Architecture

```
WeChat ──> iLink server ──getupdates long poll──> ilink.py poll
                                                       │ new messages to disk
                                                       ▼
                                               pending queue ──> assistant/worker
                                                       │ merge bursts, compose reply
                                                       ▼
                                               ilink.py send ──> WeChat
Proactive push: any program ──> ilink.py proactive (cached context_token) ──> WeChat
```

Two polling drivers sharing the same `ilink_core/engine.py` durable queue,
crash recovery, and closed-loop alerting:

| Driver | Best for | Entry point |
| --- | --- | --- |
| Standalone two-thread daemon (production-ready) | any Linux server / VPS / Docker | `daemon.py` |
| Muse hook (zero-`jq` thin wrapper) | the Muse runtime (used in production) | `examples/muse-hook/` |

> Note: `daemon.py` runs as a production two-thread Poller/Worker runtime:
> calls `ilink_core` in-process (reusing HTTPS Keep-Alive with zero subprocess
> overhead), shares the durable `ilink-pending.json` queue with instant startup
> crash recovery, replaces the old 25s blocking wait with short debounce
> (`ILINK_DEBOUNCE_SECS=1.5`) + pre-send queue re-check (up to 3 rounds), shares
> the `alert-state.json` loop (with optional `ILINK_ALERT_CMD`), and drains
> cleanly on `SIGTERM`. Pass `--legacy` for the old synchronous loop.

Only one driver may run at a time, enforced by a shared driver lock
(`ilink-driver.lock` in the hook state dir): the first driver wins
and the latecomer stays quiet — the daemon refuses to start when
the hook heartbeat is fresh, and a hook run that cannot take the
lock exits without polling or waking.

## Quick start

```bash
pip install -r requirements.txt

# 1. QR login (prints a QR image path; scan it with WeChat)
python3 ilink.py qrcode
python3 ilink.py login <qrcode-id>     # session saved to data/session.json

# 2. Bind the owner (required): open the 10-minute binding window, then
#    send the bot any message. The first sender becomes the Owner and
#    gets a four-part welcome confirming the binding (the fourth asks
#    about subscribing to release reminders); on BIND_TIMEOUT
#    just run the command again to reopen the window.
python3 ilink.py bind

# 3. Start long polling (--echo is a demo handler: parrots everything back)
python3 daemon.py --echo

# Now send the bot a couple of WeChat messages in a row —
# you'll get a single merged reply
```

To have an LLM write the replies (any OpenAI-compatible API: OpenAI,
DeepSeek, Qwen, Moonshot, a local Ollama, ...), use `--llm` mode instead —
configuration is all environment variables:

```bash
LLM_API_KEY=sk-... python3 daemon.py --llm
# optional: LLM_BASE_URL (default https://api.openai.com/v1),
#           LLM_MODEL (default gpt-4o-mini), LLM_SYSTEM_PROMPT
```

`--llm` is an example handler: per-user context of the last 10 messages,
stdlib only. For an agent setup with tools and long-term memory, see
`examples/muse-hook/`.

Docker works too — this route is mainly for **self-hosting on your own
VPS / NAS**: run the standalone `daemon.py` on a server around the clock,
independent of a Muse environment. (Deploying inside Muse uses the
AGENTS.md route above — no Docker needed, and Muse sandboxes usually
don't have Docker anyway.) Session and media persist in the `./data` volume:

```bash
docker compose run --rm bot python3 ilink.py qrcode        # QR login, once
docker compose run --rm bot python3 ilink.py login <qrcode-id>
docker compose run --rm bot python3 ilink.py bind          # message the bot within 10 min to bind the owner
docker compose up -d                                       # --echo by default
```

Command cheat sheet:

```bash
python3 ilink.py --version                              # print client & channel version
python3 ilink.py bind                                   # bind the owner (10-min window, first sender wins)
python3 ilink.py poll                                   # fetch one round of new messages (JSON)
python3 ilink.py send <user_id> <context_token> -       # reply (body via stdin)
python3 ilink.py proactive <user_id> -                  # proactive push (body via stdin)
python3 ilink.py typing <user_id> <start|stop>          # show/cancel "typing…"
python3 ilink.py send-image <user_id> <ctx> <image>     # reply with an image
python3 ilink.py send-file <user_id> <ctx> <file>       # reply with a file
python3 ilink.py send-video <user_id> <ctx> <video>     # reply with a video
python3 ilink.py proactive-image <user_id> <image>      # proactively push an image
python3 ilink.py proactive-file <user_id> <file>        # proactively push a file
python3 ilink.py proactive-video <user_id> <video>      # proactively push a video
python3 ilink.py version-check [--notify]              # check upstream latest Release (--notify: subscribed owners only)
python3 ilink.py subscribe <owner_id>                  # opt in to update reminders
python3 ilink.py unsubscribe <owner_id>                # opt out of update reminders
python3 ilink.py update-to <tag> [--hook-dir <dir>]    # install a Release tag (archive/single-file two-phase verify + rollback)
python3 ilink.py rollback [--hook-dir <dir>]           # restore from newest .bak-* snapshot dir or backup
python3 ilink.py watchdog [--max-age-mins N] [--json]  # hook heartbeat watchdog (default 30 min, JSON output optional)
python3 ilink.py health [--offline] [--json]           # self-check (exit 0/1/2, JSON output optional)
python3 ilink.py stats [--json]                        # offline snapshot (no server calls, JSON output optional)
python3 ilink.py preflight [--json]                    # pre-login environment check (JSON output optional)
python3 ilink.py rotate-chatlog                        # archive past-month chatlog lines (locked atomic writes)
python3 ilink.py prune-media [--dry-run]               # media retention cleanup (default 30 days + 500MB)
python3 ilink.py smoke-test [--no-send] [--json]       # end-to-end self-check (JSON output optional)
python3 ilink.py hook-tick [--format shell|json]       # run one full Muse hook cycle in a single Python process
python3 ilink.py warm-wait                             # low-latency warm wait (default 1.0s check + 10s heartbeat)
```

The data directory defaults to `./data/` and can be overridden with the
`ILINK_DATA_DIR` environment variable.

## Known limitations (the fine print, up front)

- **Outbound voice bubbles don't work (upstream limitation, awaiting
  official support)**: the bot can *receive* voice messages (with WeChat's
  transcript attached), but *sending* them is silently dropped server-side
  by the iLink channel — the API returns success, yet the message never
  renders in the client. Reproduced by this project and several
  independent SDKs. This is a limitation of Tencent's channel, not of
  this implementation; it has been requested in Tencent's official repo
  (Tencent/openclaw-weixin #91, #282) and remains unimplemented. A
  complete `send-voice` implementation (full SILK pipeline) ships in
  this repo and will start working the moment the channel allows it.
  Until then, audio can still be delivered as a file or video message.
- **Tool-call progress messages don't go through (defined by the
  protocol, ignored by the channel)**: the iLink protocol does define
  these — message types 11 (`tool_call_start_item`) and 12
  (`tool_call_result_item`) — and Tencent's official plugin sends one
  each time the model calls a tool (a start message and a result message
  carrying the tool name and a completed/failed/blocked status), meant
  to render as "calling tool X…" progress in WeChat. Tested (Oct 2026):
  sending them exactly as the official `reply-progress-sender.ts`
  constructs them, with the envelope matching the official `send.ts`
  field by field (message_type=2, message_state=2, tried with and
  without run_id), the server answered HTTP 200 both times but with an
  empty body and no message_id; the same envelope carrying plain text
  returned a message_id normally. Conclusion: the server never creates
  a message for this item type, so the client has nothing to render —
  this is the channel not accepting them, not the client failing to
  display them. Unlike outbound voice (API reports success, client
  never renders), tool progress fails one step earlier: no message is
  created at all. No workaround for now; while the worker is busy, the
  "typing…" indicator remains the only progress signal.
- **Outbound quotes don't work (channel-side, tested)**: the bot can
  restore messages you quote (local quote cache), but it cannot send a
  quoted reply itself. Tested (Oct 26, 2026): adding `ref_msg` to
  sendmessage in both shapes seen on the inbound side (nested
  `message_item.msg_id` and flat `msg_id`) — the server returned a
  message_id and delivered both times, but WeChat rendered them as plain
  messages with no quoted original above. No quote field exists in the
  sendmessage structures of three independent SDKs either. Conclusion:
  the outbound message schema has no quote concept at all — this is not
  a formatting issue. Inbound and outbound are asymmetric: inbound full
  quotes carry only the quoted msg_id (svr_id is just a fallback lookup
  for refs that carry only svr_id), while outbound has no corresponding
  field. This project therefore does not implement outbound quoting, and
  does not fake it by pasting the original text into the message body.
- **Session lifetime is uncertain**: early community reports suggested
  roughly 24 hours, but in production a single login here has stayed valid
  for 3+ days (Oct 2026); it may vary by account. Expiry means a human has
  to re-scan the QR code (this repo only implements "notify once" —
  re-scanning is still manual).
- **Bots only see messages sent to the bot**: iLink is a separate bot
  identity. It cannot see your main account's messages, contacts, or
  Moments — the official protocol simply has no such endpoints. Anyone
  claiming otherwise is using a reverse-engineered protocol (with ban risk).
- **Your egress network needs to be stable**: cross-border links
  occasionally cut long-polling connections; the client must back off and
  reconnect (handled here — `POLL_ERROR` lines in the log are regulars and
  harmless).
- **Updates: code auto-upgrades, the contract (AGENTS.md) does not**:
  after subscribing to release reminders, a new release brings a WeChat
  notification with a summary, and replying "安装更新" installs the new
  ilink.py and hook scripts in the background (verify everything first,
  then swap everything, roll back on failure, state files never
  touched). But AGENTS.md currently cannot auto-upgrade and must be
  changed manually — whenever a release changes the contract, the
  updater downloads the new AGENTS.md to AGENTS.md.new in the deployment
  directory for reference, and the post-update message says so
  explicitly. Only release tags are installed, never the latest code on
  main, and never from an arbitrary URL.
- **In-chat slash commands: not implemented**: unlike Telegram, WeChat
  shows no command menu when you type `/` — a slash command is just
  plain text with no discovery entry point. The bot is an LLM, so
  natural language already covers the same intents ("how are you
  doing?", "forget what I said above"); actions that must execute
  exactly (subscribe/unsubscribe/install update) use exact keyword
  matching instead of slashes.

## Incident log: the night the bot sent "--key"

At 00:11 on Oct 27, 2026, the owner told the bot good night before bed
("a 醇我涂完了，我要睡觉了，晚安" — night routine done, off to sleep).
The bot meant to reply "涂完就好，晚安，好好睡" (nicely done, good
night, sleep well). What actually arrived was this:

  <img src="docs/key-incident.jpg" alt="Screenshot of the bot replying '--key' to the owner's good night" width="300">

What happened: the worker dropped the `-` text placeholder while
assembling the send command, so the dedup flag `--key` slid into the
text slot — and the bridge, which validated nothing about the text,
sent it verbatim. The guard added afterwards: send/proactive now
validate the text before any API call, and empty text or text starting
with `--` is refused outright and only logged as refused. A malformed
call now fails loudly instead of delivering a flag as a message.

## Security notes

`data/session.json` is a **login credential**, equivalent to a password: keep
it local, it is already in `.gitignore`, and **never commit or share it**.
The same goes for chat logs and the contacts cache.

**Owner allowlist (enforced in code)**: `owner_ids` in `data/owner.json`
is the only set of senders that can wake the bot (several accounts of the
same human are fine; `owner_id` is the primary). Anyone else's messages
are dropped at poll time: never queued, never waking the agent, never
written to the contacts cache, media never downloaded. The sender's id
is only recorded in `data/unknown_senders.json` for manual approval.
With no `owner.json` at all, **everyone is denied** — complete step 2 of
the quick start (`bind`) first. The binding window is a setup-time,
10-minute affair — never leave one open unattended.

## Acknowledgments

The human-like reply polish borrows ideas — not code — from the
following projects (what was *not* taken is noted too, so nobody
mistakes this for a copy):

- [ElmerAlan-an/human_chat_operit](https://github.com/ElmerAlan-an/human_chat_operit) — short colloquial sentences, a reply self-checklist, anti-repetition; its slash-command system and persona roleplay were not adopted
- [oaa529/zhichi](https://github.com/oaa529/zhichi) — a realism engine's message splitting, typing rhythm, and emotional continuity; its deliberate typos and take-backs were not adopted
- [huihuihenqiang/WeClone-llm](https://github.com/huihuihenqiang/WeClone-llm) — sentence-by-sentence replies; its hard punctuation splitting (which strips punctuation) was not adopted
- [Napus-BackendDev/GenieAi-ChatBOT](https://github.com/napus-backenddev/genieai-chatbot/blob/HEAD/CLAUDE.md) — separator-based bubble splitting plus length-scaled pauses in its dispatcher; the pause tiers are not implemented yet, reference only
- [freestylefly/openclaw-wechat](https://deepwiki.com/freestylefly/openclaw-wechat/4.5-reply-dispatcher) — Reply Dispatcher chunking and delivery timing
- [molang163/chinese-natural-reply](https://github.com/molang163/chinese-natural-reply) — conclusion first, plain language, no defensive hedging
- [speak-human-tw](https://www.typingmind.com/skills/raymondhou0917-speak-human-tw) — facts first, then de-AI the wording, then add human flavor
- [Treasure-hub-agent/ai-with-u](https://github.com/Treasure-hub-agent/ai-with-u) — time-gap awareness: resume naturally after a night or days away
- [kroxchan/xinyi](https://github.com/kroxchan/xinyi) — an emotion state machine (no abrupt emotional flips, negative tones fade slowly, gradual transitions) and a five-dimension authenticity self-check; its learn-a-person / decrypt-chat-history approach was not adopted

The protocol itself comes from Tencent's official iLink / openclaw-weixin
ecosystem. WeChat decryption, desktop automation, and chat-history
fine-tuning clones were all deliberately not used.

## License

MIT
