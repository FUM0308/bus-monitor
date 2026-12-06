"""高速バスネット 空席監視(パソコン版)

使い方:
  python monitor_pc.py --once --show   # 試運転(ブラウザの動きが見えます・1回だけ)
  python monitor_pc.py                 # 本番(config_pc.json の間隔で繰り返し)
"""
import argparse
import datetime as dt
import json
import os
import re
import time
import urllib.request

from playwright.sync_api import sync_playwright

URL = "https://www.kousokubus.net/"
JST = dt.timezone(dt.timedelta(hours=9))
BASE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE, "state_pc.json")
UNAVAILABLE = ["空席なし", "満席", "受付終了", "発売終了", "販売終了"]

cfg = json.load(open(os.path.join(BASE, "config_pc.json"), encoding="utf-8"))


class Blocked(Exception):
    pass


def log(*a):
    print(dt.datetime.now(JST).strftime("%m/%d %H:%M:%S"), *a, flush=True)


# ---------- 通知(Discord) ----------
def webhook_url():
    u = os.environ.get("DISCORD_WEBHOOK_URL")
    p = os.path.join(BASE, "webhook.txt")
    if not u and os.path.exists(p):
        u = open(p, encoding="utf-8").read().strip()
    return u


def notify(title, message):
    url = webhook_url()
    if not url:
        log("(webhook未設定)", title, message)
        return
    body = json.dumps({"content": f"**{title}**\n{message}\n{URL}"}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "User-Agent": "bus-monitor/1.0"})
    urllib.request.urlopen(req, timeout=15)


# ---------- フォーム操作 ----------
def visible_text(page, text, exact=True):
    return page.get_by_text(text, exact=exact).filter(visible=True)


MODAL_IDS = {"出発地": ("departureModal", "departure"), "到着地": ("arrivalModal", "arrival")}


def field_value(page, input_id):
    try:
        return page.evaluate("id => (document.getElementById(id) || {}).value || ''", input_id)
    except Exception:
        return ""


def open_picker_generic(page, label, region_text):
    """モーダルIDで開けなかった場合の代替手段"""
    label_loc = page.get_by_text(label, exact=True).filter(visible=True).first
    region = visible_text(page, region_text).first
    openers = [
        lambda: label_loc.click(timeout=5000),
        lambda: label_loc.locator("xpath=..").click(timeout=5000),
        lambda: label_loc.locator(
            "xpath=following::*[self::input or self::button or self::a or self::div][1]"
        ).click(timeout=5000),
    ]
    for op in openers:
        try:
            op()
            region.wait_for(timeout=4000)
            return
        except Exception:
            continue
    raise RuntimeError(f"{label}の選択画面を開けませんでした")


def pick_place(page, label, spec):
    """出発地/到着地の選択: 地方タブ → 都道府県(開閉) → 地名"""
    modal_id, input_id = MODAL_IDS[label]
    modal = page.locator(f"#{modal_id}")
    scope = page
    try:
        # 前の選択のあとで自動的に開いている場合はそのまま使う
        if modal.count() == 0 or not modal.first.is_visible():
            page.locator(f'[data-toggle="{modal_id}"]').first.click(timeout=8000)
        modal.first.wait_for(state="visible", timeout=8000)
        scope = modal.first
    except Exception:
        log(f"{label}: 画面IDで開けなかったので代替の方法を試します")
        scope = page
        open_picker_generic(page, label, spec["region"])
    region = scope.get_by_text(spec["region"], exact=True).filter(visible=True).first
    region.click(timeout=8000)
    page.wait_for_timeout(500)
    place_loc = scope.get_by_text(spec["place"], exact=True).filter(visible=True)
    if place_loc.count() == 0:
        pref = scope.get_by_text(re.compile(rf"^{spec['pref']}(（.*）)?$")).filter(visible=True).first
        pref.click(timeout=8000)
        page.wait_for_timeout(500)
    scope.get_by_text(spec["place"], exact=True).filter(visible=True).first.click(timeout=8000)
    page.wait_for_timeout(1000)
    val = field_value(page, input_id)
    log(f"{label}の入力値: {val!r}")
    if not val:
        raise RuntimeError(f"{label}を選んでも入力されませんでした")


def datepicker_status(page):
    try:
        return page.evaluate("""() => {
          const out = [];
          for (const e of document.querySelectorAll('.datepicker-header')) {
            const r = e.getBoundingClientRect();
            const cs = getComputedStyle(e);
            out.push({display: cs.display, vis: cs.visibility, w: Math.round(r.width), h: Math.round(r.height)});
          }
          return out;
        }""")
    except Exception:
        return []


def calendar_visible(page):
    return any(x["w"] > 0 and x["h"] > 0 and x["display"] != "none" and x["vis"] != "hidden"
               for x in datepicker_status(page))


def open_calendar(page):
    src = page.locator("#from")
    attempts = [
        ("強制クリック", lambda: src.click(force=True, timeout=4000)),
        ("click送信", lambda: src.dispatch_event("click")),
        ("親要素クリック", lambda: src.locator("xpath=..").click(force=True, timeout=4000)),
    ]
    for name, at in attempts:
        try:
            at()
        except Exception as e:
            log(f"カレンダー: {name}は失敗: {str(e)[:60]}")
            continue
        for _ in range(8):  # 最大8秒、表示を待つ
            page.wait_for_timeout(1000)
            if calendar_visible(page):
                log(f"カレンダーを開けました({name})")
                return
        log(f"カレンダー: {name}後も表示されず status={datepicker_status(page)}")
    raise RuntimeError("出発日のカレンダーを開けませんでした")


def click_day_js(page, day):
    return page.evaluate("""(day) => {
      const hdr = [...document.querySelectorAll('.datepicker-header')].find(e => {
        const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
      if (!hdr) return 'no-header';
      const root = (hdr.parentElement && hdr.parentElement.closest('[class*="datepicker"], .modal, [role="dialog"]')) || document.body;
      const cands = [...root.querySelectorAll('*')]
        .filter(e => e.children.length === 0 && e.textContent.trim() === String(day))
        .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
      if (!cands.length) return 'no-day';
      cands[cands.length - 1].click();
      return 'clicked';
    }""", day)


def click_next_month(page):
    for sel in ['[aria-label*="次"]', '[class*="next" i]', '[class*="arrow" i]', "text=→"]:
        loc = page.locator(sel).filter(visible=True)
        if loc.count():
            loc.first.click()
            page.wait_for_timeout(400)
            return
    raise RuntimeError("カレンダーの「次の月」ボタンが見つかりません")


def set_date(page, d):
    open_calendar(page)
    today = dt.datetime.now(JST).date()
    # カレンダーは今月から始まるので、先の月なら月数ぶん「次」を押す
    ahead = (d.year - today.year) * 12 + (d.month - today.month)
    for _ in range(max(0, ahead)):
        click_next_month(page)
    loc = visible_text(page, str(d.day))
    if loc.count() > 0:
        loc.last.click(timeout=8000)
    else:
        res = click_day_js(page, d.day)
        log("日付クリック(JS):", res)
        if res != "clicked":
            raise RuntimeError(f"{d.day}日を選べませんでした({res})")
    page.wait_for_timeout(1000)
    val = field_value(page, "from")
    log("出発日の入力値:", repr(val))
    if not val:
        raise RuntimeError("出発日を選んでも入力されませんでした")


def fetch_text(page, d):
    resp = page.goto(cfg.get("start_url", URL), wait_until="networkidle", timeout=60000)
    status = resp.status if resp else None
    head = page.inner_text("body")[:200]
    if (status and status >= 400) or "エラー" in page.title() or "メンテナンス" in head:
        raise Blocked(f"サイトに入れません (HTTP {status} / {page.title()})")
    page.get_by_text("片道", exact=True).first.click()
    pick_place(page, "出発地", cfg["from"])
    pick_place(page, "到着地", cfg["to"])
    set_date(page, d)
    page.get_by_text("この条件で検索する").first.click()
    try:
        page.wait_for_load_state("networkidle", timeout=30000)
    except Exception:
        pass
    page.wait_for_timeout(2000)
    page.wait_for_function(
        "() => /運賃確認|見つかりません|ありません/.test(document.body.innerText)",
        timeout=30000)
    page.wait_for_timeout(1500)
    return page.inner_text("body")


def parse(text):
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


def log_form_html(page):
    try:
        items = page.evaluate("""() => {
          const out = [];
          for (const el of document.querySelectorAll('*')) {
            if (el.children.length === 0 && ['出発地','到着地','出発日'].includes(el.textContent.trim())) {
              let p = el;
              for (let i = 0; i < 2 && p.parentElement; i++) p = p.parentElement;
              out.push(p.outerHTML.slice(0, 700));
            }
          }
          return out.slice(0, 4);
        }""")
        for h in items:
            log("FORM HTML:", h.replace("\n", " "))
        st = page.evaluate("""() => ({
            dep: (document.getElementById('departure') || {}).value,
            arr: (document.getElementById('arrival') || {}).value,
            modals: [...document.querySelectorAll('[id$="Modal"]')].map(
              e => e.id + ':' + (e.offsetParent !== null ? 'visible' : 'hidden'))
        })""")
        log("STATE:", json.dumps(st, ensure_ascii=False))
        info = page.evaluate("""() => ({
            inputs: [...document.querySelectorAll('input')].map(e => ({
              id: e.id, ph: e.placeholder, ro: e.readOnly, dis: e.disabled, type: e.type,
              vis: e.offsetParent !== null,
              toggle: (e.closest('[data-toggle]') || {getAttribute: () => null}).getAttribute('data-toggle')
            })).slice(0, 12),
            toggles: [...document.querySelectorAll('[data-toggle]')].map(
              e => (e.getAttribute('data-toggle') || '') + '|' + e.id + '|' + String(e.className).slice(0, 40)).slice(0, 12),
            cal: (((document.querySelector('.datepicker-header') || {}).parentElement || {}).parentElement || {outerHTML: ''}).outerHTML.replace(/\\s+/g, ' ').slice(0, 1200),
            dialogs: [...document.querySelectorAll('.modal, [role=dialog], [class*=calendar], [class*=datepicker]')]
              .filter(e => e.offsetParent !== null)
              .map(e => (e.id || String(e.className).slice(0, 30)) + ': ' + e.innerText.slice(0, 120).replace(/\\n/g, ' '))
              .slice(0, 4)
        })""")
        log("DATE INFO:", json.dumps(info, ensure_ascii=False))
    except Exception as e:
        log("FORM HTML 取得失敗:", e)


# ---------- 実行 ----------
def load_state():
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH, encoding="utf-8"))
    return {}


def save_state(state):
    json.dump(state, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def in_maintenance(now):
    """サイトのメンテナンス(1:00〜5:00)の前後に余裕を持たせてスキップ"""
    start = cfg.get("skip_from", "00:55")
    end = cfg.get("skip_until", "05:05")
    to_min = lambda t: int(t.split(":")[0]) * 60 + int(t.split(":")[1])
    m = now.hour * 60 + now.minute
    return to_min(start) <= m < to_min(end)


def run_once(p, show):
    if in_maintenance(dt.datetime.now(JST)):
        log("サイトのメンテナンス時間帯のため、確認をスキップします")
        return None
    state = load_state()
    today = dt.datetime.now(JST).date()
    dates = [dt.date.fromisoformat(x) for x in cfg["dates"]]
    dates = [d for d in dates if d >= today]
    try:
        browser = p.chromium.launch(channel="msedge", headless=not show)
    except Exception:
        browser = p.chromium.launch(headless=not show)
    ctx = browser.new_context(viewport={"width": 390, "height": 844},
                              locale="ja-JP", timezone_id="Asia/Tokyo")
    error_msg = None
    for d in dates:
        page = ctx.new_page()
        try:
            found = parse(fetch_text(page, d))
            log(d, found)
            for t in cfg["times"]:
                avail, seats = found.get(t, (None, ""))
                key = f"{d.isoformat()}_{t}"
                if avail is None:
                    log(f"{key}: 便が見つからない/判定不能")
                    continue
                if avail and not state.get(key, False):
                    notify("🚌 空席が出ました",
                           f"{d.month}/{d.day} {t}発 新宿→草津温泉 {seats}")
                state[key] = avail
        except Blocked as e:
            error_msg = str(e)
            log("ブロック:", e)
            page.close()
            break
        except Exception as e:
            error_msg = f"{d}: {e}"
            log("エラー:", e)
            log_form_html(page)
            shot = os.path.join(BASE, f"debug_{dt.datetime.now(JST):%H%M%S}.png")
            try:
                log("PAGE TITLE:", page.title())
                log("PAGE TEXT:", page.inner_text("body")[:400].replace("\n", " / "))
                page.screenshot(path=shot, full_page=True)
                log("画面を保存しました:", shot)
            except Exception:
                pass
        finally:
            try:
                page.close()
            except Exception:
                pass
        time.sleep(3)
    browser.close()
    if error_msg and state.get("_error_day") != today.isoformat():
        notify("⚠️ バス監視エラー", error_msg[:300])
        state["_error_day"] = today.isoformat()
    save_state(state)
    return error_msg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="1回だけ実行")
    ap.add_argument("--show", action="store_true", help="ブラウザを表示")
    args = ap.parse_args()
    interval = max(10, int(cfg.get("interval_minutes", 10)))
    with sync_playwright() as p:
        while True:
            err = run_once(p, args.show)
            if args.once:
                if err:
                    raise SystemExit(1)
                break
            log(f"{interval}分後に再確認します")
            time.sleep(interval * 60)


main()
