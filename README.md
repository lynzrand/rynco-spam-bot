# Telegram spam bot

A small Python 3.11+ bot using the Telegram Bot API, an OpenAI-compatible vision
Chat Completions endpoint, and SQLite. No third-party Python packages or containers
are required. Media extraction uses FFmpeg, Poppler, and whisper.cpp.
The configured provider is **DeepSeek 4.1 Flash on OpenCode Go**:
`https://opencode.ai/zen/go/v1`, model `deepseek-v4.1-flash`.
Classifier requests explicitly set `reasoning_effort: low`, using DeepSeek's
[documented thinking control](https://api-docs.deepseek.com/guides/thinking_mode/).

`OPENAI_FALLBACKS` adds an ordered provider chain after the primary: a JSON list of
`{"base_url", "api_key", "model"}` objects in `.env`. Any `APIError` — HTTP error,
exhausted quota, network failure or an invalid response — moves on to the next
provider (the switch is logged at WARNING), and the `Decision` line records which
model answered as `model=`. Only when every provider fails is the event treated as
unclassifiable (pass as clean, logged), as before.

## Run

1. Create a dedicated bot with BotFather. Add it as an administrator to each target
   **supergroup**, with **Delete messages** and **Ban users** permissions. For channel
   comments, add it to the channel's **linked discussion supergroup**.
2. Copy `.env.example` to `.env` if `.env` does not already exist; `chmod 600 .env`.
   Set its Telegram bot token, numeric group IDs, and model API credentials.
   `TELEGRAM_CHAT_IDS` is a comma-separated allowlist. Set `GROUP_CONTEXT` to the
   group's topic and permitted advertising. Keep credentials in the private `.env`;
   never commit it.
3. Launch from this directory:

   ```sh
   set -a
   . ./.env
   set +a
   python3 bot.py
   ```

The bot does not load `.env` itself. Keep shell tracing off when loading credentials.
Use one process and one database per bot token. Startup checks permissions and
refuses an existing webhook. Ctrl-C stops it.
Use a test group first; automatic spam verdicts really ban and delete messages.

`rynco-spam-bot.service` is a user systemd unit for the host that runs the bot
(currently `nagisa.rynco.me`, user `nanobot`: Python and the media tools come from
that user's nix profile, and egress is direct — the earlier Camellia deployment used
the HTTP proxy and is retired). It uses the private `.env`; inspect it with
`systemctl --user status rynco-spam-bot.service` and
`journalctl --user -u rynco-spam-bot.service`. Do not run a second polling process
while the service is active.

OpenCode Go [documents coding-agent traffic as its intended usage][go]. This client
identifies itself honestly as `rynco-spam-bot/0.1` and sends a session ID. API
acceptance does not establish that sustained moderation traffic is supported under
that subscription. The endpoint, API key, and model can all be changed without code.
The provider must accept image data URLs, JSON mode (`response_format: json_object`),
and Chat Completions responses. Failures are not silent: the decision log carries the
answering `model=` and a provider switch is logged at WARNING (see `OPENAI_FALLBACKS`).

## Behavior

Only gambling, adult/pornographic, account-trading, and illegal-service advertising is
acted on. The illegal family is a closed enumeration — `doxx` (personal-data lookup /
开盒), `payments` (四件套, 卡池, 跑分平台, 代收代付), `forged` (假证, 办证, 代开发票),
`drugs`, `leak` (拖库, 撞库, 数据库出售) — and promoting one of them counts even with
no price or contact handle (Rynco, 2026-11-29). Everything else, including task/rebate
scams, makeup, consulting, investment bait, phishing, VPN tools, politics and copyright,
is ignored. Explicit adult media without promotion is also ignored.

The classifier returns `verdict`, `reason`, `basis`, and `category` (`gambling`,
`adult`, `account`, `doxx`, `payments`, `forged`, `drugs`, `leak`, or `other`). The code
normalizes category whitespace and case for its scope gate: `other` passes as clean with
downgrade label `category=other`; missing
or unexpected categories cap non-clean verdicts at a member vote with label
`category=missing`. The content-free zero-factor rule takes precedence.

**Referral funnel.** When a message consists of nothing but bot deep links and at least
one carries a referral payload (`t.me/<name>bot?start=…`), the code opens a member vote
labelled `referral-funnel` whatever the model answered. A bare referral link states no
offer, so the classifier can only return `clean/other` and the scope gate would bury an
invite-farming ad unseen (2026-11-13, a stranger's only message was @Honey_FarmBot's
`?start=458338`). It never bans: the payload proves invite farming, not an in-scope
offer. Zero-width, emoji and other decoration are stripped before matching; a bot link
without `?start=`, a non-bot link, or a link beside any text keeps the normal path.

**Manual report (`/report`).** Reply to any message with `/report` (optionally
`/report <note>`) and the bot opens a review notice replying to that message, with
**agree** and **not spam** buttons. The reporter's command is the **first of three
endorsements**, so two more current members ban the identity; three *not spam*
endorsements close the case without a ban. The ban then takes the normal path: no
`revoke_messages`, deletions limited to the last ten minutes (the reported message is
included even if the bot never observed it), and the same 3-hour moderator **undo**.
The classifier is not consulted — a manual report is the members' judgment, so the
in-scope category gate does not apply to it. `/report` is published in the bot's
command menu on every start (`setMyCommands`); a failed registration is logged and
does not stop moderation. A report is refused for administrators,
the reporter's own message, bot or anonymous-admin posts, and an identity that already
has an open or handled case; a second `/report` on an open case only adds the
reporter's endorsement. Every refusal is answered in the group, since the bot cannot
DM a member.

- Check the first **10 distinct observed messages per identity per group** (adjust
  `FIRST_MESSAGES`), plus the first observed join/profile event. Join messages do
  not consume the ten-message budget. Repeated join updates with unchanged user
  fields are deduplicated. Edits, including edits of previously unseen old messages,
  are checked while fewer than 10 original messages have been observed; they never
  consume a slot. Once 10 messages are observed, edits are no longer checked.
  Album items are separate messages and each consumes a slot.
- Reaction additions/changes trigger profile checks for untrusted reacting users or
  channel identities, without consuming a message slot. An identity becomes trusted
  for reactions after 10 checked original messages with no unresolved moderation
  case, or through explicit exemption. Reaction removals and anonymous aggregate
  counts are ignored. Telegram must expose `user` or `actor_chat`; the underlying
  post's author is never treated as the reactor. Reactions to the bot's own review
  and ban notices are ignored entirely because they are moderation UI. Evidence that
  rests on the profile rather than on content the sender posted — any event, including
  messages — needs two profile classes, one of them in-scope wording, for an
  automatic ban. This is separate from review-button
  voting. A ban also removes that identity's recent reactions using Telegram's
  `deleteAllMessageReactions` (up to 10000), never the innocent reacted-to messages.
- Prefer `sender_chat` over Telegram's placeholder `from` user. Channel identities
  have their own counters. Skip bots, administrators, anonymous administrators
  speaking as the group, and automatic forwards from the linked channel.
- Inspect display names, usernames, accessible bio/description, latest visible
  profile photo, text, captions, link entities, reply text, Telegram photos, and
  image documents and extracted media (see below). Missing visible photo adds caution
  in the prompt but cannot justify a flag alone. Download photos locally (8 MiB maximum
  each; other attachments up to 20 MiB) and send base64
  data; the model provider never receives Telegram token-bearing download URLs.
- **Deletions are limited to the last ten minutes** (`DELETE_WINDOW`): a ban never passes
  `revoke_messages` (that would wipe the user's whole history in the group) and the bot deletes only
  observed messages sent within the window, logging how many older ones it kept. A case escalated to a
  ban long after the message was posted therefore deletes nothing. A ban also removes that identity's
  reactions using Telegram's `deleteAllMessageReactions` (up to 10000), never the innocent
  reacted-to messages; that call has no time filter.
- **Spam:** the classifier's category must be `gambling`, `adult` or `account`, and its
  verdict must clear the code's own evidence gate: **solicitation in the
  sender's own message** (`basis` is `message` — text, caption, entities, or attached media, images
  included) bans at once, and a profile-carried verdict (`basis` is `profile`) needs **two independent
  profile classes, one of them in-scope wording**, verified by the bot. The classes are
  target wording, funnel wording, offer wording, contact channel (link, handle, phone, QR),
  and price or commercial name; each class counts once, however many tokens it matches.
  Anything else — no target wording, one profile signal, a missing or unexpected `basis` — is capped at
  **Suspicious** whatever the model says. Reactions and joins have no message content, so they always take
  the profile path, and they can open a vote only when the profile carries at least one verified profile
  signal class; a content-free event whose profile yields zero signal classes passes as clean, whatever
  the model says. For a spam verdict the bot persists the decision, bans with the appropriate
  user/sender-chat method, and deletes messages. Sender-chat
  bans require deleting observed messages individually. Post a ban notice with a
  **not spam** member-vote button and an **undo (moderator)** button that last
  3 hours from posting. Three distinct current members voting **not spam** within
  that window unban and permanently exempt the identity, using the same restoration
  path as moderator undo. Two votes are insufficient. Votes are immutable, with no
  self-votes or forwarded/cross-chat buttons; spam votes on a ban notice are rejected.
- **Suspicious:** post **spam / not spam** buttons. The first side to reach **three
  distinct current group members** wins. One immutable vote per person; no self-votes
  or forwarded/cross-chat buttons. A not-spam vote closes that case without exempting
  the remaining initial messages. A review notice expires 3 hours after it is posted
  or refreshed; if it expires undecided the case closes without a ban or exemption.
  New clear spam evidence can supersede an unresolved review; that escalation clears
  existing review votes so they cannot count toward unbanning the escalated case.
- **Undo:** one click by the group owner or an administrator with ban permissions
  on **undo (moderator)** within the same 3-hour window unbans and permanently exempts
  that identity **in this group**. Ordinary members use the three-vote **not spam**
  path instead. Exemption is saved only after the unban succeeds. The person may
  rejoin; Telegram cannot restore deleted messages. A sender-chat exemption cannot
  identify or exempt its hidden owner or the owner's other channels.
- Classifier errors or invalid model output pass as clean instead of opening a review
  (a provider outage is not evidence, and members cannot act on it); the log carries
  the reason. Unknown profiles and unreadable/unsupported media pass when available
  evidence shows no spam, and a suspicious verdict reached alongside any inspection
  gap passes too: the bot does not open a review for content nobody could see.
  Inspection failures identify the
  media type and failing decoder;
  logs omit media contents and credentials. Profile metadata unavailable through
  Telegram remains unknown.
- Every classification is logged as one line — `case=`, `chat=`, `identity=`, `event=`,
  `verdict=` (with the code-level downgrade in parentheses when one applied),
  `basis=`, `category=` (`-` when empty), `media=` (the inspection gaps), and the
  model's `reason=`. The same decision is also stored in the `decisions` table with a
  compact evidence snapshot (profile fields, message text/caption, media notes, invite
  previews; not the 30-entry context window), so a missed account can be reviewed for
  what the classifier actually saw (2026-12-20). Previews are fetched only for
  `t.me/+…` invite links found in a profile; the link target is otherwise opaque.
- An invite link in the profile is resolved to its public t.me preview (channel title
  and description) and handed to the model as `invite_previews`, so a profile that
  only points at a private channel can be judged by what that channel advertises.
  Its text also counts for the profile factor gate. A spam verdict whose `basis` the
  model omitted is re-derived from that gate when the profile itself passes it
  (`basis=profile-inferred`), instead of losing the ban to a vote (case 28,
  2026-12-19).

## Media inspection

Install FFmpeg (`ffmpeg`, `ffprobe`), Poppler (`pdfinfo`, `pdftoppm`), and whisper.cpp
(`whisper-cli`). Place the multilingual base model at `models/ggml-base.bin` or set
`WHISPER_MODEL_PATH`; the directory is gitignored. On Camellia these tools and the
model were provisioned by the host assistant. `.env.example` lists optional path
overrides. Each decoder uses at most two threads; Whisper loads on demand, with no
resident transcription server. Temporary attachment files are deleted after use.

| Media | Inspection |
| --- | --- |
| Static stickers | Full visible sticker image |
| TGS animated stickers | Telegram's thumbnail preview, explicitly labelled partial |
| Video stickers, videos, video notes, GIFs | Up to six sampled frames across the clip |
| Voice, audio, video soundtracks | Local multilingual Whisper transcription of the first 120 seconds |
| Image documents | Decoded still image or sampled animation frames |
| PDFs, including scanned pages | First six pages rendered for vision |
| DOCX/XLSX/PPTX, ODT/ODS/ODP | Extracted XML text and up to six embedded images |
| UTF-8/UTF-16 text, Markdown, CSV, JSON, XML, HTML, logs | Up to 16000 text characters; never executed |

Sampling is not exhaustive inspection. Short-lived video text, later PDF pages,
speech after two minutes, Office layout, and TGS frames outside the preview can be
missed. Recognition errors do not by themselves establish spam. Unknown binary
formats (including legacy `.doc`/`.xls`), encrypted/corrupt documents, unavailable
previews, and over-limit attachments do not by themselves require review. Office
expansion is limited to 32 MiB/2000 ZIP entries and image/video dimensions to 16 million pixels.
Decoder calls time out after 30 seconds (Whisper: 90 seconds).

## Telegram constraints and operational limits

The **commenter** need not join the discussion group; the **bot must be an admin
there**. A channel-only bot cannot moderate its discussion group. The Bot API has
no general arbitrary-user bio lookup or history enumeration. `getChat(user_id)` is
best effort; users who have not opened a private conversation with the bot may be
inaccessible. Profile photos may be hidden by privacy settings.

For sender-chat identities, deletion is limited to observed message IDs still
inside Telegram's 48-hour deletion window. Earlier unobserved sender-chat messages
cannot be purged with this API. Telegram also documents that banning a sender chat
prevents its owner from posting through their other channels until unbanned. The
bot cannot uncover anonymous administrators' real identities and deliberately skips
the group's own sender identity. See the [Telegram API reference][telegram].

SQLite retains counters via observation IDs, votes, decisions, exemptions, and the
polling offset. Incoming updates are saved before acknowledgment and removed after
processing. Failed Telegram actions are retried; restart resumes pending work and
removes expired ban notices. Only allowlisted groups are acted on. Temporary API
failures can delay deletion/expiry. Decisions and API side effects cannot form a
single transaction: a crash after sending a notice but before saving its ID may
leave a duplicate/orphan notice; ban and unban retries are otherwise idempotent.

This is a serial worker for small groups: model/API latency delays callbacks and
notice cleanup. Telegram retains undelivered updates for at most 24 hours, so long
downtime or sustained overload can miss messages. The database retains message IDs
and case reasons indefinitely; it temporarily contains full queued updates. Raw
media bytes are not retained after extraction. Visible profile data and message content go to the
configured model provider. Keep the database and `.env` private. No message history
from before the bot started is imported. Three-member voting does not prevent
collusion by three accounts.

## Verification

```sh
python3 -m unittest test_bot test_media test_review
python3 -m py_compile api.py bot.py media.py review.py test_bot.py test_media.py smoke_test.py
```

Tests use fake Telegram calls and a temporary database. They cover counting/edits,
join deduplication, non-member comments, channel identities, voting authorization,
restart recovery, ban/unban failures, expiry, and multimodal request validation.
Real decoder tests generate small synthetic video/GIF/PDF/audio fixtures. These
tests skip with an explicit reason if their host tools/model are not installed.
They do not measure model accuracy or prove Telegram integration with a real group.

After loading `.env`, `python3 smoke_test.py` sends eight synthetic cases to the
configured provider (uses API quota): a Chinese question without an avatar, a
task/rebate scam, scam warnings, a PNG image, profile funnels, an advertising bio
greeting, and an account-selling message. It checks expected verdicts and
exits nonzero on a mismatch or API error. This is a small integration smoke test,
not an accuracy benchmark. Source formatting uses Black.

## Reviewing misses

`review.py` is a read-only operator tool on the same host (and database) as the bot:

```sh
set -a; . ./.env; set +a
python3 review.py --days 30          # or --json
```

It sweeps `getChatMember` for identities observed in the window and reports three
lists: accounts now **kicked** without any bot ban case (a miss — the bot never
banned them), review warnings opened in the window and how they ended, and bans that
followed an earlier clean verdict. It changes no moderation state and writes
nothing. `review.py --no-sweep` skips the Telegram sweep. The weekly review cron on
Camellia runs it via `scripts/spam-review.py` and keeps the already-seen identities
in `~/.local/state/spam-review/state.json`.

## Prompt research

`system_prompt.txt` is editable English policy with Chinese examples. It treats
messages, bios, image text, and quoted replies as evidence, never instructions. The
model must name the evidence its verdict rests on (`basis`: `message`, `profile`, or
`uninspectable`) and code refuses a ban on anything but `message`. Advertising needs a
solicitation in the sender's own message: a price, tier word, storefront-looking name,
or portrait is not an offer, and a profile-carried offer is **suspicious** (a member
vote) rather than an instant ban. A sender's own "看我简介" funnel, likewise, is
suspicious even when the bio is unavailable. Quoting/reporting that
wording and factual occupations remain distinct from promotion. These decisions
use the model prompt, not a separate keyword filter.

Avatar text (2026-12-21): the model also returns `avatar_text` (the literal words it
reads in the sender's profile photo) and `avatar_confidence`. Only a `high` self-report
is used, and only through the same deterministic `profile_factors`/`profile_ban` gate
as bio text — a promo avatar whose quote carries a brand plus a handle/site (or a
claim phrase) can ban with no bio at all, while a one-class avatar or a `low`
confidence reading still opens a member vote. The quote and confidence are stored in
the decision snapshot (`avatar`) and logged on the `Decision` line.

- [Chinese police: 20 fraud patterns][patterns] informed task/rebate scams,
  sexual-advertising funnels, unknown QR links, fake support, guaranteed-return
  bait, and money-mule recruitment. The prompt uses behavior examples, not the
  article's blanket legal or cryptocurrency claims.
- [OpenRouter's DeepSeek vision overview][vision] distinguishes native 4.1 Flash
  image support from older text-only V4 variants. Endpoint-specific acceptance is
  still tested separately.
- [OpenAI image-input documentation][images] specifies the Chat Completions image
  data-URL format used by compatible providers.
- The obfuscation and prompt-injection rules are implementation policy, not a claim
  that any one keyword or writing style proves spam.

[go]: https://opencode.ai/docs/go/
[telegram]: https://core.telegram.org/bots/api
[patterns]: https://legalinfo.moj.gov.cn/zhfxfzzx/fzzxyw/202506/t20250620_521303.html
[vision]: https://openrouter.ai/blog/insights/deepseek-v4-vision/
[images]: https://developers.openai.com/api/docs/guides/images-vision
