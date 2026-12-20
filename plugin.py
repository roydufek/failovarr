"""
Failovarr — cross-provider channel consolidation with failover for Dispatcharr.

Problem this solves
-------------------
You run two IPTV subscriptions as mutual backups — e.g. Trex and Strong. Each
auto-syncs its own full channel list, so you end up with two parallel universes of
the same channels. What you want is ONE channel per real-world channel, with both
providers' streams attached as failover, so a connection outage on one provider
transparently falls over to the other — and so a channel that only one provider
carries is still kept, never lost.

Why deterministic matching works
---------------------------------
Providers name the same channel almost identically — they differ only by the
separator and quality decoration: ``US| CNN HD`` (Trex) vs ``US: CNN HD`` (Strong).
So the matcher is a **normalize-and-group**, not fuzzy scoring:

* Strip the region prefix (``US|`` / ``EN|``), NFKD-fold superscripts
  (``ᴴᴰ`` -> HD, ``ᴿᴬᵂ`` -> RAW), drop quality tags, collapse to an uppercase key.
* Keep non-region prefixes (``GO|`` / ``PRIME|`` / ``MU|``) IN the key so distinct
  feeds don't over-merge.
* Local stations (US ABC/NBC/CBS/FOX) key on **callsign** (``KABC``) — the only
  stable cross-provider identifier; city labels are inconsistent.
* PPV / event groups are skipped (their dated names would spawn thousands of stale
  channels — hand those to Dispatcharr's native auto-sync). Foreign-country
  prefixes are filtered, keeping US-market channels regardless of language.

The union of every distinct key from any provider becomes the channel set. Both
providers carry a key -> a failover pair (priority order). One carries it ->
single-source, kept. This is a dictionary group-by: it runs in seconds and never
produces the confident-but-wrong matches fuzzy scoring does.

Ownership & reconcile
---------------------
Failovarr CREATES and OWNS its channels (unlike streammirrarr, which rides on
auto-created channels). Ownership = membership in the two managed profiles
(base + adult). The reconcile anchor is a persistent ``keymap.json`` (normalized
key -> channel id + number) kept OUTSIDE the plugin folder so it survives the
repo-managed update (which atomic-swaps the folder). Every routine run reconciles
IN PLACE — add new, update stream ordering, re-assert EPG, prune only keys gone
from every provider — so channel numbers, EPG mappings and manual tweaks are
preserved. A one-time ``seed_reset`` action rebuilds from scratch.

No external dependencies — pure stdlib + Django ORM.
"""

import datetime
import glob
import json
import logging
import os
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from django.db import close_old_connections, transaction

from apps.channels.models import (
    Channel,
    ChannelGroup,
    ChannelProfile,
    ChannelProfileMembership,
    ChannelStream,
    Stream,
)
from apps.channels.models import ChannelGroupM3UAccount
from apps.m3u.models import M3UAccount

try:
    from core.utils import send_websocket_update
except Exception:  # pragma: no cover - defensive: never block on websocket import
    def send_websocket_update(*_a, **_k):
        return None

__version__ = "0.7.0"

logger = logging.getLogger("plugins.failovarr")

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGIN_KEY = os.path.basename(PLUGIN_DIR).replace(" ", "_").lower()
STATUS_FILE = os.path.join(PLUGIN_DIR, "last_run.json")
SCHED_DIR = os.path.join(PLUGIN_DIR, ".sched")
RUN_LOCK = os.path.join(SCHED_DIR, "run.lock")
ATTEMPT_FILE = os.path.join(SCHED_DIR, "attempt.ts")

# Persistent state (keymap, health, backups) lives OUTSIDE the plugin folder so it
# survives plugin updates — the repo-managed install atomic-swaps the plugin
# folder, wiping anything inside it. The plugins dir's parent is Dispatcharr's
# persistent, bind-mounted /data in a standard install. Falls back to the plugin
# dir if that isn't writable.
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(PLUGIN_DIR)), "failovarr-data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = PLUGIN_DIR
KEYMAP_FILE = os.path.join(DATA_DIR, "keymap.json")
# PPV events are ephemeral and churn constantly, so they get their OWN keymap and are
# kept out of the stable channel set's ownership/health accounting entirely.
PPV_KEYMAP_FILE = os.path.join(DATA_DIR, "ppv_keymap.json")
HEALTH_FILE = os.path.join(DATA_DIR, "health.json")
# Group-governance baseline (groups Roy has decided on) + last-notified set, for the
# approve-to-enable new-group workflow. Plugin-owned, survives the atomic-swap update.
GROUP_GOV_FILE = os.path.join(DATA_DIR, "group_governance.json")
BACKUP_GLOB = os.path.join(DATA_DIR, "backup_*.json")

# Channel-drop safeguard. If a reconcile's computed diff would prune more than
# HEALTH_DROP_FRAC of the existing owned channels (a provider outage returning an
# empty/tiny stream set), skip the pruning and fire a high-priority alert instead.
HEALTH_MIN_BASELINE = 50   # never alarm below this many existing channels
HEALTH_DROP_FRAC = 0.5     # would-prune > 50% of existing = a collapse

# Scheduler tuning.
SCHED_TICK_SECS = 30
SCHED_WINDOW_SECS = 6 * 3600
SCHED_COOLDOWN_SECS = 15 * 60
# Governance refresh: after enabling new groups, refresh that provider's playlist and wait
# (Dispatcharr only imports streams for ENABLED groups). Per-account wait cap; on timeout
# the run carries on and the channels arrive with the next regular refresh.
REFRESH_TIMEOUT_SECS = 600
# A slow nightly VOD read is re-checked on a 2nd movie after this long: strong holds an
# abandoned VOD session ~5 min and refuses new reads (407) until it lets go.
VOD_RECHECK_WAIT_SECS = 330
MAX_DAILY_ATTEMPTS = 3        # hard cap on scheduled runs per day (stops retry/notify spam)
# A crashed holder is reclaimed IMMEDIATELY via the pid-liveness check; this age-only
# ceiling is just the backstop for the rare pid-reuse case, set well above any real run
# (reconciles take seconds; even a seed + EPG refresh is a couple of minutes) so a
# legitimate long run is never stolen out from under itself.
LOCK_STALE_SECS = 60 * 60
LOCK_YOUNG_SECS = 120  # an unreadable lock younger than this is mid-creation, not stale
BACKUP_KEEP = 7

# ---------------------------------------------------------------- defaults
DEFAULT_SKIP_GROUPS = (
    r"PPV|EVENT|EXCLUSIVE|8K\b|ESPN\s*\+|ESPN PLUS|FLO |NFHS|MILB|DAZN|NCAAB|NBA TEAM|BTN"
)
DEFAULT_ADULT_DETECT = r"18[|:+]|\bADULT\b|\bXXX\b|FOR ADULTS"
DEFAULT_REGION_ALLOW = "US,EN"
# Which provider groups hold PPV/event slots (mined for live events when ppv_events on).
_PPV_DEFAULT_GROUPS = r"PPV|EVENT|EXCLUSIVE|\bMILB\b|\bNFHS\b"
# A LIGHT default: only the clearly-junk PPV packages — high-school, per-team-duplicate
# feeds, mislabeled 24/7, a dead service, and obviously-foreign. Racing, college, minor
# league etc. are KEPT (they have real audiences); curate those to taste via Dispatcharr's
# enabled-group toggles or by editing this regex.
_PPV_SKIP_DEFAULT = r"NFHS|TEAM PPV|24/7|\bFITE\b|\bSTAN\b|VIAPLAY"

# Static defaults the scheduler tick merges over saved settings (kept static so the
# 30s tick never runs an expensive aggregate — see _SCHED_DEFAULTS use).
_SCHED_DEFAULTS = {
    "provider_priority": "",
    "skip_groups": DEFAULT_SKIP_GROUPS,
    "include_247": True,
    "filter_foreign_country": True,
    "keep_us_market": True,
    "region_allowlist": DEFAULT_REGION_ALLOW,
    "duplicate_prefixes": "",
    "merge_quality_variants": True,
    "skip_junk_names": True,
    "adult_profile_split": True,
    "base_profile": "failovarr",
    "adult_profile": "failovarr+18",
    "adult_detect": DEFAULT_ADULT_DETECT,
    "epg_match": True,
    "respect_manual_epg": True,
    "channel_number_start": 1,
    "channel_group_name": "Failovarr",
    "merge_group_suffixes": True,
    "locals_by_name": True,
    "stable_event_slots": True,
    "event_slots_to_ppv": False,
    "group_governance": False,
    "group_governance_auto": False,
    "governance_refresh": True,
    "provider_refresh_retry": True,
    "provider_health_check": True,
    "provider_health_vod": True,
    "provider_health_min_mbps": 15,
    "ppv_events": False,
    "ppv_min_providers": 1,
    "ppv_groups": _PPV_DEFAULT_GROUPS,
    "ppv_skip": _PPV_SKIP_DEFAULT,
    "ppv_number_start": 90000,
    "ppv_schedule_minutes": 0,
    "skip_stale": True,
    "schedule_time": "",
    "notify_mode": "off",
    "ntfy_server_url": "",
    "ntfy_topic": "",
    "ntfy_token": "",
    "health_alert": True,
}

# Quality decorations dropped from keys (NFKD folds superscripts to these first).
_QUALITY = {
    "4K", "UHD", "FHD", "HD", "SD", "HQ", "LQ", "RAW", "H265", "H264", "HEVC",
    "AVC", "VIP", "FPS", "60FPS", "50FPS", "DOLBY", "ATMOS", "VISION", "DV", "HDR",
    # resolution tokens (some providers name a group purely by resolution)
    "2160P", "2160", "3840P", "3840", "1080P", "1080", "720P", "720", "480P",
}

# Foreign COUNTRY prefixes to filter (NOT languages — US-market channels are kept
# regardless of language). Matched as the leading ``XX|`` / ``XX:`` token.
_FOREIGN = {
    # Original set.
    "CL", "NL", "AR", "MX", "DE", "FR", "ES", "IT", "PT", "GR", "TR", "RU", "PL",
    "RO", "JP", "CN", "KU", "IL", "IR", "AL", "BG", "PK", "AF", "SO", "BE", "MT",
    "IN", "QC", "LA",
    # Comprehensive country/region prefixes seen across trex+strong (audit 2026-09-08).
    # US-market channels use US|/EN| and are protected by keep_us_market, so this only
    # filters genuinely foreign feeds. NOTE: deliberately EXCLUDES codes that collide with
    # non-country content — NA (North America), TS (Tennis), WC/WT (World Cricket),
    # MC (radio), and **NO** (matches "- NO EVENT STREAMING -" PPV placeholders, not
    # Norway) — never add those here.
    "UK", "ASIA", "CA", "SE", "LAT", "BR", "AFR", "DK", "CZ", "IS", "EXYU",
    "CH", "AT", "FI", "AU", "IE", "CY", "HR", "CG", "NZ", "ID", "BH", "MK", "HU",
    "CRB", "CR", "MA", "EU", "SL", "RS", "AZ", "SG", "HK", "SK", "MY", "PH", "SU",
    "SR", "SI", "KR", "AM", "KO", "LT", "EST", "BY", "UKR", "GE", "KA", "BAN", "NP",
    "AFG", "UZ", "TJ", "TH", "TAI", "VT", "BO", "VE", "VI", "KZ", "LV", "AG", "TN",
    # 3-letter / provider-specific foreign prefixes (audit 2026-09-10): BEE = beIN
    # (MENA/Arabic sports), BN = Bengali.
    "BEE", "BN",
}

# Spelled-out country / nationality names that appear as the LEADING word of a group
# (providers who don't use an "XX|" code — e.g. "DENMARK …", "GREECE NETFLIX",
# "NORWAY …", "DE - …" bodies). Maps the name to its code so the region_allowlist still
# governs it (a DE user keeps GERMANY; ENGLISH maps to EN so English shelves stay home).
# Multi-word keys are matched on the first TWO leading words. Deliberately conservative —
# only clear nation/nationality words, so ordinary titles aren't caught. English-speaking
# nations (UK/AU/IE/NZ/CA) map to codes already in _FOREIGN, matching how the plugin
# already treats their "XX|" forms; relax via region_allowlist to keep one.
_FOREIGN_NAMES = {
    "ENGLISH": "EN",  # home (language, not a foreign country) — protected by region_allow
    "DENMARK": "DK", "DANSK": "DK", "DANSKE": "DK",
    "FINLAND": "FI", "SUOMI": "FI",
    "ICELAND": "IS",
    "NORWAY": "NO", "NORSK": "NO", "NORGE": "NO",
    "SWEDEN": "SE", "SVERIGE": "SE", "SVENSK": "SE",
    "GREECE": "GR", "GREEK": "GR",
    "GERMANY": "DE", "GERMAN": "DE", "DEUTSCH": "DE", "DEUTSCHLAND": "DE",
    "FRANCE": "FR", "FRENCH": "FR", "FRANCAIS": "FR",
    "SPAIN": "ES", "SPANISH": "ES", "ESPANA": "ES",
    "ITALY": "IT", "ITALIAN": "IT", "ITALIA": "IT",
    "PORTUGAL": "PT", "PORTUGUESE": "PT",
    "TURKEY": "TR", "TURKISH": "TR", "TURKIYE": "TR",
    "POLAND": "PL", "POLSKA": "PL", "POLISH": "PL",
    "ROMANIA": "RO", "ROMANIAN": "RO",
    "RUSSIA": "RU", "RUSSIAN": "RU",
    "ALBANIA": "AL", "ALBANIAN": "AL", "SHQIP": "AL",
    "BULGARIA": "BG", "BULGARIYA": "BG", "BULGARIAN": "BG",
    "BELGIUM": "BE", "NETHERLANDS": "NL", "HOLLAND": "NL", "DUTCH": "NL",
    "CHINA": "CN", "CHINESE": "CN",
    "JAPAN": "JP", "JAPANESE": "JP",
    "KOREA": "KR", "KOREAN": "KR",
    "BRAZIL": "BR", "BRASIL": "BR",
    "MEXICO": "MX", "ARGENTINA": "AR",
    "INDIA": "IN", "HINDI": "IN", "PAKISTAN": "PK", "BENGALI": "BN",
    "MOROCCO": "MA", "ALGERIA": "DZ", "TUNISIA": "TN",
    "CROATIA": "HR", "HRVATSKA": "HR", "SERBIA": "RS", "HUNGARY": "HU", "HUNGARIAN": "HU",
    "CZECH": "CZ", "SLOVAKIA": "SK", "SLOVENIA": "SI",
    "AUSTRIA": "AT", "SWITZERLAND": "CH",
    "UKRAINE": "UKR", "UKRAINIAN": "UKR", "ARMENIA": "AM", "AZERBAIJAN": "AZ",
    "ESTONIA": "EST", "LATVIA": "LV", "LITHUANIA": "LT", "BELARUS": "BY",
    "THAILAND": "TH", "VIETNAM": "VT", "INDONESIA": "ID", "PHILIPPINES": "PH",
    "MALAYSIA": "MY", "SINGAPORE": "SG",
    "IRELAND": "IE", "AUSTRALIA": "AU", "CANADA": "CA",
    "AFRICA": "AFR", "AFRICAN": "AFR",
    # two-word
    "SOUTH AFRICA": "AFR", "SOUTH KOREA": "KR", "NEW ZEALAND": "NZ",
    "UNITED KINGDOM": "UK", "SAUDI ARABIA": "SA",
}

# PPV/event parsing. Provider event streams pack status + matchup + time + package
# into one name, e.g.
#   "End | FC Augsburg vs. FC Schalke 04 | all | 30-08-2026 | 08:25 (GMT) | 8K EXCLUSIVE | US: SOCCER PPV 124"
# trex and strong resell the same upstream, so the matchup text is near-identical
# across providers → an order-independent matchup key pairs the same live event.
# (_PPV_DEFAULT_GROUPS is defined up in the defaults section, before _SCHED_DEFAULTS.)
_PPV_IDLE = re.compile(r"NO EVENT|COMING SOON|OFF ?AIR|PLACEHOLDER", re.I)
_PPV_DONE = re.compile(r"\b(END|ENDED|FINISHED|FINAL|FULL ?TIME|\bFT\b|OVER|REPLAY|HIGHLIGHTS?)\b", re.I)
_PPV_LIVE = re.compile(r"\b(LIVE|NEXT|UPCOMING|SOON|START|STARTING|STARTS|NOW|PRE[- ]?GAME)\b", re.I)
_PPV_VS = re.compile(r"\bVS\.?\b")
# A "package / slot / quality" trailer segment (e.g. "US: APPLE TV F1 PPV 1",
# "8K EXCLUSIVE") — never the event's identity, so excluded from title extraction.
_PPV_PKG = re.compile(r"\bPPV\b|EXCLUSIVE|\b8K\b", re.I)
# tokens that are decoration/packaging, never part of the event identity
_PPV_STOP = {
    "ALL", "US", "USA", "8K", "4K", "UHD", "HD", "FHD", "RAW", "EXCLUSIVE", "EXCLUSIF",
    "PPV", "VIP", "GMT", "UTC", "EDT", "EST", "PDT", "PST", "CDT", "CST", "MDT", "MST",
    "AM", "PM", "LIVE", "NEXT", "END", "ENDED", "FINISHED", "FINAL", "SOON", "NOW",
    "EVENT", "STREAMING", "THE",
}
# Date/day/month tokens — ignored when judging whether a fallback segment is a real
# event title (kept OUT of _PPV_STOP so a team like "Sun" or "May" still matches).
_PPV_DATE = {
    "MON", "TUE", "TUES", "WED", "THU", "THUR", "THURS", "FRI", "SAT", "SUN",
    "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY",
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "SEPT", "OCT", "NOV", "DEC",
}

# Prefix = everything before the first | or : (may carry a quality tag or spaces,
# e.g. "AR 4K:" or "US|"). The leading alpha token is the country/region code.
_PREFIX_RE = re.compile(r"^\s*([^|:]{1,24})[|:]\s*(.*)$")
# Spaced-dash prefix form some providers use instead of a pipe, e.g. "DE - FILME",
# "AF - IROKO TV". Ambiguous with ordinary content ("IN - DEPTH"), so a hit is only
# treated as a country prefix when the token is a known foreign code (see _country_prefix).
_DASH_PREFIX_RE = re.compile(r"^\s*([A-Za-z]{2,4})\s+-\s+")
_LOCAL_RE = re.compile(r"\b(ABC|NBC|CBS|FOX)\b")
_CALL_PAREN = re.compile(r"\(([WK][A-Z0-9]{2,4})\)")
_CALL_BARE = re.compile(r"\b([WK][A-Z]{2,3})\b")


# ------------------------------------------------------------ normalization
# Latin look-alike letters that NFKD does NOT decompose (providers use them to dodge
# name cleaning / filters, e.g. "cɪty" with a small-cap I). Mapped to ASCII so grouping
# and matching see the real word. **LATIN-SCRIPT ONLY** — never add Cyrillic/Greek
# look-alikes here, or a genuinely foreign non-Latin name would fold to ASCII and slip
# past _is_non_latin / the foreign filter.
_HOMOGLYPHS = {
    0x026A: "I", 0x1D00: "A", 0x0299: "B", 0x1D04: "C", 0x1D05: "D", 0x1D07: "E",
    0x0262: "G", 0x029C: "H", 0x1D0A: "J", 0x1D0B: "K", 0x029F: "L", 0x1D0D: "M",
    0x0274: "N", 0x1D0F: "O", 0x1D18: "P", 0x0280: "R", 0x1D1B: "T", 0x1D1C: "U",
    0x1D20: "V", 0x1D21: "W", 0x028F: "Y", 0x1D22: "Z",
    # Look-alike vertical bars some providers use as the prefix separator ("┃US┃ NAME"):
    # read as a real "|" so the region tag is recognised (and stripped) like "US| NAME".
    0x2503: "|", 0x2502: "|", 0xFF5C: "|", 0x2223: "|", 0x01C0: "|",
}

# Display-name cleanup: some IPTV players choke on symbols and invisible characters.
_NAME_FIX = {"‘": "'", "’": "'", "`": "'", "´": "'", "“": '"', "”": '"',
             "–": "-", "—": "-", "−": "-"}
# UTF-8 punctuation decoded as cp1252 by a provider ("Vincentâ€™s").
_MOJIBAKE = (("â€™", "'"), ("â€˜", "'"), ("â€œ", '"'),
             ("â€\x9d", '"'), ("â€“", "-"), ("â€”", "-"))


def _fix_mojibake(s):
    s = s or ""
    for bad, good in _MOJIBAKE:
        s = s.replace(bad, good)
    return s


def _clean_name(s):
    """A name every player can show: keep letters, digits, spaces and real punctuation;
    straighten curly quotes/backticks/dashes; drop decorative symbols (❄ ⓧ ® ✪), invisible
    format/control characters and the broken-character mark (U+FFFD)."""
    out = []
    for ch in _fix_mojibake(s):
        ch = _NAME_FIX.get(ch, ch)
        if ord(ch) < 128:
            if ch.isprintable():
                out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in "LN" or cat in ("Po", "Ps", "Pe", "Pd"):
            out.append(ch)
        elif cat == "Zs":
            out.append(" ")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _fold(s):
    """NFKD-fold: superscripts -> plain (ᴴᴰ->HD, ⁶⁰->60), NBSP->space, drop marks, and
    map Latin look-alike letters (ɪ->I) that NFKD leaves untouched."""
    if not s:
        return ""
    s = s.translate(_HOMOGLYPHS)
    out = []
    for ch in unicodedata.normalize("NFKD", s):
        if unicodedata.category(ch) == "Mn":  # combining mark
            continue
        out.append(ch)
    return "".join(out)


def _prefix_tokens(s):
    """(prefix_tokens, body) split on the first | or :. prefix_tokens is the list of
    alnum tokens in the prefix ("AR 4K:" -> (['AR','4K'], body)); ([], s) if none.
    '&' stays INSIDE a token so a brand prefix reads whole: "AT&T:" -> ['AT&T'], not
    ['AT','T'] (which mis-read as AT = Austria and dropped a US lineup as foreign).
    A prefix wrapped in pipes reads the same as a bare one: dream writes "|US| TLC WEST"
    where trex writes "US| TLC WEST"; without this the whole name was the body and the
    region tag stayed in the key ("US TLC WEST"), so dream matched almost nothing."""
    t = s.lstrip()
    if t.startswith("|"):
        s = t[1:]
    m = _PREFIX_RE.match(s)
    if not m:
        return [], s
    toks = [t for t in re.split(r"[^0-9A-Za-z&]+", m.group(1).upper()) if t.strip("&")]
    if not toks:
        return [], s
    return toks, m.group(2)


def _tokens(s):
    return [t for t in re.split(r"[^0-9A-Za-z]+", s.upper()) if t]


_TIER_4K = {"4K", "UHD", "2160", "2160P", "3840", "3840P"}
_TIER_FHD = {"FHD", "1080", "1080P"}
_TIER_HD = {"HD", "720", "720P"}
_TIER_SD = {"SD", "480", "480P"}
_FPS_TOK = re.compile(r"^(\d{2,3})FPS$")
_RES_TOK = re.compile(r"^\d{3,4}P$")


def _is_quality_token(t):
    """A resolution/quality/framerate token (dropped from the base key)."""
    return t in _QUALITY or bool(_FPS_TOK.match(t)) or bool(_RES_TOK.match(t))


def _quality_suffix(name):
    """A CANONICAL quality label for a stream — resolution tier + framerate — so the
    same real quality matches across providers despite different decoration
    (`UHD` vs `UHD 3840P` both → `4K`). **HD/FHD (and untagged) are the modern baseline
    → no suffix**, so a channel labelled `HD` on one sub and untagged on the other still
    pairs. Only genuinely-different tiers (4K above, SD below) and framerate get a label.
    Empty when the name is baseline HD."""
    toks = set(_tokens(_fold(name)))
    if toks & _TIER_4K:
        tier = "4K"
    elif toks & _TIER_SD:
        tier = "SD"
    else:
        tier = ""  # HD / FHD / 720 / 1080 / untagged = assumed-HD baseline
    fps = ""
    for t in toks:
        mt = _FPS_TOK.match(t)
        if mt:
            fps = mt.group(1) + "FPS"
            break
    return " ".join(p for p in (tier, fps) if p)


def _consolidation_key(name, region_allow, drop_quality, dup_prefixes=frozenset()):
    """Group-by key: strip region prefix (US/EN) and any duplicate-fold prefix (e.g. TV),
    keep other prefixes. With ``drop_quality`` (merge_quality_variants ON) every
    resolution/framerate variant collapses to one channel; otherwise a canonical tier is
    appended so HD/4K/fps stay distinct but still pair across providers."""
    s = _fold(name)
    ptoks, body = _prefix_tokens(s)
    if ptoks and (ptoks[0] in region_allow or ptoks[0] in dup_prefixes):
        s = body  # region/duplicate prefix stripped; other prefixes (GO/PRIME) stay in
    # Preserve a "+" as its own token so a "+" brand stays DISTINCT from the base
    # channel (AMC vs AMC+, Paramount vs Paramount+) instead of collapsing together.
    s = s.replace("+", " PLUS ")
    base = " ".join(t for t in _tokens(s) if not _is_quality_token(t))
    if drop_quality:
        return base
    suf = _quality_suffix(name)
    return (base + " " + suf).strip() if suf else base


def _epg_key(name):
    """EPG-lookup key: strip ALL prefixes + quality (myepg.top is keyed by bare names)."""
    s = _fold(name)
    ptoks, body = _prefix_tokens(s)
    while ptoks:
        s = body
        ptoks, body = _prefix_tokens(s)
    return " ".join(t for t in _tokens(s) if not _is_quality_token(t))


# Common W/K words that match the bare-callsign shape but are NOT callsigns — so a
# national feed like "NBC WEST" or "ABC KIDS" isn't mis-keyed as a local affiliate.
_CALL_STOP = {"WEST", "KIDS", "WNBA", "WWE", "WIRE", "KND"}


def _callsign(name):
    s = _fold(name).upper()
    m = _CALL_PAREN.search(s)  # a parenthesized (KABC) is explicit — always trust it
    if m:
        return m.group(1)
    for m in _CALL_BARE.finditer(s):  # bare callsign: skip common non-callsign words
        cs = m.group(1)
        if cs not in _CALL_STOP:
            return cs
    return None


def _epg_callsign(name):
    """If an EPG entry name is a bare station callsign (`KCEN-DT`, `WHDC-LD`, `K42HT-D`
    — the US-locals XMLTV format), return the callsign with the transmission suffix
    stripped (`KCEN`), so it can be indexed for callsign lookup. Else None."""
    base = _fold(name or "").strip().upper().split("-")[0].split(" ")[0]
    return base if re.match(r"^[WK][A-Z0-9]{2,4}$", base) else None


def _local_network(group_name):
    m = _LOCAL_RE.search(_fold(group_name or "").upper())
    return m.group(1) if m else None


# US broadcast-network brands used to group city-level local affiliates (DirecTV-style
# "CITY|" feeds) beyond the big four. Token after the CITY prefix -> clean group label.
# ABC/NBC/CBS/FOX are handled upstream (callsign-keyed via _local_network) so aren't here.
_CITY_NET_GROUP = {
    "CW": "CW", "PBS": "PBS",
    "TMO": "Telemundo", "TEL": "Telemundo", "TELE": "Telemundo", "TELEMUNDO": "Telemundo",
    "MNT": "MyNetworkTV", "MYTV": "MyNetworkTV", "MY": "MyNetworkTV", "MYNET": "MyNetworkTV",
    "UNI": "Univision", "UNV": "Univision", "UNIVISION": "Univision",
    "ION": "ION", "IND": "Independent", "INDIE": "Independent",
}


def _city_local_group(name):
    """For a DirecTV-style ``CITY|`` local-affiliate feed, return a clean NETWORK group
    label from the brand token right after the prefix (``CITY| CW KDAF ...`` -> ``CW``),
    or ``Independent`` for a bare-callsign feed with no network brand
    (``CITY| KICU SAN FRANCISCO`` -> ``Independent``). ``None`` when it isn't a CITY feed,
    so normal group handling applies. Grouping only — the channel's matching key is
    unchanged, so this re-groups in place with no renumbering."""
    ptoks, body = _prefix_tokens(_fold(name or ""))
    if not ptoks or ptoks[0] != "CITY":
        return None
    toks = _tokens(body)
    if not toks:
        return None
    first = toks[0]
    if first in _CITY_NET_GROUP:
        return _CITY_NET_GROUP[first]
    if re.match(r"^[WK][A-Z0-9]{2,4}$", first):  # bare callsign, no network brand
        return "Independent"
    return None


def _country_prefix(name):
    """Leading country/region code, tolerant of the forms providers actually use:
    `US|` / `US:` / `AR 4K:` (standard), `|DE|` (leading pipe), and `DE - …` (spaced
    dash). The dash form is only accepted when the token is a known foreign code, since
    a bare `WORD - …` is otherwise ordinary content."""
    s = _fold(name or "")
    # standard, and leading-pipe by stripping a leading '|' before the split
    ptoks, _ = _prefix_tokens(s.lstrip("| "))
    if ptoks:
        return ptoks[0]
    m = _DASH_PREFIX_RE.match(s)
    if m:
        tok = m.group(1).upper()
        if tok in _FOREIGN:
            return tok
    return None


def _spelled_country(name):
    """A spelled-out country/nationality name used as the LEADING word(s) -> its code,
    else None. First one/two words only, so 'SOUTH CHINA SEA DOC' doesn't match CHINA."""
    s = _fold(name or "").lstrip("| ")
    words = re.findall(r"[A-Za-z]+", s.upper())
    if not words:
        return None
    if len(words) > 1:
        two = words[0] + " " + words[1]
        if two in _FOREIGN_NAMES:
            return _FOREIGN_NAMES[two]
    return _FOREIGN_NAMES.get(words[0])


def _is_non_latin(name):
    """True when the name is predominantly non-ASCII-Latin script (Arabic, Cyrillic,
    CJK, Hebrew…). Such channels are foreign regardless of any recognized prefix, and
    their distinctive text is lost by the Latin tokenizer (they'd collapse together)."""
    s = _fold(name)
    letters = [c for c in s if c.isalpha()]
    if not letters:
        return False
    non_ascii = sum(1 for c in letters if ord(c) > 127)
    return non_ascii >= max(2, len(letters) * 0.5)


def _group_is_foreign(name, region_allow, keep_us_market):
    """Would the plugin's foreign filter drop this group/channel? The SAME test the
    gather loop applies per stream (region prefix vs the user's region_allow, then the
    _FOREIGN denylist / non-Latin script), so it's region-aware — a `region_allowlist=DE`
    user keeps DE and filters US, not the other way round. Single source of truth for the
    group-governance keep/skip verdict and its notification labels."""
    cp = _country_prefix(name)
    protected = keep_us_market and cp in region_allow
    if protected:
        return False
    if cp and cp in _FOREIGN:
        return True
    if _is_non_latin(name):
        return True
    # Spelled-out country name (no code prefix) — still region-aware: a home nation
    # (e.g. ENGLISH -> EN) in region_allow is kept; anything else is foreign.
    code = _spelled_country(name)
    if code:
        return not (keep_us_market and code in region_allow)
    return False


# Quality-tier rank for intra-provider stream ordering (lower is tried first, so a
# standard HD/FHD feed is the default before a bandwidth-heavy 4K one).
def _quality_rank(name):
    toks = set(_tokens(_fold(name)))
    if "FHD" in toks:
        return 0
    if "HD" in toks:
        return 1
    if "4K" in toks or "UHD" in toks:
        return 4
    if "SD" in toks:
        return 5
    return 2


def _is_junk(name):
    n = _fold(name or "")
    if not re.search(r"[0-9A-Za-z]", n):
        return True
    # Labelled divider/placeholder, e.g. "##### FOX WISCONSIN #####" or
    # "## MAX ESPN HD/RAW 60fps ##" — providers bookend section headers with 2+ hashes.
    if re.search(r"#{2,}", n):
        return True
    # Idle-event placeholder ("- NO EVENT STREAMING -", "COMING SOON", "OFF AIR",
    # "PLACEHOLDER") — a dead PPV/event slot, never a real channel. These slip past the
    # PPV group-skip when they sit in a non-PPV-named group, so reject them here too.
    if _PPV_IDLE.search(n):
        return True
    return False


# Governance review surfaces (ntfy + Check report) list group names so you can
# actually audit accept/ignore. Cap is generous — a full monitor, not a teaser — with
# an honest "(+N more)" tail so a pathological churn can't produce a giant message.
_GOV_LIST_CAP = 100
# Notifications are multi-line. ntfy's default message limit is 4096 bytes (a server may
# reject or attach anything longer), so the body is clipped below it on a line boundary;
# the full report always stays in "View last results".
_NTFY_MSG_MAX = 3900
_NTFY_ICON = "https://raw.githubusercontent.com/roydufek/failovarr/main/logo.png"
_NOTIFY_MODES = ("off", "on_failure", "on_change", "on_completion")


def _notify_mode(settings):
    mode = (settings.get("notify_mode") or "off").strip()
    return mode if mode in _NOTIFY_MODES else "off"


def _clip_utf8(text, limit=_NTFY_MSG_MAX):
    """Clip to at most `limit` UTF-8 bytes, cutting at the last whole line that fits and
    saying so. Never splits a multi-byte character."""
    text = text or ""
    if len(text.encode("utf-8")) <= limit:
        return text
    tail = "\n…(cut; full report in View last results)"
    room = max(0, limit - len(tail.encode("utf-8")))
    head = text.encode("utf-8")[:room].decode("utf-8", "ignore")
    # End on a whole line, unless that would throw away a lot (one long error line).
    nl = head.rfind("\n")
    if nl >= 0 and len(head[nl:].encode("utf-8")) <= 300:
        head = head[:nl]
    return head + tail


def _ntfy_request(settings, title, message, priority, tags=()):
    """Build the ntfy JSON publish (POST <server>/ with the topic in the body; JSON keeps
    emoji and non-Latin text intact, which HTTP headers can't). Returns (url, body, headers),
    or None when ntfy isn't configured. The token is either an access token (tk_…), sent as
    Bearer, or 'user:password', sent as Basic."""
    server = (settings.get("ntfy_server_url") or "").strip().rstrip("/")
    topic = (settings.get("ntfy_topic") or "").strip().strip("/")
    if not server or not topic:
        return None
    payload = {
        "topic": topic,
        "title": title,
        "message": _clip_utf8(message) or title,
        "priority": max(1, min(5, int(priority))),
        "icon": _NTFY_ICON,
    }
    if tags:
        payload["tags"] = list(tags)
    headers = {"Content-Type": "application/json"}
    token = (settings.get("ntfy_token") or "").strip()
    if token:
        if ":" in token:
            import base64
            headers["Authorization"] = "Basic " + base64.b64encode(token.encode("utf-8")).decode("ascii")
        else:
            headers["Authorization"] = "Bearer " + token
    return server + "/", json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers


def _govt_block(label, items, cap=_GOV_LIST_CAP):
    """Multi-line block for a governance report/notification: a 'label — N:' header, then
    one '  • acct/type name' per line (capped, with an honest '…(+N more)' tail). Returns
    a list of lines to join with newlines — readable in ntfy and the on-screen report."""
    lines = ["%s — %d:" % (label, len(items))]
    lines += ["  • %s/%s %s" % (a, t, n) for a, t, n in items[:cap]]
    if len(items) > cap:
        lines.append("  …(+%d more)" % (len(items) - cap))
    return lines


_REFRESH_LABELS = {
    "ok": "done — channels imported",
    "timeout": "timed out — channels arrive with the next regular refresh",
    "error": "failed — channels arrive with the next regular refresh",
    "unavailable": "couldn't start a refresh — channels arrive with the next regular refresh",
    "cancelled": "skipped (run cancelled)",
}


def _refresh_lines(results):
    """Report lines for a governance playlist refresh ({account: result} -> list of lines)."""
    if not results:
        return []
    lines = ["Playlist refresh (to import the kept groups):"]
    for name, res in results.items():
        lines.append("  • %s — %s" % (name, _REFRESH_LABELS.get(res, res)))
    return lines


def _baseline_new_accounts(baseline, current):
    """Baseline any provider account governance hasn't seen. A new account's groups aren't
    "new groups" for the user to approve — it just arrived with its whole catalog, so auto
    mode must not enable them. Mutates baseline; returns the account names added."""
    added = []
    if not baseline:  # very first run: the caller baselines everything
        return added
    for name, types in current.items():
        if name not in baseline:
            baseline[name] = {"live": sorted(types["live"]), "vod": sorted(types["vod"])}
            added.append(name)
    return added


def _retry_lines(results):
    """Report lines for the nightly retry of a failed playlist refresh."""
    if not results:
        return []
    lines = ["Playlist retry (its last refresh had failed):"]
    for name, res in results.items():
        lines.append("  • %s — %s" % (name, "recovered" if res == "ok" else "still failing (%s) — using its last good streams" % res))
    return lines


# ---------------------------------------------------------------- provider health
_HEALTH_MARK = {"ok": "✔", "fail": "✖", "warn": "⚠", "skip": "•"}
_URL_RE = re.compile(r"https?://\S+")


def _scrub_urls(text):
    """Provider error text quotes the full request URL, and XC URLs carry the username and
    password. Nothing health-related may reach a log, ntfy or the screen with one in it."""
    return _URL_RE.sub("<url>", str(text or ""))


def _aware_utc(dt):
    """Normalize a datetime to tz-aware UTC (Dispatcharr stores aware; _now() is naive)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _read_window(chunks, clock, t_request, window_s, cap_bytes):
    """Consume an iterator of byte chunks for ~window_s seconds AFTER the first byte.
    Throughput excludes time-to-first-byte (a slow start isn't a slow pipe) and the first
    chunk itself (it lands at t_first, so it has no elapsed time to divide by).
    Returns (ttfb_s, nbytes, read_s); ttfb_s is None when nothing arrived."""
    t_first = None
    n = 0
    t_last = None
    for ch in chunks:
        if not ch:
            continue
        now = clock()
        if t_first is None:
            t_first = t_last = now
        else:
            n += len(ch)
            t_last = now
        if now - t_first >= window_s or n >= cap_bytes:
            break
    if t_first is None:
        return (None, 0, 0.0)
    return (t_first - t_request, n, max(t_last - t_first, 1e-6))


def _fmt_rate(m):
    if not m:
        return ""
    return "%.1f Mbps, first byte %.1fs" % (m.get("mbps", 0.0), m.get("ttfb", 0.0))


def _recheck_verdict(detail, second, min_mbps):
    """Judge a slow VOD read against a re-check on a DIFFERENT movie. One slow title is a
    slow file; two in a row point at the exit. second = None when the re-check couldn't
    run, else (ok, code, title, metrics). Returns (state, detail)."""
    if not second:
        return ("warn", detail + " — couldn't re-check a 2nd title (provider busy)")
    ok, code, title, met = second
    mbps = (met or {}).get("mbps")
    if not ok:
        return ("warn", detail + " — 2nd title couldn't be read (%s)" % code)
    if mbps is not None and min_mbps and mbps < min_mbps:
        return ("warn", detail + " — 2nd title also slow: %s — %s" % (_fmt_rate(met), title))
    return ("ok", "%s — %s (re-check: the 1st title was slow, not the exit)" % (_fmt_rate(met), title))


def _speed_verdict(state, detail, mbps, min_mbps):
    """Apply the route-speed threshold to a PASSING VOD check (an unthrottled movie read is
    the only reliable measure of what the exit can carry). Returns (state, detail)."""
    if state == "ok" and min_mbps and mbps is not None and mbps < min_mbps:
        return ("warn", detail + " — below %g Mbps: this exit may be too slow (4K needs ~20–25)" % min_mbps)
    return (state, detail)


def _summarize_attempts(label, attempts, fail_hint=""):
    """attempts = [(ok, status_code, message, what[, metrics])]. Pass if ANY attempt passed
    (one dead channel must not false-alarm). Returns (label, state, detail)."""
    if not attempts:
        return (label, "skip", "nothing to test")
    for a in attempts:
        ok, code, _msg, what = a[:4]
        metrics = a[4] if len(a) > 4 else None
        if ok:
            rate = _fmt_rate(metrics)
            return (label, "ok", "%s — %s%s" % (code or "OK", (rate + " — ") if rate else "", what))
    codes = ", ".join(str(a[1] or a[2]) for a in attempts)
    detail = "0/%d reachable: %s" % (len(attempts), codes)
    if fail_hint:
        detail += " — " + fail_hint
    return (label, "fail", detail)


def _health_problem(results):
    """True if any provider has a failing or warning check (= send the alert)."""
    return any(st in ("fail", "warn") for r in results for (_l, st, _d) in r["checks"])


def _health_title(results):
    bad = []
    for r in results:
        labels = [l for (l, st, _d) in r["checks"] if st in ("fail", "warn")]
        if labels:
            bad.append("%s %s" % (r["name"], "/".join(labels)))
    if not bad:
        return "Failovarr: provider check — all OK"
    return "Failovarr: provider check — " + "; ".join(bad)


def _health_lines(results):
    """Sectioned report: one block per provider, one check per line."""
    lines = []
    for r in results:
        if lines:
            lines.append("")
        lines.append(r["name"])
        for label, st, detail in r["checks"]:
            lines.append("  %s %s — %s" % (_HEALTH_MARK.get(st, "?"), label, detail))
    return lines


def _display_name(name, region_allow, dup_prefixes=frozenset()):
    """Human channel name: region/duplicate prefix stripped, superscripts folded, symbols
    and invisible characters removed (see _clean_name), legible."""
    s = _fold(_fix_mojibake(name))
    ptoks, body = _prefix_tokens(s)
    if ptoks and (ptoks[0] in region_allow or ptoks[0] in dup_prefixes):
        s = body
    s = _clean_name(s)
    return s or _clean_name(name) or (name or "").strip()


# ---------------------------------------------------------------- event slots
# Providers sell league "packages" as numbered slot channels whose NAME carries the
# day's event ("NFL | 05 - 1pm Bears at Packers", "NCAAF 52: …", ":MLS  07",
# "NEXT | … | US: NBA PASS PPV 9"). Keyed by name, a slot becomes a new channel every
# time its event changes. Keyed by (provider, label, number) it stays one channel and
# only its name follows the event. Slot numbers are NOT comparable across providers, so
# a slot never pairs with another provider's slot (same-game failover = the PPV engine).
_SLOT_LABEL = r"([A-Za-z][A-Za-z0-9+&.' ]{0,24}?)"
_SLOT_LEAD = re.compile(r"^" + _SLOT_LABEL + r"(?:\s+|\s*\|\s*)(\d{1,3})\s*(?::|\|\s|\|$|-\s|-$)(.*)$", re.I)
_SLOT_BARE = re.compile(r"^:\s*" + _SLOT_LABEL + r"\s+(\d{1,3})\s*$", re.I)
_SLOT_TRAIL = re.compile(r"^(.*?)\s:\s*" + _SLOT_LABEL + r"\s+(\d{1,3})\s*$", re.I)
_SLOT_TRAIL_CC = re.compile(r"^(.*?)\|\s*[A-Z]{2}:\s*" + _SLOT_LABEL + r"\s+(\d{1,3})\s*$")
_SLOT_REGION = re.compile(r"^\W*[A-Z]{2}\s*[|:]\s*")
_SLOT_MIN_FAMILY = 3  # a label counts as a slot family only with >= this many numbers


def _event_slot(name):
    """(label, number, event_text) when the stream name has a numbered-slot shape, else
    None. Region prefixes ("US|", "US:") are stripped first; event_text is "" for an
    empty slot. Shape alone isn't proof — `_slot_families` requires a series."""
    s = _fold(name or "").strip()
    if not s.startswith(":"):
        s = _SLOT_REGION.sub("", s)
    m = _SLOT_LEAD.match(s)
    if m:
        label, num, rest = m.group(1), m.group(2), m.group(3)
    else:
        m = _SLOT_BARE.match(s)
        if m:
            label, num, rest = m.group(1), m.group(2), ""
        else:
            m = _SLOT_TRAIL.match(s) or _SLOT_TRAIL_CC.match(s)
            if not m:
                return None
            rest, label, num = m.group(1), m.group(2), m.group(3)
    label = re.sub(r"\s+", " ", label).strip()
    rest = re.sub(r"\s+", " ", rest).strip(" |:-@")
    if not label:
        return None
    return (label, int(num), rest)


def _slot_families(slots):
    """Labels (upper-cased) seen with >= _SLOT_MIN_FAMILY distinct numbers among one
    provider's slots — a real slot package is a series (NFL 01…16); a lone "SPECTRUM
    NEWS 1" is just a channel name with a number in it."""
    nums = {}
    for sl in slots:
        if sl:
            nums.setdefault(sl[0].upper(), set()).add(sl[1])
    return {lab for lab, ns in nums.items() if len(ns) >= _SLOT_MIN_FAMILY}


def _slot_key(slot, provider):
    """Stable keymap key for a slot channel (never collides with a name key — those
    are space-joined tokens with no '|')."""
    return "SLOT|%s|%s|%d" % (provider, slot[0].upper(), slot[1])


def _slot_display(slot, idle=False):
    """'NFL 05' for an empty/idle slot, 'NFL 05 - 1pm Bears at Packers' with an event."""
    base = "%s %02d" % (slot[0], slot[1])
    return _clean_name(base if (idle or not slot[2]) else "%s - %s" % (base, slot[2]))


# Generic trailing words dropped from group labels when merge_group_suffixes is on,
# so providers that name the same category differently ("ABC NETWORK" vs "ABC") merge.
_GENERIC_GROUP_SUFFIX = {"NETWORK", "NETWORKS", "CHANNEL", "CHANNELS", "TV"}

# Default group aliases: providers split the same shelf by singular/plural
# ("US| SPORT" vs "US| SPORTS"), which becomes two adjacent guide categories after
# the prefix is stripped. Canonicalize the obvious, universally-safe case. Users add
# their own pairs via the "Merge equivalent group names" setting.
_GROUP_ALIAS_DEFAULT = "SPORT = SPORTS"


def _parse_group_aliases(raw):
    """Parse a user 'FROM = TO' / 'FROM -> TO' alias list (newline- or comma-separated)
    into ``{FROM_UPPERCASED: TO_verbatim}``. Deterministic, explicit — merges ONLY the
    pairs named, never guesses (no generic plural-folding, which would collide
    News/New, Kids/Kid, Movies/Movie). The lookup is case-insensitive; the TO value's
    casing is kept verbatim so the user controls the resulting label."""
    out = {}
    for line in re.split(r"[\r\n,]+", raw or ""):
        m = re.match(r"\s*(.+?)\s*(?:->|=>|=|:)\s*(.+?)\s*$", line)
        if not m:
            continue
        frm, to = m.group(1).strip(), m.group(2).strip()
        if frm and to:
            out[frm.upper()] = to
    return out


def _parse_subset_profiles(raw, reserved=()):
    """Parse subset-profile config into ``[(profile_name, frozenset(GROUPS_UPPER)), …]``.
    One lineup per line OR separated by ';':  ``name = GROUP, GROUP``. Each becomes an
    ADDITIVE channel profile (an HDHR/Plex lineup) holding only channels whose cleaned
    category group is in the list — the base lineup is never touched. A name colliding
    with the base/adult profile (``reserved``), or a line with no name/groups, is skipped;
    a repeated profile name is ignored after its first occurrence."""
    reserved = {r.lower() for r in reserved}
    out, seen = [], set()
    for line in re.split(r"[\r\n;]+", raw or ""):
        m = re.match(r"\s*(.+?)\s*[:=]\s*(.+?)\s*$", line)
        if not m:
            continue
        name = m.group(1).strip()
        groups = frozenset(g.strip().upper() for g in m.group(2).split(",") if g.strip())
        low = name.lower()
        if not name or not groups or low in reserved or low in seen:
            continue
        seen.add(low)
        out.append((name, groups))
    return out


def _group_display(gname, drop_suffix=False, aliases=None):
    """Clean a provider group name into a channel-group label for the IPTV client:
    strip ANY leading prefix (``US|``/``US:``/``18|``/``MU|`` …) so trex's ``US| PRIME``
    and strong's ``US: PRIME`` land in ONE group, fold superscripts, collapse spaces.
    Groups are the client's category navigation, so this preserves the provider's own
    taxonomy (News/Sports/Locals/24-7/…) instead of one giant bucket. With ``drop_suffix``
    a trailing generic word (NETWORK/CHANNEL/TV) is removed too, merging near-duplicates
    like ``ABC NETWORK`` (trex) with ``ABC`` (strong)."""
    s = _fold(gname or "").replace("\xa0", " ")
    ptoks, body = _prefix_tokens(s)
    if ptoks:  # strip whatever prefix the group carries (region OR provider tag)
        s = body
    # drop decoration that isn't a category: pure-quality words (RAW, 60FPS, UHD,
    # 3840P, 1920P …) and standalone symbol tokens (☼ ▶ ◉ ⚽). Use the same
    # quality-token test as the channel key (regex-based, so any `<res>P`/`<n>FPS`
    # is caught — not just the literal _QUALITY set), so a label like "RELAX 1920P"
    # and a decorated "RELAX ☼" both collapse to the same clean "RELAX" group.
    kept = []
    for w in s.split():
        subs = [t for t in re.split(r"[^0-9A-Za-z]+", w) if t]
        if not subs:
            continue  # token has no letters/digits — decorative glyph, not a word
        if all(_is_quality_token(t.upper()) for t in subs):
            continue
        kept.append(w)
    if drop_suffix:
        while len(kept) > 1 and kept[-1].upper() in _GENERIC_GROUP_SUFFIX:
            kept.pop()
    name = _clean_name(" ".join(kept))
    if name:
        return (aliases or {}).get(name.upper(), name)  # canonicalize named equivalents
    # Nothing left = a group named purely by quality/resolution (e.g. "4K| UHD 3840P").
    # Give it a clean quality label instead of dumping it in the fallback bucket.
    up = _fold(gname or "").upper()
    if any(t in up for t in ("4K", "UHD", "2160", "3840")):
        return (aliases or {}).get("4K", "4K")
    return ""  # let the caller apply the configured fallback group name


def _ppv_teamtoks(side):
    return tuple(t for t in re.split(r"[^0-9A-Z]+", side.upper()) if t and t not in _PPV_STOP)


def _ppv_parse(name):
    """Parse a provider PPV/event stream name into
    {key, status, title} — or None for an idle/unusable slot.

    ``key`` is order-independent so the SAME event on two providers collides:
      * a "A vs B" matchup -> ``VS:<sorted team-token sides>``
      * otherwise the normalized descriptive title -> ``T:<tokens>``
    ``status`` is 'live' | 'done' | 'unknown' (from the leading segment); the caller
    filters. ``title`` is a clean human label for the channel."""
    if not name or _PPV_IDLE.search(name) or _is_junk(name):
        return None
    segs = [s.strip() for s in re.split(r"[|@]", name) if s.strip()]
    if not segs:
        return None
    first = segs[0]
    if _PPV_DONE.search(first):
        status = "done"
    elif _PPV_LIVE.search(first):
        status = "live"
    else:
        status = "unknown"

    # 1) matchup segment (contains "vs")
    vs_seg = next((s for s in segs if _PPV_VS.search(_fold(s).upper())), None)
    if vs_seg:
        folded = _fold(vs_seg).upper()
        parts = _PPV_VS.split(folded)
        if len(parts) >= 2:
            a, b = _ppv_teamtoks(parts[0]), _ppv_teamtoks(parts[-1])
            if a and b:
                canon = "|".join(sorted([" ".join(a), " ".join(b)]))
                title = re.sub(r"\s+", " ", vs_seg).strip()
                return {"key": "VS:" + canon, "status": status, "title": title}

    # 2) fallback: the most word-rich non-noise segment = the event title. Date/day/
    #    month/timezone tokens don't count toward identity (so a pure "Mon 31 Aug
    #    12:00 EDT" segment isn't mistaken for an event); real names still count.
    best, best_alpha = None, []
    for s in segs:
        if _PPV_PKG.search(s):  # a package/slot/quality trailer, not the event title
            continue
        toks = [t for t in re.split(r"[^0-9A-Za-z]+", _fold(s)) if t]
        alpha = [t for t in toks
                 if any(c.isalpha() for c in t) and t.upper() not in _PPV_STOP and t.upper() not in _PPV_DATE]
        if len(alpha) > len(best_alpha):
            best, best_alpha = s, alpha
    if best and len(best_alpha) >= 2:  # need a couple of real words to be an identity
        canon = " ".join(t.upper() for t in best_alpha)
        return {"key": "T:" + canon, "status": status, "title": re.sub(r"\s+", " ", best).strip()}
    return None


def _is_task_worker(argv):
    """True inside a Celery process (worker, autoscale child, beat). Dispatcharr loads
    plugins in every Celery child it forks, but those come and go with load (a run could
    be killed mid-reconcile) and their plugin log lines never reach the container log —
    so the scheduler must live in the long-lived web workers only."""
    for a in list(argv or [])[:3]:
        a = str(a)
        if os.path.basename(a) in ("celery", "celery.exe"):
            return True
        if a.replace("\\", "/").endswith("/celery/__main__.py"):
            return True
    return False


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _iso(dt):
    return dt.replace(microsecond=0).isoformat() + "Z"


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False
    except Exception:
        return True


class Plugin:
    name = "Failovarr"
    version = __version__
    description = (
        "Consolidate N IPTV providers into unified channels with cross-provider "
        "failover, by deterministic normalized-name matching (no fuzzy). One channel "
        "per normalized name, both providers' streams stacked as failover, so a "
        "channel enabled on either provider is never lost. Locals key on callsign; "
        "PPV/event groups skipped; adult split; deterministic EPG match with free "
        "logos. In-place reconcile, safe to run daily."
    )
    author = "Roy Dufek"

    _cancel = threading.Event()
    _sched_thread = None
    _sched_stop = threading.Event()

    actions = [
        {
            "id": "preview",
            "label": "🔍 Preview (dry-run)",
            "description": "Compute exactly what the reconcile would change and report it. Writes nothing.",
            "button_label": "Preview",
            "button_variant": "outline",
        },
        {
            "id": "run",
            "label": "▶️ Reconcile now",
            "description": "Consolidate providers into unified channels with failover, in place (add/update/prune by normalized name).",
            "button_label": "Reconcile",
            "button_variant": "filled",
            "confirm": {
                "required": True,
                "title": "Run cross-provider reconcile?",
                "message": (
                    "Unions the configured providers into unified channels with "
                    "failover, updating in place — new channels added, stream "
                    "ordering refreshed, channels gone from every provider pruned. "
                    "A backup is taken first. Proceed?"
                ),
            },
        },
        {
            "id": "epg_match",
            "label": "📺 Match EPG + logos",
            "description": "Map channels to guide entries by name, then refresh (pulls schedules and applies logos).",
            "button_label": "Match EPG",
            "button_variant": "outline",
        },
        {
            "id": "ppv_preview",
            "label": "🥊 Preview PPV events (dry-run)",
            "description": "Show live/upcoming PPV events and which ones pair across providers. Writes nothing.",
            "button_label": "Preview PPV",
            "button_variant": "outline",
        },
        {
            "id": "ppv_refresh",
            "label": "🥊 Refresh PPV events now",
            "description": "With 'PPV events' ON: build/update live PPV event channels with failover and remove ended ones. With it OFF: remove all PPV channels (clean off-switch).",
            "button_label": "Refresh PPV",
            "button_variant": "filled",
        },
        {
            "id": "scan_groups",
            "label": "🔎 Check for new groups",
            "description": "Group governance: report provider groups/VOD categories added since the baseline, classified keep/foreign, and notify (ntfy) if the set changed. Changes nothing. (Requires 'Group governance' on.)",
            "button_label": "Check groups",
            "button_variant": "outline",
        },
        {
            "id": "approve_new_groups",
            "label": "✅ Approve new groups",
            "description": "Group governance: enable the new groups your foreign filter would KEEP (region-aware), leave foreign/junk disabled, accept all pending into the baseline, refresh that provider's playlist so their channels import, and reconcile them in.",
            "button_label": "Approve new",
            "button_variant": "filled",
            "confirm": {
                "required": True,
                "title": "Approve new groups?",
                "message": (
                    "Enables the pending new groups your region filter keeps "
                    "(foreign/junk stay disabled), commits all pending to the "
                    "baseline, refreshes that provider's playlist, then reconciles the kept channels in. "
                    "Proceed?"
                ),
            },
        },
        {
            "id": "dismiss_new_groups",
            "label": "🚫 Dismiss new groups",
            "description": "Group governance: accept all pending new groups into the baseline WITHOUT enabling any — they stop being flagged and stay disabled.",
            "button_label": "Dismiss new",
            "button_variant": "outline",
        },
        {
            "id": "seed_reset",
            "label": "🌱 Seed / reset (rebuild from scratch)",
            "description": "Delete all Failovarr-owned channels and rebuild them fresh. For the initial build or a clean re-seed.",
            "button_label": "Seed / reset",
            "button_variant": "filled",
            "button_color": "red",
            "confirm": {
                "required": True,
                "title": "Delete and rebuild all Failovarr channels?",
                "message": (
                    "This DELETES every channel Failovarr owns and rebuilds them "
                    "from scratch. Channel numbers and manual EPG tweaks on those "
                    "channels are lost. A backup is taken first. Use only for the "
                    "initial seed or a deliberate clean rebuild. Proceed?"
                ),
            },
        },
        {
            "id": "provider_health",
            "label": "🩺 Check providers now",
            "description": "Check each provider: last playlist refresh, account status, a live channel and a movie (through the real VPN/proxy path). Shows the result here; the nightly run notifies only on failure.",
            "button_label": "Check providers",
            "button_variant": "outline",
        },
        {
            "id": "test_notify",
            "label": "🔔 Send test notification",
            "description": "Send one test message to your ntfy server and topic (save settings first). Shows whether it was accepted.",
            "button_label": "Send test",
            "button_variant": "outline",
        },
        {
            "id": "view_last",
            "label": "📄 View last results",
            "description": "Show the report from the most recent run.",
            "button_label": "View",
            "button_variant": "subtle",
        },
        {
            "id": "clear_lock",
            "label": "🧹 Clear operation lock",
            "description": "Force-clear a stuck run lock if a previous run was interrupted.",
            "button_label": "Clear lock",
            "button_variant": "subtle",
        },
    ]

    def __init__(self):
        try:
            self._ensure_scheduler()
        except Exception:
            logger.debug("scheduler start deferred", exc_info=True)
        logger.info("[Failovarr] v%s initialized", __version__)

    # ------------------------------------------------------------------ fields
    @property
    def fields(self):
        accounts = []
        profiles = []
        try:
            accounts = list(
                M3UAccount.objects.filter(is_active=True)
                .values("id", "name", "account_type")
                .order_by("name")
            )
        except Exception:
            logger.debug("could not list M3U accounts for fields", exc_info=True)
        try:
            profiles = list(ChannelProfile.objects.values("name").order_by("name"))
        except Exception:
            logger.debug("could not list channel profiles for fields", exc_info=True)

        xc_names = [a["name"] for a in accounts if a["account_type"] == "XC"]
        priority_default = ",".join(xc_names)
        prof_names = [p["name"] for p in profiles]
        base_default = "failovarr" if "failovarr" in prof_names else (prof_names[0] if prof_names else "failovarr")
        adult_default = "failovarr+18" if "failovarr+18" in prof_names else base_default

        return [
            {
                "id": "provider_priority",
                "label": "Providers (comma-separated, priority order)",
                "type": "string",
                "default": priority_default,
                "placeholder": "trex,strong",
                "help_text": (
                    "The M3U accounts to union, in failover priority order. The first "
                    "is the primary (order 0); the rest attach as failover. Only "
                    "streams in each account's ENABLED groups are considered."
                ),
            },
            {
                "id": "skip_groups",
                "label": "Skip these groups (regex)",
                "type": "string",
                "default": DEFAULT_SKIP_GROUPS,
                "help_text": (
                    "Groups whose name matches are skipped entirely — PPV/event feeds "
                    "with dated one-off names. Hand those to Dispatcharr's native "
                    "auto-channel-sync, not Failovarr."
                ),
            },
            {
                "id": "stable_event_slots",
                "label": "Keep event slots as fixed channels",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "League 'package' slot channels (NFL | 05 - …, NCAAF 52: …, :MLS 07) "
                    "carry the day's game in their name. ON: each slot stays ONE channel "
                    "(steady number for guides/DVR) and only its name follows the event; "
                    "idle slots are kept. Slots stay per provider — slot numbers don't "
                    "match across providers (same-game failover is the PPV feature's job). "
                    "OFF: keyed by name, so a slot becomes a new channel when its event changes."
                ),
            },
            {
                "id": "event_slots_to_ppv",
                "label": "↳ Send event slots to PPV instead (same-game failover)",
                "type": "boolean",
                "default": False,
                "help_text": (
                    "Needs PPV events on. Event slots leave the regular lineup and become PPV "
                    "events, where the SAME game is paired across providers as failover (matched "
                    "by the event, not the slot number). Team, replay and other channels in the "
                    "same groups stay in the regular lineup. Idle slots disappear until they "
                    "carry an event, like any PPV event."
                ),
            },
            {
                "id": "include_247",
                "label": "Include 24/7 channels",
                "type": "boolean",
                "default": True,
                "help_text": "Keep 24/7 loop channels (good background watchables). Off skips groups starting '24/7'.",
            },
            {
                "id": "filter_foreign_country",
                "label": "Filter foreign-country channels",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "Drop streams whose name starts with a foreign country prefix "
                    "(CL/MX/DE/FR/…). Filters on country prefix, NOT language."
                ),
            },
            {
                "id": "keep_us_market",
                "label": "Always keep US-market channels",
                "type": "boolean",
                "default": True,
                "help_text": "Protect US|/EN| channels (incl. Spanish-language US networks) from the foreign filter.",
            },
            {
                "id": "region_allowlist",
                "label": "Region prefixes to strip (comma-separated)",
                "type": "string",
                "default": DEFAULT_REGION_ALLOW,
                "help_text": "Prefixes stripped from the matching key (kept for display). Other prefixes (GO/PRIME) stay in the key.",
            },
            {
                "id": "duplicate_prefixes",
                "label": "Duplicate prefixes to fold (comma-separated)",
                "type": "string",
                "default": "",
                "help_text": (
                    "Provider prefixes that are just a redundant copy of your lineup "
                    "(e.g. a flat 'TV|' dump of channels you already have). Listed prefixes "
                    "are stripped from the matching key so those streams MERGE onto your "
                    "existing channels as extra failover — but they never take over a "
                    "channel's name or group (a non-duplicate stream always wins). Unlike "
                    "'Region prefixes to strip', this does not affect the foreign filter. "
                    "Leave blank if you don't have such a dump."
                ),
            },
            {
                "id": "merge_quality_variants",
                "label": "Merge quality variants (HD/4K/fps → one channel)",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "On: pool every resolution/framerate variant of a channel into one "
                    "(fewer channels, more failover streams). Off: keep 4K and framerate "
                    "variants as their OWN channels — HD is treated as the baseline (so an "
                    "'HD' feed and an untagged feed still pair across providers), while 4K, "
                    "SD and 60/50/25 fps each get their own cross-provider channel."
                ),
            },
            {
                "id": "skip_junk_names",
                "label": "Skip junk / divider names",
                "type": "boolean",
                "default": True,
                "help_text": "Skip all-symbol dividers like '##### FOX WISCONSIN #####'.",
            },
            {
                "id": "adult_profile_split",
                "label": "Split adult channels to a +18 profile",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "Adult channels go to the adult profile ONLY; everything else goes "
                    "to both the base and adult profiles (the adult profile is the "
                    "superset). Turn off to put everything in the base profile."
                ),
            },
            {
                "id": "base_profile",
                "label": "Base (family-safe) profile name",
                "type": "select",
                "options": [{"value": n, "label": n} for n in prof_names] or [{"value": base_default, "label": base_default}],
                "default": base_default,
                "help_text": "The profile that holds everything EXCEPT adult channels. Auto-created (empty) if it doesn't exist yet.",
            },
            {
                "id": "adult_profile",
                "label": "Adult (+18) profile name",
                "type": "select",
                "options": [{"value": n, "label": n} for n in prof_names] or [{"value": adult_default, "label": adult_default}],
                "default": adult_default,
                "help_text": "The profile that holds every channel including adult (the superset). Auto-created (empty) if it doesn't exist yet.",
            },
            {
                "id": "adult_detect",
                "label": "Adult group detection (regex)",
                "type": "string",
                "default": DEFAULT_ADULT_DETECT,
                "help_text": "Group names matching this are treated as adult (e.g. '18| FOR ADULTS').",
            },
            {
                "id": "subset_profiles",
                "label": "Subset profiles (HDHR / Plex lineups)",
                "type": "string",
                "default": "",
                "help_text": (
                    "Curated additive lineups for HDHR clients (Plex/Emby/Jellyfin). One "
                    "per line (or separated by ';'): 'name = GROUP, GROUP'. Each becomes a "
                    "channel profile holding ONLY channels in those (cleaned) category "
                    "groups — your base lineup is never touched. Point the client's HDHR "
                    "DVR at /hdhr/<name>/discover.json. Example: 'plex = ENTERTAINMENT'. "
                    "Group names are case-insensitive; blank disables the feature."
                ),
            },
            {
                "id": "epg_match",
                "label": "Match EPG guide + logos",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "After consolidating, map each channel to a real guide entry by "
                    "name and refresh — pulls schedules and applies channel logos."
                ),
            },
            {
                "id": "respect_manual_epg",
                "label": "Respect manual EPG mappings",
                "type": "boolean",
                "default": True,
                "help_text": "Don't overwrite a channel that already has an EPG guide assigned (protects hand-fixed guides).",
            },
            {
                "id": "channel_number_start",
                "label": "First channel number",
                "type": "number",
                "default": 1,
                "min": 0,
                "help_text": "Channels are numbered sequentially from here. Numbers are stable across reconciles.",
            },
            {
                "id": "channel_group_name",
                "label": "Fallback channel group name",
                "type": "string",
                "default": "Failovarr",
                "help_text": "Used only when a channel's provider group can't be determined. Normally each channel takes its primary provider's (cleaned) category group.",
            },
            {
                "id": "merge_group_suffixes",
                "label": "Tidy group names (drop trailing NETWORK / CHANNEL / TV)",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "Merge near-duplicate categories that providers name differently — "
                    "e.g. 'ABC NETWORK' (one provider) and 'ABC' (another) become one "
                    "'ABC' group. Off keeps each provider's exact group wording."
                ),
            },
            {
                "id": "group_aliases",
                "label": "Merge equivalent group names",
                "type": "string",
                "default": _GROUP_ALIAS_DEFAULT,
                "help_text": (
                    "Fold categories that mean the same thing into one guide group. One "
                    "'FROM = TO' pair per line (or comma-separated), case-insensitive on "
                    "the left. Applied to the cleaned label (after the 'US|' prefix is "
                    "stripped), so 'SPORT = SPORTS' puts a provider's 'US| SPORT' channels "
                    "into the 'SPORTS' group. Only the pairs you list are merged — nothing "
                    "is guessed. Clear the box to keep every group exactly as-is."
                ),
            },
            {
                "id": "locals_by_name",
                "label": "Detect local stations by name (merge affiliates across packages)",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "Normally locals are matched by callsign only inside the "
                    "ABC/NBC/CBS/FOX network groups. With this on, a channel whose NAME "
                    "carries a network + callsign is treated as that local no matter "
                    "which group it's in — so the same affiliate packaged twice (e.g. an "
                    "'ABC NETWORK' feed and a 'DirecTV city' feed of WSB Atlanta) merges "
                    "into one channel by callsign. Off = groups-only detection."
                ),
            },
            {
                "id": "group_governance",
                "label": "Group governance (watch + approve new provider groups)",
                "type": "boolean",
                "default": False,
                "help_text": (
                    "Watch for new provider groups/VOD categories (from nightly refreshes) "
                    "and notify you (ntfy) instead of letting them silently go live. New "
                    "groups stay DISABLED until you approve. Requires Dispatcharr's "
                    "'auto-enable new groups' to be OFF — this plugin enforces that on each "
                    "run. Use the 'Check for new groups' / 'Approve' / 'Dismiss' actions, or "
                    "turn on Auto mode below. Off = feature dormant."
                ),
            },
            {
                "id": "group_governance_auto",
                "label": "↳ Auto mode (auto-enable kept new groups)",
                "type": "boolean",
                "default": False,
                "help_text": (
                    "With Group governance on: each run auto-enables new groups your foreign "
                    "filter would KEEP (region_allowlist / keep US-market — NOT hardcoded to "
                    "US) and reconciles them in; foreign/junk stay disabled. Off = manual: "
                    "you're notified and approve via the action buttons."
                ),
            },
            {
                "id": "governance_refresh",
                "label": "↳ Refresh playlist after enabling new groups",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "Dispatcharr only imports a group's channels while it is ENABLED, and new "
                    "groups arrive disabled — so a group enabled after the nightly playlist pull "
                    "would stay empty until the next one. On: when governance enables groups "
                    "(auto mode or Approve), Failovarr refreshes just that provider's playlist, "
                    "waits for it (up to 10 min), then reconciles — the channels land the same "
                    "run. Only fires on days something new was enabled. Note: the refresh also "
                    "rebuilds that provider's VOD in the background for a few minutes."
                ),
            },
            {
                "id": "provider_refresh_retry",
                "label": "Retry a failed playlist refresh before the nightly run",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "If a provider's last playlist refresh failed (a one-off provider error, say), "
                    "the nightly run refreshes it once more before reconciling, so you don't spend "
                    "the day on yesterday's streams and events. One provider at a time, waits up "
                    "to 10 minutes. Skipped on days nothing failed. The notification says what "
                    "happened; if it still fails, the provider health check alerts you."
                ),
            },
            {
                "id": "provider_health_check",
                "label": "Nightly provider health check",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "At the end of the nightly run, check every provider: did its last playlist "
                    "refresh succeed (and actually run in the last day), is the account still "
                    "Active, does a live channel play, does a movie play. Uses Dispatcharr's own "
                    "URL building and stream validator over the provider's real path (VPN/proxy), "
                    "tries up to 3 items each, and skips the live/VOD test if someone is watching "
                    "on that provider. ntfy alert ONLY when something fails (every night while "
                    "it stays broken). Also available any time via 'Check providers now'."
                ),
            },
            {
                "id": "provider_health_vod",
                "label": "↳ Include the VOD check",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "Requests the first bytes of up to 3 movies per provider. Catches the 'live "
                    "works but VOD is blocked from this VPN server' case. Note: some providers keep "
                    "an abandoned VOD session open for a few minutes and refuse new connections "
                    "meanwhile, so this runs last, after the reconcile."
                ),
            },
            {
                "id": "provider_health_min_mbps",
                "label": "↳ Speed warning below (Mbps, judged on the VOD read; 0 = off)",
                "type": "number",
                "default": 15,
                "min": 0,
                "help_text": (
                    "The VOD check times ~8 s of a real movie through each provider's actual VPN/proxy "
                    "path. Movie downloads aren't bitrate-throttled, so this is what the exit can really "
                    "carry; warn when it's below this (a 4K stream needs ~20–25 Mbps). Live Mbps is shown "
                    "for information only — a live channel arrives at its own bitrate (4K ranges ~8–31 "
                    "Mbps by encoding), so it can't judge the route. Needs the VOD check on."
                ),
            },
            {
                "id": "skip_stale",
                "label": "Skip dead/stale streams",
                "type": "boolean",
                "default": True,
                "help_text": "Ignore streams Dispatcharr has flagged stale, so you never attach a dead failover.",
            },
            {
                "id": "ppv_events",
                "label": "PPV events with cross-provider failover (experimental)",
                "type": "boolean",
                "default": False,
                "help_text": (
                    "Surface live/upcoming PPV events (skipped by normal consolidation) "
                    "as channels, merging the SAME event across providers into one "
                    "failover channel so it doesn't drop mid-event. Events churn fast — "
                    "they refresh on their own cadence below and are kept separate from "
                    "your stable channels. Off by default."
                ),
            },
            {
                "id": "ppv_skip",
                "label": "PPV categories to skip (regex)",
                "type": "string",
                "default": _PPV_SKIP_DEFAULT,
                "help_text": (
                    "PPV packages to leave out. The default is light — only clear junk "
                    "(high-school, per-team-duplicate feeds, 24/7, a dead service, foreign). "
                    "Racing, college and minor-league are KEPT. Curate to taste here, or "
                    "just disable the PPV groups you don't want in Dispatcharr (Failovarr "
                    "only mines enabled groups)."
                ),
            },
            {
                "id": "ppv_min_providers",
                "label": "PPV: minimum providers per event",
                "type": "number",
                "default": 1,
                "min": 1,
                "help_text": (
                    "1 = every live event from any provider (marquee events are often on "
                    "just one provider, so keep this at 1 to see them). 2 = only events on "
                    "BOTH providers, i.e. cross-provider failover pairs — but those skew "
                    "toward niche feeds both resell, so 2 hides most premium events."
                ),
            },
            {
                "id": "ppv_groups",
                "label": "PPV / event group match (regex)",
                "type": "string",
                "default": _PPV_DEFAULT_GROUPS,
                "help_text": "Which provider groups hold the PPV/event slots to mine for live events.",
            },
            {
                "id": "ppv_schedule_minutes",
                "label": "Extra PPV refresh interval (minutes, 0 = daily only)",
                "type": "number",
                "default": 0,
                "min": 0,
                "help_text": (
                    "PPV events refresh once with the daily reconcile by default (0) — a "
                    "once-a-day IPTV client only sees a daily snapshot anyway, and "
                    "cross-provider failover works during playback with no refresh. Only "
                    "set this (e.g. 120–360) if your client pulls the playlist several "
                    "times a day and you want fresher event listings."
                ),
            },
            {
                "id": "ppv_number_start",
                "label": "First PPV channel number",
                "type": "number",
                "default": 90000,
                "min": 0,
                "help_text": "PPV event channels are numbered from here — a high range so they cluster together and never collide with your stable channels.",
            },
            {
                "id": "schedule_time",
                "label": "Daily reconcile time (HH:MM, UTC — blank = off)",
                "type": "string",
                "default": "",
                "placeholder": "10:00",
                "help_text": "Server time is UTC. 10:00 UTC ≈ 3:00 AM US-Pacific. Blank disables. Retries for 6h on failure. Never seeds/wipes — reconcile only.",
            },
            {
                "id": "notify_mode",
                "label": "Notifications (ntfy) for scheduled runs",
                "type": "select",
                "options": [
                    {"value": "off", "label": "Off"},
                    {"value": "on_failure", "label": "On failure only"},
                    {"value": "on_change", "label": "On change (added/pruned/updated) or failure"},
                    {"value": "on_completion", "label": "On every completion"},
                ],
                "default": "off",
                "help_text": (
                    "Send an ntfy notification after the daily scheduled run. 'On change' "
                    "pings you only when the run actually added, pruned or re-grouped "
                    "channels (e.g. a provider added a new group) — or if it failed. Any "
                    "setting but Off also sends new-group and provider-check alerts. Use "
                    "'Send test notification' to check the setup."
                ),
            },
            {
                "id": "ntfy_server_url",
                "label": "ntfy server URL",
                "type": "string",
                "default": "",
                "placeholder": "https://ntfy.sh",
                "help_text": "Base URL of the ntfy server (no topic, no path): https://ntfy.sh or your own.",
            },
            {
                "id": "ntfy_topic",
                "label": "ntfy topic",
                "type": "string",
                "default": "",
                "placeholder": "failovarr",
                "help_text": (
                    "Topic to publish to. On the public ntfy.sh anyone who knows the topic can "
                    "read it, so pick a hard-to-guess name or use a token-protected server."
                ),
            },
            {
                "id": "ntfy_token",
                "label": "ntfy access token (optional)",
                "type": "string",
                "input_type": "password",
                "default": "",
                "placeholder": "tk_…",
                "help_text": (
                    "Only if your server requires a login: an access token (tk_…) or "
                    "user:password. Stored in Dispatcharr's database, never committed."
                ),
            },
            {
                "id": "health_alert",
                "label": "Channel-drop safeguard (recommended)",
                "type": "boolean",
                "default": True,
                "help_text": (
                    "If a reconcile would suddenly prune most of your channels (the "
                    "signature of a provider outage returning an empty list), skip the "
                    "pruning and send an urgent ntfy alert even if notifications "
                    "are Off. A deliberate large cleanup goes through on the next run."
                ),
            },
        ]

    # --------------------------------------------------------------- dispatch
    def run(self, action, params, context):
        settings = (context or {}).get("settings", {}) or {}
        if action == "view_last":
            return self._action_view_last()
        if action == "clear_lock":
            return self._action_clear_lock()
        if action in ("preview", "run"):
            return self._action_start("reconcile", dry_run=(action == "preview"), settings=settings)
        if action == "seed_reset":
            return self._action_start("seed", dry_run=False, settings=settings)
        if action == "epg_match":
            return self._action_start("epg", dry_run=False, settings=settings)
        if action in ("ppv_preview", "ppv_refresh"):
            return self._action_start("ppv", dry_run=(action == "ppv_preview"), settings=settings)
        if action == "scan_groups":
            return self._action_governance("scan", settings)
        if action == "approve_new_groups":
            return self._action_governance("approve", settings)
        if action == "dismiss_new_groups":
            return self._action_governance("dismiss", settings)
        if action == "provider_health":
            return self._action_provider_health(settings)
        if action == "test_notify":
            return self._action_test_notify(settings)
        if action == "stop":
            self._cancel.set()
            return {"status": "ok", "message": "Cancellation requested."}
        return {"status": "error", "message": f"Unknown action: {action}"}

    def stop(self, context=None):
        self._cancel.set()
        self._sched_stop.set()

    # --------------------------------------------------------------- actions
    def _action_start(self, job_kind, dry_run, settings):
        if not self._acquire_lock():
            return {
                "status": "error",
                "message": "A run is already in progress (locked). Use 'Clear lock' if it's stuck.",
            }
        self._cancel.clear()
        # Run synchronously and return the real result. Dispatcharr runs on
        # uWSGI + gevent (early monkey-patch); a greenlet spawned from the request
        # handler and left detached is NOT reliably scheduled once the response is
        # sent. These jobs take seconds and uWSGI http-timeout is 600s, so inline
        # execution is safe and hands the UI the actual result immediately.
        try:
            if job_kind == "seed":
                report = self._run_job(dry_run=False, settings=dict(settings), mode="seed")
            elif job_kind == "epg":
                report = self._epg_only(dict(settings))
            elif job_kind == "ppv":
                report = self._ppv_job(dry_run=dry_run, settings=dict(settings))
            else:
                report = self._run_job(dry_run=dry_run, settings=dict(settings), mode="reconcile")
            return {
                "status": report.get("status", "ok"),
                "message": report.get("message", "Done."),
                "result": report,
            }
        except Exception as exc:
            logger.exception("failovarr job failed")
            err = {
                "status": "error",
                "dry_run": dry_run,
                "finished": _iso(_now()),
                "error": str(exc),
                "message": f"Run failed: {exc}",
            }
            self._write_status(err)
            send_websocket_update(
                "updates", "update",
                {"type": "failovarr", "status": "error", "message": str(exc)},
            )
            return err
        finally:
            close_old_connections()
            self._release_lock()

    def _action_view_last(self):
        data = self._read_status()
        if not data:
            return {"status": "ok", "message": "No runs recorded yet."}
        return {"status": "ok", "message": self._format_report(data), "result": data}

    def _action_clear_lock(self):
        existed = os.path.exists(RUN_LOCK)
        self._release_lock()
        self._cancel.clear()
        return {"status": "ok", "message": "Lock cleared." if existed else "No lock was held."}

    def _action_governance(self, mode, settings):
        if not bool(settings.get("group_governance", False)):
            return {"status": "ok", "message": "Group governance is off — enable it in settings first."}
        if not self._acquire_lock():
            return {"status": "error", "message": "A run is already in progress (locked). Use 'Clear lock' if it's stuck."}
        self._cancel.clear()
        try:
            report = self._group_governance(dict(settings), mode=mode, do_reconcile=(mode == "approve"))
            return {"status": "ok", "message": report.get("message", "Done."), "result": report}
        except Exception as exc:
            logger.exception("failovarr group-governance action failed")
            return {"status": "error", "message": f"Group governance failed: {exc}"}
        finally:
            close_old_connections()
            self._release_lock()

    # --------------------------------------------------------- cross-proc lock
    def _acquire_lock(self):
        """Take the run lock. The lock must appear WITH its contents in one step: with a
        create-then-write, a 2nd worker could read the still-empty file, call it stale,
        delete it and run too (both nightly runs fired 2026-11-19). So the payload goes to a
        private temp file that is hard-linked into place, which fails if a lock exists."""
        os.makedirs(SCHED_DIR, exist_ok=True)
        payload = f"{os.getpid()}|{time.time()}".encode()
        tmp = "%s.%d.%d" % (RUN_LOCK, os.getpid(), threading.get_ident())
        for _ in range(3):
            try:
                with open(tmp, "wb") as fh:
                    fh.write(payload)
                try:
                    os.link(tmp, RUN_LOCK)
                    return True
                except FileExistsError:
                    raise
                except OSError:
                    # Filesystem without hard links: exclusive create, still never empty
                    # for long, and a young unreadable lock isn't treated as stale.
                    fd = os.open(RUN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(fd, payload)
                    os.close(fd)
                    return True
            except FileExistsError:
                if not self._lock_is_stale():
                    return False
                try:
                    os.remove(RUN_LOCK)
                    logger.warning("[Failovarr] removing a stale run lock")
                except FileNotFoundError:
                    pass
                except Exception:
                    return False
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return False

    def _lock_is_stale(self):
        try:
            with open(RUN_LOCK, "r") as fh:
                pid_s, ts_s = fh.read().strip().split("|")
            pid, ts = int(pid_s), float(ts_s)
        except FileNotFoundError:
            return True
        except Exception:
            # Unreadable / empty: only stale once it's clearly not mid-creation.
            try:
                return (time.time() - os.path.getmtime(RUN_LOCK)) > LOCK_YOUNG_SECS
            except OSError:
                return True
        if (time.time() - ts) > LOCK_STALE_SECS:
            return True
        return not _pid_alive(pid)

    def _release_lock(self):
        try:
            os.remove(RUN_LOCK)
        except FileNotFoundError:
            pass
        except Exception:
            logger.debug("could not remove run lock", exc_info=True)

    # =================================================================== engine
    def _run_job(self, dry_run, settings, mode="reconcile"):
        """Consolidate providers -> unified channels. mode: reconcile | seed."""
        started = _now()
        providers = self._resolve_providers(settings)
        region_allow = self._region_allow(settings)
        cfg = self._engine_cfg(settings, region_allow)

        self._write_status({
            "status": "running", "mode": mode, "dry_run": dry_run,
            "started": _iso(started),
            "providers": [p.name for p in providers],
            "message": "Gathering streams and computing keys…",
        })

        buckets, gstats = self._gather(providers, cfg)

        # Ownership snapshot BEFORE any change (owned = members of the two profiles).
        base_prof, adult_prof = self._get_profiles(settings)
        owned_before = self._owned_channel_ids(base_prof, adult_prof)

        keymap = {} if mode == "seed" else self._read_keymap()
        # Drop keymap entries whose channel was deleted externally.
        if keymap:
            live = set(
                Channel.objects.filter(id__in=[v["id"] for v in keymap.values()])
                .values_list("id", flat=True)
            )
            keymap = {k: v for k, v in keymap.items() if v["id"] in live}

        # Event slots: adopt the channel the name-based engine made for this slot's
        # current stream (first run with slots on) instead of pruning + recreating it,
        # so it keeps its channel number.
        gstats["slots_adopted"] = 0
        for k, b in buckets.items():
            if b.get("slot") and k not in keymap:
                for old in sorted(b.get("legacy") or ()):
                    if old in keymap and old not in buckets:
                        keymap[k] = keymap.pop(old)
                        gstats["slots_adopted"] += 1
                        break

        desired = set(buckets)
        existing = set(keymap)
        to_create = sorted(desired - existing)
        to_prune = sorted(existing - desired)
        common = desired & existing

        # Channel-collapse safeguard — measured on THIS run's computed diff, not a
        # lagging owned count. A provider outage returns an empty/tiny stream set, so
        # `desired` collapses and `to_prune` becomes most of the existing channels;
        # refuse to prune and alert. A collapse that PERSISTS to the next run is treated
        # as a real reduction (an outage would have recovered by then) and let through,
        # so a deliberate large cleanup is never blocked forever.
        existing_n = len(existing)
        collapse = existing_n >= HEALTH_MIN_BASELINE and len(to_prune) > existing_n * HEALTH_DROP_FRAC
        already_alerted = bool(self._read_health().get("alerted", False))
        prune_blocked = bool(collapse and not already_alerted and mode != "seed")
        if not dry_run:
            # Next-state 'alerted' is True only on a fresh collapse we're blocking;
            # a persisted collapse (accepted) or no-collapse resets it.
            self._write_health({
                "alerted": bool(collapse and not already_alerted),
                "existing": existing_n, "to_prune": len(to_prune),
                "desired": len(buckets), "updated": _iso(_now()),
            })
        health = {
            "existing": existing_n, "desired": len(buckets), "to_prune": len(to_prune),
            "collapse": collapse, "blocked": prune_blocked, "alert": prune_blocked,
        }

        report = {
            "status": "done", "mode": mode, "dry_run": dry_run,
            "started": _iso(started), "finished": _iso(_now()),
            "providers": [p.name for p in providers],
            "health": health,
            "stats": {
                "streams_scanned": gstats["scanned"],
                "streams_skipped_event": gstats["skip_event"],
                "streams_skipped_foreign": gstats["skip_foreign"],
                "streams_skipped_junk": gstats["skip_junk"],
                "streams_skipped_stale": gstats["skip_stale"],
                "keys_total": len(buckets),
                "failover_pairs": gstats["pairs"],
                "single_source": gstats["single"],
                "adult": gstats["adult"],
                "locals_by_callsign": gstats["locals"],
                "event_slots": gstats["slots"],
                "event_slots_adopted": gstats["slots_adopted"],
                "event_slots_to_ppv": gstats["slots_to_ppv"],
                "channels_existing": len(existing),
                "channels_to_create": len(to_create),
                "channels_to_prune": len(to_prune),
            },
            "samples": {
                "create_examples": [buckets[k]["display"] for k in to_create[:20]],
                "prune_examples": [keymap[k]["id"] for k in to_prune[:20]],
            },
        }

        if dry_run:
            report["message"] = (
                f"DRY-RUN: {len(buckets)} unified channels from {len(providers)} providers "
                f"({gstats['pairs']} failover pairs, {gstats['single']} single-source, "
                f"{gstats['adult']} adult). Would create {len(to_create)}, prune "
                f"{len(to_prune)}, keep {len(common)}. Nothing written."
            )
            self._write_status(report)
            logger.info("[Failovarr] %s", report["message"])
            self._ws_done(report["message"], dry_run=True)
            return report

        # ---- real write path ----
        backup_path = self._backup(owned_before, keymap)

        base_prof, adult_prof = self._get_profiles(settings)
        subsets = self._get_subset_profiles(cfg)  # additive HDHR/Plex lineups
        gcache = {}  # cleaned group name -> ChannelGroup (built lazily)

        with transaction.atomic():
            if mode == "seed" and owned_before:
                # Sanctioned wipe: delete every owned channel, rebuild fresh.
                for chunk in _chunks(list(owned_before), 2000):
                    Channel.objects.filter(id__in=chunk).delete()
                keymap = {}
                existing = set()
                to_create = sorted(desired)
                to_prune = []
                common = set()

            next_num = self._next_number(cfg["number_start"], keymap)

            # CREATE new channels.
            created = self._create_channels(
                to_create, buckets, gcache, base_prof, adult_prof, cfg, keymap, next_num, subsets
            )
            report["stats"]["created"] = created

            # UPDATE existing channels (stream order + membership + adult flag + group).
            updated = 0
            if common:
                updated = self._update_channels(
                    common, buckets, keymap, base_prof, adult_prof, cfg, gcache, subsets
                )
            report["stats"]["updated"] = updated

            # PRUNE keys gone from every provider (unless a collapse is suspected).
            pruned = 0
            if to_prune and not prune_blocked:
                gone_ids = [keymap[k]["id"] for k in to_prune]
                for chunk in _chunks(gone_ids, 2000):
                    Channel.objects.filter(id__in=chunk).delete()
                for k in to_prune:
                    keymap.pop(k, None)
                pruned = len(gone_ids)
            report["stats"]["pruned"] = pruned
            report["stats"]["prune_blocked"] = prune_blocked

        # Persist the anchor right after commit. A write failure is logged loudly (disk
        # error); the only residual gap is a hard process-kill in the millisecond window
        # between commit and this write, which could orphan freshly-created channels from
        # the keymap and duplicate them next run — rare, and fixed by a re-seed.
        self._write_keymap(keymap)

        # EPG match (own transaction / external refresh).
        epg = None
        if cfg["epg_match"]:
            epg = self._epg_match(buckets, keymap, settings, cfg)
            report["epg"] = epg

        report["backup"] = backup_path
        report["finished"] = _iso(_now())
        report["message"] = (
            f"{'Seeded' if mode == 'seed' else 'Reconciled'}: {report['stats'].get('created', 0)} created, "
            f"{report['stats'].get('updated', 0)} updated, {report['stats'].get('pruned', 0)} pruned "
            f"({len(buckets)} channels total: {gstats['pairs']} failover pairs, "
            f"{gstats['single']} single-source, {gstats['adult']} adult)."
        )
        if epg:
            report["message"] += f"  EPG: {epg.get('matched', 0)} mapped."
        if prune_blocked:
            report["message"] += (
                f"  ⚠️ Channel-drop suspected — pruning of {len(to_prune)} channels "
                "was SKIPPED as a precaution."
            )
        self._write_status(report)
        logger.info("[Failovarr] %s (backup: %s)", report["message"], backup_path or "none")
        if health.get("alert") and bool(settings.get("health_alert", True)):
            self._emergency_alert(settings, health)
        self._ws_done(report["message"])
        send_websocket_update("updates", "update", {"type": "channels_refresh"})
        return report

    # ------------------------------------------------------------ gather/bucket
    def _gather(self, providers, cfg):
        """Walk each provider's enabled groups, classify, and union by key.

        Returns (buckets, stats). buckets[key] = {
            display, is_adult, epg_key, callsign,
            prov: {provider_idx: [stream_pk, …]},
        }
        """
        buckets = {}
        stats = {
            "scanned": 0, "skip_event": 0, "skip_foreign": 0, "skip_junk": 0,
            "skip_stale": 0, "pairs": 0, "single": 0, "adult": 0, "locals": 0, "slots": 0,
            "slots_to_ppv": 0,
        }
        adult_re = _compile(cfg["adult_re"])
        region_allow = cfg["region_allow"]

        for idx, acct in enumerate(providers):
            rows, families = self._lineup_rows(acct, cfg, stats)
            if not rows:
                continue

            # Pass 2: key and bucket.
            for pk, name, gid, s_adult, gname, slot in rows:
                if slot is not None and slot[0].upper() not in families:
                    slot = None
                if slot is not None and cfg["slots_to_ppv"]:
                    stats["slots_to_ppv"] += 1  # the PPV engine carries these (same-game failover)
                    continue
                if slot is not None and not cfg["stable_slots"]:
                    slot = None  # detected only for PPV routing; key by name as before
                # An idle slot ("NO EVENT STREAMING") is junk as a channel name, but the
                # slot's channel must survive idle days — keep it, shown as "NBA PASS PPV 11".
                idle = cfg["skip_junk"] and _is_junk(name)
                if idle and slot is None:
                    stats["skip_junk"] += 1
                    continue

                is_adult = bool(s_adult) or bool(adult_re and adult_re.search(gname))

                if slot is not None:
                    # Event slot: one channel per (provider, label, number); the name
                    # follows the event. "legacy" = the key the name-based engine would
                    # have used today, so an existing channel can be adopted, not recreated.
                    skey = _slot_key(slot, acct.name)
                    disp = _slot_display(slot, idle)
                    legacy = None if idle else _consolidation_key(
                        name, region_allow, cfg["merge_quality"], cfg["dup_prefixes"])
                    b = buckets.get(skey)
                    if b is None:
                        b = buckets[skey] = {
                            "display": disp, "is_adult": is_adult, "epg_key": "",
                            "callsign": None,
                            "group": _group_display(gname, cfg["merge_group_suffixes"], cfg["group_aliases"]),
                            "prov": {}, "dup_src": False,
                            "slot": (slot[0].upper(), acct.name), "legacy": set(), "idle": idle,
                        }
                    else:
                        b["is_adult"] = b["is_adult"] or is_adult
                        if b["idle"] and not idle:  # a live stream names the slot
                            b["display"], b["idle"] = disp, False
                    if legacy:
                        b["legacy"].add(legacy)
                    b["prov"].setdefault(idx, []).append((_quality_rank(name), pk))
                    continue

                # Local station? key on callsign (network + callsign). Detect the
                # network from the GROUP (ABC/NBC/CBS/FOX network groups) and — when
                # locals_by_name is on — from the channel NAME too, so the same
                # affiliate packaged under a different group (e.g. a 'DirecTV city'
                # feed) still merges by callsign.
                key = None
                callsign = None
                local_net = None
                net = _local_network(gname)
                if not net and cfg["locals_by_name"]:
                    net = _local_network(name)
                if net:
                    callsign = _callsign(name)
                    if callsign:
                        key = f"{net} {callsign}"
                        local_net = net  # group locals under their network, not the package
                if key is None:
                    key = _consolidation_key(name, region_allow, cfg["merge_quality"], cfg["dup_prefixes"])
                if not key:
                    stats["skip_junk"] += 1
                    continue

                # Is this stream from a "duplicate-fold" prefix (e.g. TV|)? Such streams
                # merge in as failover but must NOT drive the channel's name/group — a
                # non-duplicate stream always wins presentation.
                ptoks, _body = _prefix_tokens(_fold(name))
                is_dup = bool(ptoks and ptoks[0] in cfg["dup_prefixes"])

                # Group: a big-four local sits under its NETWORK; a DirecTV-style CITY|
                # affiliate (CW/PBS/Telemundo/MyNetworkTV/Independent…) is grouped under
                # its network too (name-detected, key unchanged — re-groups in place);
                # everything else takes its primary stream's cleaned provider category.
                if local_net:
                    grp = local_net
                else:
                    grp = (cfg["locals_by_name"] and _city_local_group(name)) or \
                        _group_display(gname, cfg["merge_group_suffixes"], cfg["group_aliases"])

                b = buckets.get(key)
                if b is None:
                    b = buckets[key] = {
                        "display": _display_name(name, region_allow, cfg["dup_prefixes"]),
                        "is_adult": is_adult,
                        "epg_key": _epg_key(name),
                        "callsign": callsign,
                        "group": grp,
                        "prov": {},
                        "dup_src": is_dup,  # did the current name/group come from a dup stream?
                    }
                else:
                    b["is_adult"] = b["is_adult"] or is_adult
                    # A non-duplicate stream reclaims the name/group from a duplicate one.
                    if b.get("dup_src") and not is_dup:
                        b["display"] = _display_name(name, region_allow, cfg["dup_prefixes"])
                        b["group"] = grp
                        b["epg_key"] = _epg_key(name)
                        b["dup_src"] = False
                b["prov"].setdefault(idx, []).append((_quality_rank(name), pk))

        for b in buckets.values():
            if len(b["prov"]) > 1:
                stats["pairs"] += 1
            else:
                stats["single"] += 1
            if b["is_adult"]:
                stats["adult"] += 1
            if b.get("callsign"):  # local station keyed on callsign
                stats["locals"] += 1
        # Slot channels never pair across providers, so the same package from two
        # providers would show twice under one name — tag those with the provider.
        slot_provs = {}
        for b in buckets.values():
            if b.get("slot"):
                slot_provs.setdefault(b["slot"][0], set()).add(b["slot"][1])
        for b in buckets.values():
            if b.get("slot"):
                stats["slots"] += 1
                if len(slot_provs[b["slot"][0]]) > 1:
                    b["display"] = "%s (%s)" % (b["display"], b["slot"][1])
        return buckets, stats

    def _lineup_rows(self, acct, cfg, stats):
        """One provider's streams that the regular lineup would consider (enabled groups,
        not skipped, not foreign), each tagged with its event slot when slot detection is
        on. Returns (rows, families): rows = (pk, name, gid, is_adult, group_name, slot);
        families = slot labels that form a real package on this provider. Shared by the
        lineup and the PPV engine so both agree exactly on what a slot is."""
        skip_re = _compile(cfg["skip_re"])
        region_allow = cfg["region_allow"]
        gid_name = dict(
            ChannelGroup.objects.filter(
                id__in=ChannelGroupM3UAccount.objects.filter(
                    m3u_account=acct, enabled=True
                ).values_list("channel_group_id", flat=True)
            ).values_list("id", "name")
        )
        if not gid_name:
            return [], set()
        qs = Stream.objects.filter(m3u_account=acct, channel_group_id__in=list(gid_name))
        if cfg["skip_stale"]:
            qs = qs.exclude(is_stale=True)
        detect = cfg["stable_slots"] or cfg["slots_to_ppv"]
        rows = []
        for pk, name, gid, s_adult in qs.values_list("id", "name", "channel_group_id", "is_adult").iterator():
            stats["scanned"] = stats.get("scanned", 0) + 1
            gname = gid_name.get(gid, "") or ""
            # Skip PPV/event GROUPS (by group name only — matching the stream name too
            # would wrongly drop legit channels that happen to contain a token like EVENT/8K).
            if skip_re and skip_re.search(gname):
                stats["skip_event"] = stats.get("skip_event", 0) + 1
                continue
            if not cfg["include_247"] and _fold(gname).lstrip().upper().startswith(("24/7", "24 7", "247")):
                stats["skip_event"] = stats.get("skip_event", 0) + 1
                continue
            if cfg["filter_foreign"] and _group_is_foreign(name, region_allow, cfg["keep_us_market"]):
                stats["skip_foreign"] = stats.get("skip_foreign", 0) + 1
                continue
            slot = _event_slot(name) if detect else None
            if slot is not None:
                # "FOX 5 - NEW YORK" is a local station (keyed by callsign), not a slot.
                net = _local_network(gname) or (cfg["locals_by_name"] and _local_network(name))
                if net and _callsign(name):
                    slot = None
            rows.append((pk, name, gid, s_adult, gname, slot))
        return rows, _slot_families(r[5] for r in rows)

    def _ordered_streams(self, bucket, nproviders):
        """Final failover order: provider 0 first, then 1, 2, …; within a provider,
        by quality tier (HD/FHD before 4K) then stream id for determinism."""
        out = []
        for idx in range(nproviders):
            for _rank, pk in sorted(bucket["prov"].get(idx, [])):
                out.append(pk)
        return out

    # -------------------------------------------------------------- create
    def _group_obj(self, name, cache, cfg):
        name = (name or cfg.get("group_name") or "Failovarr").strip() or "Failovarr"
        g = cache.get(name)
        if g is None:
            g, _ = ChannelGroup.objects.get_or_create(name=name)
            cache[name] = g
        return g

    def _create_channels(self, keys, buckets, gcache, base_prof, adult_prof, cfg, keymap, next_num, subsets=()):
        if not keys:
            return 0
        nprov = cfg["nproviders"]
        split = cfg["adult_split"]
        rows = []
        order = []  # parallel: (key, is_adult, streams)
        num = next_num
        for k in keys:
            b = buckets[k]
            streams = self._ordered_streams(b, nprov)
            if not streams:
                continue
            rows.append(Channel(
                name=b["display"][:255] or k,
                channel_number=float(num),
                channel_group=self._group_obj(b.get("group"), gcache, cfg),
                is_adult=b["is_adult"],
            ))
            order.append((k, b["is_adult"], streams, num))
            num += 1

        created_objs = Channel.objects.bulk_create(rows, batch_size=1000)

        cs_rows = []
        mem_rows = []
        for ch, (k, is_adult, streams, cnum) in zip(created_objs, order):
            # store the computed display in the keymap so reconcile can tell an
            # untouched auto-name from one the user has manually renamed.
            keymap[k] = {"id": ch.id, "num": cnum, "name": ch.name}
            for o, spk in enumerate(streams):
                cs_rows.append(ChannelStream(channel_id=ch.id, stream_id=spk, order=o))
            # Membership: adult profile always; base only for non-adult.
            mem_rows.append(ChannelProfileMembership(channel_profile=adult_prof, channel_id=ch.id, enabled=True))
            if not (split and is_adult):
                mem_rows.append(ChannelProfileMembership(channel_profile=base_prof, channel_id=ch.id, enabled=True))
            # Additive subset lineups: also add to any subset profile whose group list matches.
            grp_up = (buckets[k]["group"] or "").upper()
            for subprof, sgroups in subsets:
                if grp_up in sgroups:
                    mem_rows.append(ChannelProfileMembership(channel_profile=subprof, channel_id=ch.id, enabled=True))

        for chunk in _chunks(cs_rows, 2000):
            ChannelStream.objects.bulk_create(chunk, ignore_conflicts=True)
        for chunk in _chunks(mem_rows, 2000):
            ChannelProfileMembership.objects.bulk_create(chunk, ignore_conflicts=True)
        return len(created_objs)

    # -------------------------------------------------------------- update
    def _update_channels(self, keys, buckets, keymap, base_prof, adult_prof, cfg, gcache, subsets=()):
        """Sync stream order, membership, adult flag and channel group for existing channels."""
        nprov = cfg["nproviders"]
        split = cfg["adult_split"]
        ch_ids = [keymap[k]["id"] for k in keys]

        # current streams per channel
        cur = {}
        for ch_id, spk, o, cs_id in (
            ChannelStream.objects.filter(channel_id__in=ch_ids)
            .values_list("channel_id", "stream_id", "order", "id").iterator()
        ):
            cur.setdefault(ch_id, {})[spk] = (o, cs_id)

        # current adult flag + group + name per channel
        info_now = {
            cid: (ad, gid, nm)
            for cid, ad, gid, nm in Channel.objects.filter(id__in=ch_ids)
            .values_list("id", "is_adult", "channel_group_id", "name")
        }
        mem_now = set()
        managed_pids = [base_prof.id, adult_prof.id] + [sp.id for sp, _ in subsets]
        for pid, cid in ChannelProfileMembership.objects.filter(
            channel_id__in=ch_ids, channel_profile_id__in=managed_pids
        ).values_list("channel_profile_id", "channel_id"):
            mem_now.add((pid, cid))

        to_create_cs, to_update_cs, to_delete_cs = [], [], []
        adult_flip = []
        group_flip = []
        name_flip = []
        mem_add = []
        changed = 0

        for k in keys:
            ch_id = keymap[k]["id"]
            b = buckets[k]
            streams = self._ordered_streams(b, nprov)
            existing = cur.get(ch_id, {})
            desired_set = set(streams)
            local_changed = False

            for o, spk in enumerate(streams):
                if spk in existing:
                    cur_o, cs_id = existing[spk]
                    if cur_o != o:
                        to_update_cs.append(ChannelStream(id=cs_id, order=o))
                        local_changed = True
                else:
                    to_create_cs.append(ChannelStream(channel_id=ch_id, stream_id=spk, order=o))
                    local_changed = True
            for spk, (cur_o, cs_id) in existing.items():
                if spk not in desired_set:
                    to_delete_cs.append(cs_id)
                    local_changed = True

            cur_adult, cur_gid, cur_name = info_now.get(ch_id, (None, None, None))
            if cur_adult != b["is_adult"]:
                adult_flip.append((ch_id, b["is_adult"]))
                local_changed = True
            desired_g = self._group_obj(b.get("group"), gcache, cfg)
            if cur_gid != desired_g.id:
                group_flip.append((ch_id, desired_g.id))
                local_changed = True
            # Refresh the display name if the channel's key contents changed it — but
            # ONLY when the user hasn't manually renamed it (current name still equals
            # the last name we computed, tracked in the keymap; absent = migrate).
            desired_name = (b["display"] or k)[:255]
            stored_name = keymap[k].get("name")
            if stored_name is None:
                # First time tracking this key's name (pre-name-tracking keymap):
                # adopt the current name as the baseline WITHOUT renaming, so a manual
                # rename made before tracking existed is never clobbered. If it's
                # actually a stale auto-name, the next run (stored == current) fixes it.
                keymap[k]["name"] = cur_name
            elif stored_name == cur_name and cur_name != desired_name:
                # Untouched since we set it (auto-owned) and now stale -> refresh.
                name_flip.append((ch_id, desired_name))
                keymap[k]["name"] = desired_name
                local_changed = True
            # else: user manually renamed it -> leave it alone

            if (adult_prof.id, ch_id) not in mem_now:
                mem_add.append(ChannelProfileMembership(channel_profile=adult_prof, channel_id=ch_id, enabled=True))
                local_changed = True
            want_base = not (split and b["is_adult"])
            has_base = (base_prof.id, ch_id) in mem_now
            if want_base and not has_base:
                mem_add.append(ChannelProfileMembership(channel_profile=base_prof, channel_id=ch_id, enabled=True))
                local_changed = True
            elif (not want_base) and has_base:
                ChannelProfileMembership.objects.filter(
                    channel_profile=base_prof, channel_id=ch_id
                ).delete()
                local_changed = True

            # Additive subset lineups: membership tracks whether the channel's group is listed.
            grp_up = (b["group"] or "").upper()
            for subprof, sgroups in subsets:
                want = grp_up in sgroups
                has = (subprof.id, ch_id) in mem_now
                if want and not has:
                    mem_add.append(ChannelProfileMembership(channel_profile=subprof, channel_id=ch_id, enabled=True))
                    local_changed = True
                elif has and not want:
                    ChannelProfileMembership.objects.filter(
                        channel_profile=subprof, channel_id=ch_id
                    ).delete()
                    local_changed = True

            if local_changed:
                changed += 1

        if to_delete_cs:
            for chunk in _chunks(to_delete_cs, 5000):
                ChannelStream.objects.filter(id__in=chunk).delete()
        if to_create_cs:
            for chunk in _chunks(to_create_cs, 2000):
                ChannelStream.objects.bulk_create(chunk, ignore_conflicts=True)
        if to_update_cs:
            ChannelStream.objects.bulk_update(to_update_cs, ["order"], batch_size=2000)
        if mem_add:
            for chunk in _chunks(mem_add, 2000):
                ChannelProfileMembership.objects.bulk_create(chunk, ignore_conflicts=True)
        for ch_id, val in adult_flip:
            Channel.objects.filter(id=ch_id).update(is_adult=val)
        for ch_id, val in name_flip:
            Channel.objects.filter(id=ch_id).update(name=val)
        if group_flip:
            by_g = {}
            for ch_id, gid in group_flip:
                by_g.setdefault(gid, []).append(ch_id)
            for gid, ids in by_g.items():
                for chunk in _chunks(ids, 2000):
                    Channel.objects.filter(id__in=chunk).update(channel_group_id=gid)
        return changed

    # -------------------------------------------------------------- EPG
    def _epg_only(self, settings):
        started = _now()
        region_allow = self._region_allow(settings)
        cfg = self._engine_cfg(settings, region_allow)
        providers = self._resolve_providers(settings)
        buckets, _ = self._gather(providers, cfg)
        keymap = self._read_keymap()
        epg = self._epg_match(buckets, keymap, settings, cfg)
        report = {
            "status": "done", "mode": "epg", "dry_run": False,
            "started": _iso(started), "finished": _iso(_now()),
            "epg": epg,
            "message": f"EPG: mapped {epg.get('matched', 0)} channels, refresh triggered.",
        }
        self._write_status(report)
        self._ws_done(report["message"])
        return report

    def _all_epg_sources(self):
        """Every EPG source that has real (non-dummy) entries, most-entries first.
        Matching across ALL sources means adding a second guide (e.g. a US-locals
        XMLTV) lifts coverage automatically — no code change needed."""
        from apps.epg.models import EPGSource, EPGData
        rows = []
        for src in EPGSource.objects.all():
            n = EPGData.objects.filter(epg_source=src).exclude(tvg_id__startswith="dummy").count()
            if n > 0:
                rows.append((n, src))
        rows.sort(key=lambda r: -r[0])
        return [src for _n, src in rows]

    def _build_epg_index(self, sources):
        """name-key -> (epg_data_id, tvg_id, source_id). Real entries only. On a key
        collision prefer a ``.us`` id, then the higher-priority (more-entries) source
        — which is iterated first, so it wins ties naturally."""
        from apps.epg.models import EPGData
        index = {}
        for src in sources:  # best source first
            for eid, tvg_id, ename in (
                EPGData.objects.filter(epg_source=src)
                .exclude(tvg_id__startswith="dummy")
                .values_list("id", "tvg_id", "name").iterator()
            ):
                key = _epg_key(ename)
                if not key:
                    continue
                prev = index.get(key)
                if prev is None:
                    index[key] = (eid, tvg_id, src.id)
                elif str(tvg_id or "").lower().endswith(".us") and not str(prev[1] or "").lower().endswith(".us"):
                    index[key] = (eid, tvg_id, src.id)
                # Also index a bare-callsign name (US-locals guides key by callsign),
                # so a local channel can match on its callsign alone. Don't overwrite an
                # existing key (a real named entry wins).
                cs = _epg_callsign(ename)
                if cs and cs not in index:
                    index[cs] = (eid, tvg_id, src.id)
        return index

    def _epg_match(self, buckets, keymap, settings, cfg):
        sources = self._all_epg_sources()
        if not sources:
            return {"matched": 0, "message": "no EPG source found"}
        index = self._build_epg_index(sources)
        respect_manual = cfg["respect_manual_epg"]

        ch_ids = [keymap[k]["id"] for k in buckets if k in keymap]
        already = dict(Channel.objects.filter(id__in=ch_ids).values_list("id", "epg_data_id"))

        updates = []
        matched_source_ids = set()
        for k, b in buckets.items():
            v = keymap.get(k)
            if not v:
                continue
            ch_id = v["id"]
            if respect_manual and already.get(ch_id):
                continue
            hit = self._lookup_epg(b, index)
            if not hit:
                continue
            eid, tvg, sid = hit
            updates.append((ch_id, eid, tvg))
            matched_source_ids.add(sid)

        for ch_id, eid, tvg in updates:
            Channel.objects.filter(id=ch_id).update(epg_data_id=eid, tvg_id=tvg or "")

        refreshed = []
        if updates:
            try:
                from apps.epg.tasks import refresh_epg_data
                for sid in matched_source_ids:
                    refresh_epg_data(sid)
                    refreshed.append(sid)
            except Exception:
                logger.warning("[Failovarr] refresh_epg_data failed", exc_info=True)

        return {
            "matched": len(updates),
            "sources": [s.name for s in sources],
            "refresh_triggered": bool(refreshed),
        }

    def _lookup_epg(self, bucket, index):
        """Deterministic layered lookup. Returns (eid, tvg, source_id) or None. Every
        candidate is an EXACT index hit — no fuzzy scoring, so no confident-but-wrong
        guides."""
        ek = bucket["epg_key"]
        if not ek:  # event-slot channels carry no guide key
            return None
        toks = ek.split()
        cands = [ek]
        # timeshift feed -> base guide (East/West/Pacific share the same schedule)
        t = toks[:]
        while len(t) > 1 and t[-1] in _EPG_TIMESHIFT:
            t = t[:-1]
        if t and " ".join(t) != ek:
            cands.append(" ".join(t))
        # drop a trailing generic word
        if len(toks) > 1 and toks[-1] in ("NETWORK", "CHANNEL", "TV"):
            cands.append(" ".join(toks[:-1]))
        # tiny hand-verified alias table
        if ek in _EPG_ALIAS:
            cands.append(_EPG_ALIAS[ek])
        # callsign for locals
        if bucket.get("callsign"):
            cands.append(bucket["callsign"])
        for c in cands:
            hit = index.get(c)
            if hit:
                return hit
        return None

    # ================================================================ PPV events
    def _gather_ppv(self, providers, cfg):
        """Walk each provider's PPV/event groups, parse live/upcoming events, and union
        the SAME event across providers by matchup key. Returns buckets shaped exactly
        like the stable engine's so `_create_channels`/`_update_channels` are reused."""
        ppv_re = _compile(cfg["ppv_groups"]) or _compile(_PPV_DEFAULT_GROUPS)
        skip_re = _compile(cfg.get("ppv_skip"))
        buckets = {}
        stats = {"scanned": 0, "idle": 0, "done": 0, "pairs": 0, "single": 0, "skip_category": 0}
        for idx, acct in enumerate(providers):
            gid_name = dict(
                ChannelGroup.objects.filter(
                    id__in=ChannelGroupM3UAccount.objects.filter(m3u_account=acct, enabled=True)
                    .values_list("channel_group_id", flat=True)
                ).values_list("id", "name")
            )
            gids = [gid for gid, nm in gid_name.items()
                    if ppv_re.search(nm or "") and not (skip_re and skip_re.search(nm or ""))]
            src = []
            if gids:
                qs = Stream.objects.filter(m3u_account=acct, channel_group_id__in=gids)
                if cfg["skip_stale"]:
                    qs = qs.exclude(is_stale=True)
                src = list(qs.values_list("id", "name", "channel_group_id").iterator())
            if cfg["slots_to_ppv"]:
                # Event slots the regular lineup handed over (same detector, same rules).
                rows, families = self._lineup_rows(acct, cfg, {})
                src += [(pk, name, gid) for pk, name, gid, _a, _g, sl in rows
                        if sl is not None and sl[0].upper() in families]
            for pk, name, gid in src:
                stats["scanned"] += 1
                p = _ppv_parse(name)
                if p is None:
                    stats["idle"] += 1
                    continue
                if p["status"] == "done":  # live + upcoming only
                    stats["done"] += 1
                    continue
                key = p["key"]
                b = buckets.get(key)
                if b is None:
                    b = buckets[key] = {
                        "display": (_clean_name(p["title"]) or key)[:255],
                        "is_adult": False,
                        "epg_key": "",
                        "callsign": None,
                        "group": _group_display(gid_name.get(gid, "PPV"), cfg["merge_group_suffixes"], cfg["group_aliases"]),
                        "prov": {},
                    }
                b["prov"].setdefault(idx, []).append((_quality_rank(name), pk))
        for b in buckets.values():
            if len(b["prov"]) > 1:
                stats["pairs"] += 1
            else:
                stats["single"] += 1
        return buckets, stats

    def _ppv_job(self, dry_run, settings):
        started = _now()
        providers = self._resolve_providers(settings)
        region_allow = self._region_allow(settings)
        cfg = self._engine_cfg(settings, region_allow)
        base_prof, adult_prof = self._get_profiles(settings)

        if cfg["ppv_events"]:
            buckets, gstats = self._gather_ppv(providers, cfg)
            # Keep only events carried by at least ppv_min_providers (2 = cross-provider
            # failover pairs only; 1 = every live event, "management" mode).
            minp = cfg["ppv_min_providers"]
            if minp > 1:
                buckets = {k: b for k, b in buckets.items() if len(b["prov"]) >= minp}
        else:
            # PPV turned OFF -> desired set is empty, so a refresh removes every PPV
            # channel (turn it off, hit Refresh, they're gone — a clean off-switch).
            buckets, gstats = {}, {"scanned": 0, "idle": 0, "done": 0, "pairs": 0, "single": 0}
        keymap = self._read_ppv_keymap()
        if keymap:
            live = set(Channel.objects.filter(id__in=[v["id"] for v in keymap.values()]).values_list("id", flat=True))
            keymap = {k: v for k, v in keymap.items() if v["id"] in live}

        desired = set(buckets)
        existing = set(keymap)
        to_create = sorted(desired - existing)
        to_prune = sorted(existing - desired)
        common = desired & existing

        report = {
            "status": "done", "mode": "ppv", "dry_run": dry_run,
            "started": _iso(started), "finished": _iso(_now()),
            "providers": [p.name for p in providers],
            "stats": {
                "streams_scanned": gstats["scanned"],
                "idle_skipped": gstats["idle"],
                "ended_dropped": gstats["done"],
                "events_total": len(buckets),
                "failover_pairs": gstats["pairs"],
                "single_source": gstats["single"],
                "events_existing": len(existing),
                "events_to_create": len(to_create),
                "events_to_prune": len(to_prune),
            },
            "samples": {"pairs": [buckets[k]["display"] for k in desired
                                  if len(buckets[k]["prov"]) > 1][:20]},
        }

        if dry_run:
            if not cfg["ppv_events"]:
                report["message"] = f"DRY-RUN PPV: disabled — would remove {len(to_prune)} PPV channel(s)."
            else:
                report["message"] = (
                    f"DRY-RUN PPV: {len(buckets)} live/upcoming events "
                    f"({gstats['pairs']} cross-provider failover pairs, {gstats['single']} single). "
                    f"Would create {len(to_create)}, prune {len(to_prune)}, keep {len(common)}."
                )
            self._write_status(report)
            self._ws_done(report["message"], dry_run=True)
            return report

        gcache = {}
        with transaction.atomic():
            next_num = self._next_number(cfg["ppv_number_start"], keymap)
            created = self._create_channels(to_create, buckets, gcache, base_prof, adult_prof, cfg, keymap, next_num)
            updated = self._update_channels(common, buckets, keymap, base_prof, adult_prof, cfg, gcache) if common else 0
            pruned = 0
            if to_prune:
                ids = [keymap[k]["id"] for k in to_prune]
                for chunk in _chunks(ids, 2000):
                    Channel.objects.filter(id__in=chunk).delete()
                for k in to_prune:
                    keymap.pop(k, None)
                pruned = len(ids)
        self._write_ppv_keymap(keymap)

        report["stats"].update({"created": created, "updated": updated, "pruned": pruned})
        report["finished"] = _iso(_now())
        if not cfg["ppv_events"]:
            report["message"] = f"PPV disabled — removed {pruned} event channel(s)."
        else:
            report["message"] = (
                f"PPV: {created} events added, {updated} updated, {pruned} ended/removed "
                f"({len(buckets)} live now: {gstats['pairs']} failover pairs, {gstats['single']} single)."
            )
        self._write_status(report)
        logger.info("[Failovarr] %s", report["message"])
        self._ws_done(report["message"])
        send_websocket_update("updates", "update", {"type": "channels_refresh"})
        return report

    # ----------------------------------------------------------- providers/cfg
    def _resolve_providers(self, settings):
        by_name = {}
        dup = set()
        for a in M3UAccount.objects.all():
            if a.name in by_name:
                dup.add(a.name)
            by_name[a.name] = a
        raw = (settings.get("provider_priority") or "").strip()
        names = [x.strip() for x in raw.split(",") if x.strip()]
        if not names:
            names = [a.name for a in M3UAccount.objects.filter(is_active=True, account_type="XC").order_by("name")]
        providers = []
        for nm in names:
            if nm in dup:
                raise ValueError(f"Multiple M3U accounts are named '{nm}'. Rename them uniquely.")
            acct = by_name.get(nm)
            if not acct:
                raise ValueError(f"Provider '{nm}' not found. Check 'Providers' in settings.")
            if acct not in providers:
                providers.append(acct)
        if len(providers) < 1:
            raise ValueError("No providers configured.")
        return providers

    def _region_allow(self, settings):
        raw = (settings.get("region_allowlist") or DEFAULT_REGION_ALLOW)
        return {t.strip().upper() for t in raw.split(",") if t.strip()}

    def _engine_cfg(self, settings, region_allow):
        providers = self._resolve_providers(settings)
        return {
            "nproviders": len(providers),
            "region_allow": region_allow,
            "dup_prefixes": {t.strip().upper() for t in (settings.get("duplicate_prefixes") or "").split(",") if t.strip()},
            "skip_re": settings.get("skip_groups", DEFAULT_SKIP_GROUPS),
            "adult_re": settings.get("adult_detect", DEFAULT_ADULT_DETECT),
            "include_247": bool(settings.get("include_247", True)),
            "filter_foreign": bool(settings.get("filter_foreign_country", True)),
            "keep_us_market": bool(settings.get("keep_us_market", True)),
            "merge_quality": bool(settings.get("merge_quality_variants", True)),
            "skip_junk": bool(settings.get("skip_junk_names", True)),
            "skip_stale": bool(settings.get("skip_stale", True)),
            "adult_split": bool(settings.get("adult_profile_split", True)),
            "subset_profiles": _parse_subset_profiles(
                settings.get("subset_profiles", ""),
                reserved=(
                    (settings.get("base_profile") or "failovarr").strip(),
                    (settings.get("adult_profile") or "failovarr+18").strip(),
                ),
            ),
            "epg_match": bool(settings.get("epg_match", True)),
            "respect_manual_epg": bool(settings.get("respect_manual_epg", True)),
            "number_start": int(settings.get("channel_number_start", 1) or 0),
            "group_name": (settings.get("channel_group_name") or "Failovarr").strip() or "Failovarr",
            "merge_group_suffixes": bool(settings.get("merge_group_suffixes", True)),
            "group_aliases": _parse_group_aliases(settings.get("group_aliases", _GROUP_ALIAS_DEFAULT)),
            "locals_by_name": bool(settings.get("locals_by_name", True)),
            "stable_slots": bool(settings.get("stable_event_slots", True)),
            # Only meaningful with PPV on: otherwise the slots would vanish entirely.
            "slots_to_ppv": bool(settings.get("event_slots_to_ppv", False)) and bool(settings.get("ppv_events", False)),
            "group_governance": bool(settings.get("group_governance", False)),
            "group_governance_auto": bool(settings.get("group_governance_auto", False)),
            "governance_refresh": bool(settings.get("governance_refresh", True)),
            "ppv_events": bool(settings.get("ppv_events", False)),
            "ppv_min_providers": max(1, int(settings.get("ppv_min_providers", 1) or 1)),
            "ppv_groups": settings.get("ppv_groups", _PPV_DEFAULT_GROUPS),
            "ppv_skip": settings.get("ppv_skip", _PPV_SKIP_DEFAULT),
            "ppv_number_start": int(settings.get("ppv_number_start", 90000) or 90000),
            "ppv_schedule_minutes": int(settings.get("ppv_schedule_minutes", 0) or 0),
        }

    # ----------------------------------------------------------- profiles/group
    def _ensure_profile(self, name):
        """Get a channel profile by name, **creating it if it doesn't exist**. A newly
        created profile is created EMPTY (``_start_empty``) so Dispatcharr's post-save
        signal does not auto-populate it with every existing channel — the reconcile
        then controls its membership. An existing profile is returned untouched."""
        prof = ChannelProfile.objects.filter(name=name).first()
        if prof is None:
            prof = ChannelProfile(name=name)
            prof._start_empty = True  # skip the auto-add-all-channels post_save signal
            prof.save()
        return prof

    def _get_profiles(self, settings):
        # The base (family-safe) and adult (+18) profiles are auto-created if missing.
        base = self._ensure_profile((settings.get("base_profile") or "failovarr").strip())
        if bool(settings.get("adult_profile_split", True)):
            adult = self._ensure_profile((settings.get("adult_profile") or "failovarr+18").strip())
        else:
            adult = base
        return base, adult

    def _get_subset_profiles(self, cfg):
        """Resolve configured subset lineups to ``[(ChannelProfile, frozenset(groups)), …]``
        (auto-creating each profile empty). Additive HDHR/Plex views; empty when none set.
        The reconcile fills each with only the channels in its listed groups, and the
        update pass keeps that owned membership in sync as groups drift."""
        return [(self._ensure_profile(name), groups) for name, groups in cfg.get("subset_profiles", [])]

    def _owned_channel_ids(self, base_prof, adult_prof):
        pids = {base_prof.id, adult_prof.id}
        ids = set(
            ChannelProfileMembership.objects.filter(channel_profile_id__in=pids)
            .values_list("channel_id", flat=True)
        )
        # Exclude PPV-event channels: they live in the same profiles but churn on
        # their own cadence, so they must not drive the stable set's health/seed math.
        return ids - {v["id"] for v in self._read_ppv_keymap().values()}

    def _get_group(self, name):
        group, _ = ChannelGroup.objects.get_or_create(name=name)
        return group

    def _next_number(self, start, keymap):
        nums = [v.get("num", 0) for v in keymap.values() if isinstance(v.get("num", 0), (int, float))]
        base = max(nums) + 1 if nums else start
        return max(base, start)

    # ----------------------------------------------------------- keymap I/O
    def _read_keymap(self):
        try:
            with open(KEYMAP_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh) or {}
        except Exception:
            return {}

    def _write_keymap(self, keymap):
        try:
            tmp = KEYMAP_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(keymap, fh)
            os.replace(tmp, KEYMAP_FILE)
        except Exception:
            logger.exception("[Failovarr] could not write keymap")

    def _read_ppv_keymap(self):
        try:
            with open(PPV_KEYMAP_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh) or {}
        except Exception:
            return {}

    def _write_ppv_keymap(self, keymap):
        try:
            tmp = PPV_KEYMAP_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(keymap, fh)
            os.replace(tmp, PPV_KEYMAP_FILE)
        except Exception:
            logger.exception("[Failovarr] could not write ppv keymap")

    # ----------------------------------------------------------- backups
    def _backup(self, owned_ids, keymap):
        try:
            rows = list(
                ChannelStream.objects.filter(channel_id__in=list(owned_ids))
                .values_list("channel_id", "stream_id", "order")
            )
            chans = list(
                Channel.objects.filter(id__in=list(owned_ids))
                .values("id", "name", "channel_number", "channel_group_id", "epg_data_id", "tvg_id", "is_adult")
            )
            ts = _now().strftime("%Y%m%d-%H%M%S-%f")
            path = os.path.join(DATA_DIR, f"backup_{ts}.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"channels": chans, "streams": rows, "keymap": keymap}, fh)
            for old in sorted(glob.glob(BACKUP_GLOB))[:-BACKUP_KEEP]:
                try:
                    os.remove(old)
                except Exception:
                    pass
            return path
        except Exception:
            logger.exception("[Failovarr] backup failed (continuing)")
            return None

    # ----------------------------------------------------------- status I/O
    def _write_status(self, data):
        try:
            tmp = STATUS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, STATUS_FILE)
        except Exception:
            logger.debug("could not write status file", exc_info=True)

    def _read_status(self):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return None

    def _ws_done(self, message, dry_run=False):
        send_websocket_update(
            "updates", "update",
            {"type": "failovarr", "status": "done", "dry_run": dry_run, "message": message},
        )

    # --------------------------------------------------- channel-drop safeguard
    def _read_health(self):
        try:
            with open(HEALTH_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh) or {}
        except Exception:
            return {}

    def _write_health(self, data):
        try:
            tmp = HEALTH_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, HEALTH_FILE)
        except Exception:
            logger.debug("could not write health file", exc_info=True)

    # ------------------------------------------------------- group governance
    def _read_gov(self):
        try:
            with open(GROUP_GOV_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh) or {}
        except Exception:
            return {}

    def _write_gov(self, data):
        try:
            tmp = GROUP_GOV_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, GROUP_GOV_FILE)
        except Exception:
            logger.debug("could not write group-governance file", exc_info=True)

    # Dispatcharr per-account keys that auto-enable newly-imported groups. Governance
    # REQUIRES these off (new groups must arrive disabled), so it enforces that on each run.
    _AUTO_ADD_KEYS = (
        "auto_enable_new_groups_live",
        "auto_enable_new_groups_vod",
        "auto_enable_new_groups_series",
    )

    def _enforce_auto_add_off(self, providers):
        """Ensure Dispatcharr's auto-enable-new-groups is OFF on every provider account —
        the premise governance depends on. Returns the list of account names it had to flip."""
        flipped = []
        for acct in providers:
            cp = dict(acct.custom_properties or {})
            if any(cp.get(k, True) for k in self._AUTO_ADD_KEYS):
                for k in self._AUTO_ADD_KEYS:
                    cp[k] = False
                acct.custom_properties = cp
                acct.save(update_fields=["custom_properties"])
                flipped.append(acct.name)
        return flipped

    def _snapshot_groups(self, providers):
        """Current provider groups per account: {acct_name: {'live': set(names), 'vod': set(names)}}.
        'live' = ChannelGroupM3UAccount; 'vod' = M3UVODCategoryRelation (movies + series categories)."""
        snap = {}
        try:
            from apps.vod.models import M3UVODCategoryRelation
        except Exception:
            M3UVODCategoryRelation = None
        for acct in providers:
            live = set(
                ChannelGroupM3UAccount.objects.filter(m3u_account=acct)
                .values_list("channel_group__name", flat=True)
            )
            vod = set()
            if M3UVODCategoryRelation is not None:
                vod = set(
                    M3UVODCategoryRelation.objects.filter(m3u_account=acct)
                    .values_list("category__name", flat=True)
                )
            snap[acct.name] = {"live": {n for n in live if n}, "vod": {n for n in vod if n}}
        return snap

    def _enable_groups(self, acct, live_names, vod_names):
        """Enable the named live groups / VOD categories on an account (approve)."""
        if live_names:
            ChannelGroupM3UAccount.objects.filter(
                m3u_account=acct, channel_group__name__in=list(live_names)
            ).update(enabled=True)
        if vod_names:
            try:
                from apps.vod.models import M3UVODCategoryRelation
                M3UVODCategoryRelation.objects.filter(
                    m3u_account=acct, category__name__in=list(vod_names)
                ).update(enabled=True)
            except Exception:
                logger.debug("could not enable VOD categories", exc_info=True)

    def _group_governance(self, settings, mode, do_reconcile):
        """Watch/approve new provider groups. mode: 'scan' (notify only), 'auto'
        (enable KEPT new groups), 'approve' (same as auto, from the button), 'dismiss'
        (baseline all pending, enable nothing). Returns a short report dict."""
        region_allow = self._region_allow(settings)
        cfg = self._engine_cfg(settings, region_allow)
        keep_us = cfg["keep_us_market"]
        providers = self._resolve_providers(settings)
        by_id = {a.name: a for a in providers}

        flipped = self._enforce_auto_add_off(providers)
        current = self._snapshot_groups(providers)
        gov = self._read_gov()
        baseline = gov.get("baseline", {})
        first_run = not baseline
        new_accounts = _baseline_new_accounts(baseline, current)
        if new_accounts:
            gov["baseline"] = baseline
            self._write_gov(gov)

        # pending = current groups not yet in the baseline (Roy hasn't decided on them).
        pending = []  # (acct, typ, name, is_foreign)
        for acct_name, types in current.items():
            for typ, names in types.items():
                base = set(baseline.get(acct_name, {}).get(typ, []))
                for name in sorted(names - base):
                    foreign = _group_is_foreign(name, region_allow, keep_us) or _is_junk(name)
                    pending.append((acct_name, typ, name, foreign))

        def _rebaseline():
            nb = {a: {"live": sorted(current[a]["live"]), "vod": sorted(current[a]["vod"])} for a in current}
            gov["baseline"] = nb

        report = {"mode": mode, "flipped_auto_add": flipped, "pending": len(pending), "enabled": 0}

        if first_run:
            _rebaseline()
            gov["last_notified"] = []
            self._write_gov(gov)
            report["message"] = "Group-governance baseline established (%d live+vod groups); diffs start next run." % (
                sum(len(t["live"]) + len(t["vod"]) for t in current.values())
            )
            return report

        keep = [(a, t, n) for (a, t, n, f) in pending if not f]
        skip = [(a, t, n) for (a, t, n, f) in pending if f]

        if mode in ("auto", "approve") and keep:
            for acct_name in {a for (a, _t, _n) in keep}:
                acct = by_id.get(acct_name)
                if not acct:
                    continue
                self._enable_groups(
                    acct,
                    [n for (a, t, n) in keep if a == acct_name and t == "live"],
                    [n for (a, t, n) in keep if a == acct_name and t == "vod"],
                )
            report["enabled"] = len(keep)
            # New groups arrive disabled, so the playlist pull that discovered them imported
            # no streams. Refresh just those providers now (in priority order) so the
            # reconcile that follows actually brings the channels in.
            if cfg.get("governance_refresh", True):
                names = {a for (a, _t, _n) in keep}
                accts = [a for a in providers if a.name in names]
                report["refreshed"] = self._refresh_accounts(accts)

        if mode in ("auto", "approve", "dismiss"):
            _rebaseline()  # both approve and dismiss "decide" all pending -> into baseline
            gov["last_notified"] = []
            self._write_gov(gov)
            if do_reconcile and report["enabled"]:
                try:
                    self._run_job(dry_run=False, settings=dict(settings), mode="reconcile")
                except Exception:
                    logger.exception("failovarr governance reconcile failed")

        # Notify: on scan/auto, only when the pending set changed since last notification.
        sig = sorted("%s␟%s␟%s" % (a, t, n) for (a, t, n, _f) in pending)
        if mode in ("scan", "auto"):
            if sig and sig != gov.get("last_notified", []) and _notify_mode(settings) != "off":
                self._group_alert(settings, pending, mode, flipped, report.get("refreshed"))
                gov["last_notified"] = sig
                self._write_gov(gov)

        report["message"] = self._format_gov(mode, pending, keep, skip, flipped, report["enabled"],
                                             report.get("refreshed"))
        if new_accounts:
            # Governance leaves a new account's groups alone, but whatever is enabled on it
            # still feeds the lineup — and a new account usually arrives with everything on.
            counts = ["%s: %d live groups enabled" % (
                a.name, ChannelGroupM3UAccount.objects.filter(m3u_account=a, enabled=True).count())
                for a in providers if a.name in new_accounts]
            note = ("New provider account — its groups are recorded, none changed. Every enabled "
                    "group becomes channels, so review them in Dispatcharr.\n  • " + "\n  • ".join(counts))
            report["message"] = note + "\n\n" + report["message"]
            if mode in ("scan", "auto") and _notify_mode(settings) != "off":
                self._notify_send(settings, "Failovarr: new provider", note, 4, ("new",))
        return report

    # ------------------------------------------------------- provider health check
    def _action_provider_health(self, settings):
        try:
            results = self._provider_health(dict(settings))
        except Exception as exc:
            logger.exception("failovarr provider health check failed")
            return {"status": "error", "message": f"Provider check failed: {exc}"}
        head = "Provider health check — " + ("problems found" if _health_problem(results) else "all OK")
        return {"status": "ok", "message": "\n".join([head, ""] + _health_lines(results)), "result": results}

    def _scheduled_health(self, cfg, datestr):
        """Run the nightly provider check once per target day (a marker stops retry runs
        from repeating the alert) and notify only if something failed."""
        if not bool(cfg.get("provider_health_check", True)):
            return
        marker = os.path.join(SCHED_DIR, f"health-{datestr}.marker")
        if os.path.exists(marker):
            return
        _touch(marker)
        try:
            results = self._provider_health(cfg, recheck_wait=VOD_RECHECK_WAIT_SECS)
        except Exception:
            logger.exception("failovarr scheduled provider health check failed")
            return
        logger.info("[Failovarr] provider health: %s", _health_title(results))
        for line in _health_lines(results):  # full detail, so a warning can be read from the log
            if line:
                logger.info("[Failovarr] provider health:   %s", line)
        if _health_problem(results) and _notify_mode(cfg) != "off":
            self._notify_send(cfg, _health_title(results), "\n".join(_health_lines(results)), 4, ("warning",))

    def _provider_health(self, settings, recheck_wait=0):
        """Per provider: playlist refresh, account status, a live channel, a movie.
        Returns [{"name": acct, "checks": [(label, state, detail), ...]}]."""
        cfg = self._engine_cfg(settings, self._region_allow(settings))
        want_vod = bool(settings.get("provider_health_vod", True))
        results = []
        for acct in self._resolve_providers(settings):
            if self._cancel.is_set():
                break
            close_old_connections()
            acct = M3UAccount.objects.get(id=acct.id)

            def safe(label, fn, *a):
                # One broken check must never sink the whole report.
                try:
                    return fn(*a)
                except Exception as exc:
                    logger.exception("[Failovarr] provider health: %s check errored", label)
                    return (label, "warn", "check itself errored: %s" % exc)

            checks = [safe("Playlist", self._hc_playlist, acct)]
            profile = self._hc_profile(acct)
            acc = safe("Account", self._hc_account, profile) if profile else None
            if acc:
                checks.append(acc)
            ua = self._hc_user_agent(acct)
            min_mbps = float(settings.get("provider_health_min_mbps", 15) or 0)
            checks.append(safe("Live", self._hc_live, acct, profile, ua, cfg))
            if want_vod:
                v = safe("VOD", self._hc_vod, acct, profile, ua, min_mbps, recheck_wait)
                if v:
                    checks.append(v)
            results.append({"name": acct.name, "checks": [(l, st, _scrub_urls(d)) for (l, st, d) in checks]})
        return results

    def _hc_playlist(self, acct):
        if not acct.is_active:
            return ("Playlist", "fail", "account is disabled in Dispatcharr")
        st = (acct.status or "").lower()
        msg = (acct.last_message or "").strip()
        when = _aware_utc(acct.updated_at)
        now = datetime.datetime.now(datetime.timezone.utc)
        age_h = (now - when).total_seconds() / 3600 if when else None
        stamp = when.strftime("%m-%d %H:%M UTC") if when else "never"
        if st in ("fetching", "parsing"):
            return ("Playlist", "skip", "refresh in progress right now")
        if st == "error":
            return ("Playlist", "fail", "last refresh (%s) FAILED: %s" % (stamp, msg[:160] or "no message"))
        if age_h is None or age_h > 26:
            return ("Playlist", "fail", "no refresh in over a day (last: %s)" % stamp)
        m = re.search(r"Total processed:\s*(\d+)", msg)
        if m and int(m.group(1)) == 0:
            return ("Playlist", "fail", "last refresh (%s) returned 0 streams" % stamp)
        return ("Playlist", "ok", "refreshed %s%s" % (stamp, (" (%s streams)" % format(int(m.group(1)), ",")) if m else ""))

    def _hc_profile(self, acct):
        try:
            return (acct.profiles.filter(is_default=True).first()
                    or acct.profiles.filter(is_active=True).first())
        except Exception:
            return None

    def _hc_account(self, profile):
        """Account status/expiry from Dispatcharr's last account-info refresh (no API call)."""
        try:
            status = profile.get_account_status()
            exp = profile.get_account_expiration()
        except Exception:
            return None
        if not status and not exp:
            return None
        if status and str(status).lower() != "active":
            return ("Account", "fail", "provider reports status %r" % status)
        if exp:
            try:
                exp = _aware_utc(exp)
                days = (exp - datetime.datetime.now(datetime.timezone.utc)).days
            except (TypeError, AttributeError):
                days = None
            if days is not None and days < 0:
                return ("Account", "fail", "subscription EXPIRED on %s" % exp.strftime("%Y-%m-%d"))
            if days is not None and days <= 7:
                return ("Account", "warn", "subscription expires in %d day(s) (%s)" % (days, exp.strftime("%Y-%m-%d")))
            return ("Account", "ok", "Active, expires %s" % exp.strftime("%Y-%m-%d"))
        return ("Account", "ok", "Active")

    def _hc_user_agent(self, acct):
        try:
            return acct.get_user_agent_string()
        except Exception:
            return "VLC/3.0.20 LibVLC/3.0.20"

    def _hc_in_use(self, profile):
        """True when the provider's connections are all taken (someone's watching), so the
        probe must not compete for (or kick) the slot."""
        if not profile or not profile.max_streams:
            return False
        try:
            from core.utils import RedisClient
            from apps.m3u.connection_pool import get_profile_connection_count
            used = get_profile_connection_count(profile, RedisClient.get_client())
        except Exception:
            used = int(getattr(profile, "current_viewers", 0) or 0)
        return used >= profile.max_streams

    def _hc_measure(self, url, ua, window_s):
        """Open the stream the way playback does (account UA, Connection: close), wait up to
        20 s for the first byte (shorter windows false-fail on redirected live streams), then
        time ~window_s seconds of data. Returns (ok, status_code, message, metrics|None).
        The connection is always closed before returning, releasing the provider slot. The
        URL is never logged or returned (XC credentials live in the path)."""
        if not url:
            return (False, 0, "no URL", None)
        cap = 200 * 1024 * 1024
        t_req = time.time()
        try:
            import requests
        except ImportError:
            requests = None
        if requests is not None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": ua, "Connection": "close"})
            r = None
            try:
                r = sess.get(url, stream=True, timeout=(10, 20), allow_redirects=True)
                if not (200 <= r.status_code < 300):
                    return (False, r.status_code, "HTTP %s" % r.status_code, None)
                ttfb, n, secs = _read_window(r.iter_content(65536), time.time, t_req, window_s, cap)
                if ttfb is None:
                    return (False, r.status_code, "empty response", None)
                return (True, r.status_code, "ok", {"mbps": n * 8 / secs / 1e6, "ttfb": ttfb})
            except requests.exceptions.Timeout:
                return (False, 0, "timeout", None)
            except requests.exceptions.RequestException as e:
                return (False, 0, type(e).__name__, None)
            finally:
                if r is not None:
                    r.close()
                sess.close()
        try:  # stdlib fallback
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Connection": "close"})
            with urllib.request.urlopen(req, timeout=20) as r:
                ttfb, n, secs = _read_window(iter(lambda: r.read(65536), b""), time.time, t_req, window_s, cap)
                if ttfb is None:
                    return (False, r.status, "empty response", None)
                return (True, r.status, "ok", {"mbps": n * 8 / secs / 1e6, "ttfb": ttfb})
        except urllib.error.HTTPError as e:
            return (False, e.code, "HTTP %s" % e.code, None)
        except Exception as e:
            return (False, 0, type(e).__name__, None)

    def _hc_live_url(self, stream, acct, profile):
        try:
            from apps.proxy.live_proxy.url_utils import _resolve_live_stream_url
            return _resolve_live_stream_url(stream, acct, profile)
        except Exception:
            pass
        if acct.account_type == "XC" and stream.stream_id:
            base = (acct.server_url or "").rstrip("/")
            return "%s/live/%s/%s/%s.ts" % (base, acct.username, acct.password, stream.stream_id)
        return stream.url

    def _hc_live(self, acct, profile, ua, cfg):
        """Try up to 3 live channels (~5 s read each); pass on the first that delivers data,
        so one dead channel can't false-alarm. Mbps is informational — a live channel
        arrives at its own bitrate, so it says nothing about the route's capacity."""
        if self._hc_in_use(profile):
            return ("Live", "skip", "provider in use (someone's watching) — not tested")
        ids = list(ChannelStream.objects.filter(
            stream__m3u_account=acct, channel__channel_number__lt=cfg.get("ppv_number_start", 90000),
        ).values_list("stream_id", flat=True).distinct()[:5000])
        attempts = []
        for sid in random.sample(ids, min(3, len(ids))):
            stream = Stream.objects.filter(id=sid).first()
            if not stream:
                continue
            ok, code, msg, met = self._hc_measure(self._hc_live_url(stream, acct, profile), ua, 5)
            attempts.append((ok, code, msg, stream.name, met))
            if ok:
                break
        label, state, detail = _summarize_attempts("Live", attempts, "live is down or blocked from this exit")
        if state == "ok":
            detail = detail.replace(" Mbps,", " Mbps (channel bitrate),", 1)
        return (label, state, detail)

    def _hc_vod(self, acct, profile, ua, min_mbps=0, recheck_wait=0):
        props = acct.custom_properties if isinstance(acct.custom_properties, dict) else {}
        if acct.account_type != "XC" or not props.get("enable_vod"):
            return None
        if self._hc_in_use(profile):
            return ("VOD", "skip", "provider in use (someone's watching) — not tested")
        try:
            from apps.vod.models import M3UMovieRelation, M3UVODCategoryRelation
        except Exception:
            return None
        cats = list(M3UVODCategoryRelation.objects.filter(m3u_account=acct, enabled=True).values_list("category_id", flat=True))
        ids = list(M3UMovieRelation.objects.filter(m3u_account=acct, category_id__in=cats).values_list("id", flat=True)[:5000])
        attempts = []
        tried = set()

        def read(rid):
            tried.add(rid)
            rel = M3UMovieRelation.objects.select_related("movie").filter(id=rid).first()
            if not rel:
                return None
            try:
                url = rel.get_stream_url(profile)
            except Exception:
                url = None
            ok, code, msg, met = self._hc_measure(url, ua, 8)
            return (ok, code, msg, rel.movie.name if rel.movie else rel.stream_id, met)

        for rid in random.sample(ids, min(3, len(ids))):
            a = read(rid)
            if not a:
                continue
            attempts.append(a)
            if a[0]:
                break
        label, state, detail = _summarize_attempts("VOD", attempts, "VOD may be blocked from this VPN exit")
        win = next((a for a in attempts if a[0]), None)
        mbps = (win[4] or {}).get("mbps") if win and len(win) > 4 else None
        state, detail = _speed_verdict(state, detail, mbps, min_mbps)
        slow = win is not None and state == "warn"
        if slow and not recheck_wait:
            detail += " — one title only (the nightly check re-tests a 2nd title before alerting)"
        elif slow:
            # One slow file isn't a slow exit: wait out the provider's hold on the session we
            # just closed, then read a different movie.
            logger.info("[Failovarr] provider health: %s VOD slow on one title; re-checking another in %ds",
                        acct.name, recheck_wait)
            end = time.time() + recheck_wait
            while time.time() < end and not self._cancel.is_set():
                time.sleep(5)
            second = None
            rest = [i for i in ids if i not in tried]
            if rest and not self._cancel.is_set() and not self._hc_in_use(profile):
                b = read(random.choice(rest))
                if b:
                    second = (b[0], b[1] or b[2], b[3], b[4])
            state, detail = _recheck_verdict(detail, second, min_mbps)
        return (label, state, detail)

    def _retry_failed_refreshes(self, settings):
        """Nightly self-heal: a provider whose last playlist refresh FAILED gets one more
        try before the reconcile, so a one-off provider error doesn't leave a day-old
        lineup and PPV set. Returns {account_name: result}; {} when nothing had failed."""
        ids = [a.id for a in self._resolve_providers(settings)]
        failed = list(M3UAccount.objects.filter(id__in=ids, status="error", is_active=True))
        if not failed:
            return {}
        return self._refresh_accounts(failed, why="last refresh failed")

    def _refresh_accounts(self, accounts, timeout=REFRESH_TIMEOUT_SECS, why="to import newly enabled groups"):
        """Refresh M3U accounts ONE AT A TIME and wait for each to finish, so groups just
        enabled get their streams imported (Dispatcharr only imports ENABLED groups, and new
        groups arrive disabled). Sequential on purpose: simultaneous refreshes on the same
        provider trip provider-side 404s. Never raises; returns {account_name: result}."""
        results = {}
        try:
            from apps.m3u.tasks import refresh_single_m3u_account
        except Exception:
            logger.exception("[Failovarr] governance refresh: cannot import refresh task")
            return {a.name: "unavailable" for a in accounts}
        terminal = ("success", "error")
        for acct in accounts:
            if self._cancel.is_set():
                results[acct.name] = "cancelled"
                continue
            close_old_connections()
            before = M3UAccount.objects.filter(id=acct.id).values_list("updated_at", flat=True).first()
            try:
                refresh_single_m3u_account.delay(acct.id)
            except Exception:
                logger.exception("[Failovarr] governance refresh: could not queue %s", acct.name)
                results[acct.name] = "unavailable"
                continue
            logger.info("[Failovarr] playlist refresh: refreshing %s (%s)", acct.name, why)
            start = time.time()
            res, seen_busy = "timeout", False
            while time.time() - start < timeout:
                time.sleep(5)
                close_old_connections()
                row = M3UAccount.objects.filter(id=acct.id).values("status", "updated_at").first() or {}
                st = row.get("status")
                if st and st not in terminal:
                    seen_busy = True
                    continue
                # Finished = terminal status AND (we saw it working, or it was re-stamped after
                # we queued it and enough time passed that a queued task would have started).
                restamped = bool(before and row.get("updated_at") and row["updated_at"] > before)
                if st in terminal and (seen_busy or (restamped and time.time() - start >= 30)):
                    res = "ok" if st == "success" else "error"
                    break
            results[acct.name] = res
            logger.info("[Failovarr] playlist refresh: %s -> %s (%.0fs)", acct.name, res, time.time() - start)
        return results

    def _group_alert(self, settings, pending, mode, flipped, refreshed=None):
        kept = [(a, t, n) for (a, t, n, f) in pending if not f]
        forn = [(a, t, n) for (a, t, n, f) in pending if f]
        lines = ["%d new provider group(s) past baseline." % len(pending)]
        if kept:
            verb = "auto-enabled" if mode == "auto" else "to approve"
            lines.append("")
            lines += _govt_block("KEEP (%s)" % verb, kept)
        if forn:
            lines.append("")
            lines += _govt_block("foreign/junk (ignored)", forn)
        if refreshed:
            lines.append("")
            lines += _refresh_lines(refreshed)
        if flipped:
            lines.append("")
            lines.append("(enforced auto-enable-new-groups OFF on: %s)" % ", ".join(flipped))
        # Auto mode already enabled the kept groups (FYI); manual mode waits for you (today).
        prio = 3 if (mode == "auto" or not kept) else 4
        self._notify_send(settings, "Failovarr: new groups", "\n".join(lines), prio, ("new",))

    def _format_gov(self, mode, pending, keep, skip, flipped, enabled, refreshed=None):
        parts = []
        if flipped:
            parts.append("enforced auto-add OFF on %s" % ", ".join(flipped))
        parts.append("%d pending (%d keep, %d foreign/junk)" % (len(pending), len(keep), len(skip)))
        if mode in ("auto", "approve"):
            parts.append("enabled %d" % enabled)
        elif mode == "dismiss":
            parts.append("dismissed all pending (baselined, none enabled)")
        lines = ["Group governance: " + "; ".join(parts) + "."]
        if keep:
            lines.append("")
            lines += _govt_block("KEEP", keep)
        if skip:
            lines.append("")
            lines += _govt_block("foreign/junk", skip)
        if refreshed:
            lines.append("")
            lines += _refresh_lines(refreshed)
        return "\n".join(lines)

    def _emergency_alert(self, settings, health):
        msg = (
            f"A Failovarr reconcile would have pruned {health.get('to_prune','?')} of "
            f"{health.get('existing','?')} channels (only {health.get('desired','?')} "
            "survived the provider gather).\n\n"
            "This is the signature of a provider outage: an M3U refresh came back "
            "empty/tiny. Pruning was SKIPPED as a precaution — Failovarr will not delete "
            "channels during a suspected collapse.\n\n"
            "To recover: refresh the provider M3U accounts once they're back, then run "
            "Failovarr reconcile. (If this was a deliberate large cleanup, just run it "
            "again — the next run lets the reduction through.)"
        )
        self._notify_send(settings, "Failovarr: CHANNEL DROP — pruning skipped", msg, 5, ("rotating_light",))

    # --------------------------------------------------------------- reporting
    def _format_report(self, data):
        """Sectioned, one-metric-per-line report — reads cleanly in ntfy and the
        View-last panel. Built from the stats dict (not a comma-run-on sentence), and
        mode-aware so a PPV run labels its own numbers. Each row is emitted only when its
        value exists, so nothing prints as '?'. """
        mode = data.get("mode", "?")
        tag = " · dry-run" if data.get("dry_run") else ""
        title = {
            "reconcile": "Reconcile", "seed": "Seed / reset",
            "ppv": "PPV events", "epg": "EPG match",
        }.get(mode, str(mode).title())
        lines = ["%s — %s%s" % (title, data.get("status", "?"), tag)]
        s = data.get("stats", {}) or {}

        def section(header, rows):
            rows = [(v, l) for (v, l) in rows if v is not None]
            if not rows:
                return
            lines.append("")
            lines.append(header)
            for v, l in rows:
                lines.append(("  • %s %s" % (v, l)).rstrip())

        if mode == "ppv":
            section("Events", [
                (s.get("created"), "added"),
                (s.get("updated"), "updated"),
                (s.get("pruned"), "ended / removed"),
            ])
            pairs, single = s.get("failover_pairs"), s.get("single_source")
            total = (pairs or 0) + (single or 0) if (pairs is not None or single is not None) else None
            section("Live now", [
                (total, "total"),
                (pairs, "failover pairs"),
                (single, "single-source"),
            ])
        else:
            section("Streams", [
                (s.get("streams_scanned"), "scanned"),
                (s.get("streams_skipped_event"), "skipped (event)"),
                (s.get("streams_skipped_foreign"), "skipped (foreign)"),
                (s.get("streams_skipped_junk"), "skipped (junk)"),
            ])
            section("Channels", [
                (s.get("keys_total"), "total"),
                (s.get("failover_pairs"), "failover pairs"),
                (s.get("single_source"), "single-source"),
                (s.get("adult"), "adult"),
                (s.get("locals_by_callsign"), "locals"),
                (s.get("event_slots") or None, "event slots (fixed)"),
                (s.get("event_slots_adopted") or None, "slots kept their existing channel"),
                (s.get("event_slots_to_ppv") or None, "event-slot streams sent to PPV"),
            ])
            created = s.get("created", s.get("channels_to_create"))
            updated = s.get("updated")
            pruned = s.get("pruned", s.get("channels_to_prune"))
            section("Changes", [
                (("+%s" % created) if created is not None else None, "added"),
                (("~%s" % updated) if updated is not None else None, "updated"),
                (("-%s" % pruned) if pruned is not None else None, "pruned"),
            ])

        e = data.get("epg")
        if e:
            srcs = e.get("sources") or ([e.get("source")] if e.get("source") else [])
            src = (" (%s)" % ", ".join(srcs)) if srcs else ""
            section("EPG", [("%s mapped%s" % (e.get("matched", "?"), src), "")])

        h = data.get("health")
        if h:
            section("Health", [(h.get("existing"), "owned"), (h.get("to_prune"), "would prune")])
            if h.get("collapse"):
                lines.append("  ⚠️ COLLAPSE — prune blocked")

        if data.get("backup"):
            section("Backup", [(data["backup"], "")])

        # Fallback: nothing structured (e.g. a plain/error report) — show the message so
        # the notification is never just a bare header line.
        if len(lines) == 1 and data.get("message"):
            lines += ["", data["message"]]
        return "\n".join(lines)

    # ----------------------------------------------------------------- ntfy
    def _notify_send(self, settings, title, message, priority, tags=()):
        """Publish one ntfy message. Priority is ntfy's 1-5: 5 act now, 4 today, 3 FYI,
        2 quiet. Returns True on a 2xx; a failure is logged, never raised."""
        try:
            req = _ntfy_request(settings, title, message, priority, tags)
            if req is None:
                return False
            url, body, headers = req
            r = urllib.request.Request(url, data=body, headers=headers, method="POST")
            raw = urllib.request.urlopen(r, timeout=10).read(4096)
            # A redirect (http -> https) turns the POST into a GET that returns the web app
            # with a 200; only ntfy's JSON reply with a message id means it was published.
            try:
                if json.loads(raw.decode("utf-8")).get("id"):
                    return True
            except Exception:
                pass
            logger.warning("[Failovarr] ntfy notify failed: the server didn't answer like ntfy "
                           "(redirected? use the https:// URL)")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(300).decode("utf-8", "replace").strip()
            except Exception:
                pass
            logger.warning("[Failovarr] ntfy notify failed: HTTP %s %s", exc.code, detail)
        except Exception as exc:
            logger.warning("[Failovarr] ntfy notify failed: %s", exc)
        return False

    def _notify_run(self, settings, ok, message, changed=None):
        mode = _notify_mode(settings)
        if mode == "off":
            return
        if mode == "on_failure" and ok:
            return
        if mode == "on_change" and ok and changed == 0:
            return  # succeeded with nothing to do — stay quiet
        if not ok:
            self._notify_send(settings, "Failovarr: nightly run FAILED", message, 4, ("x",))
        elif changed == 0:
            self._notify_send(settings, "Failovarr: nightly run OK, no changes", message, 2, ("white_check_mark",))
        else:
            self._notify_send(settings, "Failovarr: nightly run OK", message, 3, ("white_check_mark",))

    def _action_test_notify(self, settings):
        server = (settings.get("ntfy_server_url") or "").strip().lower()
        if not server or not (settings.get("ntfy_topic") or "").strip():
            return {"status": "error", "message": "Set the ntfy server URL and topic first (and Save settings)."}
        if not server.startswith(("https://", "http://")):
            return {"status": "error", "message": "The ntfy server URL must start with https:// (e.g. https://ntfy.sh)."}
        mode = _notify_mode(settings)
        msg = ("Test from Failovarr v%s. If you can read this, notifications work.\n"
               "Notifications for scheduled runs: %s." % (__version__, mode.replace("_", " ")))
        if self._notify_send(settings, "Failovarr: test notification", msg, 3, ("bell",)):
            note = "" if mode != "off" else " Notifications are Off, so nightly runs won't send any yet."
            return {"status": "ok", "message": "Test notification sent." + note}
        return {"status": "error",
                "message": "ntfy didn't accept it. Check the server URL, topic and token; the "
                           "Dispatcharr log has the server's answer ('ntfy notify failed')."}

    # ------------------------------------------------------------- scheduler
    def _ensure_scheduler(self):
        if _is_task_worker(sys.argv):
            return
        for t in threading.enumerate():
            if t.name == "failovarr-sched" and t.is_alive():
                return
        Plugin._sched_stop.clear()
        t = threading.Thread(target=self._scheduler_loop, name="failovarr-sched", daemon=True)
        Plugin._sched_thread = t
        t.start()
        logger.info("[Failovarr] scheduler thread active (checks schedule_time every %ss)", SCHED_TICK_SECS)

    def _scheduler_loop(self):
        os.makedirs(SCHED_DIR, exist_ok=True)
        while not Plugin._sched_stop.wait(SCHED_TICK_SECS):
            try:
                self._scheduler_tick()
            except Exception:
                logger.exception("failovarr scheduler tick failed")

    def _scheduler_tick(self):
        close_old_connections()
        # NEVER run the schedule while the plugin is disabled. The scheduler thread
        # keeps ticking (it can't reliably be torn down on disable), so the gate has
        # to live here — otherwise a disabled plugin would keep firing the daily run
        # and its notifications.
        if not self._plugin_enabled():
            return
        cfg = self._scheduled_settings()
        # PPV events run on their own fast cadence, independent of the daily reconcile.
        self._ppv_tick(cfg)
        target = self._parse_hhmm(cfg.get("schedule_time"))
        if not target:
            return
        now = _now()
        target_today = now.replace(hour=target[0], minute=target[1], second=0, microsecond=0)
        target_dt = target_today if target_today <= now else target_today - datetime.timedelta(days=1)
        if (now - target_dt).total_seconds() > SCHED_WINDOW_SECS:
            return
        datestr = target_dt.strftime("%Y%m%d")
        success_marker = os.path.join(SCHED_DIR, f"success-{datestr}.marker")
        if os.path.exists(success_marker):
            return
        # Hard cap: at most MAX_DAILY_ATTEMPTS runs per target day, spaced by the
        # cooldown. On failure it retries a couple of times then GIVES UP for the day
        # (no indefinite 15-min retry, no notification spam). A success writes the
        # marker above and stops further attempts regardless.
        att = self._read_attempt()
        if att.get("date") != datestr:
            att = {"date": datestr, "count": 0, "last": 0.0}
        if att.get("count", 0) >= MAX_DAILY_ATTEMPTS:
            return
        if att.get("last") and (time.time() - att["last"]) < SCHED_COOLDOWN_SECS:
            return
        # Acquire the lock BEFORE consuming a daily attempt — otherwise lock contention
        # (a manual run, or another worker) would burn all 3 attempts without ever
        # running and skip the day's reconcile.
        if not self._acquire_lock():
            return
        att["count"] = att.get("count", 0) + 1
        att["last"] = time.time()
        self._write_attempt(att)
        self._cancel.clear()
        ok = False
        notify_body = ""
        changed = None
        try:
            logger.info("[Failovarr] scheduled reconcile firing (target %02d:%02d UTC)", *target)
            # Group governance runs BEFORE the reconcile: in auto mode it enables kept new
            # groups so the reconcile below folds them in (no double reconcile); in manual
            # mode it just notifies. do_reconcile=False — the tick's own reconcile follows.
            if bool(cfg.get("group_governance", False)):
                try:
                    gmode = "auto" if bool(cfg.get("group_governance_auto", False)) else "scan"
                    self._group_governance(cfg, mode=gmode, do_reconcile=False)
                except Exception:
                    logger.exception("failovarr scheduled group-governance failed")
            # After governance (its own refresh may already have cleared the failure).
            retried = {}
            if bool(cfg.get("provider_refresh_retry", True)):
                try:
                    retried = self._retry_failed_refreshes(cfg)
                except Exception:
                    logger.exception("failovarr playlist refresh retry failed")
            report = self._run_job(dry_run=False, settings=cfg, mode="reconcile")
            ok = bool(report and report.get("status") == "done")
            st = (report or {}).get("stats", {}) or {}
            changed = (st.get("created", 0) or 0) + (st.get("updated", 0) or 0) + (st.get("pruned", 0) or 0)
            # Full multi-line report in the notification (not just the one-line summary).
            notify_body = self._format_report(report) if report else "no report"
            if retried:
                notify_body = "\n".join(_retry_lines(retried)) + "\n\n" + notify_body
            # Refresh PPV events once, right after the daily reconcile — a once-a-day
            # client only sees a daily snapshot anyway, and failover works at playback
            # without a refresh. (Intra-day cadence is opt-in via _ppv_tick.)
            if ok and bool(cfg.get("ppv_events", False)):
                try:
                    prep = self._ppv_job(dry_run=False, settings=cfg)
                    if prep:
                        notify_body += "\n\n" + self._format_report(prep)
                except Exception:
                    logger.exception("failovarr daily PPV refresh failed")
            if ok:
                _touch(success_marker)
                self._cleanup_markers()
        except Exception as exc:
            logger.exception("failovarr scheduled run failed")
            ok = False
            notify_body = f"Reconcile failed:\n{exc}"
        finally:
            close_old_connections()
            self._release_lock()
            self._notify_run(cfg, ok, notify_body, changed)
        # Provider health check runs LAST: a VOD probe can make a provider refuse new
        # connections for a few minutes, so it must not precede the governance refresh.
        try:
            self._scheduled_health(cfg, datestr)
        except Exception:
            logger.exception("failovarr provider health check failed")

    def _ppv_tick(self, cfg):
        """OPTIONAL intra-day PPV refresh, for clients that pull the playlist more than
        once a day. Off by default (0) — PPV normally refreshes once with the daily
        reconcile, which is all a once-a-day client can see anyway. Shares the run lock."""
        if not bool(cfg.get("ppv_events", False)):
            return
        minutes = int(cfg.get("ppv_schedule_minutes", 0) or 0)
        if minutes <= 0:
            return
        interval = max(5, minutes) * 60
        marker = os.path.join(SCHED_DIR, "ppv_last.ts")
        last = self._read_ts(marker)
        if last and (time.time() - last) < interval:
            return
        if not self._acquire_lock():
            return
        try:
            _atomic_write(marker, str(time.time()))
            self._cancel.clear()
            report = self._ppv_job(dry_run=False, settings=cfg)
            logger.info("[Failovarr] scheduled PPV refresh: %s", (report or {}).get("message", "?"))
        except Exception:
            logger.exception("failovarr ppv tick failed")
        finally:
            close_old_connections()
            self._release_lock()

    def _read_ts(self, path):
        try:
            with open(path) as fh:
                return float(fh.read().strip())
        except Exception:
            return None

    def _scheduled_settings(self):
        from apps.plugins.models import PluginConfig
        cfg = PluginConfig.objects.filter(key=PLUGIN_KEY).values("settings").first()
        saved = (cfg or {}).get("settings", {}) or {}
        merged = dict(_SCHED_DEFAULTS)
        merged.update({k: v for k, v in saved.items() if v is not None})
        return merged

    def _parse_hhmm(self, val):
        val = (val or "").strip()
        if not val:
            return None
        try:
            hh, mm = val.split(":")
            hh, mm = int(hh), int(mm)
            if 0 <= hh < 24 and 0 <= mm < 60:
                return (hh, mm)
        except Exception:
            pass
        return None

    def _read_attempt(self):
        try:
            with open(ATTEMPT_FILE, "r") as fh:
                return json.load(fh) or {}
        except Exception:
            return {}

    def _write_attempt(self, data):
        _atomic_write(ATTEMPT_FILE, json.dumps(data))

    def _plugin_enabled(self):
        """Is this plugin currently enabled? Fail CLOSED (treat unknown as disabled)
        so the schedule never fires for a disabled/unregistered plugin."""
        try:
            from apps.plugins.models import PluginConfig
            row = PluginConfig.objects.filter(key=PLUGIN_KEY).values("enabled").first()
            return bool(row and row["enabled"])
        except Exception:
            logger.debug("could not read plugin enabled state", exc_info=True)
            return False

    def _cleanup_markers(self):
        try:
            cutoff = time.time() - 8 * 86400
            for fn in os.listdir(SCHED_DIR):
                fp = os.path.join(SCHED_DIR, fn)
                if fn.startswith(("success-", "health-")) and os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
        except Exception:
            pass


# Trailing timeshift tokens: an East/West/Pacific feed shares the base channel's
# guide (schedule offset only), so falling back to the base key is safe/deterministic.
_EPG_TIMESHIFT = {"EAST", "WEST", "PACIFIC"}

# ----------------------------------------------------------------- tiny alias table
# Deterministic EPG aliases (channel key -> myepg.top name key). Grown over time.
_EPG_ALIAS = {
    "A AND E": "AE",
    "AE": "A AND E",
    "TBS NETWORK": "TBS",
}


def _compile(pattern):
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        logger.warning("[Failovarr] bad regex %r — ignoring", pattern)
        return None


def _atomic_write(path, text):
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        pass


def _touch(path):
    _atomic_write(path, _iso(_now()))


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]
