"""
Site Fetch Middleware v0.4 - one config-driven middleware for many sites.

Site types handled (all from sites.json, no code change per site):
  A. Data in the URL response                 -> mode "http"   (+ extract / embedded <script> data)
  B. Page loads data later via JavaScript      -> mode "browser" + waitFor
  C. Page needs interaction (type, click, select) before the table loads
                                               -> mode "browser" + "actions" list
  D. Page calls an internal API behind the scenes
                                               -> "capture": {"urlContains": "/api/..."} returns that API's JSON
                                                  (then optionally switch the site to call that API directly, mode "http")
"""
import asyncio, json, logging, os, re, time, uuid
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, quote, urlencode

import httpx
from bs4 import BeautifulSoup
from fastapi import Body, FastAPI, Header, HTTPException, Request, Security
from fastapi.security import APIKeyHeader

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("middleware")

API_KEY = os.getenv("MIDDLEWARE_API_KEY", "change-me")
SITES_FILE = Path(os.getenv("SITES_FILE", Path(__file__).with_name("sites.json")))
DEFAULT_TIMEOUT = int(os.getenv("DEFAULT_TIMEOUT_SEC", "90"))
MAX_TIMEOUT = int(os.getenv("MAX_TIMEOUT_SEC", "600"))
LOADING_MARKERS = ["loading", "please wait"]
RESERVED = {"params", "mode", "timeoutSec", "maxChars", "includeText"}

app = FastAPI(title="Site Fetch Middleware", version="0.4.0")
api_key_header = APIKeyHeader(name="X-Api-Key", auto_error=False)   # gives /docs an Authorize button
JOBS: Dict[str, dict] = {}
BROWSER_SLOTS = asyncio.Semaphore(int(os.getenv("MAX_BROWSERS", "1")))


# ================================================================== config
def load_sites() -> dict:
    return json.loads(SITES_FILE.read_text(encoding="utf-8"))["sites"]


def get_site(name: str) -> dict:
    sites = load_sites()
    if name not in sites:
        raise HTTPException(404, f"Unknown site '{name}'. Available: {', '.join(sites)}")
    return sites[name]


def env_sub(value: str) -> str:
    return re.sub(r"\$\{(\w+)\}", lambda m: os.getenv(m.group(1), ""), value)


def fill(template, values: Dict[str, str]):
    """Replace {param} placeholders in strings (recursively for dict/list)."""
    if isinstance(template, str):
        return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)
    if isinstance(template, list):
        return [fill(t, values) for t in template]
    if isinstance(template, dict):
        return {k: fill(v, values) for k, v in template.items()}
    return template


def build_request(cfg: dict, given: Dict[str, str]) -> dict:
    spec: dict = cfg.get("params", {})
    unknown = set(given) - set(spec)
    if unknown:
        raise HTTPException(400, f"Unknown params {sorted(unknown)}. Allowed: {sorted(spec)}")
    values = {}
    for name, p in spec.items():
        v = given.get(name, p.get("default"))
        if v in (None, "") and p.get("required"):
            raise HTTPException(400, f"Missing required param '{name}'")
        if v not in (None, ""):
            values[name] = str(v)

    path = cfg.get("path", "/")
    query, headers = {}, {k: env_sub(v) for k, v in cfg.get("headers", {}).items()}
    for name, v in values.items():
        loc = spec[name].get("in", "query")      # path | query | header | action (used only in actions/body)
        key = spec[name].get("name", name)
        if loc == "path":
            path = path.replace("{" + name + "}", quote(v, safe=""))
        elif loc == "header":
            headers[key] = v
        elif loc == "query":
            query[key] = v
    path = re.sub(r"\{[^}]+\}", "", path)
    body = fill(cfg["body"], values) if cfg.get("body") is not None else None
    url = cfg["baseUrl"].rstrip("/") + "/" + path.lstrip("/")
    if query:
        url += ("&" if "?" in url else "?") + urlencode(query)
    return {"url": url, "method": cfg.get("method", "GET").upper(), "headers": headers, "body": body,
            "values": values, "actions": fill(cfg.get("actions", []), values)}


# ================================================================== parsing helpers
def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    return re.sub(r"\n\s*\n+", "\n", soup.get_text("\n")).strip()


def _balanced(s: str, start: int) -> Optional[str]:
    open_c = s[start]; close_c = "]" if open_c == "[" else "}"
    depth, in_str, esc, q = 0, False, False, ""
    for i in range(start, len(s)):
        c = s[i]
        if in_str:
            if esc: esc = False
            elif c == "\\": esc = True
            elif c == q: in_str = False
        elif c in "\"'": in_str, q = True, c
        elif c == open_c: depth += 1
        elif c == close_c:
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return None


def extract_embedded_data(html: str) -> List[dict]:
    found = []
    for sc in BeautifulSoup(html, "html.parser").find_all("script"):
        if sc.get("src"):
            continue
        code = sc.string or sc.get_text() or ""
        for m in re.finditer(r"([A-Za-z_$][\w$.]*)\s*=\s*(?=[\[{])", code):
            block = _balanced(code, m.end())
            if block and len(block) >= 20:
                try: found.append({"variable": m.group(1), "data": json.loads(block)})
                except json.JSONDecodeError: pass
    return found


def find_data_urls_in_html(html: str) -> List[str]:
    pats = [r"fetch\(\s*['\"]([^'\"]+)", r"\.ajax\(\s*\{[^}]*url\s*:\s*['\"]([^'\"]+)",
            r"\.open\(\s*['\"](?:GET|POST)['\"]\s*,\s*['\"]([^'\"]+)",
            r"['\"](/[^'\"]*(?:/api/|\.ashx|\.asmx|\.svc)[^'\"]*)['\"]"]
    return sorted({u for p in pats for u in re.findall(p, html, flags=re.I)})


def extract_items(html: str, rule: dict) -> List[dict]:
    """
    {"items": "<css per row>", "fields": {"name": "css" | "css@attr" | "@attr"}}   -> rows by CSS
    {"table": "<css of table>"}                                                    -> rows from an HTML table using its header
    """
    soup = BeautifulSoup(html, "html.parser"); out = []
    if rule.get("table"):
        for table in soup.select(rule["table"]):
            rows = table.select("tr")
            if not rows:
                continue
            head = [c.get_text(" ", strip=True) for c in rows[0].find_all(["th", "td"])]
            for tr in rows[1:]:
                cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                if cells:
                    out.append({(head[i] if i < len(head) and head[i] else f"col{i+1}"): v for i, v in enumerate(cells)})
        return out
    for el in soup.select(rule["items"]):
        row = {}
        for field, sel in rule.get("fields", {}).items():
            css, _, attr = sel.partition("@")
            node = el.select_one(css) if css else el
            row[field] = None if node is None else (node.get(attr) if attr else node.get_text(" ", strip=True))
        out.append(row)
    return out


# ================================================================== fetchers
async def fetch_http(req: dict, timeout: int, verify: bool = True) -> dict:
    t0 = time.time()
    async with httpx.AsyncClient(timeout=timeout,follow_redirects=True,verify=verify) as client:
        r = await client.request(req["method"], req["url"],
                                 headers={"User-Agent": "Mozilla/5.0 (SiteFetchMiddleware)", **req["headers"]},
                                 json=req["body"])
    out = {"mode": "http", "status": "ready" if r.is_success else "error", "statusCode": r.status_code,
           "url": str(r.url), "elapsedSec": round(time.time() - t0, 2)}
    if "json" in r.headers.get("content-type", ""):
        out["json"] = r.json()
    else:
        out["html"] = r.text
    return out


async def run_actions(page, actions: List[dict], remaining):
    """
    Supported steps (selectors are CSS; values can use {param}):
      {"fill": "#search", "value": "{q}"}        type into a box
      {"click": "#searchBtn"}                     click a button/link
      {"press": "#search", "key": "Enter"}        press a key in a field
      {"select": "#author", "value": "{author}"}  choose a dropdown option (by value or label)
      {"check": "#includeClosed"}                 tick a checkbox
      {"waitFor": ".results tr"}                  wait for an element
      {"waitForResponse": "/api/search"}          wait for a background call whose URL contains this
      {"waitForNetworkIdle": true}                wait until background calls stop
      {"sleep": 2000}                             fixed wait (ms)
    """
    for i, step in enumerate(actions):
        t = remaining()
        try:
            if "fill" in step:
                await page.fill(step["fill"], step.get("value", ""), timeout=t)
            elif "click" in step:
                if step.get("waitForResponse"):
                    async with page.expect_response(lambda r: step["waitForResponse"] in r.url, timeout=t):
                        await page.click(step["click"], timeout=t)
                else:
                    await page.click(step["click"], timeout=t)
            elif "press" in step:
                await page.press(step["press"], step.get("key", "Enter"), timeout=t)
            elif "select" in step:
                v = step.get("value", "")
                try:
                    await page.select_option(step["select"], value=v, timeout=t)
                except Exception:
                    await page.select_option(step["select"], label=v, timeout=t)
            elif "check" in step:
                await page.check(step["check"], timeout=t)
            elif "waitFor" in step:
                await page.wait_for_selector(step["waitFor"], timeout=t)
            elif "waitForResponse" in step:
                await page.wait_for_event("response", lambda r: step["waitForResponse"] in r.url, timeout=t)
            elif "waitForNetworkIdle" in step:
                await page.wait_for_load_state("networkidle", timeout=t)
            elif "sleep" in step:
                await page.wait_for_timeout(min(int(step["sleep"]), t))
        except Exception as e:
            raise RuntimeError(f"Action #{i + 1} {json.dumps(step)} failed: {type(e).__name__}: {str(e)[:200]}")


async def fetch_browser(req: dict, cfg: dict, timeout: int) -> dict:
    from playwright.async_api import async_playwright, TimeoutError as PWTimeout
    if req["method"] != "GET":
        raise HTTPException(400, "Browser mode supports GET only (use actions to submit forms)")
    wait_for = cfg.get("waitFor")
    t0 = time.time(); captured, pending = [], []

    async def grab(resp):
        try:
            if resp.request.resource_type not in ("xhr", "fetch"):
                return
            body = await resp.text()
            item = {"url": resp.url, "method": resp.request.method, "status": resp.status,
                    "requestBody": resp.request.post_data}
            try: item["json"] = json.loads(body)
            except Exception: item["textPreview"] = body[:1500]
            captured.append(item)
        except Exception:
            pass

    async with BROWSER_SLOTS:
        deadline = time.time() + timeout
        remaining = lambda: max(1000, int((deadline - time.time()) * 1000))
        async with async_playwright() as p:
            args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--no-zygote"]
            if os.getenv("AUTH_SERVER_ALLOWLIST"):
                args.append(f"--auth-server-allowlist={os.getenv('AUTH_SERVER_ALLOWLIST')}")
            browser = await p.chromium.launch(headless=True, args=args)
            page = await browser.new_page(
                extra_http_headers=req["headers"] or None,
                ignore_https_errors=bool(cfg.get("ignoreHttpsErrors", False))
            )
            page.on("response", lambda r: pending.append(asyncio.ensure_future(grab(r))))
            status, error = "ready", None
            try:
                await page.goto(req["url"], wait_until="domcontentloaded", timeout=timeout * 1000)
                if req["actions"]:
                    await run_actions(page, req["actions"], remaining)
                if wait_for and wait_for.startswith("text-gone:"):
                    await page.wait_for_function("t => !document.body.innerText.toLowerCase().includes(t)",
                                                 arg=wait_for.split(":", 1)[1].lower(), timeout=remaining())
                elif wait_for:
                    await page.wait_for_selector(wait_for, timeout=remaining())
                elif not req["actions"]:
                    last, stable = "", 0
                    while time.time() < deadline:
                        txt = await page.inner_text("body")
                        if txt == last and len(txt) > 200 and not any(m in txt.lower() for m in LOADING_MARKERS):
                            stable += 1
                            if stable >= 3: break
                        else:
                            stable = 0
                        last = txt
                        await asyncio.sleep(1)
                    else:
                        status = "timeout"
            except PWTimeout:
                status = "timeout"
            except RuntimeError as e:
                status, error = "action_failed", str(e)
            html = await page.content(); final_url = page.url
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await browser.close()
    out = {"mode": "browser", "status": status, "url": final_url, "elapsedSec": round(time.time() - t0, 2),
           "html": html, "discoveredDataUrls": sorted({c["url"] for c in captured})}
    if error:
        out["error"] = error
    cap = cfg.get("capture")
    if cap:   # type D: return the internal API's response(s) as the main data
        hits = [c for c in captured if cap.get("urlContains", "") in c["url"]]
        out["data"] = [c.get("json", c.get("textPreview")) for c in hits]
        out["dataSource"] = [{"url": c["url"], "method": c["method"], "requestBody": c["requestBody"]} for c in hits]
    else:
        out["dataCalls"] = captured
    return out


# ================================================================== orchestration
def shape(res: dict, cfg: dict, include_text: bool, max_chars: int) -> dict:
    html = res.pop("html", None)
    if html is not None:
        if cfg.get("extract"):
            res["items"] = extract_items(html, cfg["extract"])
        if include_text or not (res.get("items") or res.get("data")):
            res["text"] = html_to_text(html)[:max_chars]
        if res["mode"] == "http":
            res["embeddedData"] = extract_embedded_data(html)
            res["dataUrlsInHtml"] = find_data_urls_in_html(html)
    return res


async def run_site(site, params, mode, timeout_sec, max_chars, include_text, upn) -> dict:
    cfg = get_site(site)
    req = build_request(cfg, params)
    mode = mode or cfg.get("mode", "auto")
    if req["actions"] or cfg.get("capture"):
        mode = "browser"          # interaction / capture always needs the browser
    timeout = min(timeout_sec or cfg.get("timeoutSec", DEFAULT_TIMEOUT), MAX_TIMEOUT)
    log.info("site=%s user=%s mode=%s url=%s", site, upn or "-", mode, req["url"])
    try:
        if mode == "browser":
            res = await fetch_browser(req, cfg, timeout)
        elif mode == "http":
            res = await fetch_http(
    req,
    timeout,
    verify=not cfg.get("ignoreHttpsErrors", False)
)
        else:
            res = await fetch_http(
    req,
    timeout,
    verify=not cfg.get("ignoreHttpsErrors", False)
)
            html = res.get("html")
            if html is not None:
                txt = html_to_text(html)
                has_items = bool(cfg.get("extract") and extract_items(html, cfg["extract"]))
                if not has_items and (len(txt) < 200 or any(m in txt.lower() for m in LOADING_MARKERS)):
                    res = await fetch_browser(req, cfg, timeout)
    except HTTPException:
        raise
    except Exception as e:
        log.exception("fetch failed")
        raise HTTPException(502, f"Fetch failed: {type(e).__name__}: {str(e)[:300]}")
    return shape({"site": site, "params": req["values"], **res}, cfg, include_text, max_chars)


def check_key(key: Optional[str]):
    if API_KEY and key != API_KEY:
        raise HTTPException(401, "Invalid or missing X-Api-Key")


def parse_params(request: Request, params: Optional[str]) -> Dict[str, str]:
    merged = dict(parse_qsl(params.replace(";", "&"))) if params else {}
    merged.update({k: v for k, v in request.query_params.items() if k not in RESERVED})
    return {k.strip(): v.strip() for k, v in merged.items()}


# ================================================================== endpoints
@app.get("/")
@app.get("/health")
def health():
    return {"status": "ok", "sites": list(load_sites())}


@app.get("/sites")
def list_sites(x_api_key: Optional[str] = Security(api_key_header)):
    check_key(x_api_key)
    return [{"site": k, "description": v.get("description", ""),
             "params": {n: {"description": p.get("description", ""), "default": p.get("default"),
                            "required": p.get("required", False)} for n, p in v.get("params", {}).items()}}
            for k, v in load_sites().items()]


@app.get("/sites/{site}/query")
async def query_site_get(site: str, request: Request, params: Optional[str] = None, mode: Optional[str] = None,
                         timeoutSec: Optional[int] = None, maxChars: int = 15000, includeText: bool = False,
                         x_api_key: Optional[str] = Security(api_key_header),
                         x_user_upn: Optional[str] = Header(None)):
    check_key(x_api_key)
    return await run_site(site, parse_params(request, params), mode, timeoutSec, maxChars, includeText, x_user_upn)


@app.post("/sites/{site}/query")
async def query_site_post(site: str, payload: dict = Body(default={}),
                          x_api_key: Optional[str] = Security(api_key_header),
                          x_user_upn: Optional[str] = Header(None)):
    check_key(x_api_key)
    return await run_site(site, {k: str(v) for k, v in (payload.get("params") or {}).items()}, payload.get("mode"),
                          payload.get("timeoutSec"), payload.get("maxChars", 15000),
                          payload.get("includeText", False), x_user_upn)


@app.post("/sites/{site}/jobs", status_code=202)
async def start_job(site: str, payload: dict = Body(default={}),
                    x_api_key: Optional[str] = Security(api_key_header),
                    x_user_upn: Optional[str] = Header(None)):
    check_key(x_api_key)
    params = {k: str(v) for k, v in (payload.get("params") or {}).items()}
    build_request(get_site(site), params)
    job_id = uuid.uuid4().hex
    JOBS[job_id] = {"status": "running", "site": site, "started": time.time()}

    async def work():
        try:
            JOBS[job_id].update(status="done", result=await run_site(
                site, params, payload.get("mode"), payload.get("timeoutSec"), payload.get("maxChars", 15000),
                payload.get("includeText", False), x_user_upn))
        except Exception as e:
            JOBS[job_id].update(status="failed", error=getattr(e, "detail", str(e)))
    asyncio.create_task(work())
    return {"jobId": job_id, "status": "running"}


@app.get("/jobs/{job_id}")
def get_job(job_id: str, x_api_key: Optional[str] = Security(api_key_header)):
    check_key(x_api_key)
    if job_id not in JOBS:
        raise HTTPException(404, "Unknown job")
    return {"jobId": job_id, **JOBS[job_id]}
