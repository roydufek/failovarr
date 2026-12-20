"""Standalone unit tests for Failovarr's PURE (string-only) functions.

These lock the deterministic matching contract — the normalize/key/classify logic
that decides how channels consolidate. They need NO Dispatcharr/Django runtime:
plugin.py's only module-load imports outside the stdlib are `django.db` and the
`apps.*` models, and none of the pure functions touch them, so we stub those three
and import plugin.py by path.

Run:
    python tests/test_pure.py     # plain, no dependencies
    pytest tests/                 # if pytest is installed
"""
import importlib.util
import os
import sys
import types

# --- stub the Dispatcharr/Django imports plugin.py does at module load ----------
def _stub(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    m.__getattr__ = lambda attr: type(attr, (object,), {})  # any other name -> dummy class
    sys.modules[name] = m
    return m


class _Tx:
    def atomic(self, *a, **k):
        class _C:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

        return _C()


_stub("django")
_stub("django.db", close_old_connections=lambda *a, **k: None, transaction=_Tx())
for _n in ("apps", "apps.channels", "apps.channels.models", "apps.m3u", "apps.m3u.models"):
    _stub(_n)

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("failovarr_plugin", os.path.join(_HERE, "..", "plugin.py"))
fv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fv)

REGION = {"US", "EN"}


# --- quality tier logic ---------------------------------------------------------
def test_is_quality_token():
    for t in ("HD", "4K", "UHD", "FHD", "SD", "720P", "1080", "2160", "3840", "60FPS", "RAW"):
        assert fv._is_quality_token(t), f"{t} should be quality"
    for t in ("CNN", "ESPN", "480", "66", "NEWS", "CW"):
        assert not fv._is_quality_token(t), f"{t} should NOT be quality"


def test_quality_suffix_canonical_tiers():
    assert fv._quality_suffix("US| ESPN HD") == ""          # HD is baseline
    assert fv._quality_suffix("US| ESPN") == ""             # untagged = baseline
    assert fv._quality_suffix("US| ESPN FHD") == ""         # FHD folds to baseline
    assert fv._quality_suffix("US| ESPN 4K") == "4K"
    assert fv._quality_suffix("US| ESPN UHD 3840P") == "4K"  # different decoration, same tier
    assert fv._quality_suffix("US| ESPN SD") == "SD"
    assert fv._quality_suffix("US| ESPN 60FPS") == "60FPS"
    assert fv._quality_suffix("US| ESPN 4K 60FPS") == "4K 60FPS"


# --- consolidation key ----------------------------------------------------------
def test_consolidation_key_separator_and_baseline():
    # Trex "US|" and Strong "US:" of the same HD channel collapse to one key.
    assert fv._consolidation_key("US| CNN HD", REGION, False) == \
           fv._consolidation_key("US: CNN HD", REGION, False)
    # HD/untagged both baseline -> same key.
    assert fv._consolidation_key("US| CNN", REGION, False) == \
           fv._consolidation_key("US| CNN HD", REGION, False)


def test_pipe_wrapped_prefix_matches_bare():
    # dream writes "|US| NAME"; trex "US| NAME"; strong "US: NAME" — one channel.
    k = fv._consolidation_key("US| TLC WEST", REGION, True)
    assert fv._consolidation_key("|US| TLC WEST", REGION, True) == k == "TLC WEST"
    assert fv._consolidation_key("|US| CBS ᴴᴰ", REGION, True) == fv._consolidation_key("US: CBS HD", REGION, True)
    assert fv._display_name("|US| TLC WEST", REGION) == "TLC WEST"
    # group labels: "|US| ✪ NEWS" lands in the same group as trex's "US| NEWS"
    assert fv._group_display("|US| ✪ NEWS") == fv._group_display("US| NEWS") == "NEWS"
    # a foreign pipe-wrapped prefix is still a prefix (kept in the key, flagged foreign)
    assert fv._consolidation_key("|TH| CNN", REGION, True) == "TH CNN"
    assert fv._group_is_foreign("|TH| CNN", REGION, True)
    # names with a pipe that ISN'T a leading prefix are unchanged
    assert fv._consolidation_key("NEXT | HOFSTRA VS. FORDHAM", REGION, True) == "NEXT HOFSTRA VS FORDHAM"


def test_clean_names_for_players():
    cn = fv._clean_name
    assert cn("❄ Home Alone") == "Home Alone"
    assert cn("Football Event 99ⓧ: No Scheduled Event") == "Football Event 99: No Scheduled Event"
    assert cn("MLS Wrap-Up⁩") == "MLS Wrap-Up"                        # invisible control char
    assert cn("Men`s GS: Copper Run 2") == "Men's GS: Copper Run 2"
    assert cn("90 DAY FIANC�") == "90 DAY FIANC"                      # broken-character mark
    assert cn("SPECTRUM OC16®") == "SPECTRUM OC16"
    assert cn("St. Vincentâ€™s") == "St. Vincent's"       # cp1252 mojibake
    assert cn("¡HOLA! TV") == "¡HOLA! TV" and cn("A – B") == "A - B"
    # the box-drawing bar is read as a prefix separator, so the region tag goes too
    assert fv._display_name("┃US┃ REALITY SHOW 17 HD", REGION) == "REALITY SHOW 17 HD"
    assert fv._consolidation_key("┃US┃ PLAY KIDZ SONIC HD", REGION, True) == fv._consolidation_key("US| PLAY KIDZ SONIC", REGION, True)
    assert fv._display_name("US| CNN HD", REGION) == "CNN HD"                # ordinary names unchanged
    assert fv._slot_display(("Football Event", 99, "No Scheduled Event")) == "Football Event 99 - No Scheduled Event"


def test_consolidation_key_tiers_and_plus():
    k_hd = fv._consolidation_key("US| ESPN HD", REGION, False)
    k_4k = fv._consolidation_key("US| ESPN 4K", REGION, False)
    assert k_hd != k_4k                      # HD vs 4K are distinct channels when merge is OFF
    assert fv._consolidation_key("US| ESPN UHD", REGION, False) == k_4k  # UHD == 4K tier
    # merge_quality ON drops the tier -> HD and 4K collapse.
    assert fv._consolidation_key("US| ESPN 4K", REGION, True) == \
           fv._consolidation_key("US| ESPN HD", REGION, True)
    # "+" brand stays distinct from base.
    assert fv._consolidation_key("US| AMC", REGION, False) != \
           fv._consolidation_key("US| AMC+", REGION, False)
    # non-region prefix (GO/PRIME) is kept in the key.
    assert "GO" in fv._consolidation_key("GO| FOO", REGION, False)


# --- group aliases --------------------------------------------------------------
def test_parse_group_aliases():
    assert fv._parse_group_aliases("SPORT = SPORTS") == {"SPORT": "SPORTS"}
    assert fv._parse_group_aliases("") == {}
    assert fv._parse_group_aliases("a -> b, c => d") == {"A": "b", "C": "d"}  # case-insensitive key
    assert fv._parse_group_aliases("news:NEWS") == {"NEWS": "NEWS"}


# --- subset profiles ------------------------------------------------------------
def test_parse_subset_profiles():
    assert fv._parse_subset_profiles("plex = ENTERTAINMENT") == [("plex", frozenset({"ENTERTAINMENT"}))]
    multi = dict(fv._parse_subset_profiles("plex = A, B\nkids = C"))
    assert multi["plex"] == frozenset({"A", "B"}) and multi["kids"] == frozenset({"C"})
    # semicolon separator + lowercase groups uppercased
    assert dict(fv._parse_subset_profiles("plex=entertainment; sports = SPORTS"))["sports"] == frozenset({"SPORTS"})
    # reserved (base/adult) names skipped; duplicate name keeps first
    assert fv._parse_subset_profiles("failovarr = X", reserved=("failovarr", "failovarr+18")) == []
    assert dict(fv._parse_subset_profiles("plex = A\nplex = B"))["plex"] == frozenset({"A"})


# --- group display / cleaning ---------------------------------------------------
def test_group_display_cleaning_and_alias():
    # superscripts + resolution + decorative glyph all stripped -> clean label
    assert fv._group_display("4K| RELAX ᵁᴴᴰ ³⁸⁴⁰ᴾ ☼", True) == "RELAX"
    # alias folds singular into plural
    assert fv._group_display("US| SPORT", True, {"SPORT": "SPORTS"}) == "SPORTS"
    # generic trailing word dropped when drop_suffix on
    assert fv._group_display("US| NEWS NETWORK", True) == "NEWS"
    # resolution-only group -> clean 4K label
    assert fv._group_display("4K| UHD 3840P", True) == "4K"


def test_city_local_group():
    assert fv._city_local_group("CITY| CW KDAF MIAMI RAW") == "CW"
    assert fv._city_local_group("CITY| PBS WGBH BOSTON") == "PBS"
    assert fv._city_local_group("CITY| TMO KVEA LA") == "Telemundo"
    assert fv._city_local_group("CITY| KICU SAN FRANCISCO") == "Independent"  # bare callsign
    assert fv._city_local_group("US| CNN HD") is None                        # not a CITY feed


# --- callsign / prefix / junk ---------------------------------------------------
def test_epg_callsign():
    assert fv._epg_callsign("KCEN-DT") == "KCEN"
    assert fv._epg_callsign("WHDC-LD") == "WHDC"
    assert fv._epg_callsign("Discovery Channel") is None


def test_callsign_stopwords():
    assert fv._callsign("ABC ATLANTA (KABC)") == "KABC"   # parenthesized wins
    assert fv._callsign("NBC WEST") is None               # WEST is a stopword, not a callsign
    assert fv._callsign("ABC KIDS") is None               # KIDS is a stopword


def test_country_prefix():
    assert fv._country_prefix("AR| FOO") == "AR"
    assert fv._country_prefix("US| CNN") == "US"
    assert fv._country_prefix("No Prefix Here") is None


def test_group_is_foreign_region_aware():
    RA = {"US", "EN"}
    # home-market prefixes kept
    assert fv._group_is_foreign("US| CNN HD", RA, True) is False
    assert fv._group_is_foreign("EN| BBC", RA, True) is False
    assert fv._group_is_foreign("AMAZON MOVIES", RA, True) is False  # no prefix -> kept
    # denylisted foreign prefixes filtered
    assert fv._group_is_foreign("DE| FOO", RA, True) is True
    assert fv._group_is_foreign("AR| BAR", RA, True) is True
    # non-Latin script is foreign regardless of prefix (e.g. an Arabic VOD category)
    assert fv._group_is_foreign("مسلسلات كرتون للكبار", RA, True) is True
    # region-aware (NOT US-hardcoded): add DE to the allowlist -> DE now kept
    assert fv._group_is_foreign("DE| FOO", {"US", "EN", "DE"}, True) is False


def test_group_is_foreign_alt_naming_forms():
    RA = {"US", "EN"}
    F = lambda n: fv._group_is_foreign(n, RA, True)  # noqa: E731
    # leading-pipe form
    assert F("|DE| ANIME FILME") is True
    assert F("|AR| TABII") is True
    assert F("|EN| 4K MOVIES") is False          # EN = home
    # spaced-dash form (accepted only for known codes)
    assert F("DE - FILME 2025/2026") is True
    assert F("AF - IROKO TV") is True
    assert F("BN - BENGALI") is True
    assert F("EN - COMEDY") is False             # EN = home
    assert F("SPORTS - EXTRA") is False          # non-code word is NOT a prefix
    # spelled-out country as the leading word
    assert F("DENMARK SPORT HD") is True
    assert F("GREECE NETFLIX") is True
    assert F("NORWAY GOLD RAW") is True
    assert F("CHINA ANIMATION") is True
    assert F("SOUTH AFRICA SERIES") is True      # two-word key
    assert F("ENGLISH SERIES") is False          # language, not a foreign country
    # BEE (beIN) denylist prefix
    assert F("BEE| AL KASS") is True


def test_group_is_foreign_no_false_positives():
    """US/English content must never read as foreign (would block auto-enable)."""
    RA = {"US", "EN"}
    F = lambda n: fv._group_is_foreign(n, RA, True)  # noqa: E731
    for n in (
        "US| CNN HD", "NETFLIX MOVIES", "DISNEY+ KIDS", "APPLE+ MOVIES",
        "HBO MAX SERIES", "PARAMOUNT+", "SOCCER FOOTBALL", "MARVEL MOVIES (MULTI)",
        "24/7 COMEDY VIP", "RATED R", "TOP IMDB/OSCAR MOVIES", "FORMULA 1 + MOTO GP",
        "|EN| NETFLIX", "EN - KIDS", "ENGLISH REALITY SERIES", "FOR ADULTS",
        "4K RELAX UHD 3840P", "Default Group", "Uncategorized",
    ):
        assert F(n) is False, n


def test_group_is_foreign_region_relax_all_forms():
    """A DE user keeps German content in every naming form; AR stays foreign."""
    RA = {"US", "EN", "DE"}
    F = lambda n: fv._group_is_foreign(n, RA, True)  # noqa: E731
    assert F("|DE| ANIME") is False
    assert F("DE - FILME") is False
    assert F("GERMANY DOKU SERIEN") is False
    assert F("|AR| TABII") is True


def test_homoglyph_fold():
    # Latin small-cap look-alikes NFKD leaves alone get mapped to ASCII
    assert fv._fold("cɪty") == "cIty"          # ɪ -> I
    assert fv._fold("ɴᴀ") == "NA"          # ɴᴀ -> NA
    # superscripts still fold as before (NFKD)
    assert fv._fold("ᴴᴰ") == "HD"          # ᴴᴰ -> HD
    # real non-Latin is NOT touched (must stay foreign-detectable)
    assert fv._is_non_latin("مسلسلات") is True
    assert fv._is_non_latin("Россия") is True


def test_duplicate_prefix_fold():
    RA = {"US", "EN"}
    DUP = {"TV"}
    # a TV|-dump channel now shares the key with the clean copy -> they merge
    k_clean = fv._consolidation_key("US| A&E HD", RA, True, frozenset())
    k_tv = fv._consolidation_key("TV| A&E RAW", RA, True, DUP)
    assert k_clean == k_tv
    # without the dup list, TV stays in the key (distinct channel) — the old behaviour
    assert fv._consolidation_key("TV| A&E RAW", RA, True, frozenset()) != k_clean
    # display name drops the folded prefix too
    assert fv._display_name("TV| A&E RAW", RA, DUP) == "A&E RAW"
    # a non-region, non-dup prefix (GO/PRIME) is still kept
    assert "GO" in fv._consolidation_key("GO| FOO", RA, True, DUP)


def test_refresh_lines():
    assert fv._refresh_lines({}) == []
    ls = fv._refresh_lines({"strong": "ok", "trex": "timeout"})
    assert ls[0].startswith("Playlist refresh")
    assert any("strong" in l and "imported" in l for l in ls)
    assert any("trex" in l and "next regular refresh" in l for l in ls)


# --- governance refresh: the wait loop (fake DB rows + fake clock) ---------------
class _FakeClock:
    def __init__(self):
        self.t = 0.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _run_refresh(status_seq, accounts=(("strong", 11),), task_ok=True, timeout=600):
    """Drive Plugin._refresh_accounts with a scripted status sequence per account."""
    import types as _t
    calls = []
    seqs = {aid: list(status_seq) for _n, aid in accounts}

    class _QS:
        def __init__(self, aid):
            self.aid, self.mode = aid, None

        def values_list(self, *a, **k):
            self.mode = "before"
            return self

        def values(self, *a):
            self.mode = "row"
            return self

        def first(self):
            if self.mode == "before":
                return 100  # updated_at before we queued
            q = seqs[self.aid]
            st = q.pop(0) if len(q) > 1 else q[0]  # last status sticks
            return {"status": st, "updated_at": 200 if st in ("success", "error") else 150}

    class _Mgr:
        def filter(self, id=None, **k):
            return _QS(id)

    fake_acct_model = _t.SimpleNamespace(objects=_Mgr())
    task_mod = _t.ModuleType("apps.m3u.tasks")
    if task_ok:
        task_mod.refresh_single_m3u_account = _t.SimpleNamespace(delay=lambda aid: calls.append(aid))
    clock = _FakeClock()
    saved = (fv.M3UAccount, fv.time, sys.modules.get("apps.m3u.tasks"))
    fv.M3UAccount, fv.time = fake_acct_model, clock
    sys.modules["apps.m3u.tasks"] = task_mod
    try:
        p = fv.Plugin.__new__(fv.Plugin)
        fv.Plugin._cancel.clear()
        accts = [_t.SimpleNamespace(name=n, id=i) for n, i in accounts]
        return p._refresh_accounts(accts, timeout=timeout), calls
    finally:
        fv.M3UAccount, fv.time = saved[0], saved[1]
        if saved[2] is None:
            sys.modules.pop("apps.m3u.tasks", None)
        else:
            sys.modules["apps.m3u.tasks"] = saved[2]


def test_refresh_waits_for_success():
    res, calls = _run_refresh(["fetching", "parsing", "parsing", "success"])
    assert res == {"strong": "ok"} and calls == [11]


def test_refresh_reports_error():
    res, _ = _run_refresh(["fetching", "error"])
    assert res == {"strong": "error"}


def test_refresh_times_out_when_stuck():
    res, _ = _run_refresh(["fetching"], timeout=60)
    assert res == {"strong": "timeout"}


def test_refresh_terminal_without_busy_needs_grace():
    # Never saw fetching/parsing: a terminal status is only trusted once re-stamped AND >=30s
    # have passed (so a leftover 'success' from the previous refresh isn't taken as done).
    res_early, _ = _run_refresh(["success"], timeout=20)
    assert res_early == {"strong": "timeout"}
    res_late, _ = _run_refresh(["success"], timeout=60)
    assert res_late == {"strong": "ok"}


def test_refresh_sequential_multi_and_unavailable():
    res, calls = _run_refresh(["fetching", "success"], accounts=(("trex", 10), ("strong", 11)))
    assert list(res) == ["trex", "strong"] and calls == [10, 11]
    res2, calls2 = _run_refresh(["success"], task_ok=False)
    assert res2 == {"strong": "unavailable"} and calls2 == []


def test_brand_prefix_with_ampersand():
    RA = {"US", "EN"}
    # AT&T reads as one prefix word, not AT (Austria)
    assert fv._country_prefix("AT&T: ZONA TUDN \u1d3f\u1d2c\u1d42") == "AT&T"
    assert fv._group_is_foreign("AT&T: ZONA TUDN RAW", RA, True) is False
    assert fv._group_is_foreign("AT&T: WORLD POKER TOUR RAW", RA, True) is False
    # real Austria is still foreign
    assert fv._group_is_foreign("AT| ORF 1 HD", RA, True) is True
    # folded as a duplicate prefix -> same key as the clean copy, display drops it
    DUP = {"TV", "AT&T"}
    assert fv._consolidation_key("AT&T: ZONA TUDN RAW", RA, True, DUP) == \
        fv._consolidation_key("US| ZONA TUDN", RA, True, frozenset())
    assert fv._display_name("AT&T: ZONA TUDN RAW", RA, DUP) == "ZONA TUDN RAW"
    # without it, AT&T stays in the key (distinct channel)
    assert fv._consolidation_key("AT&T: ZONA TUDN RAW", RA, True, {"TV"}) != \
        fv._consolidation_key("US| ZONA TUDN", RA, True, frozenset())


# --- provider health check -------------------------------------------------------
def test_summarize_attempts():
    assert fv._summarize_attempts("Live", [])[1] == "skip"
    lab, st, d = fv._summarize_attempts("Live", [(False, 404, "x", "A"), (True, 200, "ok", "ESPN")])
    assert (lab, st) == ("Live", "ok") and "ESPN" in d          # any pass = pass
    lab, st, d = fv._summarize_attempts("VOD", [(False, 404, "x", "m1"), (False, 404, "x", "m2"),
                                                (False, 0, "Timeout", "m3")], "VOD may be blocked")
    assert st == "fail" and "0/3" in d and "404, 404" in d and "blocked" in d


def test_health_problem_title_and_lines():
    ok = {"name": "trex", "checks": [("Playlist", "ok", "refreshed"), ("Live", "ok", "200 — ESPN")]}
    bad = {"name": "strong", "checks": [("Playlist", "ok", "refreshed"), ("Live", "skip", "in use"),
                                        ("VOD", "fail", "0/3 reachable: 404, 404, 404")]}
    warn = {"name": "x", "checks": [("Account", "warn", "expires in 3 day(s)")]}
    assert fv._health_problem([ok]) is False
    assert fv._health_problem([ok, {"name": "y", "checks": [("Live", "skip", "in use")]}]) is False  # skip != problem
    assert fv._health_problem([ok, bad]) is True and fv._health_problem([warn]) is True
    t = fv._health_title([ok, bad])
    assert "strong VOD" in t and "trex" not in t
    ls = fv._health_lines([ok, bad])
    assert ls[0] == "trex" and "strong" in ls and "" in ls      # one block per provider
    assert any(l.startswith("  \u2716 VOD") for l in ls)        # ✖ marker, one check per line


def _fake_acct(status="success", age_h=3, msg="Processing completed. Total processed: 9916.", active=True):
    import datetime as _d, types as _t
    when = _d.datetime.now(_d.timezone.utc) - _d.timedelta(hours=age_h)
    return _t.SimpleNamespace(is_active=active, status=status, last_message=msg, updated_at=when)


def test_hc_playlist():
    p = fv.Plugin.__new__(fv.Plugin)
    assert p._hc_playlist(_fake_acct())[1] == "ok"
    assert "9,916" in p._hc_playlist(_fake_acct())[2]
    assert p._hc_playlist(_fake_acct(status="error", msg="player_api 404"))[1] == "fail"
    assert p._hc_playlist(_fake_acct(age_h=30))[1] == "fail"                      # missed a day
    assert p._hc_playlist(_fake_acct(msg="Total processed: 0"))[1] == "fail"       # empty pull
    assert p._hc_playlist(_fake_acct(status="parsing"))[1] == "skip"
    assert p._hc_playlist(_fake_acct(active=False))[1] == "fail"
    # naive timestamps must not crash (normalized to UTC)
    import datetime as _d
    a = _fake_acct(); a.updated_at = a.updated_at.replace(tzinfo=None)
    assert p._hc_playlist(a)[1] == "ok"


def test_hc_account():
    import datetime as _d, types as _t
    p = fv.Plugin.__new__(fv.Plugin)
    now = _d.datetime.now(_d.timezone.utc)
    def prof(status, days):
        exp = now + _d.timedelta(days=days) if days is not None else None
        return _t.SimpleNamespace(get_account_status=lambda: status, get_account_expiration=lambda: exp)
    assert p._hc_account(prof("Active", 200))[1] == "ok"
    assert p._hc_account(prof("Active", 3))[1] == "warn"
    assert p._hc_account(prof("Active", -1))[1] == "fail"
    assert p._hc_account(prof("Banned", 200))[1] == "fail"
    assert p._hc_account(prof(None, None)) is None                                  # no info -> no line


# --- provider health: throughput ---------------------------------------------------
def _clocked_chunks(times_and_sizes):
    """Yield chunks of given sizes while a fake clock advances to the given times."""
    clock = {"t": 0.0}
    def gen():
        for t, size in times_and_sizes:
            clock["t"] = t
            yield b"x" * size
    return gen(), (lambda: clock["t"])


def test_read_window_excludes_ttfb_and_first_chunk():
    # request at t=0, first byte at t=4 (ttfb 4s), then 1 MB/s for 10s
    seq = [(4.0, 1000)] + [(4.0 + i, 1_000_000) for i in range(1, 11)]
    chunks, clock = _clocked_chunks(seq)
    ttfb, n, secs = fv._read_window(chunks, clock, 0.0, 10, 10**9)
    assert ttfb == 4.0
    assert n == 10_000_000 and abs(secs - 10.0) < 1e-9          # first 1000 B excluded
    assert abs(n * 8 / secs / 1e6 - 8.0) < 1e-9                 # 8 Mbps


def test_read_window_stops_at_window_and_cap():
    chunks, clock = _clocked_chunks([(1.0, 10)] + [(1.0 + i, 500) for i in range(1, 100)])
    ttfb, n, secs = fv._read_window(chunks, clock, 0.0, 5, 10**9)
    assert abs(secs - 5.0) < 1e-9 and n == 5 * 500             # stopped at the 5 s window
    chunks, clock = _clocked_chunks([(0.5, 10)] + [(0.5 + i, 1000) for i in range(1, 100)])
    ttfb, n, secs = fv._read_window(chunks, clock, 0.0, 999, 3000)
    assert n == 3000                                             # stopped at the byte cap


def test_read_window_nothing_arrived():
    chunks, clock = _clocked_chunks([(1.0, 0), (2.0, 0)])
    assert fv._read_window(chunks, clock, 0.0, 10, 10**9)[0] is None


def test_event_slot_formats():
    es = fv._event_slot
    assert es("NFL  | 05 - 1pm Bears at Packers") == ("NFL", 5, "1pm Bears at Packers")
    assert es("NFL  | 13 -") == ("NFL", 13, "")
    assert es("NHL | 03 - 8pm Golden Knights at Wild")[:2] == ("NHL", 3)
    assert es("NCAAF 52: 7PM Jacksonville State at Eastern Michigan")[:2] == ("NCAAF", 52)
    assert es("NCAAF 19:") == ("NCAAF", 19, "")
    assert es("MLB 01 : Dodgers x Brewers start:2026-10-12 01:00:00")[:2] == ("MLB", 1)
    assert es("NBA 09 :") == ("NBA", 9, "")
    assert es("MLB 13 | Baltimore vs Tampa Bay @ Aug 14 7:00 PM")[:2] == ("MLB", 13)
    assert es("TC+ 100:") == ("TC+", 100, "")
    assert es(":MLS  07") == ("MLS", 7, "")
    assert es(":NCAAB  04") == ("NCAAB", 4, "")
    sl = es("St Louis CITY SC vs LA Galaxy @ Oct 11 6:30 PM :MLS  01")
    assert sl[:2] == ("MLS", 1) and sl[2].startswith("St Louis CITY SC vs LA Galaxy")
    sl = es("NEXT | UTA - JAZZ VS SAS - SPURS | Mon 12 Oct 20:00 EDT (US) | 8K EXCLUSIVE | US: NBA PASS PPV 9")
    assert sl[:2] == ("NBA PASS PPV", 9) and "JAZZ VS SAS" in sl[2]
    assert es("- NO EVENT STREAMING - | 8K EXCLUSIVE | US: NBA PASS PPV 11")[:2] == ("NBA PASS PPV", 11)
    assert es("US| NHL | 04 - 7pm Mammoth at Devils")[:2] == ("NHL", 4)   # region prefix stripped


def test_event_slot_rejects_real_channels():
    es = fv._event_slot
    for name in ("US| SPECTRUM NEWS 13", "SKY SPORT 3", "F1: Qualifying", "F1 | Race Replay",
                 "US| 007: ROAD TO A MILLION", "NFL REPLAY 12 HD", "NBA TEAM| CHARLOTTE HORNETS",
                 "US| MLB BOSTON RED SOX HD", "ESPN 2", "US| BIG BROTHER CAMERA 4", "WNBA 10", ""):
        assert es(name) is None, name


def test_slot_families_need_a_series():
    slots = [fv._event_slot(n) for n in (
        "NFL  | 01 -", "NFL  | 02 - 1pm Bears at Packers", "NFL  | 03 -",
        "US| SPECTRUM NEWS 1 - SO CAL",            # slot-shaped, but a lone channel
        "NBA 01 :", "NBA 02 :",                    # only two numbers: not a series
        "US| SKY SPORT 3")]
    assert fv._slot_families(slots) == {"NFL"}


def test_slot_key_and_display():
    sl = ("NFL", 5, "1pm Bears at Packers")
    assert fv._slot_key(sl, "trex") == "SLOT|trex|NFL|5"
    assert fv._slot_key(("nfl", 5, ""), "trex") == "SLOT|trex|NFL|5"   # case-stable
    assert fv._slot_display(sl) == "NFL 05 - 1pm Bears at Packers"
    assert fv._slot_display(sl, idle=True) == "NFL 05"
    assert fv._slot_display(("TC+", 100, "")) == "TC+ 100"
    assert "|" not in fv._consolidation_key("NFL 05", set(), True)        # no collision with name keys


def test_slot_settings_defaults():
    # Fixed slots on by default; routing them to PPV is opt-in (would hide them without PPV).
    assert fv._SCHED_DEFAULTS["stable_event_slots"] is True
    assert fv._SCHED_DEFAULTS["event_slots_to_ppv"] is False
    ids = [f["id"] for f in fv.Plugin.__new__(fv.Plugin).fields]
    assert ids.index("event_slots_to_ppv") == ids.index("stable_event_slots") + 1


def test_run_lock_is_exclusive_and_never_empty():
    import tempfile, os as _os, time as _time
    td = tempfile.mkdtemp()
    saved = (fv.SCHED_DIR, fv.RUN_LOCK)
    fv.SCHED_DIR, fv.RUN_LOCK = td, _os.path.join(td, "run.lock")
    try:
        p = fv.Plugin.__new__(fv.Plugin)
        assert p._acquire_lock() is True
        assert open(fv.RUN_LOCK).read().count("|") == 1          # appeared WITH its contents
        assert p._acquire_lock() is False                         # held by a live pid (us)
        assert sorted(_os.listdir(td)) == ["run.lock"]           # temp file cleaned up
        p._release_lock()
        # The 2026-11-19 race: an EMPTY lock that was just created must not count as stale.
        open(fv.RUN_LOCK, "w").close()
        assert p._lock_is_stale() is False
        assert p._acquire_lock() is False
        old = _time.time() - fv.LOCK_YOUNG_SECS - 5               # ...but a long-dead empty one is
        _os.utime(fv.RUN_LOCK, (old, old))
        assert p._lock_is_stale() is True
        assert p._acquire_lock() is True
        p._release_lock()
        assert _os.listdir(td) == []
    finally:
        fv.SCHED_DIR, fv.RUN_LOCK = saved


def test_recheck_verdict():
    d = "200 — 4.1 Mbps, first byte 1.1s — The Glorias — below 15 Mbps"
    fast = (True, 200, "Sweet Navidad", {"mbps": 178.5, "ttfb": 1.1})
    st, det = fv._recheck_verdict(d, fast, 15)
    assert st == "ok" and "178.5 Mbps" in det and "1st title was slow" in det and "Sweet Navidad" in det
    st, det = fv._recheck_verdict(d, (True, 200, "Frantz", {"mbps": 6.0, "ttfb": 1.0}), 15)
    assert st == "warn" and "2nd title also slow" in det and det.startswith(d)
    st, det = fv._recheck_verdict(d, (False, 407, "X", None), 15)
    assert st == "warn" and "(407)" in det
    st, det = fv._recheck_verdict(d, None, 15)
    assert st == "warn" and "provider busy" in det
    assert fv.VOD_RECHECK_WAIT_SECS > 300            # must outlast strong's ~5 min VOD hold


def test_scrub_urls():
    msg = ("Failed to get categories from XC server: 404 Client Error: Not Found for url: "
           "http://host.example/player_api.php?username=abc&password=def&action=get_live_categories")
    out = fv._scrub_urls(msg)
    assert "abc" not in out and "def" not in out and "player_api" not in out
    assert out.endswith("for url: <url>")
    assert "password=" not in fv._scrub_urls(msg[:120])          # cut mid-URL by msg[:160]
    assert fv._scrub_urls("200 — 5.0 Mbps — NF - Santana (2020)") == "200 — 5.0 Mbps — NF - Santana (2020)"
    assert fv._scrub_urls(None) == ""


def test_baseline_new_accounts():
    cur = {"trex": {"live": {"A"}, "vod": set()}, "trex2": {"live": {"B", "A"}, "vod": {"C"}}}
    base = {"trex": {"live": ["A"], "vod": []}}
    assert fv._baseline_new_accounts(base, cur) == ["trex2"]
    assert base["trex2"] == {"live": ["A", "B"], "vod": ["C"]}
    assert base["trex"] == {"live": ["A"], "vod": []}          # known account untouched
    assert fv._baseline_new_accounts(base, cur) == []          # second pass: nothing new
    # A NEW GROUP on a known account is still pending, not swallowed by the baseline.
    cur["trex"]["live"].add("NEW")
    assert fv._baseline_new_accounts(base, cur) == []
    assert "NEW" not in base["trex"]["live"]
    empty = {}
    assert fv._baseline_new_accounts(empty, cur) == [] and empty == {}   # first run: caller's job


def test_retry_lines():
    assert fv._retry_lines({}) == []
    out = "\n".join(fv._retry_lines({"trex": "ok", "strong": "error"}))
    assert "trex — recovered" in out
    assert "strong — still failing (error)" in out


def test_retry_failed_refreshes_only_failed_accounts():
    import types as _t
    seen = {}

    class _Mgr:
        def filter(self, **k):
            seen.update(k)
            return [a for a in accts if a.status == k["status"]]

    accts = [_t.SimpleNamespace(id=10, name="trex", status="error"),
             _t.SimpleNamespace(id=11, name="strong", status="success")]
    p = fv.Plugin.__new__(fv.Plugin)
    p._resolve_providers = lambda s: accts
    calls = []
    p._refresh_accounts = lambda a, why="": calls.append(([x.name for x in a], why)) or {"trex": "ok"}
    saved = fv.M3UAccount
    fv.M3UAccount = _t.SimpleNamespace(objects=_Mgr())
    try:
        assert p._retry_failed_refreshes({}) == {"trex": "ok"}
        assert calls == [(["trex"], "last refresh failed")]
        assert seen["id__in"] == [10, 11] and seen["is_active"] is True
        accts[0].status = "success"                 # nothing failed -> no refresh at all
        calls.clear()
        assert p._retry_failed_refreshes({}) == {} and calls == []
    finally:
        fv.M3UAccount = saved


def test_health_title_all_ok_has_no_warning():
    ok = {"name": "trex", "checks": [("Live", "ok", "")]}
    assert fv._health_title([ok]) == "Failovarr: provider check — all OK"


def test_notify_mode():
    assert fv._notify_mode({}) == "off"
    assert fv._notify_mode({"notify_mode": " on_change "}) == "on_change"
    assert fv._notify_mode({"notify_mode": "bogus"}) == "off"
    assert fv._notify_mode({"gotify_notify": "on_change"}) == "off"   # old Gotify setting is ignored


def test_clip_utf8():
    assert fv._clip_utf8("short") == "short"
    big = "\n".join("  • ✅ line %03d — ünïcödé" % i for i in range(400))
    out = fv._clip_utf8(big, 1000)
    assert len(out.encode("utf-8")) <= 1000
    assert out.endswith("(cut; full report in View last results)")
    body = out[:out.index("\n…(cut")]
    assert all(l.startswith("  • ✅ line ") and l.endswith("ünïcödé") for l in body.split("\n"))  # whole lines only
    err = fv._clip_utf8("Reconcile failed:\n" + "E" * 5000, 1000)      # one long error line is kept, cut mid-line
    assert len(err.encode("utf-8")) <= 1000 and err.count("E") > 900
    assert len(fv._clip_utf8("a" * 100, 20).encode("utf-8")) <= 60          # limit below the tail never grows it


def test_ntfy_request():
    import json as _j, base64 as _b
    assert fv._ntfy_request({}, "t", "m", 3) is None
    assert fv._ntfy_request({"ntfy_server_url": "https://n.example"}, "t", "m", 3) is None   # no topic
    url, body, h = fv._ntfy_request({"ntfy_server_url": " https://n.example/ ", "ntfy_topic": "/fv/"},
                                    "Failovarr: test ⚠️", "", 9, ("x",))
    d = _j.loads(body.decode("utf-8"))
    assert url == "https://n.example/" and d["topic"] == "fv" and d["title"] == "Failovarr: test ⚠️"
    assert d["priority"] == 5 and d["tags"] == ["x"] and d["message"] == "Failovarr: test ⚠️"
    assert "Authorization" not in h and h["Content-Type"] == "application/json"
    _u, _b2, h = fv._ntfy_request({"ntfy_server_url": "https://n", "ntfy_topic": "fv", "ntfy_token": "tk_abc"}, "t", "m", 0)
    assert h["Authorization"] == "Bearer tk_abc" and _j.loads(_b2)["priority"] == 1
    _u, _b2, h = fv._ntfy_request({"ntfy_server_url": "https://n", "ntfy_topic": "fv", "ntfy_token": "bob:pw"}, "t", "m", 3)
    assert h["Authorization"] == "Basic " + _b.b64encode(b"bob:pw").decode()
    _u, b3, _h = fv._ntfy_request({"ntfy_server_url": "https://n", "ntfy_topic": "fv"}, "t", "x" * 9000, 3)
    assert len(_j.loads(b3)["message"].encode("utf-8")) <= fv._NTFY_MSG_MAX


def test_is_task_worker():
    assert fv._is_task_worker(["/dispatcharrpy/bin/celery", "-A", "dispatcharr", "worker"])
    assert fv._is_task_worker(["/usr/bin/python", "/venv/lib/celery/__main__.py", "beat"])
    assert not fv._is_task_worker(["uwsgi"])
    assert not fv._is_task_worker(["/dispatcharrpy/bin/daphne", "-b", "0.0.0.0"])
    assert not fv._is_task_worker(["manage.py", "shell", "--celery-note"])
    assert not fv._is_task_worker([])


def test_speed_verdict():
    st, d = fv._speed_verdict("ok", "200 — 9.5 Mbps — movie", 9.5, 15)
    assert st == "warn" and "below 15 Mbps" in d
    assert fv._speed_verdict("ok", "x", 25.3, 15)[0] == "ok"
    assert fv._speed_verdict("ok", "x", 9.5, 0)[0] == "ok"        # 0 = off
    assert fv._speed_verdict("fail", "x", 1.0, 15)[0] == "fail"   # a failure stays a failure
    assert fv._speed_verdict("ok", "x", None, 15)[0] == "ok"      # nothing measured -> no verdict


def test_summarize_attempts_shows_rate():
    lab, st, d = fv._summarize_attempts("Live", [(True, 200, "ok", "ESPN 4K", {"mbps": 31.24, "ttfb": 3.2})])
    assert st == "ok" and "31.2 Mbps" in d and "first byte 3.2s" in d and "ESPN 4K" in d


def test_govt_block():
    # header carries the true count; one bullet line per item; no tail under the cap
    items = [("trex", "live", "US| A"), ("strong", "vod", "EN - B")]
    lines = fv._govt_block("KEEP", items, cap=5)
    assert lines[0] == "KEEP — 2:"
    assert any("trex/live US| A" in l for l in lines)
    assert not any("more" in l for l in lines)
    # over the cap: exactly `cap` bullet lines + honest overflow tail
    many = [("t", "live", "G%d" % i) for i in range(10)]
    l2 = fv._govt_block("X", many, cap=3)
    assert l2[0] == "X — 10:"
    assert len([l for l in l2 if l.lstrip().startswith("•")]) == 3
    assert any("(+7 more)" in l for l in l2)
    # default cap is generous (>= 100)
    assert fv._GOV_LIST_CAP >= 100


def test_format_report_ppv_sections():
    data = {"status": "done", "mode": "ppv",
            "message": "PPV: 322 events added, 461 updated, 295 ended/removed",
            "stats": {"streams_scanned": 6174, "failover_pairs": 296, "single_source": 789,
                      "created": 322, "updated": 461, "pruned": 295}}
    out = fv.Plugin._format_report(None, data)
    ls = out.splitlines()
    assert ls[0] == "PPV events — done"
    assert "Events" in ls and "  • 322 added" in ls
    assert "Live now" in ls and "  • 1085 total" in ls   # derived pairs+single
    assert "?" not in out                                 # no reconcile-only ? rows
    # no bullet joins two metrics with a bare comma (parenthetical commas are fine)
    for ln in ls:
        if ln.lstrip().startswith("•"):
            import re as _re
            assert ", " not in _re.sub(r"\(.*?\)", "", ln)


def test_format_report_reconcile_sections():
    data = {"status": "done", "mode": "reconcile", "backup": "/x/b.json",
            "stats": {"streams_scanned": 100, "streams_skipped_foreign": 5, "keys_total": 80,
                      "failover_pairs": 30, "single_source": 50, "created": 1, "updated": 2, "pruned": 0},
            "epg": {"matched": 10, "sources": ["a", "b"]}, "health": {"existing": 80, "to_prune": 0}}
    out = fv.Plugin._format_report(None, data)
    ls = out.splitlines()
    assert ls[0] == "Reconcile — done"
    assert "  • 100 scanned" in ls and "  • 5 skipped (foreign)" in ls
    assert "  • +1 added" in ls and "  • -0 pruned" in ls
    assert "EPG" in ls and "Health" in ls and "Backup" in ls


def test_is_junk():
    assert fv._is_junk("##### FOX WISCONSIN #####") is True
    assert fv._is_junk("## MAX ESPN ##") is True          # 2-hash divider
    assert fv._is_junk("- NO EVENT STREAMING -") is True  # idle placeholder
    assert fv._is_junk("COMING SOON") is True
    assert fv._is_junk("US| CNN HD") is False


# --- plain runner (no pytest needed) --------------------------------------------
if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
        except Exception as e:  # noqa
            failed += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
