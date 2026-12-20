# Changelog

## v0.7.0

- **Notifications now go to ntfy instead of Gotify.** Gotify support is removed. If you used
  Gotify, your old settings no longer do anything: open the plugin settings, set the
  **ntfy server URL** (`https://ntfy.sh` or your own), a **topic**, an optional **access token**
  (`tk_…` or `user:password`) and **when to notify**, save, and press **Send test notification**.
  Every alert you had before still exists: the nightly result, new groups, a new provider, a
  failed provider check and the channel-drop safeguard.
- Priorities use ntfy's 1–5 scale: **5** a channel drop (pruning skipped), **4** a failed run,
  a failed provider check, or new groups/a new provider waiting for you, **3** a normal run with
  changes or groups auto mode already enabled, **2** a run with nothing to do. Each message has a
  tag (it shows as an emoji in the ntfy app) and the Failovarr icon.
- Long reports are cut at ~3.9 KB, under ntfy's default limit, at a line break; the full
  report is always in **View last results**.
- **New button: Send test notification.** It only reports success when ntfy confirms the
  message (an `http://` address that redirects to `https://` used to look like it worked).
- **Off now means off.** New-group and new-provider alerts used to go out even with
  notifications set to Off; now only the channel-drop safeguard ignores that setting.

## v0.6.8

- **Cleaner channel names for IPTV players.** Some players stumble on symbols and invisible
  characters in names. Channel, slot, PPV event and group names now drop decorative symbols
  (`❄`, `ⓧ`, `®`), invisible control characters, and the broken-character mark a provider leaves
  when its own text encoding fails (`FIANC�`). Curly quotes and backticks become `'`, long dashes
  become `-`, and one common encoding mix-up (`â€™`) is repaired. Box-drawing bars used as
  separators (`┃US┃ NAME`) now read as a normal prefix, so the region tag is removed like `US| NAME`.
  Channel matching is unchanged; existing channels with such names are renamed on the next run
  (channels you renamed yourself are left alone).

## v0.6.7

- **Providers that wrap the region tag in pipes now match.** Some providers name channels
  `|US| TLC WEST` where others write `US| TLC WEST` or `US: TLC WEST`. The leading pipe hid the
  region tag, so those channels never paired with the same channel from your other providers
  (they became separate channels) and their groups showed up as `|US| NEWS`. A pipe-wrapped tag now
  reads exactly like a bare one, for channel matching, channel names and group names. Providers
  that don't use this style see no change.

## v0.6.6

- **Fix: the nightly run could run twice.** Two web workers checking the schedule in the same
  millisecond could both start the run: the run lock was created empty and filled a moment later,
  and a worker that read it in between took it for a leftover, deleted it and ran too. You'd see
  every nightly notification twice, and both runs created the same new channels, leaving untracked
  duplicates that are never cleaned up. The lock now appears with its contents in one step, and a
  just-created lock is never treated as a leftover. If you got doubled notifications, look for
  duplicate channels (same name and number) created at that run.

## v0.6.5

- **A slow movie read is re-checked before it alerts.** The nightly provider check reads one
  movie, and one slow file looked the same as a slow VPN exit. Now, when the read is below the
  speed threshold, the check waits ~5½ minutes (some providers refuse a new movie read until
  the previous session times out) and reads a different movie. Fast → passes, noting the first
  title was slow. Slow again → warns as before. The re-check only runs on nights a read was
  slow, and only in the nightly run; the "Check providers now" button says one title was slow.

## v0.6.4

- **Fix: provider credentials could appear in a health alert.** When a playlist refresh failed,
  the provider check quoted Dispatcharr's error text, which can include the full request URL
  with your provider username and password. URLs are now removed from every health-check
  detail before it reaches the log, Gotify or the screen. If you've had a "last refresh FAILED"
  alert, check it for credentials and delete it.
- **The nightly provider check now logs its full detail**, one line per check, so a warning
  can be read from the Dispatcharr log and not only from Gotify.

## v0.6.3

- **Fix: adding a provider no longer floods group governance.** A newly added account's
  whole catalog counted as "new groups", so auto mode would enable all the non-foreign ones.
  Governance now records a new account's groups without touching them and sends one
  notification saying how many are enabled. Dispatcharr usually enables everything on a new
  account and every enabled group becomes channels, so review them before the next run.

## v0.6.2

- **Nightly run retries a failed playlist refresh.** If a provider's last refresh failed (a
  one-off provider error at refresh time, say), the nightly run refreshes it once more before
  reconciling, so a single bad moment doesn't leave you on yesterday's streams and PPV events
  all day. Nothing extra happens on days nothing failed. The notification reports the retry;
  if it still fails, the provider health check alerts as usual. New setting **Retry a failed
  playlist refresh before the nightly run** (default on).

## v0.6.1

- **New option: Send event slots to PPV instead** (default off; needs PPV events on). The
  event slots from v0.6.0 leave the regular lineup and become PPV events, where the **same
  game on two providers pairs as failover** — matched by the event, never by slot number.
  Only the slots move: team channels, replays and anything else in the same groups stay in
  the regular lineup (routing whole groups to PPV would drop them). The lineup and the PPV
  feature use one shared slot detector, so a stream is always in exactly one of the two.

## v0.6.0

- **Event slots are now fixed channels.** Providers sell league packages as numbered slot
  channels whose name carries the day's game (`NFL | 05 - 1pm Bears at Packers`,
  `NCAAF 52: …`, `:MLS 07`, `… | US: NBA PASS PPV 9`, `TC+ 100:`). Matched by name, every new
  game made a new channel (new number, nightly create/prune churn). Failovarr now spots a slot
  *package* — at least 3 numbered slots with the same label from one provider — and keeps
  one channel per slot: the number stays, only the name follows the event, and idle slots
  ("NO EVENT STREAMING") are kept as e.g. `NBA PASS PPV 11` instead of disappearing. Slots
  never pair across providers (slot numbers don't line up between providers); for same-game
  failover, point the PPV feature's group match at those groups.
  New setting **Keep event slots as fixed channels** (default **on**). Upgrading adopts the
  channels that already exist for those slots, so they keep their numbers. Manual renames
  are still respected.
- Provider-check log line no longer shows ⚠️ when everything passed.

## v0.5.4

- **Fix: the nightly run could start inside a Dispatcharr background worker.** Dispatcharr
  loads plugins in every Celery worker it spins up, and each copy started Failovarr's
  scheduler. Whichever process noticed 10:00 first ran the job — sometimes a Celery worker,
  where the run's log lines never reach the Dispatcharr log, and which Celery can shut down
  when idle (mid-run). The scheduler now runs only in the web workers, so every run is logged
  and can't be cut short by worker autoscaling. No setting changes.

## v0.5.3

- **Provider health check now measures speed.** The **VOD** check reads ~8 s of a real movie
  through the provider's actual path (VPN / split-exit proxy) and reports **Mbps and
  time-to-first-byte**; you're **warned (Gotify) when it's below a threshold** — new setting
  *↳ Speed warning below (Mbps, judged on the VOD read; 0 = off)*, default **15**. Movie
  downloads aren't bitrate-throttled, so this is what the exit can really carry. The **live**
  check shows its Mbps for information only: a live channel arrives at its own bitrate
  (measured "4K" channels ranged 8–31 Mbps on healthy routes), so it can't judge the route.
- **Fix: false "live down" alarms on slow-starting streams.** The first-byte wait was 10 s;
  redirected live streams (and strong at times) take up to ~16 s to start. Now 20 s.
  Thanks to the dispatcharr agent's exit testing for the speed idea and the timeout finding.

## v0.5.2

- **New: nightly provider health check.** At the end of the nightly run, every provider gets
  four checks — **Playlist** (last refresh succeeded, ran within a day, returned streams),
  **Account** (still Active; warns ≤7 days before expiry), **Live** (up to 3 real channels)
  and **VOD** (first bytes of up to 3 movies). A Gotify alert fires **only when something
  fails**, every night until it's fixed, laid out one check per line per provider. Requests go
  through Dispatcharr's own URL builder and stream validator, so they take the provider's real
  path (VPN / split-exit proxy) with the account's user-agent. Live/VOD tests are skipped while
  someone is watching that provider. Runs last, after the reconcile, because some providers
  refuse new connections for a few minutes after a VOD request. Toggles: **Nightly provider
  health check** and **↳ Include the VOD check** (both on). Button: **🩺 Check providers now**.

## v0.5.1

- **Fix: an `AT&T:` channel lineup was filtered out as foreign.** The prefix parser split
  `AT&T` at the `&` and read the first piece, `AT`, as the country code for Austria — so a
  provider's whole `AT&T: …` US lineup (846 streams on one box) was dropped by the foreign
  filter. `&` now stays inside the prefix word, so `AT&T` is its own prefix; genuine `AT|`
  (Austria) channels are still filtered.
- **If your provider ships such a brand-prefixed copy of channels you already have**, list
  it in **Duplicate prefixes to fold** (e.g. `TV,AT&T`) so it merges onto your existing
  channels as failover instead of creating duplicates. Without that, the newly un-filtered
  channels appear as separate channels under their own group.

## v0.5.0

- **New groups' channels now land the same run they're enabled.** Dispatcharr only imports a
  group's channels while the group is *enabled*, and with auto-enable off new groups arrive
  disabled — so the nightly playlist pull that discovers a group imports nothing, and a group
  governance enabled afterwards sat empty until the next day's pull. Now, when governance
  enables groups (auto mode or **Approve**), Failovarr refreshes **just that provider's**
  playlist, **waits for it** (up to 10 min; providers one at a time to avoid same-provider
  404s), then reconciles — so the channels arrive in the same run. Only fires on days
  something new was enabled; a refresh that fails or times out is reported and the run carries
  on (channels then arrive with the next regular refresh). The new-groups Gotify and the
  Check/Approve report show the refresh outcome. Toggle: **↳ Refresh playlist after enabling
  new groups** (on by default).

## v0.4.6

- **New: "Duplicate prefixes to fold".** For when a provider ships a redundant copy of
  your lineup under a flat prefix (e.g. a `TV|` dump of channels you already have). List
  the prefix (`TV`) and those streams **merge onto your existing channels as extra
  failover** — but they never take over a channel's name or group: a non-duplicate stream
  always wins presentation. So `TV| A&E RAW` folds into your `A&E HD` in ENTERTAINMENT
  instead of dragging it into a generic "TV" group. Unlike *Region prefixes to strip*, it
  does not touch the foreign filter. Blank by default.
- **Homoglyph folding.** `_fold` now maps Latin look-alike letters that NFKD leaves alone
  (e.g. `ɪ` U+026A → `I`, so `cɪty` → `cIty`) — providers use these to dodge name cleaning
  and filters. Scoped to Latin-script only, so genuinely non-Latin names still register as
  foreign.

## v0.4.5

- **Reports are now laid out in labelled sections, one metric per line** — no more
  comma run-on lines. Instead of `[done / ppv] PPV: 322 events added, 461 updated, …`
  a run reads:

  ```
  PPV events — done

  Events
    • 322 added
    • 461 updated
    • 295 ended / removed

  Live now
    • 1085 total
    • 296 failover pairs
    • 789 single-source
  ```

  Reconcile runs get **Streams / Channels / Changes / EPG / Health / Backup** sections
  the same way. Built from the stats (not the pre-baked sentence) and mode-aware, so
  each job labels its own numbers and only rows with real data appear. Applies to the
  scheduled-reconcile Gotify and the **View last results** panel.

## v0.4.4

- **Notifications are now multi-line and easy to read.** Gotify handles long messages, so
  every notification is laid out over lines instead of crammed onto one:
  - The **scheduled reconcile** Gotify now sends the *full* report (streams / channels /
    changes / EPG / health / backup, each on its own line) instead of just the one-line
    summary.
  - **New-groups** alerts and the on-screen **Check / Approve / Dismiss** report list one
    group per line under `KEEP — N:` / `foreign/junk — N:` headers (generous 100-per-list
    cap with an honest `…(+N more)`), instead of a single comma-crammed line.
  - The Gotify message cap was raised from 1800 to 7000 chars so those lists aren't cut off.
- **Cleaner "View last results" for PPV.** The report formatter now emits each stat row
  only when that data exists, so a PPV run no longer prints rows full of `?` for
  reconcile-only stats (skipped event/foreign/junk, total, adult, locals).

## v0.4.3

- **Governance notifications/reports now list *all* the groups, not just the first 12.**
  The Gotify alert capped the keep and foreign/junk lists at 12 names each, so on a busy
  day you couldn't see everything that was accepted/ignored (and the count in the header
  looked off versus the shorter list). The cap is now a generous 100 per category with an
  honest `…(+N more)` tail, and each list is labelled with its true count (`KEEP [14]:`,
  `foreign/junk (ignored) [14]:`). The on-screen **Check for new groups** / Approve /
  Dismiss report now lists the group names too (same generous cap), so it's a real
  accept/ignore review surface, not just counts.

## v0.4.2

- **Foreign classifier now understands the naming forms providers actually use.** The
  filter only recognized the `XX|` / `XX:` prefix (plus non-Latin script), so foreign
  groups written as `|DE| …` (leading pipe), `DE - …` (spaced dash), or spelled out
  (`DENMARK …`, `GREECE NETFLIX`, `NORWAY …`) sailed through as "keep" — cosmetic for
  live (channels were filtered anyway) but real for VOD (foreign categories leaked), and
  unsafe for governance **auto mode** (it would auto-enable them). Now:
  - `_country_prefix` also reads `|XX|` and `XX - ` forms (the dash form only when the
    token is a known foreign code, so ordinary titles like `IN - DEPTH` aren't caught).
  - a spelled-out country/nationality map (`GERMANY`, `GREECE`, `NORWAY`, …) matches the
    leading word; `ENGLISH` maps to the home region so English shelves stay kept.
  - added `BEE` (beIN) and `BN` (Bengali) to the prefix denylist.
  - all of it stays **region-aware** — `region_allowlist` + *keep US-market* still decide
    keep-vs-drop, so a non-US user's own region is protected in every form too.
- **One classifier, one source of truth.** The live-stream foreign filter used to inline
  its own copy of the test; it now calls the same `_group_is_foreign` helper as VOD and
  governance, so the three can't drift apart.
- **UI:** the **Dismiss new groups** action is now a bordered button (was a plain
  text-link).

## v0.4.1

- **Fix: the group-governance action buttons never appeared.** The three governance
  actions (**Check for new groups** / **Approve new groups** / **Dismiss new groups**)
  were added to `plugin.json` in v0.4.0 but not to the `actions` list in `plugin.py` —
  and Dispatcharr renders the action buttons from the plugin class, so they were
  invisible in the UI. The `run()` handlers were already wired; this just surfaces the
  buttons. Governance now fully drivable by hand (scan/auto were unaffected).

## v0.4.0

- **Group governance — watch, notify, and approve new provider groups.** Providers add
  new groups/VOD categories on every nightly refresh; with Dispatcharr's auto-enable now
  off they arrive disabled, but you were then blind to what's new. Turn on **Group
  governance** and the plugin snapshots your provider groups, flags anything new past its
  baseline (classified **keep vs foreign/junk** using your *own* region filter — not
  hardcoded to US), and Gotifies you. New groups stay disabled until you decide:
  - **🔎 Check for new groups** — report what's pending, change nothing.
  - **✅ Approve new groups** — enable the ones your region filter keeps, leave foreign/junk
    disabled, and reconcile them in.
  - **🚫 Dismiss new groups** — accept them into the baseline without enabling.
  - **Auto mode** (opt-in) does the approve step automatically on the nightly run.
  It also enforces the dependency it needs — auto-enable-new-groups stays OFF on your
  provider accounts. Off by default; covers live groups + VOD/series categories.
- **Fix:** the `=>` form of a group-alias separator was broken (the `=` matched first and
  leaked `>` into the value); reordered so `A => B` works. Caught by the new unit tests.

## v0.3.2

- **Much broader foreign-channel filter (backstop against creep).** The foreign-country
  prefix list was small, so if a provider auto-enabled a foreign group with a prefix the
  filter didn't know (e.g. `AFR| CABO VERDE`), its channels leaked into the lineup. Audited
  every group prefix across a live two-provider setup and expanded the list to ~90 country/
  region codes (UK, ASIA, AFR, SE, DK, NO, BR, LAT, CH, AT, FI, AU, IE, HK, SG, MY, KR, and
  many more). US-market channels (`US|`/`EN|`, protected by *keep US-market*) are untouched,
  so US Spanish like Telemundo/Univision still comes through. Deliberately excludes prefixes
  that look like codes but are content, not countries — `NA` (North America), `TS` (Tennis),
  `WC`/`WT` (World Cricket) — so legit sports aren't filtered. Now a foreign group that gets
  enabled by accident is dropped at reconcile instead of leaking channels.
- **Drop idle-event placeholders from the lineup.** Dead PPV/event slots named
  `- NO EVENT STREAMING -`, `COMING SOON`, `OFF AIR`, `PLACEHOLDER` were becoming real
  channels when they sat in a group whose name didn't trigger the PPV skip (e.g. a
  `US: NBA PASS PPV` feed in a plain group). The junk filter now rejects these idle
  placeholders directly, so they never become channels regardless of their group.

## v0.3.1

- **Base / +18 profiles now auto-create cleanly on a fresh install.** The plugin already
  created the base and `+18` channel profiles if they didn't exist, but a newly created
  profile tripped Dispatcharr's "add every channel" signal — so on a first-time install
  (with no pre-existing profiles) they'd fill with all channels instead of only
  Failovarr's. They're now created **empty** (the same way subset profiles are) and the
  reconcile fills them, so a fresh install gets clean profiles. Existing setups are
  unaffected (their profiles already exist and are reused untouched). Also documented that
  the profiles are auto-created, in the README and the settings help.

## v0.3.0

- **Subset profiles — curated HDHR / Plex lineups.** New setting to define additional
  channel profiles that each hold only the channels in a chosen set of category groups,
  so you can hand a client (Plex/Emby/Jellyfin) a small, tailored lineup via its own
  HDHR URL. One per line: `name = GROUP, GROUP` (e.g. `plex = ENTERTAINMENT`); each
  becomes a channel profile you point the client's HDHR DVR at
  (`/hdhr/<name>/discover.json`). Group names are the cleaned category labels,
  case-insensitive, comma-separated; define as many lineups as you like (`plex`, `kids`,
  `sports`…). **Purely additive** — membership is re-asserted every reconcile and your
  base `failovarr` / `failovarr+18` profiles are never touched. Blank by default (off).

## v0.2.9

- **Cleaner group names — strip leftover resolution tokens and decorative symbols.**
  Group-label cleaning now uses the same quality-token test as the channel key, so a
  nonstandard resolution tag the literal list didn't cover (e.g. `1920P`) is dropped
  from the label just like `3840P`/`UHD` already were — and a standalone decorative
  glyph (`☼`, `▶`, `⚽`) is dropped too. Fixes categories that split three ways over
  pure decoration: `RELAX`, `RELAX 1920P` and `RELAX ☼` now collapse into one clean
  `RELAX` group. Grouping only — matching keys are unchanged, so it re-groups in place
  with no renumbering.

## v0.2.8

- **City-level local affiliates group under their network** (beyond the big four).
  DirecTV-style `CITY|` local feeds — PBS, CW, Telemundo, MyNetworkTV, and independents —
  were consolidating and failing over correctly but all landed in one raw provider
  bucket (`DIREC TV city`) because the locals engine only recognized ABC/NBC/CBS/FOX.
  They now group under a clean network label (`CW`, `PBS`, `Telemundo`, `MyNetworkTV`,
  `Univision`, `Independent`) detected from the channel name — the same taxonomy the big
  four already use. Grouping only: the matching key is unchanged, so this re-groups in
  place with **no renumbering** and no effect on the failover pairs. Follows the
  **Detect locals by name** toggle.

## v0.2.7

- **Merge equivalent group names.** Providers often split the same shelf by
  singular/plural — one labels its category `US| SPORT`, the other `US| SPORTS` —
  which becomes two adjacent guide groups once the prefix is stripped. A new
  **Merge equivalent group names** setting folds named categories into one: one
  `FROM = TO` pair per line (case-insensitive on the left), applied to the cleaned
  label. Ships with a sane default (`SPORT = SPORTS`) and is fully editable — add your
  own pairs, or clear the box to keep every group exactly as each provider names it.
  Deterministic and explicit: only the pairs you list are merged, nothing is guessed
  (no blind plural-folding, which would wrongly collide News/New, Kids/Kid).

## v0.2.6

- **Quality-variant splitting done right (`merge_quality_variants` OFF).** When off, 4K
  and framerate variants become their own channels instead of pooling into one — but
  with a **canonical quality tier** so the same tier pairs across providers despite
  different decoration (`UHD` vs `UHD 3840P` both → `4K`), and **HD is the baseline**
  (an `HD` feed and an untagged feed still pair, e.g. `ESPN U` ↔ `ESPN U HD`). Result:
  clean per-quality channels each with a cross-provider failover pair — 4K its own pair,
  60/50/25 fps their own pickable channels — instead of one channel with a stack of
  mixed-quality streams. Default stays ON (pool everything, fewer channels).

## v0.2.5

- **Filter 2-hash divider/placeholder channels.** Providers bookend section headers
  with two hashes (`## MAX ESPN HD/RAW 60fps ##`), which slipped the junk filter (it
  only caught 3+). Now caught, so those placeholders no longer become channels.

## v0.2.4

- **EPG: match local channels by callsign against US-locals guides.** US-locals XMLTV
  feeds (e.g. EPGShare's `US_LOCALS`) name every entry by bare station callsign with a
  transmission suffix (`KCEN-DT`, `WHDC-LD`). Those entries are now also indexed by the
  bare callsign, so a local channel matches on its callsign alone. Adding a US-locals
  EPG source in Dispatcharr now fills in a large chunk of local-affiliate guides (and
  logos) automatically — on one live setup, EPG coverage jumped from 1,404 to 2,173
  channels (+763 locals) with the source added.

## v0.2.3

Hardening from a full code-review pass:

- **Fixed the channel-collapse safeguard (important).** It was checking the owned
  channel count *before* the run mutated it, so a provider outage that returned an
  empty stream set would pass the guard and prune everything, alerting only one run
  too late. The guard now measures **this run's actual diff** — if a reconcile would
  prune more than half your existing channels, it refuses and alerts *before* deleting.
  A deliberate large cleanup still goes through on the next run.
- **Callsign detection** no longer mis-reads common words (`NBC WEST`, `ABC KIDS`) as
  local-affiliate callsigns.
- **Scheduler:** the run lock is now acquired before a daily attempt is counted (lock
  contention can't burn the day's runs), and the stale-lock age ceiling was raised so a
  legitimate long run is never reclaimed (a crashed holder is still freed immediately).
- **Smaller fixes:** the configurable fallback group name now actually applies; a
  pre-name-tracking manual rename is never clobbered on upgrade.
- Docs: README rewritten for the full v0.2.x feature set; manifest description updated.

## v0.2.2

- **"Refresh PPV events" is now a clean on/off switch.** With **PPV events** ON it
  builds/updates the event channels as before; with it **OFF** a refresh removes every
  PPV channel. So turning PPV off and hitting Refresh cleanly deletes them (previously
  the button built them regardless of the toggle). The stable channel set is untouched
  either way.

## v0.2.1

- **PPV refreshes once daily by default, not every 30 min.** IPTV clients pull the
  playlist about once a day, so frequent PPV churn was mostly invisible to the client
  (and could create/expire an event entirely between client pulls). PPV now refreshes
  once, folded into the daily reconcile — and cross-provider failover works during
  playback with no refresh anyway. The intra-day cadence (`ppv_schedule_minutes`) is
  now opt-in (default 0), for clients that pull the playlist several times a day.

## v0.2.0

**PPV / live-event failover (experimental, opt-in).** The headline feature: surface
live PPV events — normally skipped — as channels, merging the SAME event across
providers into one failover channel so it doesn't drop mid-event.

- Parses provider event names into an order-independent key (a `A vs B` matchup, or a
  normalized title for races/single events like `ITALY: RACE`), so trex and strong —
  which resell the same upstream with near-identical names — pair on the same event.
- Idle (`NO EVENT`) slots and finished events are filtered; junk dividers rejected.
- **Kept entirely separate from your stable channels:** its own keymap, its own
  channel-number range (`ppv_number_start`, default 90000), and excluded from the
  stable set's health/seed accounting — PPV churn can never disturb the main lineup.
- **Light default filter:** a `ppv_skip` list drops only clear junk (high-school,
  per-team-duplicate feeds, 24/7, a dead service, obviously-foreign) — racing, college
  and minor-league are kept, since they have real audiences. Also respects Dispatcharr's
  enabled-group toggles, so you can curate at either layer to taste. `ppv_min_providers`
  (default 1) can restrict to cross-provider pairs only.
- **Own fast cadence:** refreshes every `ppv_schedule_minutes` (default 30) so live
  events appear/disappear promptly, independent of the daily reconcile.
- New actions: **Preview PPV events** (dry-run) and **Refresh PPV events now**.
- Off by default — enable **PPV events** in settings to try it.

## v0.1.9

- **Auto-names refresh when the channel changes — manual renames respected.** When a
  key's contents shift (e.g. the AMC/AMC+ split) the channel's display name is
  recomputed, but only if you haven't hand-renamed it: the keymap tracks the last
  auto-name, so a name you set yourself is never overwritten. Fixes channels left
  showing a stale name after a matching change.

## v0.1.8

- **`+` brands stay distinct.** `AMC` and `AMC+` (and `Paramount`/`Paramount+`, etc.)
  are no longer collapsed into one channel — a trailing `+` is preserved in the
  matching key.
- **EPG matches across all sources.** Guide matching now uses every EPG source that
  has real entries, not just the largest — so adding a second guide (e.g. a US-locals
  XMLTV) raises coverage with no code change, and each involved source is refreshed.
- **Timeshift feeds share the base guide.** An `East`/`West`/`Pacific` feed falls back
  to the base channel's guide (e.g. `CINEMAX EAST` → `CINEMAX`) — a safe, deterministic
  match (same schedule, offset only), never fuzzy.

## v0.1.7

- **Locals group under their network.** A local station now lands in its network
  group (ABC/NBC/CBS/FOX) rather than whichever package feed was seen first, so an
  affiliate merged from an `ABC NETWORK` feed and a `DirecTV city` feed sits under
  `ABC` with the rest, not in a `DirecTV city` bucket.

## v0.1.6

- **Clean 4K group names.** Groups a provider names purely by resolution (e.g.
  `4K| UHD 3840P`) now become a tidy `4K` category instead of a stray `3840P` token.
- **Detect locals by name** (`locals_by_name`, default on). A channel whose name
  carries a network + callsign is treated as that local regardless of its group, so
  the same affiliate packaged under different groups (e.g. an `ABC NETWORK` feed and a
  `DirecTV city` feed of WSB Atlanta) merges into one channel by callsign.
- **Notify on change** (`gotify_notify` → "On change"). Pings you after a scheduled run
  only when it actually added, pruned or re-grouped channels — e.g. a provider added a
  new group — or if it failed. Quiet on no-op runs.

## v0.1.5

- **Tidy group names toggle** (`merge_group_suffixes`, default on). Drops a trailing
  generic word (NETWORK / CHANNEL / TV) from group labels, so categories that providers
  name differently merge — e.g. one provider's `ABC NETWORK` and another's `ABC` become
  a single `ABC` group; `NBC NETWORK` → `NBC`, etc. Turn off to keep each provider's
  exact wording.

## v0.1.4

- **Per-category channel groups.** Each consolidated channel now takes the channel
  group of its primary stream (cleaned: the `US|`/`US:` prefix stripped so trex and
  strong categories merge, superscripts folded), instead of everything landing in one
  flat "Failovarr" group. Restores the provider's category navigation
  (News/Sports/Locals/24-7/…) in the IPTV client. The reconcile re-groups existing
  channels in place.

## v0.1.3

Scheduler hardening (before enabling the daily reconcile):

- **Never runs while the plugin is disabled.** The scheduler tick now gates on the
  plugin's enabled state, so a disabled plugin can't keep firing the daily run or its
  notifications.
- **Hard cap of 3 attempts per day.** On failure the schedule retries a couple of
  times (spaced by the cooldown) then gives up until the next day — no indefinite
  15-minute retry loop and no notification spam. A success still stops further
  attempts for the day.

## v0.1.0

Initial release.

- **Cross-provider consolidation with failover.** Unions N IPTV providers (e.g.
  trex + strong) into single channels by deterministic normalized-name matching —
  no fuzzy scoring. A channel enabled on *either* provider is never lost; when both
  carry it, each provider's stream is stacked as failover in priority order.
- **Deterministic normalize-and-group.** Providers name the same channel
  near-identically (`US| CNN HD` vs `US: CNN HD`); the matcher strips the region
  prefix, folds superscripts, drops quality tags, and groups. Locals key on
  **callsign** (never city). PPV/event groups are skipped. Foreign-country prefixes
  are filtered (keeping US-market channels regardless of language).
- **Adult split.** Channels in adult groups route to the +18 profile only;
  everything else lands in both the base and +18 profiles.
- **Deterministic EPG matching + free logos.** Maps each channel to a real
  myepg.top guide entry by name (two-key strategy), sets `epg_data`/`tvg_id`, and
  triggers a refresh that pulls schedules and applies logos in one pass.
- **In-place reconcile — never wipe-and-rebuild.** Upserts by normalized key so a
  daily run preserves channel numbers, EPG mappings, and manual tweaks. A one-time
  **Seed / reset** action is provided for the initial build.
- **Safety machinery** carried over from streammirrarr: pre-run backups to a
  persistent directory, a channel-collapse health guard (skips destructive work +
  alerts on a provider-outage wipe), Gotify notifications, a cross-process run lock,
  and a daily scheduler.
