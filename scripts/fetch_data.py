#!/usr/bin/env python3
"""Tải giá -> data/<MÃ>.json và data/manifest.json.

Nguồn chính: VCI (trading.vietcap.com.vn) — có nến ngay sau phiên đóng cửa.
Nguồn dự phòng: Yahoo Finance (trễ 1–2 ngày nhưng có lịch sử điều chỉnh cổ tức/chia tách).
Cách làm: lấy lịch sử có sẵn (file data/<MÃ>.json, hoặc Yahoo 5 năm nếu chưa có / đặt
FULL_REFRESH=1) rồi ghi đè/nối thêm vài nến gần nhất từ VCI. VCI lỗi => giữ cách cũ (Yahoo).

Danh sách mã (STOCKS) lấy từ scripts/fetch_stocks.py: file cũ GIỮ NGUYÊN
(chỉ dùng làm nơi chứa danh sách), không cần sửa gì trong đó.
"""
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fetch_stocks import STOCKS  # an toàn: file cũ chỉ chạy main() khi chạy trực tiếp

import yfinance as yf

DATA = HERE.parent / "data"
# Lấy TOÀN BỘ lịch sử ("max") để chỉ báo AIR Vortex ADX khớp TradingView: chỉ báo chuẩn hóa theo
# min/max lũy kế từ nến đầu tiên, nên lịch sử ngắn hơn TradingView sẽ cho màu thanh khác ở vài nến.
PERIOD = os.environ.get("YF_PERIOD", "max")
RETRIES = 3
MIN_KEEP_RATIO = 0.9   # ít hơn 90% số mã của lần trước => báo lỗi, không commit
# Yahoo chủ yếu có hậu tố .VN; .HN thử thêm cho HNX/UPCOM (có thể không có dữ liệu)
SUFFIXES = {"HOSE": [".VN"], "HNX": [".VN", ".HN"], "UPCOM": [".VN", ".HN"]}
VCI_URLS = ["https://trading.vietcap.com.vn/api/chart/OHLCChart/gap-chart",
            "https://trading.vietcap.com.vn/api/chart/OHLCChart/gap"]
VCI_URL = VCI_URLS[0]
VCI_BACK = 15          # số nến gần nhất lấy từ VCI mỗi lần (đủ bù vài ngày bị lỡ)
VCI_BATCH = 40         # số mã mỗi lần gọi
FULL_REFRESH = os.environ.get("FULL_REFRESH") == "1"   # =1: tải lại toàn bộ lịch sử từ Yahoo rồi chồng VCI lên
NAME_FIX = {"KHG": "Khải Hoàn Land", "GMD": "Gemadept"}
VN_TZ = timezone(timedelta(hours=7))
# 299 cổ phiếu niêm yết trên HNX chuyển sang HOSE từ phiên 28/12/2026 (UPCoM giữ nguyên trên HNX).
HNX_TO_HOSE_FROM = "2026-12-28"


ORIG_EX = {}     # mã -> sàn gốc trong danh sách (trước khi đổi HNX->HOSE), dùng để tính biên độ giá


def seam_limit(ex, date):
    """Biên độ giá tối đa của một phiên (cộng dung sai). Nhảy giá vượt mức này là lỗi ghép dữ liệu."""
    if ex == "UPCOM":
        lim = 0.15
    elif ex == "HNX":
        lim = 0.10 if date < HNX_TO_HOSE_FROM else 0.07
    else:
        lim = 0.07
    return lim + 0.008


def repair_seams(candles, ex, window=250, max_fix=3):
    """Nối lại các chỗ nhảy giá không thể có thật (ví dụ lịch sử cũ chưa điều chỉnh sau chia cổ tức /
    phát hành thêm, trong khi nến mới đã điều chỉnh): nhân các nến TRƯỚC chỗ nhảy với hệ số để liền mạch.
    - Chỉ xét `window` nến gần nhất.
    - Bỏ qua nến lỗi đơn lẻ (nhảy lên rồi nhảy xuống lại trong vòng 3 nến).
    - Quá `max_fix` chỗ nhảy => dữ liệu mã đó không đáng tin, giữ nguyên.
    Trả về (danh sách mới, số chỗ đã sửa)."""
    n = len(candles)
    if n < 3:
        return candles, 0
    cand = []                                   # (chỉ số nến, hệ số g = mở cửa / đóng cửa hôm trước)
    for i in range(max(1, n - window), n):
        prev_c, o = candles[i - 1][4], candles[i][1]
        if prev_c and o:
            g = o / prev_c
            if abs(g - 1) > seam_limit(ex, candles[i][0]):
                cand.append((i, g))
    glitch = set()
    for x in range(len(cand)):
        for y in range(x + 1, len(cand)):
            (i, g1), (j, g2) = cand[x], cand[y]
            if j - i <= 3 and abs(math.log(g1) + math.log(g2)) < 0.06:
                glitch.update((i, j))
    cand = [(i, g) for i, g in cand if i not in glitch]
    if not cand or len(cand) > max_fix:
        return candles, 0
    fac, f, k = [1.0] * n, 1.0, len(cand) - 1    # cand tăng dần theo i; đi từ nến mới về cũ
    for i in range(n - 1, -1, -1):
        fac[i] = f
        if k >= 0 and cand[k][0] == i:
            f *= cand[k][1]
            k -= 1
    out = []
    for c, m in zip(candles, fac):
        out.append(c if m == 1.0 else [c[0], round(c[1] * m, 2), round(c[2] * m, 2), round(c[3] * m, 2), round(c[4] * m, 2), c[5]])
    return out, len(cand)


def effective_exchange(ex):
    if ex == "HNX" and datetime.now(VN_TZ).strftime("%Y-%m-%d") >= HNX_TO_HOSE_FROM:
        return "HOSE"
    return ex
# Mã bổ sung (chưa có trong fetch_stocks.py). Muốn thêm mã mới thì thêm vào đây.
# Yahoo có thể không có dữ liệu một số mã; xem log của Actions để biết mã nào thất bại.
EXTRA_STOCKS = [
    ("MSB", "Hàng Hải MSB", "HOSE"), ("SHI", "Sơn Hà International", "HOSE"),
    ("BAF", "BAF Việt Nam", "HOSE"), ("TNI", "Thành Nam Group", "HOSE"),
    ("VC3", "Nam Mê Kông", "HNX"),
]


def unique_stocks():
    seen, out = set(), []
    for t, name, ex in list(STOCKS) + EXTRA_STOCKS:
        if t in seen:
            print(f"[cảnh báo] trùng mã {t}, bỏ qua")
            continue
        seen.add(t)
        ORIG_EX[t] = ex
        out.append((t, NAME_FIX.get(t, name), effective_exchange(ex)))
    return out


VCI_DIAG = []   # vài dòng chẩn đoán đầu tiên, in ra cuối log + trang Summary


def _diag(msg):
    if len(VCI_DIAG) < 8:
        VCI_DIAG.append(msg)
    print("[VCI] " + msg)


def _valid(o, h, l, c, v):
    return all(math.isfinite(x) for x in (o, h, l, c, v)) and min(o, h, l, c) > 0 and v > 0 and h >= l


def _payload(symbols, variant, back=None):
    now = int(time.time())
    end_today = int(datetime.now(VN_TZ).replace(hour=23, minute=59, second=59, microsecond=0).timestamp())
    to = [now + 86400, end_today, now, str(end_today)][variant]
    return {"timeFrame": "ONE_DAY", "symbols": symbols, "countBack": back or VCI_BACK, "to": to}


VCI_SCALE = None       # hệ số đơn vị giá của VCI (1 hoặc 1000), học được khi ghép thành công
VCI_VARIANT = 0        # kiểu tham số "to" dùng được (dò tự động ở vci_probe)


def vci_probe():
    """Thử vài cách đặt tham số trên 1 mã để tìm cách VCI chấp nhận."""
    global VCI_VARIANT, VCI_URL
    for u in VCI_URLS:
        for v in range(4):
            try:
                VCI_URL, VCI_VARIANT = u, v
                if vci_fetch_batch(["ACB"], quiet=(v > 0 or u != VCI_URLS[0])):
                    _diag(f"dò tham số: {u.rsplit('/', 1)[-1]} kiểu {v} dùng được")
                    return True
            except Exception as e:  # noqa: BLE001
                _diag(f"{u.rsplit('/', 1)[-1]} kiểu {v}: {type(e).__name__} {str(e)[:50]}")
    VCI_URL, VCI_VARIANT = VCI_URLS[0], 0
    return False


def vci_fetch_batch(symbols, quiet=False, back=None):
    """Gọi VCI cho một nhóm mã. Trả về {mã: [[ngày,o,h,l,c,v],...]} (chỉ các mã có dữ liệu)."""
    body = json.dumps(_payload(symbols, VCI_VARIANT, back)).encode()
    req = urllib.request.Request(VCI_URL, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Origin": "https://trading.vietcap.com.vn", "Referer": "https://trading.vietcap.com.vn/",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"})
    out = {}
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if not quiet:
            _diag(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[-300:]!r}")
        raise
    try:
        data = json.loads(raw)
    except ValueError:
        _diag(f"không phải JSON: {raw[:150]!r}")
        return out
    if isinstance(data, dict):
        data = data.get("data") or data.get("result") or []
    if not isinstance(data, list) or not data:
        _diag(f"phản hồi rỗng/lạ: {raw[:150]!r}")
        return out
    if not isinstance(data[0], dict) or "t" not in data[0]:
        _diag(f"định dạng lạ, khóa: {list(data[0])[:10] if isinstance(data[0], dict) else type(data[0])}")
    for item in data:
        sym = item.get("symbol")
        try:
            rows = []
            for t, o, h, l, c, v in zip(item["t"], item["o"], item["h"], item["l"], item["c"], item["v"]):
                o, h, l, c, v = float(o), float(h), float(l), float(c), float(v)
                if not _valid(o, h, l, c, v):
                    continue
                day = datetime.fromtimestamp(int(t), VN_TZ).strftime("%Y-%m-%d")
                rows.append([day, o, h, l, c, int(v)])
            rows.sort(key=lambda x: x[0])
            if sym and rows:
                out[sym] = rows
        except (KeyError, TypeError, ValueError):
            continue
    return out


def vci_fetch_all(tickers):
    """VCI chỉ trả dữ liệu khi gọi từng mã (gọi nhóm trả về rỗng) => gọi từng mã, 6 luồng song song."""
    from concurrent.futures import ThreadPoolExecutor
    res = {}
    if not vci_probe():
        _diag("VCI từ chối mọi kiểu tham số thử — bỏ qua VCI")
        return res

    def one(t):
        for attempt in range(3):
            try:
                return vci_fetch_batch([t], quiet=True)
            except Exception:  # noqa: BLE001
                time.sleep(1 + attempt)
        return {}
    with ThreadPoolExecutor(6) as ex:
        for r in ex.map(one, tickers):
            res.update(r)
    print(f"[VCI] có dữ liệu {len(res)}/{len(tickers)} mã")
    _diag(f"có dữ liệu {len(res)}/{len(tickers)} mã")
    return res


def vci_only_history(ticker):
    """Mã Yahoo không có: lấy toàn bộ lịch sử (~5 năm) từ VCI. Cần biết đơn vị giá (VCI_SCALE)."""
    if VCI_SCALE is None:
        return None
    for attempt in range(3):
        try:
            rows = vci_fetch_batch([ticker], quiet=True, back=6000).get(ticker)
            if rows:
                rows = [[d, round(o * VCI_SCALE, 4), round(h * VCI_SCALE, 4), round(l * VCI_SCALE, 4),
                         round(c * VCI_SCALE, 4), v] for d, o, h, l, c, v in rows]
                rows = drop_unfinished_bar(rows)
                return rows if len(rows) >= 2 else None
            return None
        except Exception:  # noqa: BLE001
            time.sleep(1 + attempt)
    return None


def merge_vci(base, vci):
    """Chồng các nến VCI lên lịch sử có sẵn. Trả về danh sách mới, hoặc None nếu giá lệch bất thường
    (ví dụ vừa chia cổ tức làm lịch sử bị điều chỉnh) — khi đó dùng Yahoo như cũ."""
    if not base or not vci:
        return None
    bmap = {c[0]: c for c in base}
    common = [c[0] for c in vci if c[0] in bmap]
    ref_v = next((c for c in vci if c[0] == common[-1]), None) if common else None
    ref_b = bmap[common[-1]] if common else base[-1]
    ref_c = ref_v[4] if ref_v else vci[0][4]
    ratio = ref_c / ref_b[4] if ref_b[4] else 0
    k = 1.0
    if 0.0009 < ratio < 0.0011:       # VCI trả đơn vị nghìn đồng => nhân 1000
        k = 1000.0
        ratio *= 1000
    tol = 0.03 if common else 0.2
    if abs(ratio - 1) > tol:
        return None
    global VCI_SCALE
    if common:
        VCI_SCALE = k
    first = vci[0][0]
    kept = [c for c in base if c[0] < first]
    new = [[d, round(o * k, 4), round(h * k, 4), round(l * k, 4), round(c * k, 4), v] for d, o, h, l, c, v in vci]
    return kept + new


def drop_unfinished_bar(candles):
    """Bỏ nến hôm nay nếu phiên chưa kết thúc (HOSE đóng cửa 14:45).
    Nến dở dang có volume rất nhỏ và giá chưa phải giá đóng cửa => lọc sai."""
    now = datetime.now(VN_TZ)
    if candles and candles[-1][0] == now.strftime("%Y-%m-%d") and (now.hour, now.minute) < (15, 30):
        candles.pop()
    return candles


def fetch_candles(ticker, exchange):
    """Trả về (candles, symbol) nếu được, hoặc (None, lý do lỗi)."""
    last_err = "không có dữ liệu"
    for suffix in SUFFIXES.get(exchange, [".VN"]):
        symbol = ticker + suffix
        df = None
        for attempt in range(1, RETRIES + 1):
            try:
                df = yf.Ticker(symbol).history(period=PERIOD, interval="1d", timeout=20)
                break
            except Exception as e:  # noqa: BLE001
                last_err = str(e)[:120]
                time.sleep(2 * attempt)
        if df is None or df.empty:
            continue
        candles = []
        for ts, r in df.iterrows():
            try:
                o, h, l, c, v = (float(r[k]) for k in ("Open", "High", "Low", "Close", "Volume"))
            except (TypeError, ValueError, KeyError):
                continue
            if not all(math.isfinite(x) for x in (o, h, l, c, v)):
                continue
            if min(o, h, l, c) <= 0 or v <= 0 or h < l:
                continue
            candles.append([ts.strftime("%Y-%m-%d"), round(o, 4), round(h, 4),
                            round(l, 4), round(c, 4), int(v)])
        candles = drop_unfinished_bar(candles)
        if len(candles) >= 2:
            return candles, symbol
        last_err = "dữ liệu rỗng sau khi lọc"
    return None, last_err


def write_json(path, obj, **kw):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, allow_nan=False, **kw)  # có NaN => lỗi ngay
    os.replace(tmp, path)


def main():
    DATA.mkdir(exist_ok=True)
    stocks = unique_stocks()
    try:
        manifest = json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        manifest = {}
    prev_ok = sum(1 for v in manifest.values() if v.get("candles_count", 0) > 0)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    try:
        vci = vci_fetch_all([t for t, _, _ in stocks])
    except Exception as e:  # noqa: BLE001
        print(f"[VCI] không dùng được: {e}")
        vci = {}

    ok, failed, n_vci, seams = 0, [], 0, []
    for i, (ticker, name, ex) in enumerate(stocks, 1):
        print(f"[{i}/{len(stocks)}] {ticker}...", end=" ", flush=True)
        candles, info = None, ""
        base = None
        # Chỉ dùng lịch sử sẵn có khi lần trước đã tải đủ lịch sử (cờ full_history); lần đầu sau khi
        # đổi sang "max" sẽ tự tải lại toàn bộ từ Yahoo.
        if not FULL_REFRESH and manifest.get(ticker, {}).get("full_history"):
            try:
                base = json.loads((DATA / f"{ticker}.json").read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                base = None
        if base and ticker in vci:                       # 1) lịch sử sẵn có + nến mới từ VCI
            merged = merge_vci(base, drop_unfinished_bar([list(c) for c in vci[ticker]]))
            if merged and len(merged) >= 2:
                candles, info = merged, "VCI"
                n_vci += 1
        full_hist = candles is not None                  # lịch sử sẵn có đã là bản đầy đủ
        if candles is None:                              # 2) Yahoo (đủ lịch sử), rồi chồng VCI nếu khớp
            candles, info = fetch_candles(ticker, ex)
            full_hist = bool(candles)
            if candles and ticker in vci:
                merged = merge_vci(candles, drop_unfinished_bar([list(c) for c in vci[ticker]]))
                if merged:
                    candles, info = merged, f"{info}+VCI"
                    n_vci += 1
        if not candles and ticker in vci:                # 3) Yahoo không có mã này => dùng VCI toàn bộ
            candles = vci_only_history(ticker)
            info = "VCI (toàn bộ lịch sử)"
            if candles:
                n_vci += 1
        if candles:
            candles, n_fix = repair_seams(candles, ORIG_EX.get(ticker, ex))
            if n_fix:
                info = f"{info} [nối lại {n_fix} chỗ nhảy giá]"
                seams.append(ticker)
            write_json(DATA / f"{ticker}.json", candles, separators=(",", ":"))
            manifest[ticker] = {"name": name, "exchange": ex,
                                "last_updated": now, "candles_count": len(candles),
                                "last_bar": candles[-1][0], "full_history": bool(full_hist)}
            ok += 1
            print(f"OK ({len(candles)} ngày, {info})")
        else:
            failed.append(ticker)
            manifest.setdefault(ticker, {"name": name, "exchange": ex, "candles_count": 0})
            print(f"THẤT BẠI ({info})")
        time.sleep(0.3)

    write_json(DATA / "manifest.json", manifest, indent=2)

    msg = f"Hoàn thành: {ok}/{len(stocks)} mã ({n_vci} mã có nến từ VCI). Lỗi: {', '.join(failed) or 'không'}" + (f". Đã nối lại chỗ nhảy giá ở {len(seams)} mã: {', '.join(seams[:40])}" if seams else "")
    print("\n" + msg)
    if VCI_DIAG:
        msg += "\n\nChẩn đoán VCI:\n- " + "\n- ".join(VCI_DIAG)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(msg + "\n")

    if prev_ok and ok < prev_ok * MIN_KEEP_RATIO:
        sys.exit(f"Chỉ {ok} mã thành công, lần trước {prev_ok}. Dừng để không commit dữ liệu thiếu.")


if __name__ == "__main__":
    main()
