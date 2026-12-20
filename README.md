<p align="center">
  <img src="logo.png" alt="Failovarr" width="96" height="96" />
</p>

<h1 align="center">Failovarr</h1>

<p align="center">
  <strong>Cross-provider channel consolidation with failover for Dispatcharr.</strong>
</p>

<p align="center">
  <a href="#what-it-does">What it does</a> · <a href="#how-matching-works">Matching</a> · <a href="#channel-groups">Groups</a> · <a href="#epg--logos">EPG</a> · <a href="#ppv--live-event-failover">PPV</a> · <a href="#install">Install</a> · <a href="#settings">Settings</a> · <a href="#actions">Actions</a>
</p>

<p align="center">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-blue" />
  <img alt="Python" src="https://img.shields.io/badge/python-3-3776AB?logo=python&logoColor=white" />
  <img alt="Dispatcharr" src="https://img.shields.io/badge/dispatcharr-plugin-1d9bf0?logo=plex&logoColor=white" />
  <img alt="Manifest" src="https://img.shields.io/badge/manifest-GPG--signed-brightgreen" />
</p>

---

## What it does

If you run two IPTV subscriptions as mutual backups — say **Trex** and **Strong** —
each one auto-syncs its own full channel list, so you end up with two parallel
universes of the same channels. **Failovarr unions them into one channel set with
cross-provider failover:**

- **One channel per real channel.** Both providers that carry it get their streams
  stacked as failover (priority order), so a connection outage or an in-use
  connection on one provider transparently falls over to the other.
- **Nothing is lost.** A channel only one provider carries is still kept
  (single-source), never dropped.
- **Category groups preserved.** Channels keep the provider's own categories
  (News / Sports / Locals / Entertainment / 24-7 / …) so your client stays navigable.
- **Locals merged by callsign.** US ABC/NBC/CBS/FOX affiliates match on their
  callsign (`WSB`, `KOMO`), the only stable cross-provider identifier — even when the
  same affiliate is packaged under two different provider groups.
- **Adult split.** Adult channels route to a `+18` profile only; everything else
  lands in both the base and `+18` profiles.
- **Free EPG + logos.** Each channel is mapped to a real guide entry by name (across
  every EPG source you've added) and a refresh pulls schedules and applies channel
  logos in one pass.
- **Optional PPV / live-event failover.** Surface live PPV events and merge the *same*
  event across both providers into one failover channel, so it doesn't drop mid-event.

It reconciles **in place** — a daily run adds new channels, refreshes failover
ordering, re-groups, and prunes only channels gone from *every* provider, so your
channel numbers, EPG mappings and manual tweaks are preserved. It **never
wipe-and-rebuilds** (a channel-collapse safeguard skips destructive work if a
provider outage suddenly empties your list), so it's safe to run unattended daily.

## How matching works

Providers name the same channel almost identically — they differ only by the
separator and quality decoration:

```
Trex:    US| CNN HD          Strong:  US: CNN HD
Trex:    US| DISCOVERY WEST HD    Strong:  US: DISCOVERY WEST HD
```

So the matcher is a **normalize-and-group**, not fuzzy scoring:

- Strip the region prefix (`US|` / `EN|`), NFKD-fold superscripts (`ᴴᴰ` → HD,
  `ᴿᴬᵂ` → RAW), drop quality tags (`4K/UHD/FHD/HD/…`), collapse to an uppercase key.
- **Keep** non-region prefixes (`GO|` / `PRIME|` / `MU|`) in the key so distinct feeds
  don't over-merge, along with East/West and trailing numbers. A trailing `+` is kept
  too, so `AMC` and `AMC+` stay separate channels.
- **Local stations** key on callsign; city labels are inconsistent and sometimes
  wrong, so they're never used for matching.
- **PPV / event groups are skipped** by the normal consolidation (see
  [PPV](#ppv--live-event-failover)) — their dated one-off names would spawn thousands
  of stale channels.
- **Event slots stay put.** Some providers sell league packages as numbered slot
  channels whose *name* carries the day's game (`NFL | 05 - 1pm Bears at Packers`,
  `NCAAF 52: …`, `:MLS 07`, `… | US: NBA PASS PPV 9`). Keyed by name, each new game would
  make a new channel. Failovarr recognises a slot package (a series of ≥3 numbered slots
  from one provider) and keeps **one channel per slot** — steady number for guides/DVR,
  only the name follows the event, idle slots kept. Slots never pair across providers
  (slot 05 on one provider isn't slot 05's game on another); for same-game failover,
  turn on **Send event slots to PPV** (below).
- **Foreign channels are filtered** — by country prefix *and* non-Latin script — so a
  German or Arabic feed never pollutes the list, while US-market channels (including
  Spanish-language networks like Telemundo/Univision) are kept.

The union of every distinct key from any provider becomes the channel set. It's a
dictionary group-by: it runs in **seconds**, is safe to run daily, and never produces
the confident-but-wrong matches fuzzy scoring does.

## Channel groups

Each channel takes the (cleaned) category group of its **primary** provider's stream,
so your client keeps the provider's own taxonomy instead of one giant list. The
region prefix is stripped so trex's `US| PRIME` and strong's `US: PRIME` merge into
one `PRIME` group, superscripts are folded, and — with **Tidy group names** on
(default) — a trailing `NETWORK`/`CHANNEL`/`TV` is dropped so `ABC NETWORK` and `ABC`
become one `ABC` group. Local affiliates group under their network (`ABC`, `NBC`, …).

## EPG + logos

With **Match EPG guide + logos** on, each channel is matched by name to a real guide
entry (dummy placeholders excluded, `.us` preferred for North America) across **every
EPG source you've added in Dispatcharr** — then a single refresh pulls schedules
**and** applies each channel's logo. Timeshift feeds (`CINEMAX EAST`) fall back to the
base guide. It's deterministic (exact matches only — never fuzzy), and it respects
manually-fixed guides.

> **Coverage tip — US locals.** A generic guide like myepg.top covers major
> cable/national channels well but is thin on US **local affiliates** (and has nothing
> for 24/7 loops — those have no schedule). To fill in your locals, add a **US-locals
> XMLTV** as a second EPG source in Dispatcharr. Failovarr has first-class support for
> these: US-locals feeds name each entry by station **callsign** (`KCEN-DT`, `WHDC-LD`),
> and Failovarr matches your local channels by callsign automatically — guide *and*
> logos, no plugin settings to change (it matches across all your EPG sources at once).
>
> A popular free option is **EPGShare**'s US-locals file:
>
> ```
> https://epgshare01.online/epgshare01/epg_ripper_US_LOCALS1.xml.gz
> ```
>
> They also publish `epg_ripper_US2.xml.gz` (national/cable) and `epg_ripper_US_SPORTS1.xml.gz`;
> EPGShare rotates filenames occasionally, so grab the current ones from
> <https://epgshare01.online/epgshare01/>. For the most robust US/Canada local coverage,
> **Schedules Direct** (paid) is the gold standard.

## PPV / live-event failover

*Experimental, opt-in — off by default.* Turn on **PPV events** to surface live PPV
events (normally skipped) as channels, and merge the **same event across both
providers** into one failover channel so it doesn't drop mid-event.

- Parses each provider's event name into an order-independent key — a `A vs B` matchup
  or a normalized title for races/single events (`ITALY: RACE`) — so trex and strong,
  which resell the same upstream with near-identical names, pair on the same event.
- Idle (`NO EVENT`) slots and finished events are filtered out.
- **Completely separate from your stable channels:** its own channel-number range
  (default `90000+`), grouped per package, and excluded from the stable set's health
  accounting — so PPV's fast churn can never disturb your main lineup.
- **Curated:** a light default filter drops only clear junk (high-school, per-team
  duplicate feeds, dead/foreign); racing, college and minor-league are kept. Curate
  further by disabling PPV groups in Dispatcharr (Failovarr only mines *enabled*
  groups) or by editing the skip regex.
- **Refreshes once daily** with the main reconcile by default — your client pulls the
  playlist about once a day anyway, and failover works during *playback* with no
  refresh. Set an intra-day interval only if your client refreshes more often.

**Refresh PPV events** is a clean on/off switch: with PPV events **on** it builds the
event channels; with it **off** it removes them all.

## Group governance

*Opt-in — off by default.* Providers add new category groups (and VOD categories) on
almost every nightly refresh — usually foreign, occasionally a new US shelf worth
having. Dispatcharr's own **auto-enable new groups** defaults *on*, so those silently
went live (that's how a stray `AFR| CABO VERDE` shelf appears). Turn on **Group
governance** to flip that model: new groups arrive **disabled**, and the plugin
watches, classifies, and notifies so you *opt in* instead of cleaning up after a leak.

- **Enforces the safe default.** While governance is on, each run forces Dispatcharr's
  `auto-enable new groups` (live / VOD / series) **off** on every provider account — so
  new groups can't go live behind your back. You don't have to set it yourself.
- **Adding a provider.** A new account's groups are recorded as its baseline, not treated
  as new, and you get one notification. Dispatcharr usually enables everything on a new
  account, and every enabled group becomes channels, so match its groups to what you want
  before the next run.
- **Baseline.** The first run records every current group as the baseline (no noise).
  From then on it only ever looks at **new group names not in that baseline** — the
  *diff*. It never re-examines groups it already knows about.
- **Classify + notify.** Each new group is labelled **keep** or **foreign/junk** using
  *your own* foreign filter — `region_allowlist` + **Always keep US-market** + the
  built-in foreign-prefix / non-Latin-script test — so the verdict follows your region,
  it is **not** hardcoded to the US. One notification (ntfy) per change (no daily spam).
- **You decide** with three actions — **Check for new groups** (report only, changes
  nothing), **Approve new groups** (enable the ones the filter keeps, record the rest as
  seen, and reconcile the kept channels in), **Dismiss new groups** (accept them all
  into the baseline without enabling anything). Or turn on **↳ Auto mode** to auto-enable
  the kept groups and reconcile on every run, hands-off.
- **New groups' channels land the same run.** Dispatcharr only imports a group's channels
  while it's *enabled*, and new groups arrive disabled — so a group enabled after the
  nightly playlist pull would otherwise sit empty for a day. With **↳ Refresh playlist
  after enabling new groups** (on by default), whenever governance enables something
  (auto or Approve) Failovarr refreshes just that provider's playlist, waits for it (up to
  10 min, one provider at a time), then reconciles. It only fires on days something new
  was enabled; the refresh also rebuilds that provider's VOD in the background for a few
  minutes. (From the Approve button this can outlast your browser's timeout and show a
  504 — the run still completes; check *View last results*.)

**Governance only ever *enables* — it never disables a group.** Approve/Auto set groups
to enabled; Dismiss just records them as seen. Nothing here (or anywhere in the plugin)
turns a group off. So a group you enabled by hand in Dispatcharr is safe: it's already
in the baseline, so governance ignores it, and even a brand-new one is only ever
*enabled or left as-is* — never clawed back.

### Keeping a foreign region on purpose

If you *want* a region the foreign filter would normally drop (say you're in Germany, or
want a specific `DE|` shelf), the real lever is **Region prefixes to strip**
(`region_allowlist`) — add the prefix there (e.g. `US, EN, DE`). That does two things at
once: it protects those channels from the foreign filter (so they actually populate) and
strips the prefix from the matching key so the same channel pairs across providers.

Enabling the *group* alone is not enough: the foreign filter runs at the **channel**
level on every reconcile, so a `DE|` group you enable without allowlisting `DE` will show
up **empty** — its channels get dropped as foreign. Add `DE` to the allowlist and they
flow in. (Governance won't fight you either way — see above; it never disables.)

## Install

**Via plugin repo (recommended):** In Dispatcharr go to **Plugins → Repos → Add
repo** and paste:

```
https://raw.githubusercontent.com/roydufek/failovarr/main/manifest.json
```

Then find Failovarr in the available plugins and click install. Updates show up
automatically when a new version is published.

The release manifests are **GPG-signed**. To get the ✓ *Verified Signature* badge in
Dispatcharr, paste the public key below into the repo's **public key** field when you
add it. This is optional — installs work fine unsigned.

<details>
<summary><strong>Failovarr signing public key</strong></summary>

```
-----BEGIN PGP PUBLIC KEY BLOCK-----

mDMEapXFDRYJKwYBBAHaRw8BAQdAWfTghA3bApjxc6xXx4KHyy7XyvxQgHUzvW3E
gLTHPYa0LkZhaWxvdmFyciBTaWduaW5nIEtleSA8ZmFpbG92YXJyQHJveWR1ZmVr
LmNvbT6IkAQTFgoAOBYhBNtMr9OvVES3jVGdmGLm/HE84yd+BQJqlcUNAhsDBQsJ
CAcCBhUKCQgLAgQWAgMBAh4BAheAAAoJEGLm/HE84yd+ln4A/3p4UYwBwv9DqPsa
lNo21V1sZz767cb2EseyyB8RgzqUAPwJAp2kp14jEUcwUBRJtymQrF3fjwcf1XPb
Q+hTvLOrAQ==
=UkuY
-----END PGP PUBLIC KEY BLOCK-----
```
</details>

**Manual zip upload:** Download a release zip (or run `bash build.sh`) and use
**Plugins → Import** to upload it.

**Manual copy:** Copy this folder to `…/dispatcharr/data/plugins/failovarr/`, then
**Plugins → reload**.

## Settings

After installing, enable Failovarr and configure:

**Providers & scope**
- **Providers** — comma-separated M3U account names in failover priority order
  (e.g. `trex,strong`). The first is primary (order 0). Only streams in each account's
  **enabled groups** are considered.
- **Skip these groups (regex)** — PPV/event groups to leave to the PPV feature or
  native auto-sync.
- **Keep event slots as fixed channels** (default on) — one steady channel per league
  package slot; its name follows the day's event. Off = keyed by name (a new channel
  whenever the event changes).
- **↳ Send event slots to PPV instead** (default off; needs PPV events on) — the slots
  leave the regular lineup and become PPV events, so the **same game on two providers
  pairs as failover** (matched by the event, not the slot number). Team, replay and other
  channels in the same groups stay put. Use it when your providers carry the same games;
  idle slots then disappear until they carry an event, like any PPV event.
- **Include 24/7 channels** · **Filter foreign-country channels** / **Always keep
  US-market channels** · **Region prefixes to strip** · **Merge quality variants**
  (HD + 4K → one) · **Skip junk/divider names**.

**Grouping, locals & profiles**
- **Tidy group names** — merge `ABC NETWORK` + `ABC`, drop resolution-only names.
- **Merge equivalent group names** — fold categories that mean the same thing into one
  guide group. One `FROM = TO` pair per line (or comma-separated), case-insensitive on
  the left, applied to the cleaned label. Ships with `SPORT = SPORTS` so a provider's
  singular `US| SPORT` shelf lands in the same **SPORTS** group as the plural one; add
  your own pairs, or clear the box to keep every group exactly as each provider names
  it. Only the pairs you list are merged — nothing is guessed.
- **Detect locals by name** — merge the same affiliate packaged under different groups,
  and file local stations under their network. Beyond ABC/NBC/CBS/FOX, DirecTV-style
  `CITY|` affiliates are grouped under a clean network label (CW, PBS, Telemundo,
  MyNetworkTV, Univision, Independent) instead of a raw provider bucket.
- **Adult split** + **base / +18 profile names** + **adult detection**. The base and
  `+18` channel profiles are **created automatically if they don't exist** (empty, then
  filled by the reconcile) — you don't need to pre-create them.
- **Subset profiles (HDHR / Plex lineups)** — define extra channel profiles that each
  hold only the channels in chosen category groups, for handing a client a small tailored
  lineup via its own HDHR URL. One per line, `name = GROUP, GROUP` (e.g.
  `plex = ENTERTAINMENT`); point the client's HDHR DVR at `/hdhr/<name>/discover.json`.
  Purely additive — your base lineup is never touched — and the profiles are auto-created.
- **First channel number** · **Fallback channel group name**.

**EPG**
- **Match EPG guide + logos** · **Respect manual EPG mappings**.

**Group governance** (see [Group governance](#group-governance))
- **Group governance** — watch for new provider groups/VOD categories, keep them
  disabled, and classify + notify (ntfy) so you approve instead of leaking. Enforces
  Dispatcharr's *auto-enable new groups* off. Off = dormant.
- **↳ Auto mode** — auto-enable the new groups your foreign filter keeps and reconcile
  them in, every run. Off = manual (you approve via the action buttons).
- **Nightly provider health check** (+ **↳ Include the VOD check**) — see
  [Provider health check](#provider-health-check). On by default; alerts only on failure.
- **Retry a failed playlist refresh before the nightly run** (default on) — a provider whose
  last refresh failed gets one more try before the reconcile, so a one-off provider error
  doesn't leave you on yesterday's streams. Only runs on days something failed.
- **↳ Refresh playlist after enabling new groups** — when groups are enabled, refresh that
  provider's playlist and wait so their channels import in the same run (otherwise they
  arrive with the next regular refresh). On by default.

**Schedule & notifications**
- **Daily reconcile time (HH:MM, UTC)** — blank disables. Reconcile only, never wipes.
- **Notifications (ntfy)** — off / on-failure / **on-change** / on-completion, plus the
  **ntfy server URL** (e.g. `https://ntfy.sh` or your own), **topic**, and an optional
  **access token** (`tk_…`, or `user:password`) for a server that needs a login. Any
  setting but Off also sends new-group and provider-check alerts. Priorities follow
  ntfy's scale: 5 channel drop, 4 a failure or something to review, 3 FYI, 2 a quiet
  "nothing changed". Messages over ~3.9 KB are cut (the full report stays in **View last
  results**). On the public ntfy.sh anyone who knows the topic can read it, so use a
  hard-to-guess topic there.
- **Channel-drop safeguard** — urgent alert + skip pruning on a provider-outage
  collapse.

**PPV (experimental, off by default)**
- **PPV events** — master toggle · **PPV categories to skip (regex)** · **minimum
  providers per event** · **PPV / event group match** · **Extra PPV refresh interval
  (0 = daily only)** · **First PPV channel number**.

## Using a subset profile with Plex / Emby / Jellyfin (HDHR)

Dispatcharr emulates an HDHomeRun **per channel profile**, and each subset profile is its
own distinct tuner device — so a curated lineup drops straight into Plex's DVR:

1. Add `plex = ENTERTAINMENT` (or any groups) under **Subset profiles** and run a
   reconcile. This creates a `plex` profile containing only those channels.
2. In Plex → **Live TV & DVR → Set up** → enter the tuner manually:
   `http://<dispatcharr-host>/hdhr/plex/discover.json`
3. For the guide, use the XMLTV URL **with `cachedlogos=false`**:
   `http://<dispatcharr-host>/output/epg/plex?cachedlogos=false`
   — the `?cachedlogos=false` is important: without it the guide hands Plex logo URLs
   proxied through Dispatcharr, which Plex won't cache; with it Plex gets the direct
   source logo URLs and displays channel icons correctly.

Because each profile is a separate HDHR device (unique `DeviceID`), you can define several
lineups (`plex`, `kids`, `sports`…) and add each as its own tuner. The M3U variant is
`http://<dispatcharr-host>/output/m3u/plex` if a client prefers a playlist over HDHR.

## Provider health check

A VPN exit that a provider blocks, an expired sub, or a provider outage often shows up
only when someone presses play. At the end of each nightly run Failovarr checks every
configured provider and **Gotifies only if something is wrong** (every night until it's
fixed):

- **Playlist** — did the last playlist refresh succeed, did it actually run in the last
  day, and did it return streams?
- **Account** — is the subscription still Active and not about to expire (warns at ≤7
  days)? Read from Dispatcharr's last account-info refresh; no extra request.
- **Live** — open up to 3 real live channels (~5 s each); passes if any returns video.
  Its Mbps is shown for information only: a live channel arrives at its own bitrate (a
  "4K" channel can be anywhere from ~8 to ~31 Mbps by encoding), so it can't judge the
  route.
- **VOD** — read ~8 s of up to 3 movies; catches "live works but VOD is blocked from this
  VPN server". Movie downloads aren't bitrate-throttled, so this is **what the exit can
  really carry** — you're **warned if it's below the speed threshold** (default 15 Mbps; a
  4K stream needs ~20–25). One slow movie can just be a slow file, so before warning, the
  nightly check waits ~5½ minutes (some providers refuse a new movie read until the last one
  times out) and reads a **different** movie: fast → passes with a note; slow again → warns.

Each live/VOD line also shows the **time to first byte**; the check allows up to 20 s
(redirected live streams can take that long to start, and shorter waits false-alarm).

It uses Dispatcharr's own URL building and stream validator, so every request takes the
provider's real path (your VPN, a split-exit proxy, …) with the account's user-agent —
exactly as playback would. The live/VOD tests are **skipped if someone is watching** on
that provider, so they never compete for (or kick) a single-connection slot. It runs
**last** in the nightly run because some providers hold an abandoned VOD session for a few
minutes and refuse new connections meanwhile. Run it any time with **Check providers now**.

## Actions

- **Preview (dry-run)** — reports exactly what the reconcile would change, writes
  nothing.
- **Reconcile now** — consolidate in place (add / update / prune by normalized name).
- **Match EPG + logos** — map channels to guide entries and refresh, on its own.
- **Preview PPV events** / **Refresh PPV events** — dry-run / build live PPV channels
  (or remove them all when PPV events is off).
- **Check for new groups** — report provider groups/VOD categories added since the
  baseline, classified keep/foreign, and notify (ntfy) if the set changed. Changes nothing.
- **Approve new groups** — enable the pending new groups your foreign filter keeps
  (foreign/junk stay disabled), record them all into the baseline, and reconcile the
  kept channels in.
- **Dismiss new groups** — accept all pending new groups into the baseline *without*
  enabling any (they stop being flagged and stay disabled).
- **Check providers now** — run the provider health check on demand and show the result.
- **Send test notification** — send one message to your ntfy server and topic and say
  whether it was accepted.
- **Seed / reset** — delete all Failovarr-owned channels and rebuild from scratch (for
  the initial build or a deliberate clean re-seed only).
- **View last results** · **Clear operation lock**.

## Notes

- The container runs in UTC; schedule times are UTC.
- No external dependencies (pure stdlib + Django ORM).
- Failovarr **owns** its channels (the base/`+18` profile members) and reconciles them
  in place; it never mass-deletes as a side effect. The one destructive action, **Seed
  / reset**, is explicit, confirmed, and backed up first. PPV channels are tracked and
  numbered separately and never affect the stable set.

## Publishing a new version

1. Bump `__version__` in `plugin.py` and `version` in `plugin.json`, add a
   `CHANGELOG.md` entry, commit.
2. `git push github main` then `git tag vX.Y.Z && git push github vX.Y.Z`.
3. The `release` workflow builds `failovarr-X.Y.Z.zip`, computes its sha256, refreshes
   `manifest.json` + `plugin-manifest.json`, GPG-signs them, and creates the GitHub
   Release. Dispatcharr instances see the update on their next repo refresh.

The tag (`vX.Y.Z`) must match the version in `plugin.json`, or the workflow fails.
