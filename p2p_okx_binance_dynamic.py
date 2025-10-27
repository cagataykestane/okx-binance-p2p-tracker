# p2p_okx_binance_dynamic.py
# OKX (HEADLESS, görünmez): Embedded JSON -> XHR -> DOM -> HTML
# İlk 20 görünür ilan, en dar pencere (K=12) + IQR kırpma
# Binance P2P ile kıyas, 15 sn'de günceller

import json
import re
import time
import statistics
from datetime import datetime

import requests
from playwright.sync_api import sync_playwright

BINANCE_URL = "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
INTERVAL = 15  # saniye

OKX_P2P_URL_PARTS = [
    "/api/v5/c2c", "/api/v5/p2p", "/v3/c2c-trading", "/v3/c2c", "/p2p/"
]

# ---------- Binance ----------
def get_binance_price():
    try:
        payload = {
            "asset": "USDT",
            "fiat": "VND",
            "merchantCheck": False,
            "page": 1,
            "rows": 10,
            "tradeType": "SELL"
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Content-Type": "application/json"
        }
        r = requests.post(BINANCE_URL, json=payload, headers=headers, timeout=15)
        data = r.json()
        advs = data.get("data", [])
        prices = [float(a["adv"]["price"]) for a in advs[:10] if a.get("adv")]
        return round(statistics.mean(prices), 2) if prices else None
    except Exception:
        return None

# ---------- Yardımcılar ----------
def _prices_from_texts(texts):
    out = []
    for t in texts:
        for s in re.findall(r'(\d{2,3}[.,]\d{3})\s*VND', t):
            v = float(s.replace('.', '').replace(',', ''))
            if 25000 < v < 35000:
                out.append(v)
    return out

def _prices_from_json_obj(ad_json):
    prices = []
    def try_add(item):
        try:
            fiat = item.get("fiatCurrency") or item.get("quoteCurrency")
            side = (item.get("side") or item.get("tradeType") or item.get("type") or "").lower()
            # VND ve SELL odaklı
            if (fiat in (None, "VND")) and (side in ("", "sell")):
                p = float(item.get("price"))
                prices.append(p)
        except:
            pass

    if isinstance(ad_json, dict):
        data = ad_json.get("data")
        if isinstance(data, list):
            for it in data: try_add(it)
        elif isinstance(data, dict):
            if isinstance(data.get("sell"), list):
                for it in data["sell"]: try_add(it)
            lst = data.get("list") or data.get("data")
            if isinstance(lst, list):
                for it in lst: try_add(it)
    elif isinstance(ad_json, list):
        for it in ad_json: 
            if isinstance(it, dict): try_add(it)
    return prices

def _densest_window_avg_first20(all_prices):
    prices = [p for p in all_prices if 25000 < p < 35000][:20]
    if len(prices) < 6:
        return None
    prices.sort()
    k = min(12, len(prices))
    best_i, best_span = 0, float("inf")
    for i in range(0, len(prices) - k + 1):
        w = prices[i:i+k]
        span = w[-1] - w[0]
        if span < best_span:
            best_span = span
            best_i = i
    window = prices[best_i:best_i+k]
    if len(window) >= 8:
        mid = len(window) // 2
        q1 = statistics.median(window[:mid])
        q3 = statistics.median(window[(mid + (len(window) % 2)) :])
        iqr = q3 - q1
        low, high = q1 - 1.5*iqr, q3 + 1.5*iqr
        core = [p for p in window if low <= p <= high]
        if len(core) >= 6:
            window = core
    return round(sum(window)/len(window), 2)

# ---------- OKX (HEADLESS, görünmez) ----------
def get_okx_price_headless():
    """
    Sıra:
    1) Embedded JSON (script) → sayfa içindeki gömülü veri bloklarından fiyatları çek
    2) XHR yakalama
    3) DOM all_inner_texts()
    4) HTML regex
    Hepsinde ilk 20 görünür ilanın yoğun küme ortalaması döndürülür.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--lang=en-US", "--disable-blink-features=AutomationControlled"]
        )
        context = browser.new_context(
            locale="en-US",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        )
        page = context.new_page()

        captured_from_xhr = []

        # 2) XHR hook
        def on_response(resp):
            try:
                url = resp.url
                if ("buy-usdt" in page.url) and any(part in url for part in OKX_P2P_URL_PARTS) and resp.status == 200:
                    t = resp.text()
                    if t and t.strip().startswith("{"):
                        js = json.loads(t)
                        lst = _prices_from_json_obj(js)
                        if lst: captured_from_xhr.extend(lst)
            except:
                pass

        page.on("response", on_response)

        # Sayfaya git ve bekle
        page.goto("https://www.okx.com/p2p-markets/vnd/buy-usdt", timeout=60000, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        # 1) Embedded JSON (script) dene
        try:
            # Next/Nuxt/SSR verileri genelde <script type="application/json"> veya id içeren script'lerde olur
            script_texts = page.locator("script").all_text_contents()
        except:
            script_texts = []

        embedded_prices = []
        for txt in script_texts:
            # büyük gövdeyse içinde "price" ve "VND" arayalım
            if ("price" in txt) and ("VND" in txt):
                # JSON bloklarını kaba regex ile ayırmayı dene
                for blob in re.findall(r'\{.*?\}', txt, flags=re.S):
                    if '"price"' in blob:
                        try:
                            js = json.loads(blob)
                            embedded_prices.extend(_prices_from_json_obj(js))
                        except:
                            pass
        if embedded_prices:
            browser.close()
            return _densest_window_avg_first20(embedded_prices)

        # 2) XHR bekle (biraz uzun)
        page.wait_for_timeout(6000)
        if captured_from_xhr:
            browser.close()
            return _densest_window_avg_first20(captured_from_xhr)

        # 3) DOM metinleri
        try:
            texts = page.locator("body").all_inner_texts()
        except:
            texts = []
        dom_prices = _prices_from_texts(texts if isinstance(texts, list) else [texts])
        if dom_prices:
            browser.close()
            return _densest_window_avg_first20(dom_prices)

        # 4) HTML regex
        html = page.content()
        browser.close()
        html_prices = _prices_from_texts([html])
        if html_prices:
            return _densest_window_avg_first20(html_prices)

        return None

# ---------- Döngü ----------
def main():
    print(f"🚀 OKX (headless görünmez: embedded→XHR→DOM→HTML) & Binance (P2P) — her {INTERVAL} saniyede güncelleniyor...\n")
    while True:
        okx_price  = get_okx_price_headless()
        bin_price  = get_binance_price()
        now = datetime.now().strftime("%H:%M:%S")
        if okx_price and bin_price:
            spread = round((okx_price - bin_price) / bin_price * 100, 3)
            print(f"{now} ✅ OKX(cluster): {okx_price} | Binance: {bin_price} | Spread: {spread}%")
        else:
            print(f"{now} ⚠️ Fiyat alınamadı (OKX: {okx_price}, Binance: {bin_price})")
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
