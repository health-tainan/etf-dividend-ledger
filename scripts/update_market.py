"""Fetch public TWSE/TPEx closing prices and ETF dividend disclosures.
No account data, private watchlist, token or brokerage connection.
"""
from __future__ import annotations
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import argparse, json, math, re, time, urllib.request, urllib.parse
from decimal import Decimal, InvalidOperation

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "github-pages/data/market-data.json"
TWSE_QUOTES = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_QUOTES = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_DIVS = "https://www.twse.com.tw/rwd/zh/ETF/etfDiv"
TPEX_DIVS = "https://info.tpex.org.tw/ETF/zh/dividend-list.html"
SOURCES = {"twse_prices": TWSE_QUOTES, "tpex_prices": TPEX_QUOTES,
           "twse_dividends": TWSE_DIVS, "tpex_dividends": TPEX_DIVS}

def now():
    return datetime.now(ZoneInfo("Asia/Taipei"))

def empty():
    return {"schema": 1, "updatedAt": None, "prices": {}, "dividends": [],
            "sources": {k: {"url": v, "status": "not_run", "lastSuccess": None, "count": 0} for k,v in SOURCES.items()}}

def code(v):
    x = str(v or "").strip().upper()
    return x if re.fullmatch(r"00[0-9A-Z]{2,5}", x) else None

def num(v):
    try:
        s = str(v).strip().replace(",", "")
        if not re.fullmatch(r"[+]?\d+(\.\d+)?", s): return None
        x = Decimal(s)
        return float(x) if x.is_finite() and x >= 0 and x <= 1000000 else None
    except (ValueError, InvalidOperation, OverflowError):
        return None

def iso(v):
    s = str(v or "").strip()
    if not s: return None
    # Recognize ROC calendar and Gregorian dates; never assume current date.
    m = re.fullmatch(r"(\d{2,4})[年/.-](\d{1,2})[月/.-](\d{1,2})日?", s)
    if m:
        year, mon, day = map(int, m.groups())
    elif re.fullmatch(r"\d{7,8}",s):
        year, mon, day = int(s[:-4]), int(s[-4:-2]), int(s[-2:])
    else:
        return None
    if year < 1911: year += 1911
    try: return date(year,mon,day).isoformat()
    except ValueError: return None

def fetch_json(url):
    err = None
    for i in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent":"ETFDividendLedger/1.0", "Accept":"application/json"})
            with urllib.request.urlopen(req, timeout=35) as res:
                body = res.read(12_000_001)
                if len(body)>12_000_000: raise ValueError("response too large")
                return json.loads(body.decode("utf-8-sig"))
        except Exception as e:
            err = e
            if i == 0: time.sleep(3)
    raise RuntimeError(f"request failed: {type(err).__name__}: {str(err)[:200]}")

def pick(row, *keys):
    for k in keys:
        if k in row: return row[k]
    return None

def parse_prices(payload, mkt):
    if not isinstance(payload, list) or not payload: raise ValueError("empty or invalid price response")
    items={}
    for row in payload:
        if not isinstance(row,dict): continue
        c=code(pick(row,"Code","SecuritiesCompanyCode","證券代號","代號"))
        close=num(pick(row,"ClosingPrice","Close","收盤價","收盤"))
        d=iso(pick(row,"Date","日期","資料日期"))
        if not c or close is None or close<=0 or not d: continue
        if d>now().date().isoformat(): continue
        name=str(pick(row,"Name","CompanyName","證券名稱","名稱") or c).strip()[:100]
        items[c]={"code":c,"name":name,"close":close,"date":d,"market":mkt,"source":mkt.lower()+"_prices"}
    if len(items)<10: raise ValueError("too few valid ETF price rows; possible changed schema")
    return items

def divrow(c,name,ex,paid,amount,mkt):
    c=code(c); ex=iso(ex); paid=iso(paid); amount=num(amount)
    if not c or not ex: return None
    if paid and paid<ex: paid=None
    return {"code":c,"name":str(name or c).strip()[:100],"exDate":ex,"payDate":paid,"amount":amount,
            "market":mkt,"source":mkt.lower()+"_dividends"}

def parse_twse_div(payload):
    if not isinstance(payload,dict) or not isinstance(payload.get("fields"),list) or not isinstance(payload.get("data"),list):
        raise ValueError("unexpected TWSE dividend response")
    fields=[str(x) for x in payload["fields"]]
    def idx(*parts):
        return next((i for i,k in enumerate(fields) if any(v in k for v in parts)),None)
    ci,ni,ei,pi,ai=idx("證券代號","ETF Code"),idx("證券簡稱","證券名稱","ETF Name"),idx("除息交易日","除息日","Ex-dividend Date"),idx("收益分配發放日","股息發放日","Dividend Payment Date"),idx("收益分配金額","Cash Dividend")
    if None in (ci,ni,ei,pi,ai):raise ValueError("missing required TWSE dividend columns")
    rows=[]
    for row in payload["data"]:
        if not isinstance(row,list) or len(row)<=max(ci,ni,ei,pi,ai):continue
        d=divrow(row[ci],row[ni],row[ei],row[pi],row[ai],"TWSE")
        if d:rows.append(d)
    if not rows:raise ValueError("no valid dividend disclosures")
    return rows

def parse_tpex_table(data):
    """Rows from the verified official query table: code,name,ex,record,pay,amount,..."""
    rows=[]
    for row in data:
        if not isinstance(row,list) or len(row)<6:continue
        d=divrow(row[0],row[1],row[2],row[4],row[5],"TPEX")
        if d:rows.append(d)
    if not rows:raise ValueError("no valid TPEx dividend disclosures")
    return rows

def fetch_tpex_div():
    # The TPEx ETF Center is a dynamic, public query table. Use normal browser
    # interactions on its documented form; no credentials or bypass.
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True)
        try:
            page=browser.new_page()
            page.goto(TPEX_DIVS,wait_until="domcontentloaded",timeout=60000)
            page.locator("#divForm #Start_Year option").first.wait_for(state="attached",timeout=30000)
            # Previous year's announcements may pay in the current year.
            y=now().year
            options=page.locator("#Start_Year option").evaluate_all("(a)=>a.map(x=>x.value)")
            if f"{y-1}0101" in options: page.locator("#Start_Year").select_option(f"{y-1}0101")
            ends=page.locator("#End_Year option").evaluate_all("(a)=>a.map(x=>x.value)")
            if f"{y}1231" in ends: page.locator("#End_Year").select_option(f"{y}1231")
            page.locator("#divForm button[type=submit]").click()
            page.wait_for_function("Array.from(document.querySelectorAll('#divTable tbody tr')).some(r=>r.cells.length>=6 && /^00[0-9A-Z]{2,5}$/.test(r.cells[0].innerText.trim()))",timeout=60000)
            data=page.locator("#divTable tbody tr").evaluate_all("(rows)=>rows.map(r=>Array.from(r.cells,c=>c.innerText.trim()))")
            return parse_tpex_table(data)
        finally:
            browser.close()

def fresh_twse_div():
    y=now().year
    query=urllib.parse.urlencode({"stkNo":"","startDate":f"{y-1}0101","endDate":f"{y+1}1231","response":"json"})
    return parse_twse_div(fetch_json(TWSE_DIVS+"?"+query))

def read_old(path):
    try:
        data=json.loads(path.read_text())
        if data.get("schema")==1 and isinstance(data.get("prices"),dict) and isinstance(data.get("dividends"),list):return data
    except (OSError,ValueError,AttributeError):pass
    return empty()

def merge_divs(old, new, source, stamp):
    # Successful full-window query is authoritative for that source; discard
    # removed/cancelled events, but keep distinct dates and missing amounts null.
    result=[d for d in old if d.get("source")!=source]
    unique={}
    for d in new:
        # Corrected dates and amounts reflect the current published snapshot.
        key=(d["code"],d["exDate"],d["payDate"])
        unique[key]={**d,"observedAt":stamp}
    return result+list(unique.values())

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--output",type=Path,default=OUTPUT)
    ap.add_argument("--no-tpex-browser",action="store_true",help="skip TPEx website query for local diagnostics")
    args=ap.parse_args()
    data=read_old(args.output);stamp=now().isoformat(timespec="seconds")
    data["updatedAt"]=stamp
    data.setdefault("sources",{})
    tasks=[("twse_prices",lambda: parse_prices(fetch_json(TWSE_QUOTES),"TWSE")),
           ("tpex_prices",lambda: parse_prices(fetch_json(TPEX_QUOTES),"TPEX")),
           ("twse_dividends",fresh_twse_div)]
    if not args.no_tpex_browser:tasks.append(("tpex_dividends",fetch_tpex_div))
    successes=0
    for source,fn in tasks:
        status=data["sources"].setdefault(source,{"url":SOURCES[source],"lastSuccess":None,"count":0})
        status["lastAttempt"]=stamp
        try:
            fresh=fn()
            if source.endswith("_prices"):
                for c,q in fresh.items():
                    old=data["prices"].get(c)
                    if not old or q["date"]>=old["date"]:data["prices"][c]=q
            else:data["dividends"]=merge_divs(data["dividends"],fresh,source,stamp)
            status.update(status="ok",lastSuccess=stamp,count=len(fresh));status.pop("error",None)
            successes+=1;print(f"{source}: {len(fresh)} records")
        except Exception as e:
            status.update(status="error",error=f"{type(e).__name__}: {str(e)[:250]}")
            print(f"::warning::{source} update failed; retained previous records: {type(e).__name__}: {str(e)[:200]}")
    data["dividends"].sort(key=lambda d:(d.get("code",""),d.get("exDate",""),d.get("payDate") or ""))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    t=args.output.with_suffix(".tmp");t.write_text(json.dumps(data,ensure_ascii=False,separators=(",",":"))+"\n",encoding="utf-8");t.replace(args.output)
    print(f"Completed: {successes}/{len(tasks)} sources; snapshot {data['updatedAt']}")
    # A partial or total error still produces a diagnostic snapshot, without
    # erasing older data or pretending that the old data is today's market.
if __name__=="__main__":main()
