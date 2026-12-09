"""MCP server over stdio (`web-renderer mcp`): render pages in headless Chromium (in the agent Vivaldi after a bot check), find an employer's careers page and read job lists straight from the applicant tracking system behind it, and browse Geizhals as structured data (geizhals.py).

Why it exists: fetcher-mcp (Readability over one page) drops list items, ignores load-more buttons, pagination, iframes and forms, and a job search with a dozen agents on 2026-10-07 spent most of its ~1,400 tool calls working around that with render-page.py over Bash, curl loops and throwaway parsers. The same capabilities are tools here, so agents without Bash can use them and nobody rewrites a Workday client again. Requests are handled concurrently: one Chromium, a fresh context per call, at most RENDERER_CONCURRENCY pages at once.

Started by __main__.py, which also sets up the Python environment.
"""

import asyncio
import json
import os
import re
import sys
import urllib.parse

from . import ats, geizhals
from .extraction import LINKS
from .headless import UA
from .markdown import LinkKeys, format_markdown
from .page_actions import settle
from .render import Renderer

PROTOCOL_VERSION = "2025-06-18"
LINK_KEYS = LinkKeys()
BROWSER = Renderer(concurrency=int(os.environ.get("RENDERER_CONCURRENCY", "4")), link_keys=LINK_KEYS)

RENDER_PROPS = {
    "menus": {"type": "string", "enum": ["inline", "off", "only"], "description": "inline (default): the top bar first as a table under '## Kopfleiste', other menus as tables where they stand; off: no menus, e.g. when reading many search result pages; only: just the menu tables, to navigate."},
    "mode": {"type": "string", "enum": ["auto", "defuddle", "readability", "full", "html"], "description": "Extractor. auto (default) picks the best of Defuddle/Readability/full; full = whole page minus nav and banners, best for lists; readability = single article or job ad."},
    "grep": {"type": "string", "description": "Return only lines matching this regex (case-insensitive), each with the heading above it. E.g. 'm/w/d|w/m/d' on a job list."},
    "exclude": {"type": "string", "description": "Drop lines matching this regex, e.g. 'Ausbildung|Praktikum|Werkstudent'."},
    "context": {"type": "integer", "description": "Lines of context around grep hits (default 0)."},
    "links": {"type": "string", "description": "Also return the page's links whose text or URL matches this regex ('.' for all)."},
    "links_only": {"type": "boolean", "description": "Return only the (filtered) links, no page text. For finding sub-pages."},
    "max_length": {"type": "integer", "description": "Characters per part (default 20000, 0 = all). Longer pages are cut at paragraph breaks into parts 1/n; the footer names the next part."},
    "part": {"type": "integer", "description": "Which part to return (1-based), e.g. 2 after a footer '[part 1/3 …; next: part=2]'. The page is rendered again, so prefer grep for a single fact."},
    "start": {"type": "integer", "description": "Character offset, an alternative to part."},
    "full_urls": {"type": "boolean", "description": "Keep link targets longer than 100 characters (replaced by short keys such as L7 by default, since tracking and redirect links otherwise eat half the output; render_page accepts a key as url, link_urls returns the address)."},
    "browser": {"type": "string", "enum": ["auto", "headless", "agent"], "description": "auto (default): headless Chromium, and the agents' visible Vivaldi (logged in, passes Cloudflare) if headless hits a bot check. agent: always Vivaldi, e.g. for pages behind the user's login; pages/fill/select/click_rows/iframes are not available there."},
    "accept_cookies": {"type": "boolean", "description": "Click an 'Akzeptieren'/'Accept' consent button first (any frame). Needed when content stays hidden or a backdrop blocks clicks."},
    "wait": {"type": "integer", "description": "Milliseconds to wait for the network to go idle after load and after each click (default 8000). Values below 100 are read as seconds."},
}

TOOLS = [
    {
        "name": "render_page",
        "description": "Render one page in headless Chromium and return it as Markdown. Use for JavaScript pages, job portals and lists (web_url_read sees no JavaScript; fetch_url drops list items). Clicks load-more buttons automatically ('Mehr laden', 'Load more', …; expand_pattern for others), reads iframes and web components, opens PDFs. Can also follow pagination (pages), fill and submit a search form (fill/select/submit), and open rows that have no links (click_rows). Returns Note: lines saying what it did; read them.",
        "inputSchema": {"type": "object", "required": ["url"], "properties": {
            "url": {"type": "string", "description": "Address, or a link key such as L7 from an earlier result."},
            **RENDER_PROPS,
            "pages": {"type": "integer", "description": "Follow pagination up to page N ('Weiter', '›', rel=next, else the button labelled with the next number). Each page follows as '## Seite N'."},
            "expand": {"type": "integer", "description": "Click load-more buttons up to N times (default 10, 0 = off); stops when a click adds no text."},
            "expand_pattern": {"type": "string", "description": "Texts of load-more buttons that grow the list in place, separated by | (case-insensitive, whole button text), e.g. 'Weitere Stellen|Mehr Treffer|Alle Jobs anzeigen'. Default covers Mehr laden, Mehr anzeigen, Weitere laden/anzeigen/Ergebnisse, Alle anzeigen, Load more, Show more. Buttons that open another page ('Weiter', 'Next') belong in next_pattern with pages."},
            "next_pattern": {"type": "string", "description": "Texts of the next-page control for pages, separated by |, e.g. 'Nächste Seite|Vorwärts'. Default: Weiter, Nächste, Next, Vor, ›, », >, →; rel=next, aria-labels and page numbers are tried as well."},
            "scroll": {"type": "integer", "description": "Scroll to the bottom N times, for infinite scroll."},
            "fill": {"type": "object", "additionalProperties": {"type": "string"}, "description": "CSS selector → text to type before reading, e.g. {\"input[name=plz]\": \"74821\"}."},
            "select": {"type": "object", "additionalProperties": {"type": "string"}, "description": "CSS selector of a <select> → option label or value."},
            "submit": {"type": ["boolean", "string"], "description": "After fill/select: true presses Enter, a selector clicks that button."},
            "click_rows": {"type": "string", "description": "CSS selector of list rows that open by click instead of a link (e.g. 'td.bite-jobs-list--title'); each is opened and its target URL reported."},
            "wait_for": {"type": "string", "description": "CSS selector or text=… to wait for before extracting."},
            "iframes": {"type": "string", "enum": ["separate", "inline", "off"], "description": "separate (default): each iframe as its own section; inline: merged into the page."},
            "keep_nav": {"type": "boolean", "description": "full mode: keep nav/header/footer and link-heavy sidebars in place (sidebars with real text are kept anyway). Without it menus become tables of their visible links and buttons, the top bar first under '## Kopfleiste'."},
            "images": {"type": "boolean", "description": "Keep image links (dropped by default)."},
        }},
    },
    {
        "name": "render_pages",
        "description": "Render several pages at once (shared browser, up to 4 in parallel) with the same options, e.g. the job lists of ten municipalities filtered with grep='m/w/d'. One section per URL; failures are reported per URL and do not stop the others.",
        "inputSchema": {"type": "object", "required": ["urls"], "properties": {"urls": {"type": "array", "items": {"type": "string"}, "maxItems": 30, "description": "Addresses or link keys such as L7."}, **RENDER_PROPS}},
    },
    {
        "name": "link_urls",
        "description": "Full addresses behind link keys (L7, …) from earlier render_page results, e.g. to open one with the browser tool. render_page itself accepts keys directly.",
        "inputSchema": {"type": "object", "required": ["keys"], "properties": {"keys": {"type": "array", "items": {"type": "string"}, "description": "Link keys, e.g. [\"L7\", \"L12\"]."}}},
    },
    {
        "name": "find_careers",
        "description": "Given an employer's website (or its careers page), find the careers/job pages and identify the applicant tracking system (ATS) behind them: Personio, Workday, SmartRecruiters, Recruitee, d.vinci, softgarden, Lever, Greenhouse, SuccessFactors, Eightfold, dvvbw, mein-check-in, guidecom (with adapters), plus Phenom, b-ite, umantis, rexx, Avature, interamt and others (named, no adapter). Renders the pages, so JavaScript embeds are found. Use before guessing URLs like /karriere.",
        "inputSchema": {"type": "object", "required": ["url"], "properties": {"url": {"type": "string", "description": "Home page or careers page; a bare domain works."}}},
    },
    {
        "name": "ats_jobs",
        "description": "List every opening straight from the ATS, without a browser: title | location | date | URL. Pass any URL of the careers site or ATS (job ad, list, embed) and the system and tenant are detected; or pass ats plus tenant/site/base explicitly. query/location/exclude are case-insensitive regexes over title and location. Far more complete than reading the careers page, and paginated internally.",
        "inputSchema": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Careers page, job ad or ATS URL, e.g. https://kaco-new-energy-gmbh.jobs.personio.de or https://www.mein-check-in.de/wuerzburg."},
            "ats": {"type": "string", "enum": sorted(ats.ADAPTERS), "description": "Explicit system, if no URL is given."},
            "company": {"type": "string", "description": "Recruitee numeric company id (from a careers widget)."},
            "tenant": {"type": "string", "description": "Personio/Recruitee/d.vinci/softgarden/Lever/Greenhouse slug, SmartRecruiters company id, Workday tenant, mein-check-in or guidecom org."},
            "tld": {"type": "string", "enum": ["de", "com"], "description": "Personio domain (jobs.personio.de or .com)."},
            "site": {"type": "string", "description": "Workday career site name (with wd, e.g. wd3)."},
            "wd": {"type": "string", "description": "Workday data centre, e.g. wd1, wd3, wd5."},
            "base": {"type": "string", "description": "Origin for custom-domain systems (SuccessFactors, Eightfold, dvvbw), e.g. https://sma.jobs."},
            "domain": {"type": "string", "description": "Eightfold domain parameter, e.g. infineon.com."},
            "query": {"type": "string", "description": "Regex over title; also sent to systems with server-side search (Workday, SmartRecruiters, SuccessFactors, Eightfold)."},
            "location": {"type": "string", "description": "Regex over location, e.g. 'Mannheim|Heidelberg|Karlsruhe'. Workday also narrows server-side by its location facets (English names: 'Mannheim|Germany'), otherwise large employers exceed Workday's 2,000-hit cap."},
            "exclude": {"type": "string", "description": "Regex of titles to drop, e.g. 'Ausbildung|Praktikum|Werkstudent|Duales'."},
            "limit": {"type": "integer", "description": "Maximum jobs to list (default 200)."},
        }},
    },
    {
        "name": "geizhals_categories",
        "description": "Geizhals category tree (the menus behind the breadcrumb, from Geizhals' own JSON endpoint; fast, no browser). No arguments: the 14 areas. area=N: that area's tree. query: categories whose name matches (regex) or whose cat id equals it, each with path up to the area, children (incl. preset filters such as 'M.2 (PCIe) [cat=hdssd xf=7525_M.2 (PCIe)]') and siblings. Ids in brackets go straight into geizhals_list (cat, add=[xf]).",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Regex over category names, or a cat id, e.g. 'SSD', 'Grafikkarten', 'hdssd'."},
            "area": {"type": "integer", "minimum": 1, "maximum": 14, "description": "Area number (m), e.g. 1 = Hardware; limits query to it, or alone lists its tree."},
            "depth": {"type": "integer", "description": "Levels shown with area alone (default 2)."},
        }},
    },
    {
        "name": "geizhals_list",
        "description": "A Geizhals product list as a table (name with product id, price, price per unit, availability, rating, offer count, the list's spec columns), plus path, page count, sort options, active filters and every filter of the category as short xf tokens (ADATA (45) under 'Hersteller [7136]' = token 7136_ADATA; ranges ID_MIN*MAX). Change the list with add/remove tokens, sort, page, price limits instead of building URLs. Closed filter groups open with all_filters. Use instead of render_page for Geizhals lists.",
        "inputSchema": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Any Geizhals list URL (category, filtered list, search), or a link key."},
            "cat": {"type": "string", "description": "Category id, e.g. 'hdssd' (from geizhals_categories)."},
            "search": {"type": "string", "description": "Search text (fs=), alone or within cat."},
            "add": {"type": "array", "items": {"type": "string"}, "description": "xf tokens to add, e.g. ['7136_Samsung', '7138_1000000*2000000']."},
            "remove": {"type": "array", "items": {"type": "string"}, "description": "xf tokens to remove."},
            "sort": {"type": "string", "description": "Sort key as listed under Sort, e.g. 'p' (price), 'r' (price per unit), 'bew' (rating), '-p'; '' = default."},
            "page": {"type": "integer"},
            "pagesize": {"type": "integer", "enum": [30, 100]},
            "price_min": {"type": "number", "description": "Lowest price in euro (bpmin)."},
            "price_max": {"type": "number", "description": "Highest price in euro (bpmax)."},
            "incl_shipping": {"type": "boolean", "description": "Prices including shipping (t=v)."},
            "params": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Further URL parameters, e.g. {'allvalues': 'true'} for all values of a filter (shown as 'more values'), {'hloc': 'de'}; '' removes one."},
            "all_filters": {"type": "boolean", "description": "Open every filter group (clicks 'Alle Filter ausklappen'); otherwise closed groups are only named."},
            "filters": {"type": "boolean", "description": "List the filters (default true); false for paging through results."},
            "max_products": {"type": "integer", "description": "Rows to show (default 100)."},
        }},
    },
    {
        "name": "geizhals_product",
        "description": "A Geizhals product page: offers as a table (price, shop, country, shop rating, availability, delivery time, shipping and payment), variant products and the full data sheet. Opens in the agent Vivaldi, since headless Chromium gets Cloudflare's check on product pages.",
        "inputSchema": {"type": "object", "required": ["product"], "properties": {
            "product": {"type": "string", "description": "Product id from geizhals_list ('a3265324'), or a product URL or link key."},
            "incl_shipping": {"type": "boolean", "description": "Prices including shipping."},
            "countries": {"type": "string", "description": "Shop countries, comma-separated: de, at, eu, …"},
            "max_offers": {"type": "integer", "description": "Offers to show (default 30)."},
        }},
    },
]

# Lookbehinds keep "Wettbewerb", "Haltestellen" and "vorstellen" out.
CAREER_RE = re.compile(r"karriere|career|\bjobs?\b|/jobs?\b|(?<![a-zäöü])stellen|stellenangebot|ausschreibung|(?<![a-zäöü])bewerb|arbeiten[- ]bei|arbeitgeber|vacanc|job-?portal", re.I)
COMMON_PATHS = ["/karriere", "/jobs", "/stellenangebote", "/karriere/stellenangebote", "/career", "/careers", "/de/karriere", "/unternehmen/karriere", "/ueber-uns/karriere", "/rathaus/stellenangebote"]


async def page_snapshot(url, wait=6000):
    """Rendered HTML, iframe URLs and links of a page. Used for ATS detection, where embeds only exist after JavaScript has run."""
    b = await BROWSER.get()
    async with BROWSER.sem:
        ctx = await b.new_context(locale="de-DE", user_agent=UA, ignore_https_errors=True)
        try:
            page = await ctx.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await settle(page, wait)
            html = await page.content()
            frames = " ".join(f.url for f in page.frames)
            links = await page.evaluate(LINKS)
            return {"status": resp.status if resp else 0, "url": page.url, "html": html + "\n<!-- frames: " + frames + " -->", "links": links}
        finally:
            await ctx.close()


def career_links(links, base):
    host = urllib.parse.urlsplit(base).netloc.split(".")[-2:]
    scored = {}
    for text, href in links:
        h = href.split("#")[0]
        if not CAREER_RE.search(text + " " + h) or re.search(r"\.(pdf|jpg|png)$|mailto:|facebook|linkedin|xing|instagram|kununu|stepstone|indeed", h, re.I):
            continue
        same = urllib.parse.urlsplit(h).netloc.split(".")[-2:] == host
        score = 2 * bool(CAREER_RE.search(text)) + bool(CAREER_RE.search(h)) + same
        if h not in scored or scored[h][0] < score:
            scored[h] = (score, text)
    return sorted(((s, t, h) for h, (s, t) in scored.items()), reverse=True)


def describe(found):
    lines = []
    for name, params, how in found:
        if name in ats.ADAPTERS:
            args = ", ".join(f"{k}={v!r}" for k, v in params.items())
            lines.append(f"- {name} ({how}): {args} → ats_jobs(ats={name!r}, {args})")
        else:
            hint = next((v for k, v in ats.NOTES.items() if k in name), "")
            lines.append(f"- {name} ({how}) — no adapter. {hint}".rstrip())
    return lines


async def find_careers(url):
    if not url.startswith("http"):
        url = "https://" + url.lstrip("/")
    out, notes, found = [], [], []
    try:
        snap = await page_snapshot(url)
    except Exception as e:
        raise RuntimeError(f"could not load {url}: {str(e).splitlines()[0]}")
    found += ats.detect(snap["url"], snap["html"])
    cands = career_links(snap["links"], snap["url"])
    if not cands:
        for path in COMMON_PATHS:
            probe = ats.origin(snap["url"]) + path
            try:
                status, final, _ = await asyncio.to_thread(ats.http, probe)
            except ats.AtsError:
                continue
            if status < 400:
                cands.append((1, f"(probed {path})", final))
        notes.append("no careers link on the page; probed common paths")
    visited = {snap["url"]}
    for _, text, href in cands[:3]:
        if any(f[0] in ats.ADAPTERS for f in found):
            break
        if href in visited:
            continue
        visited.add(href)
        try:
            sub = await page_snapshot(href)
        except Exception as e:
            notes.append(f"{href}: {str(e).splitlines()[0]}")
            continue
        found += [f for f in ats.detect(sub["url"], sub["html"]) if f not in found]
        # One level deeper: a "Karriere" landing page usually links to "Stellenangebote".
        for _, t2, h2 in career_links(sub["links"], sub["url"])[:2]:
            if h2 not in visited and not any(f[0] in ats.ADAPTERS for f in found):
                visited.add(h2)
                try:
                    deep = await page_snapshot(h2)
                    found += [f for f in ats.detect(deep["url"], deep["html"]) if f not in found]
                except Exception:
                    pass
    out.append(f"Site: {snap['url']}")
    out.append("\nCareers pages (best first):")
    out += [f"- [{t or h}]({h})" for _, t, h in cands[:8]] or ["- none found"]
    out.append("\nApplicant tracking systems:")
    out += describe(found) or ["- none recognised; read the careers page with render_page (mode full, grep 'm/w/d')"]
    out += [f"Note: {n}" for n in notes]
    out.append(f"Note: checked {len(visited)} page(s): " + ", ".join(sorted(visited)))
    return "\n".join(out)


async def ats_jobs(a):
    found = []
    if a.get("ats"):
        params = {k: a[k] for k in ("tenant", "company", "tld", "site", "wd", "base", "domain") if a.get(k)}
        found = [(a["ats"], params, "explicit")]
    elif a.get("url"):
        url = a["url"] if a["url"].startswith("http") else "https://" + a["url"]
        found = [f for f in ats.detect(url) if f[0] in ats.ADAPTERS]
        if not found:
            snap = await page_snapshot(url)
            found = [f for f in ats.detect(snap["url"], snap["html"]) if f[0] in ats.ADAPTERS]
            if not found:
                others = describe(ats.detect(snap["url"], snap["html"]))
                raise RuntimeError("no supported ATS found on that page." + ("\n" + "\n".join(others) if others else " Try find_careers on the employer's home page, or render_page on the list."))
    else:
        raise RuntimeError("give url, or ats plus tenant/site/base")
    name, params, how = found[0]
    # Systems with a search box get the query server-side (it also matches the ad text, not just the title), and their answer is then not filtered by title again. Only plain words are sent; a regex is applied client-side instead.
    server_q = a.get("query", "") if name in ("workday", "smartrecruiters", "successfactors", "eightfold") and re.fullmatch(r"[\w äöüÄÖÜß-]+", a.get("query", "")) else ""
    jobs = await asyncio.to_thread(ats.fetch_jobs, name, params, server_q, a.get("location", "") if name in ("eightfold", "workday") else "")
    hits = ats.filter_jobs(jobs, "" if server_q else a.get("query", ""), a.get("location", ""), a.get("exclude", ""))
    limit = a.get("limit") or 200
    head = f"ATS: {name} ({', '.join(f'{k}={v}' for k, v in params.items())}; detected from {how}). {len(hits)} of {len(jobs)} jobs match" + (f"; showing {limit}" if len(hits) > limit else "") + "."
    if len(found) > 1:
        head += "\nAlso found: " + "; ".join(f"{n} {p}" for n, p, _ in found[1:])
    return head + "\n\n" + (ats.format_jobs(hits[:limit]) or "(no matching jobs)")


async def call_tool(name, a):
    if name == "render_page":
        opts = {k: v for k, v in a.items() if k != "url"}
        return format_markdown(await BROWSER.render(LINK_KEYS.url(a["url"]), **opts))
    if name == "render_pages":
        opts = {k: v for k, v in a.items() if k != "urls"}

        async def one(u):
            try:
                return f"===== {u}\n" + format_markdown(await BROWSER.render(LINK_KEYS.url(u), **opts))
            except Exception as e:
                return f"===== {u}\nError: {str(e).splitlines()[0]}"
        return "\n\n".join(await asyncio.gather(*(one(u) for u in a["urls"])))
    if name == "link_urls":
        lines = []
        for key in a["keys"]:
            try:
                lines.append(f"{key} {LINK_KEYS.url(key)}")
            except ValueError as e:
                lines.append(f"{key} {e}")
        return "\n".join(lines)
    if name == "find_careers":
        return await find_careers(LINK_KEYS.url(a["url"]))
    if name == "ats_jobs":
        return await ats_jobs({**a, "url": LINK_KEYS.url(a["url"])} if a.get("url") else a)
    if name == "geizhals_categories":
        return await asyncio.to_thread(geizhals.categories, a.get("query"), a.get("area"), a.get("depth") or 2)
    if name in ("geizhals_list", "geizhals_product"):
        a = {**a, **{k: LINK_KEYS.url(a[k]) for k in ("url", "product") if a.get(k)}}
        chromium = await BROWSER.get()
        async with BROWSER.sem:
            return await (geizhals.geizhals_list if name == "geizhals_list" else geizhals.geizhals_product)(chromium, a)
    raise RuntimeError(f"unknown tool {name}")


async def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "web-renderer", "version": "1.0.0"}})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        p = msg.get("params") or {}
        try:
            text = await call_tool(p.get("name"), p.get("arguments") or {})
            return ok({"content": [{"type": "text", "text": text}], "isError": False})
        except Exception as e:
            # A tool result rather than a protocol error, so the model sees the reason and can correct itself.
            return ok({"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
    if method == "ping":
        return ok({})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


async def serve():
    loop = asyncio.get_running_loop()
    if sys.platform == "win32":
        # Windows' event loop cannot read the stdin pipe asynchronously; a thread reads it line by line instead.
        readline = lambda: asyncio.to_thread(sys.stdin.buffer.readline)
    else:
        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        readline = reader.readline
    write_lock = asyncio.Lock()
    tasks = set()

    async def respond(msg):
        reply = await handle(msg)
        if reply is not None:
            async with write_lock:
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    # Each request runs as its own task, so a slow render does not hold up the next call; replies go out in completion order, matched by id.
    while line := await readline():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = asyncio.create_task(respond(msg))
        tasks.add(t)
        t.add_done_callback(tasks.discard)
    if tasks:
        await asyncio.gather(*tasks)
    await BROWSER.close()
