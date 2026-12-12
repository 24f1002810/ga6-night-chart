#!/usr/bin/env python3
"""GA6 "The chart without a CSV" watcher.

Polls the GA6 status endpoint. When a chart window is open it:
  1. opens the chart in headless Chromium (Playwright) and dumps everything
     the page knows (chart-library data, SVG/DOM data, tooltips, JSON responses),
  2. extracts exact revenue per date code (direct parse first, Claude as fallback),
  3. writes report.json + README.md + extract.txt, commits and pushes,
  4. submits the commit permalink to the GA6 grader.

Secrets (environment, never committed):
  GA6_QUERY          query string from the "Open your chart" link, i.e. everything after
                     "/questionData?"  ->  email=...&quizSign=...&questionId=q-night-chart-server
  ANTHROPIC_API_KEY  optional, enables the Claude fallback extractor
Other env: GITHUB_REPOSITORY, POLL_SECONDS (default 540), DRY_RUN=1 (no git/submit),
           GA6_BASE (default https://exam.sanand.workers.dev), ANTHROPIC_MODEL.
"""
import base64, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

BASE = os.environ.get("GA6_BASE", "https://exam.sanand.workers.dev").rstrip("/")
QUERY = os.environ.get("GA6_QUERY", "").lstrip("?")
POLL = int(os.environ.get("POLL_SECONDS", "540"))
DRY = os.environ.get("DRY_RUN") == "1"
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("OUT_DIR", HERE)

P = {k: v[0] for k, v in urllib.parse.parse_qs(QUERY).items()}
for secret in (P.get("quizSign"), P.get("email")):
    if secret:
        print(f"::add-mask::{secret}")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http(method, path, body=None, timeout=30):
    req = urllib.request.Request(BASE + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "ga6-night-chart-watcher")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
            return r.status, r.headers.get("content-type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("content-type", ""), e.read()


def status():
    code, _, body = http("GET", "/night-chart-status?" + QUERY)
    if code != 200:
        raise RuntimeError(f"status HTTP {code}")
    return json.loads(body)


# ---------------------------------------------------------------- extraction
JS_DUMP = r"""
() => {
  const out = {title: document.title, text: document.body.innerText.slice(0, 20000), libs: {}, nodes: []};
  try { if (window.Chart && Chart.instances) out.libs.chartjs = Object.values(Chart.instances).map(c => ({type: c.config.type, labels: c.data.labels, datasets: c.data.datasets.map(d => ({label: d.label, data: d.data}))})); } catch (e) {}
  try { const l = []; document.querySelectorAll('.js-plotly-plot').forEach(el => l.push((el.data||[]).map(({x,y,name,text,customdata}) => ({x,y,name,text,customdata})))); if (l.length) out.libs.plotly = l; } catch (e) {}
  try { if (window.echarts) out.libs.echarts = [...document.querySelectorAll('div')].map(d => echarts.getInstanceByDom(d)).filter(Boolean).map(c => c.getOption()); } catch (e) {}
  try { if (window.Highcharts) out.libs.highcharts = Highcharts.charts.filter(Boolean).map(c => c.series.map(s => ({name: s.name, data: s.options.data}))); } catch (e) {}
  const els = [...document.querySelectorAll('svg *, [data-value], [data-date], [data-code], [aria-label], canvas, table td, table th')].slice(0, 4000);
  out.nodes = els.map(e => {
    const o = {tag: e.tagName};
    for (const a of e.attributes) if (/^(data-|aria-|id$|class$|x$|y$|width$|height$|cx$|cy$|r$)/.test(a.name) && a.value.length < 200) o[a.name] = a.value;
    if (e.__data__ !== undefined) { try { o.bound = JSON.parse(JSON.stringify(e.__data__)); } catch (_) {} }
    if (['title','text','tspan','TD','TH'].includes(e.tagName)) o.t = (e.textContent || '').trim().slice(0, 120);
    return o;
  }).filter(o => Object.keys(o).length > 1);
  return out;
}
"""

JS_TARGETS = r"""
() => {
  const sel = 'svg rect, svg circle, svg path, [data-date], [data-value], [data-code]';
  const t = [];
  for (const e of document.querySelectorAll(sel)) {
    const r = e.getBoundingClientRect();
    if (r.width >= 2 && r.height >= 2 && r.width < 400 && r.height < 600 && r.top >= 0 && r.top < innerHeight)
      t.push([r.left + r.width / 2, r.top + Math.min(r.height / 2, 6)]);
    if (t.length >= 120) break;
  }
  const c = [...document.querySelectorAll('canvas')].map(e => { const r = e.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; });
  return {t, c};
}
"""

JS_TIP = r"""
() => [...document.querySelectorAll('[role=tooltip], [class*=tooltip i], [class*=Tooltip], .tippy-box, .hovertext')]
  .filter(e => e.offsetParent !== null || e.getBBox).map(e => (e.innerText || e.textContent || '').trim()).filter(Boolean).join(' | ').slice(0, 300)
"""


def ensure_playwright():
    if os.environ.get("SKIP_INSTALL") == "1":
        return
    try:
        import playwright  # noqa
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
    subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"], check=True,
                   stdout=subprocess.DEVNULL)


def browser_dump():
    ensure_playwright()
    from playwright.sync_api import sync_playwright
    dump = {"responses": [], "tooltips": []}
    shots = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1400, "height": 900})

        def on_resp(r):
            try:
                ct = r.headers.get("content-type", "")
                if r.status == 200 and ("json" in ct or "text/plain" in ct or "javascript" in ct and "data" in r.url):
                    body = r.text()
                    if 0 < len(body) < 400_000 and r.url.split("?")[0].find("cdn.") < 0:
                        dump["responses"].append({"url": r.url.split("?")[0], "body": body})
            except Exception:
                pass

        pg.on("response", on_resp)
        pg.goto(f"{BASE}/questionData?{QUERY}", wait_until="networkidle", timeout=60_000)
        pg.wait_for_timeout(2500)
        dump["page"] = pg.evaluate(JS_DUMP)
        shots.append(pg.screenshot(full_page=True, type="png"))
        tg = pg.evaluate(JS_TARGETS)
        seen = set()
        for x, y in tg["t"]:
            pg.mouse.move(x, y)
            pg.wait_for_timeout(60)
            tip = pg.evaluate(JS_TIP)
            if tip and tip not in seen:
                seen.add(tip); dump["tooltips"].append(tip)
        for (l, t, w, h) in tg["c"]:  # canvas charts: sweep horizontally at several heights
            for fy in (0.3, 0.6, 0.85):
                for i in range(0, 121):
                    pg.mouse.move(l + w * (i / 120), t + h * fy)
                    pg.wait_for_timeout(40)
                    tip = pg.evaluate(JS_TIP)
                    if tip and tip not in seen:
                        seen.add(tip); dump["tooltips"].append(tip)
        b.close()
    return dump, shots


CODE = re.compile(r"^D\d{1,3}$")


def num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = re.sub(r"[\s,$₹€£]", "", v)
        if re.fullmatch(r"-?\d+(\.\d+)?", s):
            return float(s)
    return None


def walk(o):
    yield o
    if isinstance(o, dict):
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def direct_values(objs):
    """Look for {D01: 123, ...} or [{date:'D01', revenue:123}, ...] in any structure."""
    best = {}
    for root in objs:
        for o in walk(root):
            if isinstance(o, dict):
                vals = {k: num(v) for k, v in o.items() if CODE.match(str(k)) and num(v) is not None}
                if len(vals) > len(best):
                    best = vals
            elif isinstance(o, list) and len(o) >= 3 and all(isinstance(r, dict) for r in o):
                vals = {}
                for r in o:
                    code = next((v for v in r.values() if isinstance(v, str) and CODE.match(v)), None)
                    nums = [(k, num(v)) for k, v in r.items() if num(v) is not None and not CODE.match(str(k))]
                    pref = [n for k, n in nums if re.search(r"rev|sales|amount|value|total|usd|dollar", k, re.I)]
                    if code and (pref or nums):
                        vals[code] = (pref or [n for _, n in nums])[-1]
                if len(vals) > len(best):
                    best = vals
    # parallel arrays: labels/x = ['D01',...] with a numeric list of the same length (Chart.js, Plotly, ECharts)
    for root in objs:
        for o in walk(root):
            if not isinstance(o, dict):
                continue
            for k, v in o.items():
                if isinstance(v, list) and len(v) >= 3 and all(isinstance(c, str) and CODE.match(c) for c in v):
                    for sub in walk(o):
                        if isinstance(sub, list) and sub is not v and len(sub) == len(v) and all(num(n) is not None for n in sub):
                            vals = {c: num(n) for c, n in zip(v, sub)}
                            if len(vals) > len(best):
                                best = vals
                            break
    return best


TEXT_PAIR = re.compile(r"\b(D\d{1,3})\b[^0-9A-Za-z\-]{0,25}?([$₹€£]?\s*-?\d[\d,]*(?:\.\d+)?)")


def text_values(strings):
    vals = {}
    for s in strings:
        for code, n in TEXT_PAIR.findall(s):
            v = num(n)
            if v is not None:
                vals[code] = v
    return vals


def collect_strings(objs, extra):
    out = list(extra)
    for root in objs:
        for o in walk(root):
            if isinstance(o, str):
                out.append(o)
    return out


def find_assignment(objs, text):
    for root in objs:
        for o in walk(root):
            if isinstance(o, dict):
                for k, v in o.items():
                    if re.fullmatch(r"assignment(_?id)?", str(k), re.I) and isinstance(v, str) and v:
                        return v
    m = re.search(r"(?:assignment|ID)\s*(?:id)?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,40})", text, re.I)
    return m.group(1) if m else None


def parse_json_safe(s):
    try:
        return json.loads(s)
    except Exception:
        return None


def llm_extract(dump, shots):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    blob = json.dumps(dump, ensure_ascii=False)[:160_000]
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                            "data": base64.b64encode(s).decode()}} for s in shots[:2]]
    content.append({"type": "text", "text": (
        "Below is a dump of an interactive revenue chart page (chart-library data, SVG/DOM nodes, tooltips, "
        "JSON responses, visible text) plus a screenshot. Extract (a) the assignment ID shown on the chart and "
        "(b) the EXACT revenue in whole dollars for every date code (D01, D02, ...). Use exact numbers from the data "
        "or tooltips, not visual estimates; read the axis units/scale carefully (thousands, millions) and convert to "
        "whole dollars. Include every date code shown. Reply with ONLY JSON: "
        '{"assignment":"...","values":{"D01":12345,...}}\n\nDUMP:\n' + blob)})
    body = json.dumps({"model": MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": content}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        txt = "".join(c.get("text", "") for c in json.loads(r.read())["content"])
    m = re.search(r"\{.*\}", txt, re.S)
    return parse_json_safe(m.group(0)) if m else None


def extract():
    # 1) questionData may itself be JSON
    code, ct, body = http("GET", "/questionData?" + QUERY)
    raw = parse_json_safe(body.decode("utf8", "ignore")) if code == 200 else None
    dump, shots = browser_dump()
    objs = [raw] if raw is not None else []
    objs += [dump["page"].get("libs", {}), dump["page"].get("nodes", [])]
    for r in dump["responses"]:
        j = parse_json_safe(r["body"])
        if j is not None:
            objs.append(j)
    text = dump["page"].get("text", "") + " " + " ".join(dump["tooltips"])
    values = direct_values(objs)
    if len(values) < 3:
        values = text_values(collect_strings(objs, [text]))
    assignment = find_assignment(objs, dump["page"].get("text", ""))
    result = None
    if values and assignment:
        result = {"assignment": assignment, "values": {k: int(round(v)) for k, v in values.items()}}
        log("direct extraction:", len(values), "dates")
    llm = None
    try:
        llm = llm_extract({**dump, "raw": raw}, shots)
    except Exception as e:  # noqa
        log("LLM extraction failed:", type(e).__name__)
    if llm and llm.get("values"):
        llm = {"assignment": str(llm.get("assignment", "")),
               "values": {k: int(round(float(v))) for k, v in llm["values"].items() if CODE.match(k)}}
        if result is None:
            result = llm
            log("LLM extraction:", len(llm["values"]), "dates")
        elif llm["values"] != result["values"]:
            log("WARNING: direct and LLM values differ; keeping direct")
            result["assignment"] = result["assignment"] or llm["assignment"]
    if not result or not result["values"] or not result["assignment"]:
        raise RuntimeError("could not extract assignment/values")
    return result


# ---------------------------------------------------------------- publish + submit
def sh(*a, **k):
    return subprocess.run(a, check=True, text=True, capture_output=True, **k).stdout.strip()


def publish(result):
    with open(os.path.join(OUT, "report.json"), "w") as f:
        json.dump(result, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(os.path.join(HERE, "watch.py")) as f:
        src = f.read()
    with open(os.path.join(OUT, "extract.txt"), "w") as f:
        f.write("Reproducible extraction agent for GA6 'The chart without a CSV'.\n"
                "Run by .github/workflows/watch.yml every 5 minutes (each run polls every 30 s).\n"
                "Steps: poll /night-chart-status -> when active open /questionData in headless Chromium ->\n"
                "dump chart-library data, SVG/DOM data, hover tooltips and JSON responses -> read exact values\n"
                "(direct parse, Claude as fallback) -> write report.json -> commit -> POST permalink to the grader.\n"
                "Secrets (GA6_QUERY, ANTHROPIC_API_KEY) are supplied as GitHub Actions secrets and are not in the repo.\n\n"
                "----- watch.py -----\n" + src)
    if DRY:
        log("DRY_RUN: skipping git");
        return None
    sh("git", "config", "user.name", "github-actions[bot]")
    sh("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    sh("git", "add", "report.json", "README.md", "extract.txt")
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode != 0:
        sh("git", "commit", "-m", "Publish extracted chart values")
        for _ in range(4):
            if subprocess.run(["git", "push"], capture_output=True).returncode == 0:
                break
            sh("git", "pull", "--rebase")
        else:
            raise RuntimeError("push failed")
    sha = sh("git", "rev-parse", "HEAD")
    return f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/blob/{sha}/report.json"


def submit(url):
    for _ in range(6):  # allow GitHub a moment to serve the new commit
        code, _, body = http("POST", "/night-chart-submit",
                             {"email": P["email"], "quizSign": P["quizSign"], "url": url}, timeout=60)
        j = parse_json_safe(body.decode("utf8", "ignore")) or {}
        if code == 200:
            return j
        log("submit HTTP", code, j.get("error", ""))
        time.sleep(10)
    return None


def main():
    if not QUERY or "quizSign" not in P:
        sys.exit("GA6_QUERY secret is missing")
    end, attempts, last = time.time() + POLL, 0, None
    while time.time() < end:
        try:
            s = status()
        except Exception as e:  # noqa
            log("status error:", type(e).__name__); time.sleep(30); continue
        if s.get("score", 0) >= 1:
            log("full mark already recorded - nothing to do"); return
        if not s.get("active"):
            log("no chart open"); time.sleep(30); continue
        if attempts >= 3:
            log("attempt limit reached for this run"); return
        attempts += 1
        log(f"chart is OPEN (attempt {attempts}, best so far {s.get('score')})")
        try:
            result = extract()
            if result != last:
                url = publish(result); last = result
            if DRY:
                print(json.dumps(result)); return
            res = submit(url)
            if res:
                log(f"graded: {res.get('correct')}/{res.get('total')} exact, best mark {res.get('score')}")
                if res.get("score", 0) >= 1:
                    return
        except Exception as e:  # noqa
            log("attempt failed:", type(e).__name__, str(e)[:200])
        time.sleep(15)


if __name__ == "__main__":
    main()
