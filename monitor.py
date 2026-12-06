import datetime as dt
import json
import os
import re
import time
import urllib.request

from playwright.sync_api import sync_playwright

URL = "https://www.kousokubus.net/BusRsv/ja/vacantseat/search"
JST = dt.timezone(dt.timedelta(hours=9))
WEEKDAYS = "月火水木金土日"
UNAVAILABLE = ["空席なし", "満席", "受付終了", "発売終了", "販売終了"]

cfg = json.load(open("config.json", encoding="utf-8"))


def notify(title, message, priority=3):
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not url:
        print("DISCORD_WEBHOOK_URL 未設定:", title, message)
        return
    body = json.dumps({"content": f"**{title}**\n{message}\n{URL}"}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "User-Agent": "bus-monitor/1.0"})
    urllib.request.urlopen(req, timeout=15)


def choose_place(page, label, value):
    page.get_by_text(label, exact=True).first.click()
    page.wait_for_timeout(800)
    page.get_by_text(value, exact=True).last.click()
    page.wait_for_timeout(500)


def set_date(page, d):
    field = page.get_by_text("行き", exact=True).first.locator("xpath=following::input[1]")
    text = f"{d:%Y/%m/%d}（{WEEKDAYS[d.weekday()]}）"
    try:
        field.fill(text, timeout=3000)
        field.press("Enter")
    except Exception:
        # 入力不可のカレンダー式の場合
        field.click(force=True)
        page.wait_for_timeout(800)
        for _ in range(14):
            if page.get_by_text(re.compile(rf"{d.year}年\s*{d.month}月")).count():
                break
            page.get_by_role("button", name=re.compile("次|›|＞|>|next", re.I)).first.click()
            page.wait_for_timeout(300)
        page.get_by_text(str(d.day), exact=True).last.click()
    page.wait_for_timeout(500)


def fetch_text(page, d):
    resp = page.goto(URL, wait_until="networkidle", timeout=60000)
    print("HTTP STATUS:", resp.status if resp else None, "URL:", page.url)
    page.get_by_text("片道", exact=True).first.click(timeout=15000)
    choose_place(page, "出発地", cfg["from"])
    choose_place(page, "到着地", cfg["to"])
    set_date(page, d)
    page.get_by_text("検索する").first.click()
    page.wait_for_function(
        "() => /運賃確認|見つかりません|ありません/.test(document.body.innerText)",
        timeout=30000)
    page.wait_for_timeout(1500)
    return page.inner_text("body")


def parse(text):
    """出発時刻 -> (空席あり True/False/None, 残り席の表記)"""
    result = {}
    for seg in text.split("運賃確認・ご予約はこちら")[:-1]:
        m = re.search(r"(\d{1,2}):(\d{2})", seg)
        if not m:
            continue
        dep = f"{int(m.group(1)):02d}:{m.group(2)}"
        seats = re.search(r"残り\s*\d+\s*席", seg)
        if any(u in seg for u in UNAVAILABLE):
            avail = False
        elif seats or "空席" in seg:
            avail = True
        else:
            avail = None
        result[dep] = (avail, seats.group(0) if seats else "")
    return result


def dump(page):
    try:
        page.screenshot(path="debug.png", full_page=True)
        open("debug.html", "w", encoding="utf-8").write(page.content())
        print("PAGE TITLE:", page.title())
        print("PAGE TEXT:", page.inner_text("body")[:600].replace("\n", " / "))
        print("HTML LENGTH:", len(page.content()))
        info = page.evaluate("""() => [...document.querySelectorAll('input,select,button')].map(e => ({
            tag: e.tagName, type: e.type, name: e.name, id: e.id, ph: e.placeholder,
            ro: e.readOnly, val: e.value, txt: (e.innerText || '').slice(0, 20)}))""")
        print("DEBUG ELEMENTS:", json.dumps(info, ensure_ascii=False))
    except Exception as e:
        print("dump failed:", e)


def main():
    state = {}
    if os.path.exists("state.json"):
        state = json.load(open("state.json", encoding="utf-8"))
    today = dt.datetime.now(JST).date()
    dates = [dt.date.fromisoformat(x) for x in cfg["dates"]]
    dates = [d for d in dates if d >= today]
    errors = []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                  locale="ja-JP", timezone_id="Asia/Tokyo")
        for d in dates:
            page = ctx.new_page()
            try:
                found = parse(fetch_text(page, d))
                print(d, found)
                for t in cfg["times"]:
                    avail, seats = found.get(t, (None, ""))
                    key = f"{d.isoformat()}_{t}"
                    if avail is None:
                        print(f"{key}: 便が見つからない/判定不能")
                        continue
                    if avail and not state.get(key, False):
                        notify("🚌 空席が出ました",
                               f"{d.month}/{d.day} {t}発 新宿→草津温泉 {seats}", priority=4)
                    state[key] = avail
            except Exception as e:
                print("ERROR", d, e)
                dump(page)
                errors.append(f"{d}: {e}")
            finally:
                page.close()
            time.sleep(3)
        browser.close()

    if errors and state.get("_error_day") != today.isoformat():
        notify("⚠️ バス監視エラー", errors[0][:200], priority=2)
        state["_error_day"] = today.isoformat()
    json.dump(state, open("state.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if errors:
        raise SystemExit(1)


main()
