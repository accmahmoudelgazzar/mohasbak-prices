#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Daily prices radar for the «محاسبك» Blogger page (mohasbak.blogspot.com)
AND the «دليل كل حاجة» page «أسعار اليوم في القاهرة»
(daleel-kolhaga.blogspot.com). Free, stdlib-only Python. Run by GitHub
Actions twice daily (09:00 + 16:00 Cairo).

What it does:
  1. Fetches XAUS (gold/silver spot, EGP/gram), open.er-api (USD mid-market),
     iSagha (Egypt gold/silver buy/sell, HTML), CBE (best effort, WAF may block),
     CoinGecko (BTC/ETH, Demo key if present else keyless).
  2. Reads manual fields (CBE buy/sell, bank rates, food, EGX close, Obour
     wholesale) from config.yaml — the operator updates them; if absent,
     last good values are kept and their date is NOT advanced.
  3. Validates everything (sanity ranges, gold change < 5%, USD change < 2%,
     Obour change < 40%, iSagha vs theoretical (XAUS x USD) within 3%).
     On validation failure it exits non-zero and publishes NOTHING to
     EITHER page.
  4. Renders both Blogger page HTMLs (id-based replacement in
     pages/daily-prices-page.html and pages/guide-daily-prices-page.html),
     archives data/prices-YYYY-MM-DD.json, and (unless --dry-run) updates
     both Blogger pages via Blogger API v3 pages.update.

Usage:
  python3 fetch_prices.py --dry-run        # fetch + validate + render both, no publish
  python3 fetch_prices.py --publish        # also update both Blogger pages
  Add --force to bypass the Friday/Saturday afternoon skip (manual runs).
Env (publish mode): BLOGGER_CLIENT_ID, BLOGGER_CLIENT_SECRET,
  BLOGGER_REFRESH_TOKEN, BLOG_ID, PAGE_ID, GUIDE_BLOG_ID, GUIDE_PAGE_ID,
  COINGECKO_DEMO_KEY (optional).
"""
import json
import os
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

CAIRO = timezone(timedelta(hours=2))  # EET winter; Egypt DST (UTC+3) Apr-Oct — see README
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(BASE_DIR)
DATA_DIR = os.path.join(REPO_DIR, "data")
PAGES_DIR = os.path.join(REPO_DIR, "pages")
CONFIG_PATH = os.path.join(REPO_DIR, "config.yaml")

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
      "Accept": "application/json, text/html, */*",
      "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"}

# Sanity ranges (EGP) — values outside these are never published.
RANGES = {
    "g21_buy": (4000, 9000), "g21_sell": (4000, 9000),
    "g24_buy": (4500, 10500), "g24_sell": (4500, 10500),
    "usd_mid": (40, 70), "usd_cbe_buy": (40, 70), "usd_cbe_sell": (40, 70),
    "btc_usd": (10000, 300000), "eth_usd": (100, 20000),
    "egx30": (10000, 100000),
    # Obour wholesale (EGP/kg): lo 1–60 / hi 1–120 per item; tilapia pricier.
    "obour_tomato_lo": (1, 60), "obour_tomato_hi": (1, 120),
    "obour_potato_lo": (1, 60), "obour_potato_hi": (1, 120),
    "obour_white_onion_lo": (1, 60), "obour_white_onion_hi": (1, 120),
    "obour_red_onion_lo": (1, 60), "obour_red_onion_hi": (1, 120),
    "obour_zucchini_lo": (1, 60), "obour_zucchini_hi": (1, 120),
    "obour_baladi_cucumber_lo": (1, 60), "obour_baladi_cucumber_hi": (1, 120),
    "obour_romaine_pepper_lo": (1, 60), "obour_romaine_pepper_hi": (1, 120),
    "obour_baladi_orange_lo": (1, 60), "obour_baladi_orange_hi": (1, 120),
    "obour_baladi_lemon_lo": (1, 60), "obour_baladi_lemon_hi": (1, 120),
    "obour_tilapia_lo": (20, 200), "obour_tilapia_hi": (20, 200),
}

# Obour items (config keys obour_<item>_lo / obour_<item>_hi;
# template ids ob-<item>-lo / ob-<item>-hi, with _ kept as - in ids).
OBOUR_ITEMS = ("tomato", "potato", "white_onion", "red_onion", "zucchini",
               "baladi_cucumber", "romaine_pepper", "baladi_orange",
               "baladi_lemon", "tilapia")

MAX_GOLD_MOVE_PCT = 5.0     # vs previous snapshot
MAX_USD_MOVE_PCT = 2.0      # vs previous snapshot
MAX_OBOUR_MOVE_PCT = 60.0   # vs previous snapshot (wholesale moves fast; raised 40 -> 60 on 2026-11-19 after verified +50% zucchini move 12 -> 18, Obour official site)
MAX_THEORY_DEVIATION_PCT = 5.0  # iSagha vs XAUS theoretical (raised 3.0 -> 5.0 by owner order 2026-12-02)

# Permanent hero images for the two prices pages. They live in the page
# templates too; render_html re-asserts them on every snapshot so a template
# overwrite can never silently drop the hero at 09:00/16:00 again.
HERO_IMAGES = {
    "mohasbak": (
        "https://daleel-images.pages.dev/page-mohasbak-blog-page_12-hero.webp",
        "أسعار اليوم في مصر — الذهب والدولار والوقود والسلع",
    ),
    "guide": (
        "https://daleel-images.pages.dev/page-daleel-blog-page_181-hero.webp",
        "أسعار اليوم في القاهرة — الذهب والدولار والوقود والسلع",
    ),
}


def log(msg):
    print(f"[{datetime.now(CAIRO).strftime('%H:%M:%S')}] {msg}", flush=True)


def get_json(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_text(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        for enc in ("utf-8", "windows-1256", "iso-8859-6"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="ignore")


def fetch_xaus():
    d = get_json("https://xaus.com/api/v1/spot?currency=EGP&unit=gram")
    return {
        "gold_usd_oz": round(float(d["spot_usd_oz"]), 2),
        "gold_egp_gram_24k": round(float(d["xau"]["price"]), 2),
        "silver_usd_oz": round(float(d["silver_usd_oz"]), 2),
        "btc_usd_xaus": int(d["btc_usd"]),
        "usd_egp_mid": float(d["fx_rate"]),
    }


def fetch_erapi():
    d = get_json("https://open.er-api.com/v6/latest/USD")
    r = d["rates"]
    usd = float(r["EGP"])
    return {
        "usd_egp_mid": usd,
        "eur_mid": round(usd / float(r["EUR"]), 2),
        "gbp_mid": round(usd / float(r["GBP"]), 2),
        "sar_mid": round(usd / float(r["SAR"]), 2),
        "aed_mid": round(usd / float(r["AED"]), 2),
        "kwd_mid": round(usd / float(r["KWD"]), 2),
        "updated_utc": d.get("time_last_update_utc"),
    }


def _num_after(text, label, window=400):
    """First number (with optional comma/decimal) shortly after a label."""
    i = text.find(label)
    if i < 0:
        return None
    seg = text[i:i + window]
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", seg)
    return float(m.group(1).replace(",", "")) if m else None


def fetch_isagha():
    """Parse market.isagha.com price table (buy/sell per carat + silver).
    The table order on the page is: 24, 21, 18, gold pound, silver 999/925/800.
    Verified against live HTML 2026-11-12; if the layout changes the parser
    raises and the run keeps last good values instead of guessing.
    NOTE (2026-11-12 18:28): a news headline above the table ("عيار 21 يفقد
    60 جنيهًا...") made the old first-occurrence search grab 21/60. The parser
    now anchors on the table itself: an "عيار 24" followed by "عيار 21" within
    300 chars, and every pair must be in a plausible range with sell >= buy."""
    html = get_text("https://market.isagha.com")
    # Strip tags to a flat text with markers preserved.
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    # Find the price-table region (carat rows in sequence), not a headline.
    table = None
    start = 0
    while True:
        i = text.find("عيار 24", start)
        if i < 0:
            raise ValueError("iSagha: price table anchor not found")
        j = text.find("عيار 21", i)
        if 0 < j - i < 300:
            table = text[i:i + 600]
            break
        start = i + len("عيار 24")

    def pair(label, lo, hi):
        i = table.find(label)
        if i < 0:
            raise ValueError(f"iSagha: label {label} not found in price table")
        # Numbers AFTER the label — the label itself contains a number
        # ("عيار 24" -> 24) which must not be read as a price.
        nums = re.findall(r"(\d[\d,]*(?:\.\d+)?)", table[i + len(label):i + 200])
        if len(nums) < 2:
            raise ValueError(f"iSagha: too few numbers after {label}")
        buy = float(nums[0].replace(",", ""))
        sell = float(nums[1].replace(",", ""))
        if not (lo <= buy <= hi and lo <= sell <= hi and sell >= buy):
            raise ValueError(
                f"iSagha: implausible values after {label}: {buy}/{sell}")
        return buy, sell

    out = {}
    for carat in ("24", "21", "18"):
        out[f"g{carat}_buy"], out[f"g{carat}_sell"] = pair(
            f"عيار {carat}", 1000, 12000)
    out["gp_buy"], out["gp_sell"] = pair("جنيه ذهب", 10000, 100000)
    for code in ("999", "925", "800"):
        out[f"s{code}_buy"], out[f"s{code}_sell"] = pair(
            f"عيار {code}", 10, 300)
    return out


def fetch_cbe():
    """CBE homepage HTML. Usually WAF-blocked for bots — returns None on any
    failure; the caller keeps last good values (manual field in config.yaml)."""
    try:
        html = get_text("https://www.cbe.org.eg/", timeout=20)
    except Exception as e:
        log(f"CBE fetch failed (expected, WAF): {e}")
        return None
    if "Request Rejected" in html or "Support ID" in html:
        log("CBE fetch rejected by WAF")
        return None
    # CBE homepage tables are hard to parse reliably; do not guess.
    return {"note": "cbe html fetched but rates not auto-parsed; use manual field"}


def fetch_coingecko(demo_key=None):
    base = ("https://api.coingecko.com/api/v3/simple/price"
            "?ids=bitcoin,ethereum&vs_currencies=usd,egp")
    if demo_key:
        base += f"&x_cg_demo_api_key={demo_key}"
    d = get_json(base)
    return {
        "btc_usd": int(d["bitcoin"]["usd"]),
        "btc_egp": int(d["bitcoin"]["egp"]),
        "eth_usd": float(d["ethereum"]["usd"]),
        "eth_egp": int(d["ethereum"]["egp"]),
    }


def load_config():
    """Minimal YAML reader for the flat config (no PyYAML dependency)."""
    cfg = {"manual": {}}
    if not os.path.exists(CONFIG_PATH):
        return cfg
    section = None
    for line in open(CONFIG_PATH, encoding="utf-8"):
        line = line.rstrip("\n")
        if not line.strip() or line.strip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")) and line.rstrip().endswith(":"):
            section = line.rstrip()[:-1]
            cfg.setdefault(section, {})
            continue
        if ":" in line:
            k, v = line.strip().split(":", 1)
            v = v.strip().strip('"').strip("'")
            target = cfg[section] if section else cfg
            try:
                target[k.strip()] = float(v) if re.match(r"^-?\d+(\.\d+)?$", v) else v
            except ValueError:
                target[k.strip()] = v
    return cfg


def load_previous():
    """Latest data/*.json snapshot, or None."""
    if not os.path.isdir(DATA_DIR):
        return None
    files = sorted(f for f in os.listdir(DATA_DIR)
                   if f.startswith("prices-") and f.endswith(".json"))
    if not files:
        return None
    with open(os.path.join(DATA_DIR, files[-1]), encoding="utf-8") as f:
        return json.load(f)


def load_yesterday():
    """Latest snapshot whose date is BEFORE today (Cairo), or None.

    The «change vs yesterday» column must compare against yesterday's
    close, not against this morning's run (the daily archive file is
    overwritten by the afternoon run, so load_previous() alone would
    give the wrong baseline for the afternoon run).
    """
    if not os.path.isdir(DATA_DIR):
        return None
    today = datetime.now(CAIRO).strftime("%Y-%m-%d")
    files = sorted(f for f in os.listdir(DATA_DIR)
                   if f.startswith("prices-") and f.endswith(".json")
                   and f[7:17] < today)
    if not files:
        return None
    with open(os.path.join(DATA_DIR, files[-1]), encoding="utf-8") as f:
        return json.load(f)


def pct_change(new, old):
    """Percent change of new vs old sell price, or None if uncomputable."""
    if new is None or old in (None, 0):
        return None
    return (new - old) / old * 100


CHANGE_KEYS = ("g24_sell", "g21_sell", "g18_sell", "gp_sell",
               "s999_sell", "s925_sell", "s800_sell",
               "egx30", "egx70", "egx100")


def compute_changes(vals, yest_vals):
    """{value-key: pct-change vs yesterday's snapshot} (None if no baseline)."""
    if not yest_vals:
        return {k: None for k in CHANGE_KEYS}
    return {k: pct_change(vals.get(k), yest_vals.get(k)) for k in CHANGE_KEYS}


def fmt_chg(pct):
    """Format a change cell: +1.2% / −0.8% / 0.0% / — (no baseline)."""
    if pct is None:
        return "—"
    if pct == 0:
        return "0.0%"
    sign = "+" if pct > 0 else "−"
    return f"{sign}{abs(pct):.1f}%"


AR_WEEKDAYS = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")
AR_MONTHS = ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو",
             "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر")


def format_ar_date(iso_date):
    """«2026-11-15» -> «الأحد 15 نوفمبر 2026» (None if unparseable)."""
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    return f"{AR_WEEKDAYS[d.weekday()]} {d.day} {AR_MONTHS[d.month - 1]} {d.year}"


def next_trading_day(iso_date):
    """Next EGX trading day (Sun–Thu) after the given close date, as ISO."""
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    d += timedelta(days=1)
    while d.weekday() in (4, 5):  # Friday / Saturday — market closed
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def morning_snapshot_exists():
    """True if today's 09:00 run already archived a snapshot.

    The Fri/Sat afternoon skip keys off this, not the wall clock: a
    delayed morning run, or an afternoon run on a day whose morning run
    never fired, must still publish instead of leaving the page stale.
    Snapshots written before this field existed (e.g. manual runs) do
    not count as a morning snapshot.
    """
    today = datetime.now(CAIRO).strftime("%Y-%m-%d")
    path = os.path.join(DATA_DIR, f"prices-{today}.json")
    if not os.path.isfile(path):
        return False
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("run_slot") == "morning"
    except (OSError, ValueError):
        return False


def check_range(key, value):
    lo, hi = RANGES[key]
    if not (lo <= value <= hi):
        raise ValueError(f"Sanity range failed: {key}={value} not in [{lo},{hi}]")


def check_move(key, new, prev, max_pct):
    if prev is None:
        return
    old = prev.get(key)
    if old in (None, 0):
        return
    pct = abs(new - old) / old * 100
    if pct > max_pct:
        raise ValueError(f"Move check failed: {key} {old} -> {new} ({pct:.2f}% > {max_pct}%)")


def ensure_hero_image(html, page_kind):
    """Return html with exactly one canonical hero image at the page top.

    The hero is inserted immediately after the template <style> block (before
    the visible heading). An existing hero with the same src is normalized to
    the canonical tag/alt and duplicates of that same src are removed; no
    other image or content is touched.
    """
    hero = HERO_IMAGES.get(page_kind)
    if not hero:
        return html
    src, alt = hero
    canonical = (
        f'<img src="{src}" alt="{alt}" '
        'style="display:block;width:100%;max-width:100%;height:auto;'
        'border-radius:12px;margin:0 0 14px 0;" '
        'loading="eager" fetchpriority="high" />'
    )
    pattern = re.compile(
        r'<img\b[^>]*\bsrc=["\']' + re.escape(src) + r'["\'][^>]*>',
        re.IGNORECASE,
    )
    seen = False

    def replace(match):
        nonlocal seen
        if seen:
            return ""
        seen = True
        return canonical

    html = pattern.sub(replace, html)
    if seen:
        return html
    if "</style>" in html:
        return html.replace("</style>", "</style>\n\n" + canonical + "\n", 1)
    opening_div = re.search(r"<div\b[^>]*>", html, re.IGNORECASE)
    if opening_div:
        end = opening_div.end()
        return html[:end] + "\n" + canonical + "\n" + html[end:]
    return canonical + "\n" + html


def render_html(snapshot, template_path, page_kind):
    """Replace values inside elements by id in the given page template.

    page_kind is "mohasbak" or "guide". The Guide template drops the EGX
    and crypto sections (and the bitcoin quick card), so each kind gets
    its own cell list — reusing the محاسبك list blindly would spam a
    WARNING per missing id on every Guide run.
    """
    with open(template_path, encoding="utf-8") as f:
        html = f.read()
    html = ensure_hero_image(html, page_kind)
    vals = snapshot["values"]

    def fmt(v):
        if isinstance(v, float):
            return f"{v:,.2f}" if v < 1000 else f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"
        if isinstance(v, int):
            return f"{v:,}"
        return str(v)

    def set_cell(el_id, text):
        nonlocal html
        pat = re.compile(r'(<[^>]*id="' + re.escape(el_id) + r'"[^>]*>)(.*?)(</[^>]+>)',
                         re.DOTALL)
        new_html, n = pat.subn(lambda m: m.group(1) + text + m.group(3), html, count=1)
        if n == 0:
            log(f"WARNING: element id={el_id} not found in page HTML")
        html = new_html

    # Quick cards (shared, except the bitcoin card — محاسبك only)
    set_cell("card-g21", f"{fmt(vals['g21_sell'])} ج")
    set_cell("card-usd", f"{vals['usd_cbe_sell']} ج")
    if page_kind == "mohasbak":
        set_cell("card-btc", f"${fmt(vals['btc_usd'])}")
    # Gold
    for c in ("24", "21", "18"):
        set_cell(f"g{c}-buy", fmt(vals[f"g{c}_buy"]))
        set_cell(f"g{c}-sell", fmt(vals[f"g{c}_sell"]))
    set_cell("gp-buy", fmt(vals["gp_buy"]))
    set_cell("gp-sell", fmt(vals["gp_sell"]))
    set_cell("xau-oz", f"${fmt(vals['gold_usd_oz'])}")
    set_cell("xau-gram-egp", f"{fmt(vals['gold_egp_gram_24k'])} جنيه")
    set_cell("calc-price", fmt(vals["g21_sell"]))
    # FX
    set_cell("usd-cbe-buy", str(vals["usd_cbe_buy"]))
    set_cell("usd-cbe-sell", str(vals["usd_cbe_sell"]))
    set_cell("usd-bank-buy", str(vals["usd_bank_buy"]))
    set_cell("usd-bank-sell", str(vals["usd_bank_sell"]))
    for cur in ("eur", "gbp", "sar", "aed", "kwd"):
        set_cell(f"{cur}-mid", f"{fmt(vals[cur + '_mid'])} (وسطي)")
    # Silver
    for code in ("999", "925", "800"):
        set_cell(f"s{code}-buy", fmt(vals[f"s{code}_buy"]))
        set_cell(f"s{code}-sell", fmt(vals[f"s{code}_sell"]))
    set_cell("xau-silver-oz", f"${fmt(vals['silver_usd_oz'])}")
    # Change vs yesterday («التغير عن الأمس» — was hardcoded in the template)
    changes = snapshot.get("changes", {})
    chg_cells = {"g24_sell": "g24-chg", "g21_sell": "g21-chg",
                 "g18_sell": "g18-chg", "gp_sell": "gp-chg",
                 "s999_sell": "s999-chg", "s925_sell": "s925-chg",
                 "s800_sell": "s800-chg"}
    for key, cell in chg_cells.items():
        set_cell(cell, fmt_chg(changes.get(key)))
    if page_kind == "mohasbak":
        # Crypto
        set_cell("btc-usd", fmt(vals["btc_usd"]))
        set_cell("btc-egp", fmt(vals["btc_egp"]))
        set_cell("eth-usd", fmt(vals["eth_usd"]))
        set_cell("eth-egp", fmt(vals["eth_egp"]))
        # EGX (yesterday's close until the 16:00 snapshot)
        set_cell("egx30", fmt(vals["egx30"]))
        set_cell("egx70", fmt(vals["egx70"]))
        set_cell("egx100", fmt(vals["egx100"]))
        # EGX header + change column + source line. These were hardcoded
        # «إغلاق الخميس 12 نوفمبر» + Thursday's %s since the page was built:
        # every run updated the three values and never touched the date.
        # egx_date comes from config.yaml (manual) and is never advanced here.
        egx_label = format_ar_date(snapshot.get("egx_date")) if snapshot.get("egx_date") else None
        if egx_label:
            set_cell("egx-close-th", f"إغلاق {egx_label}")
            for key, cell in (("egx30", "egx30-chg"), ("egx70", "egx70-chg"),
                              ("egx100", "egx100-chg")):
                set_cell(cell, fmt_chg(changes.get(key)))
            nxt_label = format_ar_date(next_trading_day(snapshot["egx_date"]))
            if nxt_label:
                set_cell("egx-src", f"المصدر: البورصة المصرية — إغلاق جلسة {egx_label} (التداول الأحد–الخميس 10:00–14:30). الجلسة التالية {nxt_label}.")
        else:
            log("WARNING: no valid egx_date in snapshot — EGX header left as-is")
    elif page_kind == "guide":
        # Obour wholesale (Guide only). obour_date comes from config.yaml
        # (manual) and is never advanced here — it must stay with the values.
        ob_label = format_ar_date(snapshot.get("obour_date")) if snapshot.get("obour_date") else None
        if ob_label:
            set_cell("ob-date", ob_label)
        else:
            log("WARNING: no valid obour_date in snapshot — Obour header left as-is")

        def fmt_int(v):
            if v is None:
                return "—"
            return f"{v:,.0f}" if isinstance(v, (int, float)) else str(v)

        for item in OBOUR_ITEMS:
            cell_item = item.replace("_", "-")
            set_cell(f"ob-{cell_item}-lo", fmt_int(vals.get(f"obour_{item}_lo")))
            set_cell(f"ob-{cell_item}-hi", fmt_int(vals.get(f"obour_{item}_hi")))
    # Food
    set_cell("food-rice", fmt(vals["food_rice"]))
    set_cell("food-sugar", fmt(vals["food_sugar"]))
    set_cell("food-sunflower", fmt(vals["food_sunflower"]))
    set_cell("food-corn", fmt(vals["food_corn"]))
    set_cell("food-flour", fmt(vals["food_flour"]))
    set_cell("food-beans", fmt(vals["food_beans"]))
    # Stamp
    stamp = snapshot["stamp_cairo"]
    pat = re.compile(r'(<div class="dp-stamp" id="dp-stamp">).*?(</div>)', re.DOTALL)
    html, n = pat.subn(
        lambda m: m.group(1) + f"آخر تحديث: <b>{stamp}</b> بتوقيت القاهرة &nbsp;|&nbsp; التحديث التالي: <b>{snapshot['next_update']}</b> &nbsp;|&nbsp; الأسعار بدون مصنعية أو دمغة أو ضريبة" + m.group(2),
        html, count=1)
    if n == 0:
        log("WARNING: stamp div not found")
    # Per-source «last updated» times (were hardcoded 11:24 / 11:38 on 12 Nov)
    run_hhmm = snapshot.get("run_hhmm")
    if run_hhmm:
        html = re.sub(r"آخر تحديث للسعر: [^<]*? بتوقيت القاهرة",
                      f"آخر تحديث للسعر: {run_hhmm} بتوقيت القاهرة", html)
        html = re.sub(r"الأسعار لحظة الجلب \([^)]*\)",
                      f"الأسعار لحظة الجلب ({run_hhmm})", html)
    return html


def blogger_access_token(client_id, client_secret, refresh_token):
    import urllib.parse
    data = urllib.parse.urlencode({
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token",
                                 data=data, headers=UA)
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode())["access_token"]


def blogger_update_page(blog_id, page_id, html, token):
    url = f"https://www.googleapis.com/blogger/v3/blogs/{blog_id}/pages/{page_id}"
    body = json.dumps({"content": html}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="PATCH", headers={
        **UA, "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode())


def main():
    dry_run = "--dry-run" in sys.argv
    publish = "--publish" in sys.argv
    force = "--force" in sys.argv
    if not (dry_run or publish):
        print("Usage: fetch_prices.py --dry-run | --publish [--force]")
        return 2
    now_cairo = datetime.now(CAIRO)
    hour = now_cairo.hour
    # Friday (4) / Saturday (5): morning snapshot only — skip the afternoon
    # run ONLY if today's 09:00 snapshot already exists. A delayed morning
    # run, or an afternoon run on a day whose morning run never fired
    # (e.g. GitHub schedule delay), must still publish instead of leaving
    # the page on an old snapshot all day. --force bypasses this too
    # (explicit manual runs only).
    if (not force and now_cairo.weekday() in (4, 5) and hour >= 12
            and morning_snapshot_exists()):
        log("Friday/Saturday afternoon run skipped (morning snapshot already published).")
        return 0

    cfg = load_config()
    manual = cfg.get("manual", {})
    prev = load_previous()
    prev_vals = prev["values"] if prev else {}
    vals = {}
    notes = []

    # --- Fetch auto sources (each failure keeps last good value) ---
    try:
        x = fetch_xaus()
        vals.update(x)
        log(f"XAUS ok: gold ${x['gold_usd_oz']}/oz, {x['gold_egp_gram_24k']} EGP/g")
    except Exception as e:
        log(f"XAUS FAILED: {e} — keeping last good values")
        for k in ("gold_usd_oz", "gold_egp_gram_24k", "silver_usd_oz"):
            vals[k] = prev_vals.get(k)
        notes.append("XAUS failed")

    try:
        e = fetch_erapi()
        vals["usd_egp_mid"] = e["usd_egp_mid"]
        for cur in ("eur", "gbp", "sar", "aed", "kwd"):
            vals[cur + "_mid"] = e[cur + "_mid"]
        log(f"er-api ok: USD/EGP mid {e['usd_egp_mid']}")
    except Exception as ex:
        log(f"er-api FAILED: {ex} — keeping last good values")
        for k in ("usd_egp_mid", "eur_mid", "gbp_mid", "sar_mid", "aed_mid", "kwd_mid"):
            vals[k] = prev_vals.get(k)
        notes.append("er-api failed")

    isagha_fresh = False
    try:
        g = fetch_isagha()
        vals.update(g)
        isagha_fresh = True
        log(f"iSagha ok: 21 buy {g['g21_buy']} / sell {g['g21_sell']}")
    except Exception as ex:
        log(f"iSagha FAILED: {ex} — keeping last good values")
        for k in ("g24_buy", "g24_sell", "g21_buy", "g21_sell", "g18_buy",
                  "g18_sell", "gp_buy", "gp_sell", "s999_buy", "s999_sell",
                  "s925_buy", "s925_sell", "s800_buy", "s800_sell"):
            vals[k] = prev_vals.get(k)
        notes.append("iSagha failed")

    try:
        c = fetch_coingecko(os.environ.get("COINGECKO_DEMO_KEY"))
        vals.update(c)
        log(f"CoinGecko ok: BTC ${c['btc_usd']}")
    except Exception as ex:
        log(f"CoinGecko FAILED: {ex} — keeping last good values")
        for k in ("btc_usd", "btc_egp", "eth_usd", "eth_egp"):
            vals[k] = prev_vals.get(k)
        notes.append("CoinGecko failed")

    fetch_cbe()  # best effort only; CBE buy/sell come from the manual field.

    # --- Manual fields (operator updates config.yaml) ---
    obour_keys = []
    for _item in OBOUR_ITEMS:
        obour_keys += [f"obour_{_item}_lo", f"obour_{_item}_hi"]
    for key in ("usd_cbe_buy", "usd_cbe_sell", "usd_bank_buy", "usd_bank_sell",
                "egx30", "egx70", "egx100",
                "food_rice", "food_sugar", "food_sunflower", "food_corn",
                "food_flour", "food_beans") + tuple(obour_keys):
        if key in manual and manual[key] not in ("", None):
            vals[key] = manual[key]
        else:
            vals[key] = prev_vals.get(key)
            notes.append(f"manual field missing, kept last good: {key}")

    # --- Validation (a failure here stops the publish entirely) ---
    if vals.get("g21_buy") is None or vals.get("gold_egp_gram_24k") is None:
        log("FATAL: no gold values at all (first run needs a baseline snapshot).")
        return 1
    for key in ("g21_buy", "g21_sell", "g24_buy", "g24_sell",
                "usd_cbe_buy", "usd_cbe_sell", "btc_usd", "eth_usd", "egx30") + tuple(obour_keys):
        if vals.get(key) is not None:
            check_range(key, vals[key])
    check_move("g21_sell", vals["g21_sell"], prev_vals, MAX_GOLD_MOVE_PCT)
    check_move("usd_cbe_sell", vals["usd_cbe_sell"], prev_vals, MAX_USD_MOVE_PCT)
    for _item in OBOUR_ITEMS:
        _key = f"obour_{_item}_hi"
        if vals.get(_key) is not None:
            check_move(_key, vals[_key], prev_vals, MAX_OBOUR_MOVE_PCT)
    # iSagha vs theoretical (XAUS gram x purity) — only when iSagha was
    # fetched FRESH this run. On a fallback to last-good values the check
    # would compare stale iSagha vs live XAUS and false-fail on a normal
    # intraday gold move (seen 2026-11-12 18:29: 3.65% on stale data).
    theo_24 = vals["gold_egp_gram_24k"]
    if isagha_fresh and theo_24:
        dev = abs(vals["g24_sell"] - theo_24) / theo_24 * 100
        if dev > MAX_THEORY_DEVIATION_PCT:
            raise ValueError(
                f"Theory deviation failed: iSagha 24 sell {vals['g24_sell']} vs "
                f"theoretical {theo_24} ({dev:.2f}% > {MAX_THEORY_DEVIATION_PCT}%)")

    stamp = now_cairo.strftime("%A %d %B %Y — %I:%M %p").replace("AM", "ص").replace("PM", "م")
    # Arabic weekday/month names for the stamp:
    wd = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"][now_cairo.weekday()]
    mo = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو",
          "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"][now_cairo.month - 1]
    hh = now_cairo.strftime("%I:%M")
    ap = "ص" if now_cairo.hour < 12 else "م"
    stamp = f"{wd} {now_cairo.day} {mo} {now_cairo.year} — {hh} {ap}"
    next_update = "16:00" if hour < 16 else "09:00 (غداً)"
    # Change vs yesterday (for the «التغير عن الأمس» column) + run time
    # (for the per-source «آخر تحديث للسعر» lines, which were hardcoded).
    yest = load_yesterday()
    changes = compute_changes(vals, yest["values"] if yest else {})
    run_hhmm = f"{hh} {ap}"
    # EGX close date (manual, config.yaml) — drives the page's EGX header.
    # Never derived from today: the values keep their last good close until
    # the operator updates them, and the date must stay with those values.
    egx_date = manual.get("egx_date")
    if egx_date and not format_ar_date(egx_date):
        log(f"WARNING: egx_date {egx_date!r} is not YYYY-MM-DD — EGX header will not be updated")
        egx_date = None
    # Obour date (manual, config.yaml) — drives the Guide page's Obour
    # section header. Never derived from today: the values keep their last
    # good date until the operator updates them, and the date must stay
    # with those values.
    obour_date = manual.get("obour_date")
    if obour_date and not format_ar_date(obour_date):
        log(f"WARNING: obour_date {obour_date!r} is not YYYY-MM-DD — Obour header will not be updated")
        obour_date = None
    snapshot = {
        "date": now_cairo.strftime("%Y-%m-%d"),
        "stamp_cairo": stamp,
        "run_slot": "morning" if hour < 12 else "afternoon",
        "next_update": next_update,
        "values": vals,
        "notes": notes,
        "changes": changes,
        "run_hhmm": run_hhmm,
        "egx_date": egx_date,
        "obour_date": obour_date,
    }

    # Archive JSON
    os.makedirs(DATA_DIR, exist_ok=True)
    out_path = os.path.join(DATA_DIR, f"prices-{now_cairo.strftime('%Y-%m-%d')}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    log(f"Snapshot archived: {out_path}")
    if notes:
        log("Notes: " + "; ".join(notes))

    # Two targets, one snapshot: render both pages from the same values.
    # A validation failure above already aborted the run, so a failure
    # here still publishes NOTHING to either page (shared fail-closed gate).
    targets = [
        {"blog_id": os.environ.get("BLOG_ID"), "page_id": os.environ.get("PAGE_ID"),
         "template": os.path.join(PAGES_DIR, "daily-prices-page.html"),
         "kind": "mohasbak", "name": "محاسبك"},
        {"blog_id": os.environ.get("GUIDE_BLOG_ID"), "page_id": os.environ.get("GUIDE_PAGE_ID"),
         "template": os.path.join(PAGES_DIR, "guide-daily-prices-page.html"),
         "kind": "guide", "name": "الدليل"},
    ]
    rendered = []
    for t in targets:
        rendered.append((t, render_html(snapshot, t["template"], t["kind"])))
        log(f"Rendered {t['name']} page from {os.path.basename(t['template'])}")
    if dry_run:
        log("DRY RUN: both pages rendered, Blogger NOT updated.")
        return 0

    # Publish via Blogger API v3 pages.update — both pages, one token.
    # Missing/placeholder Guide ids fail the whole run before any PUT.
    for t in targets:
        if not t["blog_id"] or not t["page_id"] or t["page_id"] == "PLACEHOLDER":
            raise ValueError(
                f"Missing Blogger target for {t['name']}: check "
                f"{'BLOG_ID/PAGE_ID' if t['kind'] == 'mohasbak' else 'GUIDE_BLOG_ID/GUIDE_PAGE_ID'}")
    token = blogger_access_token(
        os.environ["BLOGGER_CLIENT_ID"], os.environ["BLOGGER_CLIENT_SECRET"],
        os.environ["BLOGGER_REFRESH_TOKEN"])
    for t, html in rendered:
        res = blogger_update_page(t["blog_id"], t["page_id"], html, token)
        log(f"Blogger page updated ({t['name']}): {res.get('url', res.get('id'))}")
        # Keep the rendered copy in the repo as well.
        os.makedirs(PAGES_DIR, exist_ok=True)
        with open(t["template"], "w", encoding="utf-8") as f:
            f.write(html)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as e:
        log(f"VALIDATION FAILED — nothing published: {e}")
        sys.exit(1)
    except Exception as e:
        log(f"ERROR — nothing published: {type(e).__name__}: {e}")
        sys.exit(1)
