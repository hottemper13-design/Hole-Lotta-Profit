#!/usr/bin/env python3
"""BTC 5-minute and 15-minute signal dashboard for Polymarket (signal only, never trades).

Run:  python3 btc5_signal.py      then open  http://localhost:8777
Needs Python 3.8+, no extra packages.
"""
import base64, csv, json, math, os, re, shutil, socket, ssl, struct, sys, statistics, threading, time, urllib.error, urllib.request
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


def _arg(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv and sys.argv.index(name) + 1 < len(sys.argv) else default


MINUTES = int(_arg("--minutes", 5))        # market length: 5 (default) or 15
ASSET = _arg("--asset", "btc")             # btc, or gold (Polymarket US gold markets are 15-minute only)
GOLD = ASSET == "gold"
NAME = "Gold" if GOLD else "BTC"
GOLD_PORT = None                           # set in the main copy once the gold engine is started
# Gold from OANDA (the XAU/USD price TradingView shows as OANDA:XAUUSD). Needs a free OANDA demo account's API token in the
# OANDA_TOKEN environment variable on your computer; never paste it into a chat or into this file. Without it, gold uses PAX Gold.
FROZEN = getattr(sys, "frozen", False)   # True inside the packaged Hole Lotta Profit.exe
HERE = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN else os.path.dirname(os.path.abspath(__file__))   # logs and settings live here
ENGINE_CMD = [sys.executable, "--engine"] if FROZEN else [sys.executable, os.path.abspath(__file__)]   # how to start the 15-minute and gold engines
OANDA_TOKEN_FILE = os.path.join(HERE, "oanda_token.txt")   # or put the token in this file, alone on one line
OANDA_TOKEN = os.environ.get("OANDA_TOKEN", "").strip()
if not OANDA_TOKEN:
    try:
        OANDA_TOKEN = open(OANDA_TOKEN_FILE).read().strip().splitlines()[0].strip()
    except Exception:
        OANDA_TOKEN = ""
OANDA_API = "https://api-fxtrade.oanda.com" if os.environ.get("OANDA_ENV", "").lower() == "live" else "https://api-fxpractice.oanda.com"
OANDA_GOLD = GOLD and bool(OANDA_TOKEN)
IS_CHILD = "--child" in sys.argv           # the 15-minute engine runs as a hidden second copy of this script
CHILD_PORT = None                          # set in the main copy once the 15-minute engine is started

PORT = 8777
PHONE = "--phone" in sys.argv          # also serve the page to phones and other devices (same Wi-Fi, or a private VPN like Tailscale)
VERSION = "v146"
WINDOW = 60 * MINUTES
US_FEE_RATE = 0.11     # Polymarket US taker fee coefficient: 0.11 under $10k 30-day volume, 0.10, 0.09, or 0.0695 above (see docs.polymarket.us/fees)
FEE_RATE = 0.05        # taker fee rate for BTC 5-min markets: fee = rate * p * (1 - p) per share
CERTAIN = 0.95         # a call needs the model at least this sure...
STEADY_SECS = 20       # ...and it must have stayed at least this sure, on the same side, for this many seconds
CALL_MIN_TAU = 20      # ...with at least this many seconds left to act
EARLY_LO, EARLY_HI = 0.58, 0.67   # early entry: buy while the side still costs about 60-65 cents...
EARLY_MIN_P = 0.75     # ...but only when the model gives it at least this chance (so it is worth more than it costs)
EARLY_STEADY = 20      # ...steadily for this many seconds
EARLY_MIN_TAU = 90     # ...with at least this many seconds left for the price to move
EARLY_TARGET = 0.78    # sell order for early entries (the 75-80 cent zone)
VALUE_EDGE = 0.12 if (MINUTES == 15 and not GOLD) else (0.15 if not GOLD else 0.10)   # 5m: 15 points (official results: 10-15 point
#   calls were right 50%, -$3.18 a share held; 15+ point calls 66%, +$3.15)   # (15-minute: 12 points; at 10 its live-price calls lost $2.17 even after recalibrating)
# value entry: buy when the model's (calibrated) chance beats the price by at least 10 points...
VALUE_STEADY = 5       # ...for this many seconds in a row (was 10: too slow, the price often ran before you could buy)...
VALUE_LO, VALUE_HI = 0.30, 0.85   # ...with the price in this range...
VALUE_PR_MIN = -0.3 if (MINUTES == 15 and not GOLD) else None   # 15-minute: no value call while spot pressure is this strongly against it
#   (Dec 18-20: those calls were right 31% of the time, 16 calls, -$5.73 held to the end; with pressure above it, 71% and +$4.46)
# 15-minute BTC uses the rules of "Polymarket 15M AI" (Dec 20: 10 of 10 strong calls right, +$3.28 a share). A call needs ALL of:
CHK15 = MINUTES == 15 and not GOLD
C15_MAX_TAU, C15_MIN_TAU = 240, 65   # 4:00 to 1:05 left
C15_MIN_P = 0.78                     # the model at least 78% sure
C15_EDGE = 0.04                      # at least 4 points over the price after the fee
C15_MIN_SIGNALS = 3                  # 3 of 4 signals: cushion, trend, order book, momentum
C15_CUSHION = 35.0                   # signal: BTC at least $35 past the price to beat on the called side
C15_BOOK_MIN = -0.25                 # signal: the market's order book not leaning against the call by more than this
C15_REVERSAL = 0.6                   # signal: BTC hasn't reversed more than 0.6 of a normal minute's move in the last minute
C15_SIG_FLOOR_BPS = 2.0              # its volatility: spread of 15-second moves over the last 10 minutes, scaled to a minute, at least 2 bps
C15_EXIT_P, C15_EXIT_OVER = 0.60, 0.03   # its exits for a call: sell if its chance drops under 60%, or the bid gets 3¢+ above its chance
C15_MAX_CROSSES, C15_MAX_JUMP, C15_MAX_SIG_BPS = 4, 4.0, 12.0   # safety: <=4 crosses of the price to beat in 5 min, no 15-second jump
#   over 4 normal moves, 1-minute volatility under 12 basis points
# 5-minute BTC calls go WITH the market, not against it (journal, official results, 1,318 windows Dec 17-23): the bigger HLP's model
# disagreed with the price, the more often it was wrong. A call needs all of: the 5-minute trend pointing the lean's way, BTC at least
# 0.25 of a normal 1-minute move (ATR) past the price to beat, 2:10 to 0:55 left, and the side priced 30-85¢.
# Tested: Dec 17-20 77% right; Dec 21-23 (not used to pick the rule) 80.5% right; 68-90% every day. HLP's old 5m calls: ~62-65%.
RULE5 = MINUTES == 5 and not GOLD
# 15-minute BTC calls also go with the market (journal, official results, 496 windows Dec 17-23): the 5-minute trend and the order book
# both on the lean's side, 10:00 to 2:00 left, side priced 60-85¢. Dec 17-20: 82.1% right (95 windows); Dec 21-23: 82.1% (78 windows).
# This replaces the 15M AI entry rules (since Dec 21 15M AI itself was 6 of 9, -$1.10); 15M AI's check still guides 15m scalp profit-taking.
RULE15 = MINUTES == 15 and not GOLD
R15_MAX_TAU, R15_MIN_TAU, R15_LO, R15_HI = 605, 120, 0.60, 0.85
R5_MAX_TAU, R5_MIN_TAU, R5_GAP_ATR, R5_LO, R5_HI = 130, 55, 0.25, 0.30, 0.85
VALUE_MIN_Z = 0.35     # ...and BTC at least this many "expected moves" past the price to beat on the called side. Calls closer than that
                       # were coin flips: 3 wins, 5 losses, -32¢ total (Dec 18-19), while every call further away made money
VALUE_MAX_TAU = 180 if MINUTES == 5 else 9999   # 5m: no value calls with more than 3:00 left. On live prices (Dec 19) calls with over 3:00 left
                       # were right 6 of 15 times (-$3.06 held to the end); 3:00 or less: 11 of 14 (+$2.65)
VALUE_MIN_TAU = 45     # ...and at least this many seconds left. Last night's logs: about +10¢ a share on BTC 5m, +19¢ on 15m (one night, unproven)
GOLD_CALLS = True      # (gold is now in practice mode instead, below, so it still records the calls it would have made)
# Practice mode: the engine makes and manages its calls exactly as usual and logs them (calls_*.csv, journal_*.csv), but the
# page never shows them as calls: no BUY, no sounds, no celebration. Flip to False to turn that market's calls on.
PRACTICE_BTC15 = True
PRACTICE_GOLD = True
# model chance -> how often it was right, on Polymarket's OFFICIAL results (5,101 snapshots, 1,018 windows, Dec 17-21). The old table
# came from our own close estimate, which was wrong on 7% of windows and made the model look 2-4 points worse than it is.
CALIB = ((0.5, 0.5), (0.65, 0.641), (0.751, 0.752), (0.824, 0.776), (0.875, 0.825), (0.926, 0.884), (0.969, 0.981), (1.0, 0.99))
# The 15-minute model gets its own table, from 1,122 of its snapshots (Dec 17-20): it said 80-88% when BTC's side won only 66%
CALIB15 = ((0.5, 0.5), (0.547, 0.613), (0.73, 0.673), (0.88, 0.68), (0.912, 0.874), (0.96, 0.879), (0.97, 0.976), (1.0, 0.98))
if MINUTES == 15 and not GOLD:
    CALIB = CALIB15


def calib(p):
    """The model was overconfident from 80-95%: map its chance onto how often that chance actually won."""
    for (a, fa), (b, fb) in zip(CALIB, CALIB[1:]):
        if p <= b:
            return fa + (fb - fa) * (max(p, a) - a) / (b - a)
    return CALIB[-1][1]


CANCEL = 0.75          # once called, the call is cancelled ("Get out") if the model's chance falls below this
SPREAD_LIMIT = 6.0 if GOLD else 25.0    # price sources must agree within this many dollars
SHRINK = 0.8           # the model is overconfident, so "pay up to" uses a probability pulled 20% toward 50%
MIN_EDGE = 0.03        # ...and still leaves at least this much profit per share after the fee
MIN_ROOM = 20         # a call needs at least this many shares for sale under its price limit (when the order book is readable)
BOOK_PATHS = ("/v1/markets/%s/book", "/v1/markets/%s/orderbook", "/v1/markets/%s/order-book")
CHECKPOINTS = (240, 180, 120, 60, 30) if MINUTES == 5 else (840, 600, 360, 180, 60)   # seconds-left snapshots saved for accuracy checking
_SFX = ("_gold%dm" % MINUTES) if GOLD else "" if MINUTES == 5 else "_%dm" % MINUTES
LOG = os.path.join(HERE, "signals%s.csv" % _SFX)
BASIS_LOG = os.path.join(HERE, "basis%s.csv" % _SFX)
CALLS = os.path.join(HERE, "calls%s.csv" % _SFX)

BASIS = []   # past windows: (Polymarket's price to beat) minus (our exchange median at the window start)


def calc_basis():
    last = BASIS[-10:]
    S["basis_n"] = len(BASIS)
    if GOLD:   # gold tracks spot through PAX Gold tokens, whose premium drifts slowly: use the latest window's gap at once
        S["basis"] = BASIS[-1] if BASIS and abs(BASIS[-1]) <= 80 else 0.0
        S["basis_n"] = max(len(BASIS), 8 if BASIS else 0)
        return
    if len(last) >= 8:
        med = statistics.median(last)
        mad = statistics.median([abs(x - med) for x in last])
        S["basis"] = med if (mad <= 10 and abs(med) <= 40) else 0.0   # only trusted when it has been steady
    else:
        S["basis"] = 0.0


def load_basis():
    try:
        for r in csv.DictReader(open(BASIS_LOG)):
            BASIS.append(float(r["offset"]))
    except Exception:
        pass
    calc_basis()


def update_basis(t, ws):
    """Polymarket's price to beat comes from the CF Benchmarks index, not from our exchanges. Learn the gap between the two."""
    ptb = S.get("us_ptb")
    if not ptb or not S["us"] or S.get("basis_ws") == ws or t < ws + 4:
        return
    S["basis_ws"] = ws
    pts = [p for tt, p in list(prices) if abs(tt - ws) <= 3]
    if len(pts) < 3:
        return   # the script wasn't running at the window start
    off = ptb - statistics.median(pts)
    BASIS.append(off)
    new = not os.path.exists(BASIS_LOG)
    with open(BASIS_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["window_start", "price_to_beat", "our_median", "offset"])
        w.writerow([ws, ptb, round(statistics.median(pts), 2), round(off, 2)])
    calc_basis()


REC = []   # 1 = a past call was right (held to the end), 0 = wrong; oldest first
# The shown record starts fresh at a rule change. 15-minute BTC: reset Dec 23, 2026 4:00 AM Chicago, when v143's new 15m rule began.
# calls_15m.csv keeps every past call; only the score on the page starts over.
REC_SINCE = 1798020000 if (MINUTES == 15 and not GOLD) else 0


def load_rec():
    try:
        rows = list(csv.DictReader(open(CALLS)))
        if rows:
            S["_last_call_ws"] = int(float(rows[-1]["window_start"]))
    except Exception:
        pass
    try:
        for r in csv.DictReader(open(CALLS)):
            if float(r.get("window_start") or 0) < REC_SINCE:
                continue
            v = r.get("profitable") if r.get("profitable") not in (None, "") else r.get("call_was_right")
            REC.append(1 if str(v).strip() in ("1", "True") else 0)
    except Exception:
        pass


def record():
    n, w, cur, best, run = len(REC), sum(REC), 0, 0, 0
    for x in REC:
        run = run + 1 if x else 0
        best = max(best, run)
    for x in reversed(REC):
        if not x:
            break
        cur += 1
    return {"w": w, "l": n - w, "pct": (100.0 * w / n) if n else None, "cur": cur, "best": best}


prices = deque(maxlen=12000 if GOLD else 4500)         # (unix_time, btc_usd), about 1 per second (25 minutes, enough for the 1-minute candle view)
S = {"win": None, "open": None, "open_manual": False, "tokens": None, "ptb": None, "src": None, "ev_t": 0, "us": True, "us_slug": None, "us_ptb": None, "us_t": 0, "dbg": {}, "call": None, "phist": [],
     "up": {}, "down": {}, "errors": {}, "snaps": {}, "last_price": None}
lock = threading.Lock()


def get_json(url, headers=None):
    if "gateway.polymarket.us" in url:
        # Cloudflare caches the gateway for up to 30 seconds ("max-age=30"), so a plain request can return
        # prices half a minute old. A unique query string always gets the live answer (about 50 ms).
        url += ("&" if "?" in url else "?") + "_=%d" % (time.time() * 1000)
    req = urllib.request.Request(url, headers=dict({"User-Agent": "Mozilla/5.0 btc5-signal"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("HTTP %s for %s" % (e.code, url))


SOURCES = (("coinbase", "https://api.exchange.coinbase.com/products/BTC-USD/ticker", lambda j: float(j["price"])),
           ("kraken", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD", lambda j: float(next(iter(j["result"].values()))["c"][0])),
           ("bitstamp", "https://www.bitstamp.net/api/v2/ticker/btcusd/", lambda j: float(j["last"])))
def oanda_get(path):
    return get_json(OANDA_API + path, {"Authorization": "Bearer " + OANDA_TOKEN, "Accept-Datetime-Format": "UNIX"})


def oanda_candles(gran):
    """OANDA XAU/USD mid candles, closed ones only: (start, open, high, low, close)."""
    d = oanda_get("/v3/instruments/XAU_USD/candles?price=M&count=300&granularity=%s" % {60: "M1", 300: "M5"}[gran])
    out = []
    for c in d.get("candles", []):
        if c.get("complete"):
            m = c["mid"]
            out.append((int(float(c["time"])), float(m["o"]), float(m["h"]), float(m["l"]), float(m["c"])))
    return out


if GOLD:   # live gold: PAX Gold (each token is one troy ounce) on Coinbase and Kraken, mid of bid and ask; the gap to Polymarket's spot gold is corrected each window
    SOURCES = (("coinbase", "https://api.exchange.coinbase.com/products/PAXG-USD/ticker", lambda j: (float(j["bid"]) + float(j["ask"])) / 2),
               ("kraken", "https://api.kraken.com/0/public/Ticker?pair=PAXGUSD", lambda j: (lambda r: (float(r["a"][0]) + float(r["b"][0])) / 2)(next(iter(j["result"].values())))))
if OANDA_GOLD:   # OANDA's live XAU/USD: the close of the 5-second candle still forming is the latest mid price
    SOURCES = (("oanda", "/v3/instruments/XAU_USD/candles?price=M&count=1&granularity=S5", lambda j: float(j["candles"][-1]["mid"]["c"])),)
pool = ThreadPoolExecutor(max_workers=3)


LAST = {}                      # exchange -> (time received, last trade price) from its live WebSocket
WSDBG = {}                     # exchange -> what its WebSocket is doing (shown at /api/debug)
cbflow = deque(maxlen=60000)    # Coinbase trades: (time, size in BTC, True if the buyer was the aggressor)
bnticks = deque(maxlen=100000)   # Binance.US trades (time, price): a reference reading, not part of the price median
cbticks = deque(maxlen=200000)
SPOT = deque(maxlen=300000)    # spot trades from every exchange: (time, size in BTC, +1 buyer-initiated / -1 seller-initiated)
KBOOK = {"bids": {}, "asks": {}, "t": 0}   # Kraken BTC/USD order book, top levels
BBOOK = {"bids": [], "asks": [], "t": 0}   # Bitstamp BTC/USD order book, top 5 levels
UP_RATIO = 2.0       # an Up call needs top-5 bid liquidity at least this many times the ask liquidity...
UP_MOM_SECS = 15     # ...and BTC rising over this many seconds by more than normal noise
PR_AGAINST = -0.35   # a sure call is held back while spot pressure is at least this strongly against it
PR_EARLY = 0.15      # an early entry needs spot pressure at least this much in its favour
PR_WARN = -0.50      # during a call, warn when pressure turns this strongly against it  # every Coinbase trade (time, price) for exact candle highs and lows


class WS:
    """A tiny WebSocket client (standard library only) for the exchanges' public price streams. No keys involved."""

    def __init__(self, url):
        u = urlparse(url)
        self.host, self.port, self.path = u.hostname, (u.port or 443), (u.path or "/")
        self.s = None

    def connect(self):
        raw = socket.create_connection((self.host, self.port), timeout=10)
        self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                        "Sec-WebSocket-Version: 13\r\nUser-Agent: btc5-signal\r\n\r\n" % (self.path, self.host, key)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = self.s.recv(1)
            if not c:
                raise RuntimeError("closed during handshake")
            head += c
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise RuntimeError("handshake refused: " + head.split(b"\r\n")[0].decode(errors="replace"))
        self.s.settimeout(20)

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            c = self.s.recv(n - len(buf))
            if not c:
                raise RuntimeError("connection closed")
            buf += c
        return buf

    def _frame(self, op, payload=b""):
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text):
        self._frame(1, text.encode())

    def recv(self):
        msg, op0 = b"", None
        while True:
            b1, b2 = self._read(2)
            fin, op, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            data = self._read(n)
            if op == 9:
                self._frame(10, data)
                continue
            if op == 8:
                raise RuntimeError("server closed the stream")
            if op in (1, 2):
                op0, msg = op, data
            elif op == 0:
                msg += data
            if fin and op in (0, 1, 2):
                return msg.decode(errors="replace")


def _ws_runner(name, url, sub, parse):
    """One thread per exchange: connect, subscribe, keep the latest trade price, reconnect if anything breaks."""
    while True:
        try:
            ws = WS(url)
            WSDBG[name] = "connecting"
            ws.connect()
            if sub:
                ws.send(sub)
            WSDBG[name] = "connected"
            while True:
                m = ws.recv()
                try:
                    j = json.loads(m)
                    px = parse(j)
                except Exception:
                    j, px = None, None
                if px:
                    now = time.time()
                    ets = exch_time(name, j)
                    if ets:
                        LAT.setdefault(name, deque(maxlen=200)).append((now, max(0.0, (now - ets) * 1000)))
                    LAST[name] = (now, px)
                    if name == "coinbase":
                        cbticks.append((now, px))
        except Exception as e:
            WSDBG[name] = "retrying after: %s" % e
        time.sleep(3)


LAT = {}   # exchange -> recent (time received, latency in ms) from the exchange's own trade timestamp


def _iso(s):
    from datetime import datetime
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def exch_time(name, j):
    """The exchange's own timestamp on a trade message, in epoch seconds."""
    try:
        if name == "coinbase":
            return _iso(j["time"])
        if name == "kraken" and not GOLD:
            return _iso(j["data"][-1]["timestamp"])
        if name == "bitstamp":
            return int(j["data"]["microtimestamp"]) / 1e6
        if name == "binanceus":
            return int(j.get("data", j)["T"]) / 1000.0
    except Exception:
        return None
    return None


def ws_latency(now, window=5):
    """Spot feed latency (ms): the median of each live exchange feed's latest few seconds, then the median across feeds."""
    per = []
    for name in ("coinbase", "kraken", "bitstamp"):
        v = [l for tt, l in list(LAT.get(name, [])) if now - tt <= window]
        if v:
            per.append(statistics.median(v))
    return statistics.median(per) if per else None


def _cb(j):
    if j.get("type") not in ("match", "last_match"):
        return None
    if j["type"] == "match":   # "side" is the resting order's side: a resting sell hit by a buyer means buyers were the aggressors
        cbflow.append((time.time(), float(j.get("size", 0)), j.get("side") == "sell"))
        SPOT.append((time.time(), float(j.get("size", 0)), 1 if j.get("side") == "sell" else -1))
    return float(j["price"])


def flow(now, secs=30):
    """Coinbase trade flow over the last `secs` seconds: how much of the volume was buyers hitting offers."""
    buy = sell = 0.0
    for t0, sz, tb in reversed(cbflow):
        if now - t0 > secs:
            break
        if tb:
            buy += sz
        else:
            sell += sz
    return {"buy_share": buy / (buy + sell), "btc": buy + sell, "secs": secs} if buy + sell > 0 else None


def _kr(j):
    d = j.get("data") if j.get("channel") == "trade" else None
    if not d:
        return None
    now = time.time()
    for x in d:
        SPOT.append((now, float(x.get("qty", 0)), 1 if x.get("side") == "buy" else -1))
    return float(d[-1]["price"])


def _kb(j):
    """Kraken order book (snapshot, then changes). Never returns a price."""
    if j.get("channel") != "book" or j.get("type") not in ("snapshot", "update"):
        return None
    d = j["data"][0]
    if j["type"] == "snapshot":
        KBOOK["bids"], KBOOK["asks"] = {}, {}
    for side in ("bids", "asks"):
        book = KBOOK[side]
        for lv in d.get(side, []):
            p, q = float(lv["price"]), float(lv["qty"])
            if q == 0:
                book.pop(p, None)
            else:
                book[p] = q
        keep = sorted(book, reverse=(side == "bids"))[:10]
        KBOOK[side] = {p: book[p] for p in keep}
    KBOOK["t"] = time.time()
    return None


def _kbmid(j):
    """Kraken order book for gold: keeps the book and returns its mid price (PAX Gold trades too rarely to price off trades)."""
    _kb(j)
    if KBOOK["bids"] and KBOOK["asks"] and j.get("channel") == "book":
        return (max(KBOOK["bids"]) + min(KBOOK["asks"])) / 2
    return None


def _bsb(j):
    """Bitstamp order book (top 100 sent each update; we keep 5 levels). Never returns a price."""
    if j.get("event") != "data" or not str(j.get("channel", "")).startswith("order_book"):
        return None
    d = j["data"]
    BBOOK["bids"] = [(float(p), float(q)) for p, q in d.get("bids", [])[:5]]
    BBOOK["asks"] = [(float(p), float(q)) for p, q in d.get("asks", [])[:5]]
    BBOOK["t"] = time.time()
    return None


def book5(now):
    """Bid vs ask liquidity (BTC) in the top 5 price levels of the spot order books we can see (Kraken, Bitstamp)."""
    bq = aq = 0.0
    used = []
    if KBOOK["t"] and now - KBOOK["t"] < 5 and KBOOK["bids"] and KBOOK["asks"]:
        bq += sum(KBOOK["bids"][p] for p in sorted(KBOOK["bids"], reverse=True)[:5])
        aq += sum(KBOOK["asks"][p] for p in sorted(KBOOK["asks"])[:5])
        used.append("Kraken")
    if BBOOK["t"] and now - BBOOK["t"] < 5 and BBOOK["bids"] and BBOOK["asks"]:
        bq += sum(q for p, q in BBOOK["bids"])
        aq += sum(q for p, q in BBOOK["asks"])
        used.append("Bitstamp")
    if not used or aq <= 0:
        return None
    return {"bid": round(bq, 3), "ask": round(aq, 3), "ratio": round(bq / aq, 2), "books": used}


def momentum(now, secs=UP_MOM_SECS):
    """BTC's move over the last `secs` seconds, and whether it is clearly up (beyond normal noise)."""
    sg = sigma_per_sec()
    pts = [(tt, p) for tt, p in list(prices)[-(secs + 5):] if now - tt <= secs + 1]
    if sg is None or len(pts) < secs // 2:
        return None
    mv = pts[-1][1] - pts[0][1]
    return {"move": round(mv, 2), "secs": secs, "up": mv > 0.25 * sg * math.sqrt(secs)}


def up_gate(now):
    """Up is allowed only with bids >= 2x asks in the top 5 levels and upward momentum."""
    if GOLD:   # the PAX Gold token's order book is thin and says little about spot gold: no book gate for gold
        return {"ok": True, "why": "", "book5": None, "mom": momentum(now), "na": True}
    b, m = book5(now), momentum(now)
    ok = bool(b and m and b["ratio"] >= UP_RATIO and m["up"])
    if b is None:
        why = "the spot order books aren't readable right now"
    elif b["ratio"] < UP_RATIO:
        why = "spot bids are only %.1f:1 against asks in the top 5 levels (needs %.0f:1)" % (b["ratio"], UP_RATIO)
    elif not m or not m["up"]:
        why = "BTC isn't rising over the last %d seconds" % UP_MOM_SECS
    else:
        why = ""
    return {"ok": ok, "why": why, "book5": b, "mom": m}


def _bs(j):
    if j.get("event") != "trade":
        return None
    d = j["data"]
    SPOT.append((time.time(), float(d.get("amount", 0)), 1 if d.get("type") == 0 else -1))
    return float(d["price"])


def _bn(j):
    j = j.get("data", j)
    if j.get("e") != "trade":
        return None
    px = float(j["p"])
    bnticks.append((time.time(), px))
    SPOT.append((time.time(), float(j.get("q", 0)), -1 if j.get("m") else 1))   # m: the buyer was the resting order
    return px


def lead(now):
    """Binance.US against Coinbase: the gap, and how far each moved in the last 5 seconds."""
    bn, cb = LAST.get("binanceus"), LAST.get("coinbase")
    if not bn or not cb or now - bn[0] > 5 or now - cb[0] > 5:
        return None

    def move(dq, px):
        for t0, p0 in reversed(dq):
            if now - t0 >= 5:
                return px - p0
        return None
    bm, cm = move(bnticks, bn[1]), move(cbticks, cb[1])
    return {"gap": bn[1] - cb[1], "bn_move": bm, "cb_move": cm, "lead": (bm - cm) if bm is not None and cm is not None else None}


WS_FEEDS = (("coinbase", "wss://ws-feed.exchange.coinbase.com", json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}), _cb),
            ("kraken", "wss://ws.kraken.com/v2", json.dumps({"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"]}}), _kr),
            ("binanceus", "wss://stream.binance.us:9443/stream", json.dumps({"method": "SUBSCRIBE", "params": ["btcusd@trade"], "id": 1}), _bn),
            ("krakenbook", "wss://ws.kraken.com/v2", json.dumps({"method": "subscribe", "params": {"channel": "book", "symbol": ["BTC/USD"], "depth": 10}}), _kb),
            ("bitstampbook", "wss://ws.bitstamp.net", json.dumps({"event": "bts:subscribe", "data": {"channel": "order_book_btcusd"}}), _bsb),
            ("bitstamp", "wss://ws.bitstamp.net", json.dumps({"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}}), _bs))


if GOLD:
    WS_FEEDS = (("coinbase", "wss://ws-feed.exchange.coinbase.com", json.dumps({"type": "subscribe", "product_ids": ["PAXG-USD"], "channels": ["matches"]}), _cb),
                ("krakentrade", "wss://ws.kraken.com/v2", json.dumps({"method": "subscribe", "params": {"channel": "trade", "symbol": ["PAXG/USD"]}}), _kr),
                ("kraken", "wss://ws.kraken.com/v2", json.dumps({"method": "subscribe", "params": {"channel": "book", "symbol": ["PAXG/USD"], "depth": 10}}), _kbmid))


def start_ws():
    for f in WS_FEEDS:
        threading.Thread(target=_ws_runner, args=f, daemon=True).start()


def fetch_price():
    """Median of Coinbase, Kraken and Bitstamp (Polymarket US settles on an index built from exchanges like these).
    Uses each exchange's live WebSocket price when it is fresh, and the slower REST call only for any that is not."""
    now = time.time()
    res, need = [], []
    for src in SOURCES:
        lt = LAST.get(src[0])
        if lt and now - lt[0] < 4:
            res.append(lt[1])
        else:
            res.append(None)
            need.append(src)
    if need:
        def one(src):
            try:
                return src[2](oanda_get(src[1]) if src[0] == "oanda" else get_json(src[1]))
            except Exception:
                return None
        got = dict(zip([s[0] for s in need], pool.map(one, need)))
        res = [v if v else got.get(SOURCES[i][0]) for i, v in enumerate(res)]
    vals = [v for v in res if v]
    if not vals:
        raise RuntimeError("no BTC price source reachable")
    S["feed"] = "websocket" if not need else ("mixed" if len(need) < len(SOURCES) else "polling")
    return statistics.median(vals), len(vals), max(vals) - min(vals), res[0]   # res[0] = Coinbase (None if unreachable)


def pressure(now):
    """Immediate spot-market pressure, from -1 (sellers in control) to +1 (buyers in control).
    Trade flow on Coinbase, Kraken, Bitstamp and Binance.US over 15 seconds (40%), BTC's move over the last 10 seconds
    against its normal size (30%), Kraken's order book top 10 levels (20%) and Binance.US moving ahead of Coinbase (10%).
    Parts that have no fresh data are left out and the rest are re-weighted."""
    parts, wts = {}, {}
    b = s = 0.0
    for t0, sz, sg in reversed(SPOT):
        if now - t0 > 15:
            break
        if sg > 0:
            b += sz
        else:
            s += sz
    if b + s >= 0.05:
        parts["flow"], wts["flow"] = (b - s) / (b + s), 0.4
    sg = sigma_per_sec()
    pts = [p for tt, p in list(prices)[-15:] if now - tt <= 11]
    if sg and len(pts) >= 5:
        parts["move"], wts["move"] = math.tanh((pts[-1] - pts[0]) / (sg * math.sqrt(10)) / 1.5), 0.3
    if not GOLD and KBOOK["t"] and now - KBOOK["t"] < 5 and KBOOK["bids"] and KBOOK["asks"]:
        bq, aq = sum(KBOOK["bids"].values()), sum(KBOOK["asks"].values())
        parts["book"], wts["book"] = (bq - aq) / (bq + aq), 0.2
    L = lead(now)
    if sg and L and L.get("lead") is not None:
        parts["lead"], wts["lead"] = math.tanh(L["lead"] / (sg * math.sqrt(5))), 0.1
    if not wts:
        return None
    raw = sum(parts[k] * wts[k] for k in wts) / sum(wts.values())
    return {"raw": raw, "parts": {k: round(v, 3) for k, v in parts.items()}, "btc15": round(b + s, 3)}


LAG_LOG = os.path.join(HERE, "lags%s.csv" % ("" if MINUTES == 5 else "_%dm" % MINUTES))
LAG_EDGE = 0.04        # fair value must beat the market's ask by this much after the fee
LAG_CATCHUP = 0.40     # the market counts as lagging while it has moved less than this share of the fair-value move
LAG_FAIR_MOVE = 0.06   # the spot break must move fair odds by at least this much
LAG_LIFE = 30          # seconds a lag signal stays open
FLIP_GAIN = 0.07       # "Riskier" scalps (under 45¢) are quick flips: sell 7¢ up...
FLIP_LIFE = 45         # ...or at the market after this many seconds. Held to the end they were right only 6 of 20 times (Dec 17-19)
LAG_PRACTICE = False   # 5-minute scalps live again from v145 (practice Dec 20-23: 35 of 39 won, +$3.93 a share). Set True to practice: still tracked and logged (lags.csv), never shown as a call,
#   so HLP Orders (which buys when the bot reports a live scalp) doesn't trade them either
LAG_COOLDOWN = 20      # seconds between lag signals
FT = deque(maxlen=6000)   # fast spot price, median of the live exchange feeds, about 5 times a second
LAG = {"active": None, "last_t": 0, "n": 0, "hit": 0, "w": 0, "l": 0}   # w/l: scalps that made or lost money


def load_lags():
    try:
        for r in csv.DictReader(open(LAG_LOG)):
            LAG["n"] += 1
            LAG["hit"] += r.get("outcome") == "target hit"
            try:   # a win: sold above the price paid (target hit, or settled on the right side at the window's end)
                sell = float(r["target"]) if r.get("outcome") == "target hit" else float(r.get("bid_at_end") or 0)
                if r.get("outcome") == "held to end":
                    sell = 1.0 if sell >= 0.5 else 0.0
                LAG["w" if sell > float(r["ask_at_signal"]) else "l"] += 1
            except Exception:
                pass
    except Exception:
        pass


def spot_now(now):
    vals = [v[1] for k, v in list(LAST.items()) if k in ("coinbase", "kraken", "bitstamp") and now - v[0] < 3]
    return statistics.median(vals) if len(vals) >= 2 else None


def fair_up(px, now):
    """The model's chance of Up from a spot price right now (no smoothing, so it reacts at once)."""
    ws, op, sg = S["win"], S["open"], sigma_per_sec()
    if ws is None or op is None or sg is None:
        return None
    tau, end = ws + WINDOW - now, ws + WINDOW
    if tau >= 60:
        exp_final, var = px, sg ** 2 * (tau - 40)
    else:
        bs = S.get("basis", 0.0) if S["us"] else 0.0
        known = [x[1] + bs for x in list(prices) if x[0] >= end - 60]
        r = max(tau, 0) / 60.0
        exp_final = ((1 - r) * statistics.mean(known) + r * px) if known else px
        var = (r ** 2) * sg ** 2 * max(tau, 1) / 3.0
    return min(0.97, max(0.03, ncdf((exp_final - op) / math.sqrt(max(var, sg ** 2)))))


def mid_at(t0):
    best = None
    for tt, m in S.get("mhist", []):
        if tt <= t0:
            best = m
        else:
            break
    return best


def sigma15(now):
    """15M AI's 1-minute volatility in dollars: std of 15-second price moves over the last 10 minutes x2, floored at 2 bps."""
    pts = [p for t, p in list(prices) if now - t <= 600]
    if len(pts) < 300:
        return None
    s15 = pts[::15]
    if len(s15) < 6:
        return None
    sd = statistics.pstdev([b - a for a, b in zip(s15, s15[1:])]) * 2
    return max(sd, C15_SIG_FLOOR_BPS * pts[-1] / 1e4)


def prob15(side, now, px, op, tau):
    """15M AI's chance that `side` wins: the gap to the price to beat over (1-minute volatility x sqrt(minutes left))."""
    s1 = sigma15(now)
    if s1 is None or px is None or op is None or tau is None:
        return None
    z = (px - op) / (s1 * math.sqrt(max(tau, 1) / 60.0))
    pu = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    return pu if side == "UP" else 1 - pu


def check15(side, now, px, op):
    """The 15M AI checks for one side: its 4 signals (cushion, 9/21 EMA trend on 15-second bars, order book, momentum) and safety gates."""
    s1m = sigma15(now)
    pts = [(t, p) for t, p in list(prices) if now - t <= 960]
    if s1m is None or px is None or op is None or len(pts) < 300:
        return {"data": False, "n": 0, "sig": {}, "gates": {}, "gates_ok": False}
    sgn = 1 if side == "UP" else -1
    bs = S.get("basis", 0.0) if S["us"] else 0.0
    bars, cur = [], None
    for t, p in pts:
        b = int(t // 15)
        if b != cur:
            bars.append(p + bs)
            cur = b
        else:
            bars[-1] = p + bs

    def ema(v, n):
        k, e = 2.0 / (n + 1), v[0]
        for x in v[1:]:
            e = x * k + e * (1 - k)
        return e
    ed = ema(bars, 9) - ema(bars, 21) if len(bars) >= 21 else 0.0
    m60 = [p for t, p in pts if now - t <= 61]
    mv60 = m60[-1] - m60[0] if len(m60) >= 2 else 0.0
    bk, imb = S.get("book"), None
    if bk and bk.get("imb") is not None and now - bk.get("t", 0) < 10:
        imb = (2 * bk["imb"] - 1) * sgn
    sig = {"cushion": sgn * (px - op) >= C15_CUSHION, "trend": sgn * ed > 0,
           "book": imb is not None and imb >= C15_BOOK_MIN, "momentum": sgn * mv60 > -C15_REVERSAL * s1m}
    l5 = [p + bs for t, p in pts if now - t <= 300]
    s5 = l5[::5]
    crosses = sum(1 for a, b in zip(s5, s5[1:]) if (a - op) * (b - op) < 0)
    s15 = l5[::15]
    jump = max((abs(b - a) for a, b in zip(s15, s15[1:])), default=0) / (s1m / 2)
    sbps = s1m / px * 1e4
    gates = {"crosses": crosses <= C15_MAX_CROSSES, "jump": jump <= C15_MAX_JUMP, "vol": sbps <= C15_MAX_SIG_BPS}
    return {"data": True, "n": sum(sig.values()), "sig": sig, "gates": gates, "gates_ok": all(gates.values()),
            "crosses": crosses, "jump": round(jump, 2), "vol_bps": round(sbps, 2), "ema": round(ed, 2), "imb": None if imb is None else round(imb, 3)}


def lag_step(now):
    """Spot breaks a micro-level (its 15-second high or low, or the price to beat) and the market's odds haven't caught up."""
    ws, op = S["win"], S["open"]
    raw = spot_now(now)
    if raw is None or ws is None:
        return
    bs = S.get("basis", 0.0) if S["us"] else 0.0
    px = raw + bs
    FT.append((now, px))
    a = LAG["active"]
    up, mkt_ok = dict(S["up"]), now - S.get("mkt_t", 0) <= 1.5
    if a:   # follow an open lag signal to its end
        side_bid = (up.get("bid") if a["side"] == "UP" else (1 - up["ask"] if up.get("ask") else None)) if mkt_ok else None
        if side_bid is not None:
            a["best_bid"] = max(a["best_bid"], side_bid)
            if now - a["t"] >= 10 and a["bid10"] is None:
                a["bid10"] = side_bid
        side_ask = (up.get("ask") if a["side"] == "UP" else (1 - up["bid"] if up.get("bid") else None)) if mkt_ok else None
        a["ask_now"] = side_ask
        out = None
        # Scalps are now short holds (Dec 19): held to the window's end they won ~78% at about +20¢ a share, and the price was
        # still within a cent 10 s after the signal, so there's time to get in. Out at the sell target, or at the window's end.
        if side_bid is not None and side_bid >= a["target"]:
            out = "target hit"
        elif a.get("risky") and now - a["t"] >= FLIP_LIFE and side_bid is not None:
            out = "timed out"   # quick flip didn't fill: sell at the market, don't hold a cheap scalp to the end
        elif a["ws"] != ws or ws + WINDOW - now <= 1:
            out = "held to end"
        elif CHK15 and not a.get("risky") and side_bid is not None and side_bid >= a["ask"] + 0.02 and op is not None:
            # 15M AI rule for 15m scalps: only hold for the big target while the model still backs it; otherwise take the profit
            tl = ws + WINDOW - now
            ps = prob15(a["side"], now, px, op, tl)
            if ps is not None:
                if ps < 0.5 or (tl <= C15_MAX_TAU and (ps < C15_MIN_P or check15(a["side"], now, px, op)["n"] < C15_MIN_SIGNALS)):
                    out = "took profit"
        if out:
            a.update(outcome=out, end_t=now, bid_end=side_bid)
            LAG["n"] += 1
            LAG["hit"] += out == "target hit"
            if out == "target hit":
                won = True
            elif out in ("timed out", "took profit"):
                won = side_bid > a["ask"]
            elif side_bid is not None:
                won = side_bid >= 0.5
            else:   # no market price at the very end: judge by which side of the price to beat the spot finished
                won = op is not None and ((px > op) if a["side"] == "UP" else (px < op))
            LAG["w" if won else "l"] += 1
            new = not os.path.exists(LAG_LOG)
            with open(LAG_LOG, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["window_start", "side", "secs_left", "level", "spot_move", "fair_at_signal", "ask_at_signal", "target", "outcome", "secs_open", "bid_after_10s", "best_bid", "bid_at_end"])
                w.writerow([a["ws"], a["side"], a["tau"], round(a["level"], 2), round(a["move"], 2), round(a["fair"], 3), a["ask"], a["target"], out, round(now - a["t"], 1), a["bid10"], round(a["best_bid"], 3), side_bid])
            LAG["done"], LAG["active"] = a, None
            j = a.get("j") or {}
            if a["ws"] == S["win"]: S.setdefault("jq", []).append(dict(j, event="LAG", vote=a["side"], kind="lag: broke " + a["what"], entry_price=a["ask"],
                                               fair_value=round(a["fair"], 4), confidence=round(a["fair"], 4), target=a["target"],
                                               exit_reason=out, exit_price=a["target"] if out == "target hit" else side_bid))
        return
    if op is None or not mkt_ok or not up.get("ask") or not up.get("bid") or now - LAG["last_t"] < LAG_COOLDOWN:
        return
    tau = ws + WINDOW - now
    sg = sigma_per_sec()
    if tau < 20 or now - ws < 20 or sg is None:
        return
    old = [p for tt, p in FT if now - 15 <= tt <= now - 2]
    pre = [p for tt, p in FT if now - 3 <= tt <= now - 2]
    if len(old) < 25 or not pre:
        return
    hi, lo, m = max(old), min(old), max(1.0, 0.25 * sg * math.sqrt(2))
    p0 = pre[-1]
    brk = None
    if p0 < op <= px and px - p0 >= m:
        brk = ("UP", op, "the price to beat")
    elif p0 > op >= px and p0 - px >= m:
        brk = ("DOWN", op, "the price to beat")
    elif px > hi + m:
        brk = ("UP", hi, "its 15-second high")
    elif px < lo - m:
        brk = ("DOWN", lo, "its 15-second low")
    if not brk:
        return
    side, level, what = brk
    f_now, f_before, mid_before, mid_now = fair_up(px, now), fair_up(p0, now), mid_at(now - 2.5), (up["ask"] + up["bid"]) / 2
    if f_now is None or f_before is None or mid_before is None:
        return
    vol = vol1m()
    if ((side == "UP" and not up_gate(now)["ok"]) or not aligned(side, structure(now))[0] or not decay(side, px, op, tau)[0]
            or (vol and vol["chop"]) or evaluate_market_skip(side, f_now if side == "UP" else 1 - f_now, tau, px, op, now)[0] or not costs(side, f_now if side == "UP" else 1 - f_now, up, US_FEE_RATE if S["us"] else FEE_RATE)["ok"]):
        return
    sgn = 1 if side == "UP" else -1
    fair_move, mkt_move = sgn * (f_now - f_before), sgn * (mid_now - mid_before)
    if fair_move < LAG_FAIR_MOVE or mkt_move > LAG_CATCHUP * fair_move:
        return
    fair = f_now if side == "UP" else 1 - f_now
    ask = up["ask"] if side == "UP" else 1 - up["bid"]
    rate = US_FEE_RATE if S["us"] else FEE_RATE
    shrunk = 0.5 + SHRINK * (fair - 0.5)
    if not (0.05 <= ask <= 0.92) or shrunk - ask - rate * ask * (1 - ask) < LAG_EDGE:
        return
    risky = ask < 0.45
    target = round(ask + FLIP_GAIN, 2) if risky else round(min(0.95, max(ask + 0.05, ask + TARGET_SHARE * (1 - ask))), 2)   # flips: small quick target; others: the same sell target as calls
    try:
        jj = jsnap(compute(now), now)
    except Exception:
        jj = {}
    LAG["active"] = {"j": jj, "ws": ws, "side": side, "t": now, "tau": round(tau), "level": level, "what": what, "move": px - p0, "fair": fair,
                     "ask": round(ask, 3), "pay_up_to": round(ask + 0.02, 2), "target": target, "risky": risky, "ask_now": ask,
                     "mkt_move": mkt_move, "fair_move": fair_move, "best_bid": 0.0, "bid10": None}   # under 45¢ won only about half the time: tagged riskier
    LAG["last_t"] = now


def lag_view(now):
    a, d = LAG["active"], LAG.get("done")
    n = LAG["w"] + LAG["l"]
    st = {"n": LAG["n"], "hit": LAG["hit"], "w": LAG["w"], "l": LAG["l"], "pct": (100.0 * LAG["w"] / n) if n else None}
    if LAG_PRACTICE:   # practice: the record only, no live scalp for the page or HLP Orders to act on
        return dict(st, practice=True)
    if a:
        an = a.get("ask_now")
        return dict(st, live=True, side=a["side"], age=round(now - a["t"]), flip_left=max(0, round(FLIP_LIFE - (now - a["t"]))) if a.get("risky") else None, what=a["what"], risky=a.get("risky", False),
                    buy=an is not None and an <= a["pay_up_to"] + 1e-9, ask_now=an,
                    level=a["level"], move=a["move"], fair=a["fair"], ask=a["ask"], pay=a["pay_up_to"], target=a["target"],
                    mkt_move=a["mkt_move"], fair_move=a["fair_move"])
    if d and now - d["end_t"] < 20:
        if d["outcome"] == "took profit":   # HLP Orders sells on "target hit"; the page shows it as an early profit-take
            return dict(st, live=False, side=d["side"], outcome="target hit", early=True, target=d.get("bid_end") or d["target"], big_target=d["target"],
                        end_t=d["end_t"], risky=False, bid_end=d.get("bid_end"))
        return dict(st, live=False, side=d["side"], outcome=d["outcome"], target=d["target"], end_t=d["end_t"], risky=d.get("risky", False), bid_end=d.get("bid_end"))
    return st


def lag_loop():
    if GOLD:   # quick scalps are built on BTC's exchange feeds; none for gold
        return
    while True:
        try:
            lag_step(time.time())
        except Exception as e:
            S["dbg"]["lag_err"] = str(e)
        time.sleep(0.2)


STRUCT = {"t": 0, "m1": [], "m5": [], "err": None}   # closed Coinbase candles: (start time, open, high, low, close)
FVG_LOOKBACK = 5     # a 1-minute gap or break counts if it formed in the last this-many closed 1-minute candles


def cb_candles(gran):
    if OANDA_GOLD:
        return oanda_candles(gran)
    d = get_json("https://api.exchange.coinbase.com/products/%s/candles?granularity=%d" % ("PAXG-USD" if GOLD else "BTC-USD", gran))
    now = time.time()
    rows = sorted(d, key=lambda r: r[0])   # Coinbase sends [time, low, high, open, close, volume], newest first
    return [(r[0], float(r[3]), float(r[2]), float(r[1]), float(r[4])) for r in rows if r[0] + gran <= now]


def struct_loop():
    while True:
        try:
            STRUCT.update(m1=cb_candles(60)[-300:], m5=cb_candles(300)[-30:], t=time.time(), err=None)
        except Exception as e:
            STRUCT["err"] = str(e)
        time.sleep(15)


def structure(now):
    """5-minute trend, plus the latest 1-minute Fair Value Gap and break of structure, from Coinbase candles."""
    m1, m5 = STRUCT["m1"], STRUCT["m5"]
    if now - STRUCT["t"] > 90 or len(m1) < 12 or len(m5) < 8:
        return None
    cl = [c[4] for c in m5]
    k, e, ems = 2 / 7.0, cl[0], []
    for v in cl:   # 6-candle EMA of 5-minute closes (about 30 minutes)
        e = v * k + e * (1 - k)
        ems.append(e)
    slope = ems[-1] - ems[-2]
    trend = "UP" if slope > 0 and cl[-1] >= ems[-1] else "DOWN" if slope < 0 and cl[-1] <= ems[-1] else "FLAT"
    n = len(m1)
    fvg = None
    for i in range(n - 1, max(1, n - 1 - FVG_LOOKBACK), -1):   # newest first
        a, c = m1[i - 2], m1[i]
        if a[2] < c[3] and not any(x[3] <= a[2] for x in m1[i + 1:]):     # bullish: gap between candle 1's high and candle 3's low, still open
            fvg = {"dir": "UP", "lo": a[2], "hi": c[3], "ago": n - 1 - i}
            break
        if a[3] > c[2] and not any(x[2] >= a[3] for x in m1[i + 1:]):     # bearish: gap between candle 1's low and candle 3's high
            fvg = {"dir": "DOWN", "lo": c[2], "hi": a[3], "ago": n - 1 - i}
            break
    hs, ls = [x[2] for x in m1], [x[3] for x in m1]
    piv_h = [i for i in range(2, n - 2) if hs[i] > max(hs[i - 2], hs[i - 1], hs[i + 1], hs[i + 2])]
    piv_l = [i for i in range(2, n - 2) if ls[i] < min(ls[i - 2], ls[i - 1], ls[i + 1], ls[i + 2])]
    bos = None
    for j in range(n - 1, max(0, n - 1 - FVG_LOOKBACK), -1):
        ph = [i for i in piv_h if i + 2 < j]
        pl = [i for i in piv_l if i + 2 < j]
        if ph and m1[j][4] > hs[ph[-1]] >= m1[j - 1][4]:
            bos = {"dir": "UP", "level": hs[ph[-1]], "ago": n - 1 - j}
            break
        if pl and m1[j][4] < ls[pl[-1]] <= m1[j - 1][4]:
            bos = {"dir": "DOWN", "level": ls[pl[-1]], "ago": n - 1 - j}
            break
    return {"trend": trend, "ema": round(ems[-1], 2), "fvg": fvg, "bos": bos}


TARGET_SHARE = 0.6        # sell target: entry price plus this share of the distance to $1 (64¢ in -> 86¢ out), capped at 95¢
EXIT_TAU = 90 if MINUTES == 5 else 180   # sell whatever the price once this many seconds remain
STOP_ATR = 1.0            # hard stop: BTC this many 1-minute ATRs against the entry's spot price
RIDE15 = MINUTES == 15    # 15-minute markets: no hard stop, and cancel only on a firm change of mind. On Dec 18 all 4 hard stops
NO_CANCEL5 = MINUTES == 5 or (MINUTES == 15 and not GOLD)   # 15m BTC too from v146 (its with-the-market rule was tested holding to the target or the end). 5-minute calls: keep the sell target and hard stop, no model cancel. Dec 19 overnight: 5 of 7 cancelled
                            # calls went on to win; cancels saved $0.71 but cost $3.17 (-$0.39 a share with cancels, about +$1.80 without)
RIDE_CANCEL = 0.35        # and most cancels got out of 15m calls that went on to win (made +$0.64 a share vs +$3.29 held to the end)
LATE_CUTOFF = 120 if MINUTES == 5 else 180   # seconds: inside this, no new entries...
LATE_ATR_MULT = 2.0                          # ...unless spot is past the strike by more than this many 1-minute ATRs
ATR_LEN = 14


def atr1m():
    """Average True Range of the last 14 closed 1-minute Coinbase candles, in dollars."""
    m1 = STRUCT["m1"]
    if time.time() - STRUCT["t"] > 90 or len(m1) < ATR_LEN + 1:
        return None
    trs = [max(c[2] - c[3], abs(c[2] - p[4]), abs(c[3] - p[4])) for p, c in zip(m1[-ATR_LEN - 1:-1], m1[-ATR_LEN:])]
    return sum(trs) / len(trs)


def decay(side, px, op, tau):
    """Time-decay filter for new entries. Returns (allowed, details)."""
    atr = atr1m()
    d = {"late": tau < LATE_CUTOFF, "cutoff": LATE_CUTOFF, "atr": round(atr, 2) if atr else None,
         "need": round(LATE_ATR_MULT * atr, 2) if atr else None, "dist": None}
    if px is not None and op is not None:
        d["dist"] = round((px - op) if side == "UP" else (op - px), 2)
    if not d["late"]:
        return True, d
    ok = bool(atr and d["dist"] is not None and d["dist"] > LATE_ATR_MULT * atr)
    return ok, d


CHOP_ATR_PCT = 0.012 if GOLD else 0.03    # chop if the 1-minute ATR is below this % of price (BTC: about $13 at $44,000; gold moves about 2.5x less)...
CHOP_BBW_PCT = 0.05 if GOLD else 0.12     # ...or the 1-minute Bollinger Band width (20 candles, 2 SD each side) is below this % of price
COST_SHARE = 0.40      # reject an entry if the taker fee eats more than this share of the edge (the spread has its own 3-cent limit)


def vol1m():
    """1-minute volatility from Coinbase candles: ATR and Bollinger Band width, both as % of price."""
    m1, atr = STRUCT["m1"], atr1m()
    if atr is None or len(m1) < 20:
        return None
    cl = [c[4] for c in m1[-20:]]
    mu = statistics.mean(cl)
    bbw = 4 * statistics.pstdev(cl) / mu * 100
    atrp = atr / cl[-1] * 100
    return {"atr": round(atr, 2), "atr_pct": round(atrp, 4), "bbw_pct": round(bbw, 4), "atr_min": round(CHOP_ATR_PCT / 100 * cl[-1], 2),
            "chop": atrp < CHOP_ATR_PCT or bbw < CHOP_BBW_PCT, "low": "atr" if atrp < CHOP_ATR_PCT else "bbw" if bbw < CHOP_BBW_PCT else None}


def costs(side, p, up, rate):
    """Spread and taker fee against the expected edge (cautious chance minus the price), for buying `side`."""
    if not up.get("ask") or not up.get("bid"):
        return {"ok": False, "why": "no two-sided market to measure the spread"}
    ask = up["ask"] if side == "UP" else 1 - up["bid"]
    spread = up["ask"] - up["bid"]
    fee = rate * ask * (1 - ask)
    edge = 0.5 + SHRINK * (p - 0.5) - ask
    d = {"ask": round(ask, 3), "spread": round(spread, 4), "fee": round(fee, 4), "edge": round(edge, 4)}
    if edge <= 0:
        return dict(d, ok=False, why="no edge at %d¢" % round(ask * 100))
    if fee > COST_SHARE * edge:
        return dict(d, ok=False, why="the %.1f¢ fee is %d%% of the %.1f¢ edge (max %d%%)" % (fee * 100, round(100 * fee / edge), edge * 100, round(COST_SHARE * 100)))
    return dict(d, ok=True, why="")


SKIP_MAX_SPREAD = 0.03      # 1. skip if the contract's bid-ask spread is wider than 3 cents...
BET_SHARES = float(_arg("--bet", 50))   # ...or fewer than this many shares sit within DEPTH_BAND of the mid on your side (--bet N)
DEPTH_BAND = 0.03
FLAT_RANGE_PCT = 0.015 if GOLD else 0.04        # 2. skip if BTC's 3-minute high-low range is under 0.04% of price (about $18 at $44,000)...
CHOP_CROSSES = 4             # ...or BTC crossed the strike this many times in 3 minutes
SKIP_PRICE_HI, SKIP_PRICE_LO = 0.85, 0.15   # 3. skip if the share price is above 85¢ or below 15¢ (plus the time cutoff)...
SKIP_PRICE_HI_SURE = 0.90                   # ...but a call the model is 95%+ sure of may cost up to 90¢
SKIP_MIN_EDGE = 0.05         # 4. skip if the model's chance beats the price by under 5 percentage points
MAX_LATENCY_MS = 200         # 5. skip if the spot WebSocket feed is lagging over 200 ms...
LOSS_STREAK = 3              # ...or after 3 losses in a row, for LOSS_PAUSE seconds
LOSS_PAUSE = 1800
SKIP_LOG = os.path.join(HERE, "skips%s.csv" % _SFX)
SKIPS = {"last": None, "log": deque(maxlen=50), "n": 0}


def loss_streak():
    n = 0
    for x in reversed(REC):
        if x:
            break
        n += 1
    return n


LATH = deque(maxlen=600)   # recent feed-delay readings, to tell a real spike from a PC clock that's a bit off


def evaluate_market_skip(side, sure, tau, px, op, now, min_tau=None):
    """Pre-trade validation. Returns (True, reason) to skip this market right now, or (False, "") to allow a call.
    This script never places orders: a skip means it won't recommend one."""
    up = dict(S["up"])
    mt = maintenance(now)
    if mt.get("down"):
        return True, "Polymarket US is down: %s" % mt["title"]
    # 1. spread and depth
    if not up.get("ask") or not up.get("bid"):
        return True, "no two-sided Polymarket quote"
    spread = up["ask"] - up["bid"]
    if spread > SKIP_MAX_SPREAD + 1e-9:
        return True, "spread %.1f¢ is wider than %d¢" % (spread * 100, round(SKIP_MAX_SPREAD * 100))
    bk = S.get("book")
    if not bk or now - bk["t"] > 6:   # Polymarket's book page often doesn't answer: skip the share check rather than block (blocked 65 value chances on Dec 18)
        bk = {"all_offers": [], "all_bids": []}
    mid = (up["ask"] + up["bid"]) / 2
    depth = (sum(q for p, q in bk["all_offers"] if p <= mid + DEPTH_BAND) if side == "UP"
             else sum(q for p, q in bk["all_bids"] if p >= mid - DEPTH_BAND))
    bo = bk["all_offers"][0][0] if bk["all_offers"] else None
    bb = bk["all_bids"][0][0] if bk["all_bids"] else None
    book_ok = bo is not None and bb is not None and abs(bo - up["ask"]) <= 0.015 and abs(bb - up["bid"]) <= 0.015
    S["dbg"]["book_vs_quote"] = {"book_best_offer": bo, "book_best_bid": bb, "quote_ask": up["ask"], "quote_bid": up["bid"], "agrees": book_ok}
    if book_ok and depth < BET_SHARES:   # a book that disagrees with the live quote can't be trusted for depth (last night it read 0 shares almost always)
        return True, "only %d shares within %d¢ of the mid, under your %d-share bet" % (depth, round(DEPTH_BAND * 100), BET_SHARES)
    # 2. flat or chopping spot
    bs = S.get("basis", 0.0) if S["us"] else 0.0
    pts = [p + bs for tt, p in list(prices)[-200:] if now - tt <= 180]
    if len(pts) < 60:
        return True, "under 1 minute of spot history"
    rng_ = max(pts) - min(pts)
    if rng_ < FLAT_RANGE_PCT / 100 * pts[-1]:
        return True, "spot too flat: 3-minute range $%.0f is under %.2f%% ($%.0f)" % (rng_, FLAT_RANGE_PCT, FLAT_RANGE_PCT / 100 * pts[-1])
    if op is not None:
        sides_ = [p >= op for p in pts]
        crosses = sum(1 for a, b in zip(sides_, sides_[1:]) if a != b)
        if crosses >= CHOP_CROSSES:
            return True, "spot chopping: crossed the strike %d times in 3 minutes" % crosses
    # 3. time and price band
    cut = LATE_CUTOFF if min_tau is None else min_tau   # value entries use their own, shorter cutoff
    if tau < cut:
        return True, "under %s left (cutoff %s)" % (mmss_s(tau), mmss_s(cut))
    ask = up["ask"] if side == "UP" else 1 - up["bid"]
    hi = SKIP_PRICE_HI_SURE if sure >= CERTAIN else SKIP_PRICE_HI
    if ask > hi or ask < SKIP_PRICE_LO:
        return True, "%s costs %d¢, outside %d-%d¢" % (side, round(ask * 100), round(SKIP_PRICE_LO * 100), round(hi * 100))
    # 4. edge
    edge = sure - ask
    if edge < SKIP_MIN_EDGE:
        return True, "edge %.1f points (model %d%% vs %d¢) is under %d" % (edge * 100, round(sure * 100), round(ask * 100), round(SKIP_MIN_EDGE * 100))
    # 5. feed latency and losing streak
    lat = ws_latency(now)
    if lat is not None:
        LATH.append(lat)
        base = statistics.median(LATH) if len(LATH) >= 30 else lat
        if lat - base > MAX_LATENCY_MS:
            return True, "spot feed latency %d ms is %d ms over its usual %d ms" % (lat, lat - base, base)
    if S.get("loss_pause_until", 0) > now:
        return True, "%d losses in a row: paused until %s" % (loss_streak(), time.strftime("%H:%M", time.localtime(S["loss_pause_until"])))
    return False, ""


def note_skip(skip, reason, now):
    """Log the skip reason when it changes (not every second): console, page and skips.csv."""
    cats = ("Polymarket US is down", "no two-sided", "spread", "order book", "only", "under 1 minute of spot", "spot too flat", "spot chopping", "under ",
            "UP costs", "DOWN costs", "edge", "spot WebSocket", "spot feed latency", "losses in a row")
    key = next((k for k in cats if k in reason), reason[:20]) if skip else "OK"   # one log line per kind of reason, not per number
    if key == SKIPS["last"]:
        return
    SKIPS["last"] = key
    SKIPS["n"] += 1
    line = "%s %2dm %s %s" % (time.strftime("%H:%M:%S", time.localtime(now)), MINUTES, "SKIP" if skip else "OK  ", reason if skip else "all pre-trade checks pass")
    SKIPS["log"].append([SKIPS["n"], line])
    try:
        new = not os.path.exists(SKIP_LOG)
        with open(SKIP_LOG, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_local", "market", "skip", "reason"])
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "%dm" % MINUTES, int(skip), reason])
    except Exception:
        pass


def aligned(side, st):
    """A vote needs the 5-minute trend on its side and a 1-minute FVG or structure break pointing the same way."""
    if st is None:
        return False, "the 1-minute and 5-minute candles haven't loaded"
    if st["trend"] != side:
        return False, "the 5-minute trend is %s" % ("flat" if st["trend"] == "FLAT" else st["trend"].lower())
    if (st["fvg"] or {}).get("dir") == side or (st["bos"] or {}).get("dir") == side:
        return True, ""
    return False, "no 1-minute %s fair value gap or structure break in the last %d minutes" % ("bullish" if side == "UP" else "bearish", FVG_LOOKBACK)


def mmss_s(s):
    s = int(s)
    return "%d:%02d" % (s // 60, s % 60)


def ncdf(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def max_price(p, rate=FEE_RATE):
    """Highest buy price that still leaves MIN_EDGE profit per share after the fee."""
    a = 0.95
    while a >= 0.05:
        if p - a - rate * a * (1 - a) >= MIN_EDGE:
            return round(a, 3)
        a -= 0.005
    return None


def sigma_per_sec():
    if GOLD:   # gold's 1-second price mixes two exchanges' PAX Gold quotes and looks far jumpier than gold is: use the 1-minute ATR
        a = atr1m()
        if a:
            return max(0.01, a / 1.6 / math.sqrt(60))   # a minute's typical range is about 1.6 standard deviations
    allp = [x[1] for x in list(prices)[-600:]]
    p = allp[-180:]
    if len(p) < 20:
        return None
    sd = lambda q: statistics.pstdev([b - a for a, b in zip(q, q[1:])])
    # a quiet last few minutes must not make the model overconfident, so lean on the longer history too
    return max(0.01 if GOLD else 1.0, sd(p), 0.85 * sd(allp) if len(allp) >= 120 else 0)


def steady_secs(side, now, thr=None):
    """How long the model has stayed at least CERTAIN on this side, looking back from now."""
    start, prev = None, now
    for t, p in reversed(list(S["phist"])):
        ps = p if side == "UP" else 1 - p
        if ps < (CERTAIN if thr is None else thr) or prev - t > 3:
            break
        start, prev = t, t
    return 0 if start is None else now - start


def _compute(now):
    with lock:
        ws, op, px = S["win"], S["open"], S["last_price"]
        bs = S.get("basis", 0.0) if S["us"] else 0.0
        if px is not None:
            px += bs   # shift our exchange prices onto the index Polymarket settles on
        up, dn = dict(S["up"]), dict(S["down"])
    tau = ws + WINDOW - now if ws else 0
    pr = pressure(now)
    if pr:
        pr["score"] = S["pr_s"] if S.get("pr_s") is not None else pr["raw"]
    ug = up_gate(now)
    stc = structure(now)
    mt = maintenance(now)
    out = {"maint": mt, "skiplog": list(SKIPS["log"])[-20:], "last_result": S.get("last_result"), "structure": stc, "up_gate": ug, "lag": lag_view(now), "pressure": pr, "lead": lead(now), "basis": S.get("basis", 0.0), "basis_n": S.get("basis_n", 0), "flow": flow(now), "feed": S.get("feed", "polling"), "record": record(), "minutes": MINUTES, "wl": WINDOW, "tau": max(0, round(tau)), "price": px, "open": op, "src": S["src"], "us": S["us"], "status": "ok"}
    out["version"] = VERSION
    out["gh"] = {"state": GH["state"], "remote": GH["remote"], "pending": GH["pending"]} if not IS_CHILD else None
    out["asset"] = ASSET
    out["gold_src"] = ("oanda" if OANDA_GOLD else "paxg") if GOLD else None
    if OANDA_GOLD and op is not None:   # OANDA candles are drawn as they are, so the line goes at the price to beat in OANDA's terms
        out["ptb_line"] = round(op - (S.get("basis", 0.0) if S["us"] else 0.0), 2)
    sg = sigma_per_sec()
    shut = gold_closed(now) if GOLD else None
    if shut:
        out["status"] = shut
        out["closed"] = True
    elif px is None:
        out["status"] = "Waiting for BTC price feed..."
    elif op is None:
        out["status"] = "Waiting for Polymarket to publish this window's price to beat (usually within seconds)..."
    elif sg is None:
        out["status"] = "Measuring volatility (about 20 seconds)..."
    else:
        # Polymarket settles on a 60-second average (TWAP) of the Chainlink price at window
        # end, so we estimate that average rather than the last single price.
        end = ws + WINDOW
        r_, km_ = 1.0, 0.0
        if GOLD:   # gold settles on Chainlink's single spot value at the final second, not an average
            exp_final, var = px, sg ** 2 * max(tau, 1)
        elif tau >= 60:
            exp_final, var = px, sg ** 2 * (tau - 40)
        else:
            known = [x[1] + bs for x in prices if x[0] >= end - 60]
            r = max(tau, 0) / 60.0
            r_, km_ = max(r, 0.02), (statistics.mean(known) if known else px)
            exp_final = ((1 - r) * statistics.mean(known) + r * px) if known else px
            var = (r ** 2) * sg ** 2 * max(tau, 1) / 3.0
        z = (exp_final - op) / math.sqrt(max(var, sg ** 2))
        # capped at 3%-97%: a bell-curve model is overconfident, BTC has sudden jumps
        p_up = min(0.97, max(0.03, ncdf(z)))
        out["p_raw"] = p_up
        if S.get("ps_ws") == ws and S.get("p_s") is not None:
            p_up = S["p_s"]   # smoothed over a few seconds so one jumpy tick can't flip the call
        den = math.sqrt(max(var, sg ** 2))
        out.update(p_up=p_up, sigma=sg)
        sides = {}
        rate = US_FEE_RATE if S["us"] else FEE_RATE
        for name, p, book in (("UP", p_up, up), ("DOWN", 1 - p_up, dn)):
            a = book.get("ask")
            if a:
                ev = p - a - rate * a * (1 - a)
                sides[name] = {"p": p, "ask": a, "ev": ev, "target": min(0.95, round(a + 0.5 * (1 - a), 2)), "maxp": max_price(p, rate)}
            else:
                sides[name] = {"p": p, "ask": None, "ev": None, "target": None, "maxp": max_price(p, rate)}
        out["sides"] = sides
        side = "UP" if p_up >= 0.5 else "DOWN"
        sd, sure = sides[side], max(p_up, 1 - p_up)
        ask = sd["ask"]
        cents = lambda x: "-" if x is None else "%d¢" % round(x * 100)
        ceiling = max_price(0.5 + SHRINK * (sure - 0.5), rate)   # most worth paying, using a cautious probability
        if (RULE5 or RULE15) and ask is not None:
            # with-the-market rules buy at the market's price: the model's own "worth" no longer caps it (that cap blocked 15 of 17
            # rule calls on Dec 23). Pay up to 2¢ over the ask at the call, never above the rule's top price.
            ceiling = min(R5_HI if RULE5 else R15_HI, ask + 0.02)
        gates = []
        if GOLD and not GOLD_CALLS:
            gates.append("Gold calls are paused while the gold model is checked. It still shows its lean and logs every window.")
        if S["src"] in ("estimate", "pending"):
            gates.append("Waiting for the official price to beat.")
        if now - S.get("px_t", 0) > 5:
            gates.append("BTC price feed is stale.")
        if S.get("nsrc", 0) < (1 if OANDA_GOLD else 2):
            gates.append("Only one BTC price source is reachable.")
        if S.get("spread", 0) > SPREAD_LIMIT:
            gates.append("BTC price sources disagree by $%d." % S["spread"])
        if ask is None:
            gates.append("Waiting for market prices (Polymarket US may not have opened this window yet)." if S["us"] else "No market price to compare against.")
        elif not (0.05 <= ask <= 0.95):
            gates.append("Market price %d¢ is outside the 5-95¢ range worth trading." % round(ask * 100))
        bk = S.get("book")
        room = None
        if bk and now - bk["t"] < 6 and ceiling:
            room = round(sum(q for p, q in bk["all_offers"] if p <= ceiling) if side == "UP" else sum(q for p, q in bk["all_bids"] if p >= 1 - ceiling))
            if room < MIN_ROOM:
                gates.append("Only %d shares are for sale under your %d¢ limit, too thin to trust." % (room, round(ceiling * 100)))
        out["room"] = room
        out["book"] = ({k: bk[k] for k in ("bids", "offers", "mid", "bq", "oq", "imb")} if bk and now - bk["t"] < 6 else None)
        steady = steady_secs(side, now)
        out.update(lean=side, sure=sure, ceiling=ceiling, steady=round(steady), cancel_at=CANCEL, note="", why="")
        out["cand_ok"] = bool(not gates and sure >= CERTAIN and steady >= STEADY_SECS and tau >= CALL_MIN_TAU
                              and ceiling is not None and ask <= ceiling)
        out["maybe"] = bool(not gates and (sure >= 0.80 or (sure >= EARLY_MIN_P and ask is not None and EARLY_LO <= ask <= EARLY_HI)))
        prs = (pr["score"] if side == "UP" else -pr["score"]) if pr else None   # pressure in favour of the leaning side
        out["pr_side"] = prs
        pr_block = prs is not None and prs <= PR_AGAINST
        up_block = side == "UP" and not ug["ok"]
        st_ok, st_why = aligned(side, stc)
        st_block = not st_ok
        td_ok, tdd = decay(side, px, op, tau)
        out["decay"] = tdd
        td_block = not td_ok
        vol = vol1m()
        out["vol"] = vol
        chop = bool(vol and vol["chop"])
        cst = costs(side, sure, up, rate)
        out["costs"] = cst
        cost_block = not cst["ok"]
        sk, sk_why = evaluate_market_skip(side, sure, tau, px, op, now)
        skv = sk
        if sk and "left (cutoff" in sk_why:   # the 2-minute cutoff is for chasing calls; value entries may come in down to VALUE_MIN_TAU
            skv = evaluate_market_skip(side, sure, tau, px, op, now, min_tau=VALUE_MIN_TAU)[0]
        out["skip"] = {"skip": sk, "reason": sk_why}
        if pr_block or up_block or st_block or td_block or chop or cost_block or sk:
            out["cand_ok"] = False
        kind = "sure" if out["cand_ok"] else None
        vk = (ws, side)
        pc_ = calib(sure)
        try:   # measure "how far past the price to beat" with the larger of the model's volatility and the 1-minute ATR
            sgz = max(sg or 0, (atr1m() or 0) / 1.6 / math.sqrt(60))   # the model's own figure ran low and let close calls through (Dec 19)
        except Exception:
            sgz = sg
        zr = (px - op) / (sgz * math.sqrt(max(tau, 1))) if sgz and px is not None and op is not None else 0
        zr = zr if side == "UP" else -zr
        out["value_z"] = round(zr, 2)
        base_ok = (not gates and ask is not None and VALUE_LO <= ask <= VALUE_HI and not chop and not cost_block and not skv
                   and not (VALUE_PR_MIN is not None and prs is not None and prs <= VALUE_PR_MIN))
        c15_ok = True
        if RULE15:
            b5 = ((ug or {}).get("book5") or {}).get("ratio")
            r15 = {"trend": (stc or {}).get("trend") == side,
                   "book": b5 is not None and (b5 > 1 if side == "UP" else b5 < 1),
                   "time": R15_MIN_TAU <= tau <= R15_MAX_TAU, "price": ask is not None and R15_LO <= ask <= R15_HI}
            c15_ok = all(r15.values())
            out["rule15"] = dict(r15, ok=c15_ok, book=b5)
            vok = not gates and c15_ok
        elif CHK15:
            # 15M AI decides 15m calls with its own chance and its own safety gates (HLP's older checks, like the 3:00 cutoff, don't apply)
            p15 = prob15(side, now, px, op, tau)
            ck = check15(side, now, px, op)
            c15_ok = bool(ck["data"] and p15 is not None and C15_MIN_TAU <= tau <= C15_MAX_TAU and p15 >= C15_MIN_P and ck["n"] >= C15_MIN_SIGNALS and ck["gates_ok"])
            out["chk15"] = dict(ck, ok=c15_ok, p=None if p15 is None else round(p15, 3), tau_ok=C15_MIN_TAU <= tau <= C15_MAX_TAU)
            vok = (not gates and ask is not None and VALUE_LO <= ask <= VALUE_HI and c15_ok
                   and not (VALUE_PR_MIN is not None and prs is not None and prs <= VALUE_PR_MIN)
                   and p15 - ask - rate * ask * (1 - ask) >= C15_EDGE)
        elif RULE5:
            atr = (vol or {}).get("atr")
            gap_atr = abs(px - op) / atr if atr and px is not None and op is not None else None
            r5 = {"trend": (stc or {}).get("trend") == side, "gap": gap_atr is not None and gap_atr >= R5_GAP_ATR,
                  "time": R5_MIN_TAU <= tau <= R5_MAX_TAU, "price": ask is not None and R5_LO <= ask <= R5_HI}
            c15_ok = all(r5.values())
            out["rule5"] = dict(r5, ok=c15_ok, gap_atr=None if gap_atr is None else round(gap_atr, 2))
            vok = not gates and c15_ok
        else:
            vok = base_ok and zr >= VALUE_MIN_Z and tau <= VALUE_MAX_TAU and tau >= VALUE_MIN_TAU and pc_ - ask >= VALUE_EDGE
        if vok:
            S.setdefault("vstart", {})
            S["vstart"] = {vk: S["vstart"].get(vk, now)}
        else:
            S["vstart"] = {}
        out["value"] = {"p_cal": round(pc_, 4), "edge": round(pc_ - ask, 4) if ask is not None else None,
                        "steady": round(now - S["vstart"][vk]) if vk in S.get("vstart", {}) else 0}
        if not kind and out["value"]["steady"] >= VALUE_STEADY:
            kind = "value"
        if not kind and not gates and ask is not None and EARLY_LO <= ask <= EARLY_HI and sure >= EARLY_MIN_P and tau >= EARLY_MIN_TAU:
            shrunk = 0.5 + SHRINK * (sure - 0.5)
            if (shrunk - ask - rate * ask * (1 - ask) >= 0.05 and steady_secs(side, now, EARLY_MIN_P) >= EARLY_STEADY
                    and prs is not None and prs >= PR_EARLY and not up_block and not st_block and not td_block and not chop and not cost_block and not sk):
                kind = "early"
        if (CHK15 or RULE5) and kind in ("sure", "early") and not c15_ok:   # 15m: 15M AI rules; 5m: the with-the-market rule
            kind = None
        out["cand_kind"] = kind
        out["cand_ok"] = kind is not None
        call = S["call"] if S["call"] and S["call"]["ws"] == ws else None
        if call:   # a call was made this window: it runs until it exits; no new call this window
            cs = call["side"]
            cp = sides[cs]["p"]
            out["sure"] = cp
            out.update(kind=call.get("kind", "sure"), call_t=call["t"], target_px=call["target"], stop_px=None if RIDE15 else call["stop"],
                       exit_tau=call["exit_tau"], entry=call["ask"])
            st_ = call["status"]
            if st_ != "active":
                xb = call.get("exit_bid")
                res = ("%s (you'd get about %s a share)" % ("Sell now", cents(xb))) if xb else "Sell now"
                notes = {"target": "Target reached: %s's bid hit %s. Take the profit: sell now." % (cs, cents(call["target"])),
                         "time": "Time exit: %s left. Sell now at the bid (about %s) rather than ride the final-minute average." % (mmss_s(call["exit_tau"]), cents(xb)),
                         "stop": "Stop hit: BTC went %s $%s, so the move has reversed. Sell now (about %s)." % ("below" if cs == "UP" else "above", format(round(call["stop"]), ","), cents(xb)),
                         "cancelled": "Call cancelled: the model's chance for %s fell to %d%%. Sell now if you bought (about %s)." % (cs, round(call.get("p_end", cp) * 100), cents(xb))}
                out.update(state="out", exit=st_, verdict="EXIT", side=cs, note=notes.get(st_, res) + " No new call this window.")
            else:
                cask = sides[cs]["ask"]
                cceil = max_price(0.5 + SHRINK * (cp - 0.5), rate)
                if (RULE5 or RULE15) and call.get("limit"):
                    cceil = call["limit"]   # the limit set at the call, not the model's worth
                if cceil is not None and call.get("limit"):
                    cceil = min(cceil, call["limit"])   # the limit set at the call; it never rises as the price runs
                price_ok = cask is not None and cceil is not None and cask <= cceil
                out["cancel_at"] = None if NO_CANCEL5 else (RIDE_CANCEL if RIDE15 else call.get("cancel", CANCEL))
                out.update(state="call", verdict="BUY " + cs, side=cs, ceiling=cceil, price_ok=price_ok, price_now=cask)
                stp = "$%s" % format(round(call["stop"]), ",")
                when = ("or when %s remain, whichever comes first" % mmss_s(call["exit_tau"])) if call["exit_tau"] else "or hold to the end if it doesn't fill"
                plan = ("Sell at %s %s. No hard stop on 15-minute calls: get out early only if the model's chance drops below %d%%." % (cents(call["target"]), when, round(RIDE_CANCEL * 100))
                        if RIDE15 else "Sell at %s %s. Hard stop: sell at once if BTC goes %s %s." % (cents(call["target"]), when, "below" if cs == "UP" else "above", stp))
                if price_ok:
                    out["note"] = "Enter now: %s costs %s and is worth up to %s. %s" % (cs, cents(cask), cents(cceil), plan)
                elif cask is not None and cask < call["target"]:
                    # above the buy limit but still under the sell target: still a call (your choice, Dec 19), just with less left in it
                    out["price_ok"] = True
                    out["pricey"] = True
                    out["note"] = "Still in play: %s costs %s, above the %s buy price, so only %s left to the %s target. %s" % (
                        cs, cents(cask), cents(cceil) if cceil is not None else "planned", cents(call["target"] - cask), cents(call["target"]), plan)
                elif cask is not None:
                    out["missed"] = True
                    out["note"] = "Missed it: %s has run to %s, already past the %s sell target. Don't chase. %s" % (cs, cents(cask), cents(call["target"]), plan)
                else:
                    out["note"] = "No market price for %s right now. %s" % (cs, plan)
                cprs = (pr["score"] if cs == "UP" else -pr["score"]) if pr else None
                out["pr_side"] = cprs
                if cprs is not None and cprs <= PR_WARN:
                    out["pr_warn"] = True
                    out["note"] = "Heads up: strong spot %s pressure against %s right now (%+d). Watch the stop. " % ("selling" if cs == "UP" else "buying", cs, round(cprs * 100)) + out["note"]
        else:
            out.update(state="wait", verdict="WAIT", side=None)
            lean = "%s at %d%%" % (side, round(sure * 100))
            if chop:
                out.update(state="chop", verdict="NO TRADE / CHOP")
            if gates:
                out["why"] = gates[0]
            elif chop:
                out["why"] = ("No trade: BTC is chopping. Its 1-minute %s, below the %s minimum. The model won't guess in a flat market."
                              % ("ATR is $%.0f (%.3f%% of price)" % (vol["atr"], vol["atr_pct"]) if vol["low"] == "atr" else "Bollinger Band width is %.2f%% of price" % vol["bbw_pct"],
                                 "%.3f%%" % CHOP_ATR_PCT if vol["low"] == "atr" else "%.2f%%" % CHOP_BBW_PCT))
            elif cost_block and sure >= 0.80:
                out["why"] = "Leans %s, but the entry is rejected: %s." % (lean, cst["why"])
            elif sk and sure >= 0.80:
                out["why"] = "Skipping this market: %s." % sk_why
            elif td_block and sure >= 0.80 and tau >= CALL_MIN_TAU:
                out["why"] = ("Under %d minutes left, so no new entry unless BTC is more than %s past the price to beat (2x the 1-minute ATR of $%.0f). It's %s."
                              % (LATE_CUTOFF // 60, "$%.0f" % tdd["need"] if tdd["need"] else "2 ATRs", tdd["atr"] or 0,
                                 ("$%.0f %s" % (abs(tdd["dist"]), "past it" if tdd["dist"] > 0 else "on the wrong side")) if tdd["dist"] is not None else "unknown"))
            elif st_block and sure >= 0.80:
                out["why"] = "Leans %s, but held back: %s." % (lean, st_why)
            elif up_block and sure >= 0.80:
                out["why"] = "Leans %s, but an Up call is held back: %s." % (lean, ug["why"])
            elif pr_block and sure >= CERTAIN:
                out["why"] = "Certain on %s, but spot traders are pushing the other way right now (pressure %+d). Holding the call until that eases." % (lean, round(prs * 100))
            elif sure < CERTAIN:
                out["why"] = "Not certain yet: the model leans %s. A sure call needs %d%% for %d seconds. An early entry needs %d%%+ with the price at %d-%d¢ (it is %s now)." % (lean, round(CERTAIN * 100), STEADY_SECS, round(EARLY_MIN_P * 100), round(EARLY_LO * 100), round(EARLY_HI * 100), cents(ask))
            elif steady < STEADY_SECS:
                out["why"] = "Leans %s, but only %d seconds steady so far. It needs %d so the call doesn't flip." % (lean, round(steady), STEADY_SECS)
            elif tau < CALL_MIN_TAU:
                out["why"] = "Too late for a new call: under %d seconds left." % CALL_MIN_TAU
            else:
                out["why"] = "Certain (%s), but %s already costs %s. The most worth paying is %s." % (lean, side, cents(ask), cents(ceiling) if ceiling else "nothing")
    if out.get("state") == "wait" and "sure" in out:
        out["held"] = held_by(out, gates, chop, cost_block, cst, sk, sk_why, td_block, st_block, up_block, pr_block, steady, tau)
    return out


def held_by(out, gates, chop, cost_block, cst, sk, sk_why, td_block, st_block, up_block, pr_block, steady, tau):
    """One short phrase: the first thing stopping a call right now."""
    sure, ask = out["sure"], (out["sides"][out["lean"]] or {}).get("ask")
    if gates:
        g = gates[0]
        for k, v in (("paused while", "gold calls paused: collecting data"), ("official price", "waiting for the price to beat"), ("stale", "price feed is stale"), ("one ", "only one price source"),
                     ("disagree", "price sources disagree"), ("Waiting for market", "waiting for market prices"), ("outside the 5-95", "price outside 5-95¢"),
                     ("shares are for sale", "too few shares for sale")):
            if k in g:
                return v
        return g.rstrip(".").lower()
    if chop:
        return "market too choppy"
    v = out.get("value") or {}
    if v.get("steady"):
        return "value entry: edge held %d of %ds" % (v["steady"], VALUE_STEADY)
    r = out.get("rule15")
    if r and not r.get("ok"):
        if tau > R15_MAX_TAU:
            return "15m rule: calls wait until 10:00 left"
        if tau < R15_MIN_TAU:
            return "15m rule: too late (under 2:00 left)"
        if not r["trend"]:
            return "15m rule: the 5-minute trend points the other way"
        if not r["book"]:
            return "15m rule: the order book leans the other way"
        if not r["price"]:
            return "15m rule: price outside 60-85¢"
    r = out.get("rule5")
    if r and not r.get("ok"):
        if tau > R5_MAX_TAU:
            return "5m rule: calls wait until 2:10 left"
        if tau < R5_MIN_TAU:
            return "5m rule: too late (under 0:55 left)"
        if not r["trend"]:
            return "5m rule: the 5-minute trend points the other way"
        if not r["gap"]:
            return "5m rule: BTC too close to the price to beat (%s of a normal minute's move, needs 0.25)" % ("?" if r.get("gap_atr") is None else r["gap_atr"])
        if not r["price"]:
            return "5m rule: price outside 30-85¢"
    c = out.get("chk15")
    if c and not c.get("ok"):
        names = {"cushion": "cushion", "trend": "trend", "book": "order book", "momentum": "momentum"}
        if not c.get("data"):
            return "warming up"
        if tau > C15_MAX_TAU:
            return "15m rule: calls wait until 4:00 left"
        if tau < C15_MIN_TAU:
            return "15m rule: too late (under 1:05 left)"
        if (c.get("p") or 0) < C15_MIN_P:
            return "15m rule: %s sure, needs 78%%" % ("?" if c.get("p") is None else "%d%%" % round(c["p"] * 100))
        if not c["gates"].get("crosses", True):
            return "15m rule: BTC keeps crossing the price to beat"
        if not c["gates"].get("jump", True):
            return "15m rule: a sudden jump, waiting it out"
        if not c["gates"].get("vol", True):
            return "15m rule: too volatile"
        if c["n"] < C15_MIN_SIGNALS:
            return "15m rule: only %d of 4 signals agree (missing %s)" % (c["n"], ", ".join(names[k] for k, ok in c["sig"].items() if not ok))
    if sure < EARLY_MIN_P and (v.get("edge") is None or v["edge"] < VALUE_EDGE):
        return "no edge over the price yet"
    if sure < EARLY_MIN_P and tau > VALUE_MAX_TAU and (v.get("edge") or 0) >= VALUE_EDGE:
        return "too early: value calls wait until %s left" % mmss_s(VALUE_MAX_TAU)
    if sure < EARLY_MIN_P and out.get("value_z", 9) < VALUE_MIN_Z:
        return "too close to the price to beat: coin flip"
    if (sure < EARLY_MIN_P and VALUE_PR_MIN is not None and out.get("pr_side") is not None and out["pr_side"] <= VALUE_PR_MIN
            and (v.get("edge") or 0) >= VALUE_EDGE):
        return "spot pressure is strongly against it"
    if sk:
        for k, v in (("down", "Polymarket is down"), ("two-sided", "no market quote"), ("spread", "spread over 3¢"), ("order book", "order book not readable"),
                     ("shares within", "too few shares near the price"), ("spot history", "warming up"), ("too flat", "price too flat"),
                     ("chopping", "chopping around the price to beat"), ("costs", "price outside the allowed range"), ("edge", "edge under 5 points"),
                     ("latency", "price feed lagging"), ("losses", "paused after 3 losses"), ("under ", "too late in the window")):
            if k in sk_why:
                return v
        return sk_why
    if cost_block:
        return "fee too big for the edge"
    if td_block:
        return "too late in the window"
    if st_block:
        return "1-minute pattern disagrees with the trend"
    if up_block:
        return "Up needs 2:1 bids and a rising price"
    if pr_block:
        return "spot pressure against it"
    if sure < CERTAIN:
        return "needs 95%, or 75%+ at 58-67¢ for an early entry"
    if steady < STEADY_SECS:
        return "holding steady %d of %ds" % (steady, STEADY_SECS)
    if tau < CALL_MIN_TAU:
        return "too late in the window"
    return "price above the most worth paying"


def compute(now):
    out = _compute(now)
    if PRACTICE_GOLD if GOLD else (PRACTICE_BTC15 and MINUTES == 15):
        out["practice"] = True
        st = out.get("state")
        if st in ("call", "out"):   # keep the call to ourselves: log it, don't show it
            side, entry = out.get("side"), out.get("entry")
            if st == "call":
                out["held"] = "practice: tracking %s call bought at %s" % ("an Up" if side == "UP" else "a Down", "%d¢" % round(entry * 100) if entry else "?")
            else:
                out["held"] = "practice: %s call closed (%s)" % (str(side).title(), out.get("exit") or "done")
            out.update(state="wait", verdict="Calculating", maybe=False)
        out["last_result"] = None
    if GOLD:   # the engine's messages are written for BTC; say gold
        for k in ("why", "note", "status"):
            if isinstance(out.get(k), str):
                out[k] = out[k].replace("BTC", "Gold")
        sk = out.get("skip")
        if sk and isinstance(sk.get("reason"), str):
            sk["reason"] = sk["reason"].replace("BTC", "Gold")
    return out


CHILD_PROCS = []   # the 15-minute and gold engines this copy started


def _vnum(v):
    try:
        return int(str(v).lstrip("v"))
    except ValueError:
        return 0


def find_update():
    """The newest btc5_signal*.py in the bot's own folder, if it's newer than the version running now. That can be
    btc5_signal.py itself (you replaced it) or a copy beside it, like "btc5_signal (1).py"."""
    dl = HERE
    best = None
    try:
        names = [n for n in os.listdir(dl) if n.lower().startswith("btc5_signal") and n.lower().endswith(".py")]
    except Exception as e:
        return {"current": VERSION, "found": None, "why": "Couldn't open the bot's folder (%s)." % e}
    for n in names:
        try:
            with open(os.path.join(dl, n), encoding="utf-8", errors="ignore") as f:
                head = f.read(200000)
            mv = __import__("re").search(r'^VERSION = "(v\d+)"', head, __import__("re").M)
            if mv and "PAGE = r" in head and (best is None or _vnum(mv.group(1)) > _vnum(best[0])):
                best = (mv.group(1), os.path.join(dl, n))
        except Exception:
            pass
    if not best:
        return {"current": VERSION, "found": None, "why": "No btc5_signal.py in the bot's folder."}
    if _vnum(best[0]) <= _vnum(VERSION):
        return {"current": VERSION, "found": best[0], "why": "You're up to date."}
    return {"current": VERSION, "found": best[0], "path": best[1]}


def install_update(path):
    me = os.path.join(HERE, "btc5_signal.py")
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(me)):
        return   # btc5_signal.py itself was replaced: just restart onto it
    if os.path.exists(me):
        shutil.copy2(me, os.path.join(HERE, "btc5_signal_previous.py"))   # the old version, in case
    shutil.copy2(path, me)


def _stop_children():
    for p in CHILD_PROCS:
        try:
            p.terminate()
        except Exception:
            pass


def restart_self():
    """Start the new version in place of this one, on the same port, so the open window just reloads."""
    time.sleep(0.6)
    import subprocess
    script = [sys.executable, "--engine"] if FROZEN else [sys.executable, os.path.join(HERE, "btc5_signal.py")]
    args = [a for a in sys.argv[1:] if a != "--wait-port"] + ["--wait-port"]
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")   # packaged program: the new copy unpacks itself fresh (this copy's files go when it exits)
    subprocess.Popen(script + args, cwd=HERE, env=env, creationflags=0x08000000 if (os.name == "nt" and FROZEN) else 0)
    _stop_children()
    os._exit(0)


# ---------------------------------------------------------------------------------------------------------------
# AUTO-UPDATE FROM GITHUB
# Every 15 seconds the main copy reads version.txt from the Hole-Lotta-Profit repo. When it names a newer version, it
# downloads btc5_signal.py, checks the file is complete and valid Python, and lights up the Update button. Clicking
# Update installs it right away (the old file is kept as btc5_signal_previous.py) and restarts in about 2 seconds.
GH_REPO = "hottemper13-design/Hole-Lotta-Profit"
GH_EVERY = 15           # seconds between checks: GitHub doesn't count "not changed" answers (HTTP 304) against its hourly limit
GH = {"state": "starting", "remote": None, "checked": 0, "err": None, "pending": None}
_PAGE_MARK = "PAGE = r" + '"' * 3   # written this way so this line is never mistaken for the page itself


def gh_get(path, etag=False):
    """A file from the repo. With etag=True, ask "has it changed since last time?": an unchanged file comes back as None
    and costs nothing against GitHub's 60-an-hour limit, which is what lets the bot check every 15 seconds."""
    h = {"Accept": "application/vnd.github.raw", "User-Agent": "HoleLottaProfit-updater"}
    if etag and GH.get("etag"):
        h["If-None-Match"] = GH["etag"]
    req = urllib.request.Request("https://api.github.com/repos/%s/contents/%s?ref=main" % (GH_REPO, path), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if etag:
                GH["etag"] = r.headers.get("ETag")
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None
        raise


def gh_head():
    """The newest commit on main, read straight from GitHub's git server: no cache and no hourly limit,
    so the Update button sees a new version the moment it's published."""
    req = urllib.request.Request("https://github.com/%s.git/info/refs?service=git-upload-pack" % GH_REPO,
                                 headers={"User-Agent": "HoleLottaProfit-updater", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=20) as r:
        m = re.search(rb"([0-9a-f]{40}) refs/heads/main", r.read())
    if not m:
        raise RuntimeError("couldn't find the main branch")
    return m.group(1).decode()


def gh_raw(sha, path):
    """A file exactly as it is in commit sha (a pinned address, so it's never an old cached copy)."""
    req = urllib.request.Request("https://raw.githubusercontent.com/%s/%s/%s" % (GH_REPO, sha, path),
                                 headers={"User-Agent": "HoleLottaProfit-updater"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def busy_now():
    """True while a call or scalp is live on any market, so an update never restarts the bot mid-trade."""
    c = S.get("call")
    if (c and c.get("status") == "active") or (LAG.get("active") and not LAG_PRACTICE):
        return True
    for port in (CHILD_PORT, GOLD_PORT):
        if not port:
            continue
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/state?m=15" % port, timeout=3) as r:
                d = json.loads(r.read())
            if d.get("state") == "call" or (d.get("lag") or {}).get("live"):
                return True
        except Exception:
            pass
    return False


def gh_fetch(v, sha=None):
    """Download version v from GitHub into the bot's folder, check it, and return its path."""
    path = os.path.join(HERE, "btc5_signal_github.py")
    if GH.get("pending") == v and os.path.exists(path):
        return path
    data = gh_raw(sha, "btc5_signal.py") if sha else gh_get("btc5_signal.py")
    txt = data.decode("utf-8")
    if ('VERSION = "%s"' % v) not in txt or _PAGE_MARK not in txt:
        raise RuntimeError("downloaded file doesn't match version.txt (%s)" % v)
    compile(txt, "btc5_signal.py", "exec")   # refuse a broken or half-downloaded file
    with open(path, "wb") as f:
        f.write(data)
    GH["pending"] = v
    return path


def gh_loop():
    """Watch GitHub for a newer version and light up the Update button. Installing happens only when you click it."""
    time.sleep(5)
    while True:
        wait = GH_EVERY
        try:
            raw = gh_get("version.txt", etag=True)
            v = raw.decode("utf-8", "ignore").strip() if raw is not None else (GH.get("remote") or "")
            GH.update(remote=v, checked=time.time(), err=None)
            if v.startswith("v") and _vnum(v) > _vnum(VERSION):
                gh_fetch(v)   # downloaded and checked ahead of time, so clicking Update is instant
                GH["state"] = "available"
            else:
                GH["state"] = "up to date"
        except Exception as e:
            GH["err"] = str(e)[:200]
            GH["state"] = "can't reach GitHub" if isinstance(e, (urllib.error.URLError, OSError, TimeoutError)) and not isinstance(e, SyntaxError) else "update check failed"
            wait = 60
        time.sleep(wait)


def gh_update_now():
    """The Update button: get the newest version from GitHub and install it right away."""
    sha = None
    try:
        try:   # force a fresh check: newest commit first, then its files (never a cached copy)
            sha = gh_head()
            v = gh_raw(sha, "version.txt").decode("utf-8", "ignore").strip()
        except Exception:
            sha = None
            v = gh_get("version.txt").decode("utf-8", "ignore").strip()
        GH.update(remote=v, checked=time.time(), err=None)
    except Exception as e:
        return {"github": False, "why": "Couldn't reach GitHub (%s)." % str(e)[:120]}
    if not (v.startswith("v") and _vnum(v) > _vnum(VERSION)):
        GH["state"] = "up to date"
        return {"github": True, "current": VERSION, "found": VERSION, "why": "You're up to date."}
    try:
        if GH.get("pending") != v:
            GH.pop("pending", None)
        path = gh_fetch(v, sha)
        GH["state"] = "installing"
        install_update(path)
        try:
            os.remove(path)
        except Exception:
            pass
    except Exception as e:
        return {"github": True, "current": VERSION, "found": v, "installed": False, "error": str(e)[:200]}
    threading.Thread(target=restart_self, daemon=True).start()
    return {"github": True, "current": VERSION, "found": v, "installed": True}


def shutdown():
    time.sleep(0.3)
    _stop_children()
    os._exit(0)


def _et(now):
    """US Eastern time as a struct_time, without needing time zone data installed (DST: 2nd Sunday of March to 1st Sunday of November)."""
    from datetime import timezone
    y = time.gmtime(now).tm_year

    def nth_sunday(month, n):
        d = 1
        while datetime(y, month, d).weekday() != 6:
            d += 1
        return d + 7 * (n - 1)
    dst_start = datetime(y, 3, nth_sunday(3, 2), 7, tzinfo=timezone.utc).timestamp()    # 2 AM EST = 7:00 UTC
    dst_end = datetime(y, 11, nth_sunday(11, 1), 6, tzinfo=timezone.utc).timestamp()     # 2 AM EDT = 6:00 UTC
    return time.gmtime(now + (-4 if dst_start <= now < dst_end else -5) * 3600)


def gold_closed(now):
    """Polymarket US lists gold windows only Sunday 6:15 PM to Friday 5:00 PM Eastern, with a 5:00-6:15 PM break each day."""
    e = _et(now)
    hm = e.tm_hour * 60 + e.tm_min
    wd = e.tm_wday   # Monday = 0 ... Sunday = 6
    closed = wd == 5 or (wd == 4 and hm >= 17 * 60) or (wd == 6 and hm < 18 * 60 + 15) or (17 * 60 <= hm < 18 * 60 + 15)
    return ("Gold markets are closed right now. Polymarket US runs them Sunday 6:15 PM to Friday 5:00 PM Eastern, "
            "with a daily break from 5:00 to 6:15 PM Eastern.") if closed else None


PR_LOG = os.path.join(HERE, "pressure%s.csv" % _SFX)


JOURNAL = os.path.join(HERE, "journal%s.csv" % _SFX)
JCOLS = ["market", "event", "window_start_local", "signal_time_local", "hour_local", "weekday", "secs_left", "vote", "kind",
         "spot_price", "price_to_beat", "spot_minus_strike", "up_ask", "down_ask", "entry_price", "fair_value", "confidence",
         "atr_1m", "atr_pct", "bb_width_pct", "chop", "spot_pressure", "top5_bid_ask", "trend_5m",
         "target", "stop_btc", "exit_reason", "exit_price", "exit_time_local", "exit_spot", "close_price", "went_up", "vote_won", "pnl_hold_to_end", "pnl_with_exit_plan", "profitable"]


def jsnap(c, t):
    """What the market looked like at one moment, for the journal."""
    v = c.get("vol") or {}
    st = c.get("structure") or {}
    lt = time.localtime(t)
    return {"signal_time_local": time.strftime("%Y-%m-%d %H:%M:%S", lt), "hour_local": lt.tm_hour, "weekday": time.strftime("%a", lt),
            "secs_left": c.get("tau"), "spot_price": round(c["price"], 2) if c.get("price") else None, "price_to_beat": c.get("open"),
            "spot_minus_strike": round(c["price"] - c["open"], 2) if c.get("price") and c.get("open") else None,
            "up_ask": round(S["up"]["ask"], 3) if S["up"].get("ask") else None, "down_ask": round(S["down"]["ask"], 3) if S["down"].get("ask") else None, "atr_1m": v.get("atr"), "atr_pct": v.get("atr_pct"),
            "bb_width_pct": v.get("bbw_pct"), "chop": int(bool(v.get("chop"))) if v else None,
            "spot_pressure": round(c["pressure"]["score"], 3) if c.get("pressure") else None,
            "top5_bid_ask": ((c.get("up_gate") or {}).get("book5") or {}).get("ratio"), "trend_5m": st.get("trend")}


def log_journal(ws, op, close):
    """At the end of each window: every call, lag signal and checkpoint of that window, with its hypothetical outcome."""
    if op is None or close is None:
        S["jq"] = []
        return
    went_up = int(close >= op)   # Polymarket: Up wins ties
    fee = US_FEE_RATE if S["us"] else FEE_RATE
    wl = time.strftime("%Y-%m-%d %H:%M", time.localtime(ws))
    rows = []
    for e in S.get("jq", []):
        r = dict(e)
        r.update(market="%dm" % MINUTES, window_start_local=wl, close_price=round(close, 2), went_up=went_up)
        v = r.get("vote")
        if v in ("UP", "DOWN"):
            won = went_up if v == "UP" else 1 - went_up
            r["vote_won"] = won
            a = r.get("entry_price")
            if a:
                r["pnl_hold_to_end"] = round(won - a - fee * a * (1 - a), 4)
                xp = r.get("exit_price")
                if r.get("exit_reason") in ("target", "time", "stop", "cancelled", "spot fell back", "timed out", "target hit") and xp is not None:
                    r["pnl_with_exit_plan"] = round(xp - a - fee * a * (1 - a) - fee * xp * (1 - xp), 4)
                else:
                    r["pnl_with_exit_plan"] = r["pnl_hold_to_end"]
                r["profitable"] = int(r["pnl_with_exit_plan"] > 0)
        rows.append(r)
    for k, j in sorted(S.get("jsnaps", {}).items(), reverse=True):   # model checkpoints, signal or not
        r = dict(j)
        p = r.pop("p_up")
        r.update(market="%dm" % MINUTES, event="CHECKPOINT", window_start_local=wl, close_price=round(close, 2), went_up=went_up,
                 vote=r.get("vote") or "WAIT", fair_value=round(max(p, 1 - p), 4), confidence=round(max(p, 1 - p), 4))
        lean = "UP" if p >= 0.5 else "DOWN"
        r["vote_won"] = went_up if lean == "UP" else 1 - went_up
        r["kind"] = "lean " + lean.lower()
        rows.append(r)
    S["jq"], S["jsnaps"] = [], {}
    if not rows:
        return
    new = not os.path.exists(JOURNAL)
    with open(JOURNAL, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=JCOLS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def log_window(ws, op, close):
    if op is None or not S["snaps"]:
        return
    new = not os.path.exists(PR_LOG)
    with open(PR_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["window_start", "secs_left", "spot_pressure", "p_up", "went_up", "top5_bid_ask_ratio"])
        for k, s in sorted(S["snaps"].items(), reverse=True):
            if len(s) > 3 and s[3] is not None:
                w.writerow([ws, k, round(s[3], 3), round(s[0], 4), int(close >= op), s[4] if len(s) > 4 else None])
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["window_start", "secs_left", "p_up", "up_ask", "down_ask", "open", "close", "went_up"])
        for k, s in sorted(S["snaps"].items(), reverse=True):
            w.writerow([ws, k, round(s[0], 4), s[1], s[2], op, close, int(close > op)])


def update_call(c, t):
    """Runs once a second. Starts a call only when every condition holds, then keeps it until it is cancelled."""
    ws = S["win"]
    if "p_up" not in c:
        return
    call = S["call"] if S["call"] and S["call"]["ws"] == ws else None
    if call is None:
        if c.get("cand_ok"):
            sd = c["sides"][c["lean"]]
            kind = c.get("cand_kind", "sure")
            ask = sd["ask"]
            target = EARLY_TARGET if kind == "early" else min(0.95, ask + TARGET_SHARE * (1 - ask))
            target = round(max(target, ask + 0.05), 2)
            atr = (c.get("decay") or {}).get("atr") or (c.get("sigma") or 1.0) * math.sqrt(60)
            spot = c.get("price")
            stop = spot - STOP_ATR * atr if c["lean"] == "UP" else spot + STOP_ATR * atr
            exit_tau = EXIT_TAU if c["tau"] > EXIT_TAU + 15 else 0
            S["call"] = {"j": jsnap(c, t), "target": target, "stop": stop, "exit_tau": exit_tau, "spot_in": spot, "stop_n": 0, "ws": ws, "side": c["lean"], "t": t, "tau": c["tau"], "ask": sd["ask"], "kind": kind,
                         "cancel": CANCEL if kind == "sure" else max(0.5, round(sd["ask"], 2)), "peak_bid": 0,   # early/value: out if the chance drops below the price paid
                         "ceiling": c["ceiling"], "p": sd["p"], "status": "active", "low": 0,
                         "limit": round(max(ask, min(c["ceiling"] or ask, target - 0.05)), 3),   # fixed when the call is made: never chase the price
                         "imb": (round(c["book"]["imb"], 3) if c.get("book") and c["book"].get("imb") is not None else None),
                         "flow": (round(c["flow"]["buy_share"], 3) if c.get("flow") else None),
                         "pr": (round(c["pr_side"], 3) if c.get("pr_side") is not None else None),
                         "atr": (c.get("decay") or {}).get("atr"),
                         "trend5": (c.get("structure") or {}).get("trend"),
                         "b5": ((c.get("up_gate") or {}).get("book5") or {}).get("ratio"),
                         "bn_gap": (round(c["lead"]["gap"], 2) if c.get("lead") else None),
                         "bn_lead": (round(c["lead"]["lead"], 2) if c.get("lead") and c["lead"].get("lead") is not None else None)}
    elif call["status"] == "active":
        ps = c["sides"][call["side"]]["p"]
        bid = (S["up"] if call["side"] == "UP" else S["down"]).get("bid") or 0
        call["peak_bid"] = max(call.get("peak_bid", 0), bid)
        call["low"] = call["low"] + 1 if ps < (RIDE_CANCEL if RIDE15 else call.get("cancel", CANCEL)) else 0
        call["very_low"] = (call.get("very_low", 0) + 1 if ps < 0.5 else 0) if not RIDE15 else 0
        spot = c.get("price")
        against = spot is not None and ((spot < call["stop"]) if call["side"] == "UP" else (spot > call["stop"]))
        call["stop_n"] = call.get("stop_n", 0) + 1 if against else 0
        ex = None
        p15 = prob15(call["side"], t, spot, S.get("open"), c.get("tau")) if CHK15 else None
        if CHK15 and p15 is not None:
            call["p15"] = round(p15, 3)
            call["low15"] = call.get("low15", 0) + 1 if p15 < C15_EXIT_P else 0
        if bid and bid >= call["target"]:
            ex = "target"
        elif CHK15 and not RULE15:   # 15M AI exits: its chance under 60% (2 checks in a row), or the market pays 3¢+ more than its chance
            if call.get("low15", 0) >= 2:
                ex = "cancelled"
                call["p_end"] = p15
            elif p15 is not None and bid and bid >= p15 + C15_EXIT_OVER:
                ex = "target" if bid > call["ask"] else "cancelled"
        elif call["stop_n"] >= 2 and not RIDE15:        # two seconds through the stop, not one stray tick
            ex = "stop"
        elif call["exit_tau"] and c["tau"] <= call["exit_tau"]:
            ex = "time"
        elif (call["low"] >= 6 or call["very_low"] >= 3) and not NO_CANCEL5:   # a real change of mind, not one noisy tick
            ex = "cancelled"
            call["p_end"] = ps
        if ex:
            call.update(status=ex, exit_bid=bid or None, exit_t=t)
            call["exit_time"] = time.strftime("%H:%M:%S", time.localtime(t))
            call["exit_spot"] = round(c["price"], 2) if c.get("price") else None
    S["phist"].append((t, c["p_up"]))
    del S["phist"][:-400]


CALLS_LOCK = threading.Lock()


def log_call(ws, op, close):
    call = S["call"]
    if not call or call["ws"] != ws or op is None:
        return
    S.setdefault("jq", []).insert(0, dict(call.get("j") or {}, event="CALL", vote=call["side"], kind=call.get("kind"), entry_price=call["ask"],
                                          fair_value=round(call["p"], 4), confidence=round(call["p"], 4), target=call.get("target"),
                                          stop_btc=round(call.get("stop") or 0, 2), exit_reason=call["status"] if call["status"] != "active" else "held to end",
                                          exit_price=call.get("exit_bid"), exit_time_local=call.get("exit_time"), exit_spot=call.get("exit_spot")))
    went_up = int(close >= op)   # Polymarket: Up wins ties
    right = went_up if call["side"] == "UP" else 1 - went_up
    new = not os.path.exists(CALLS)
    with CALLS_LOCK, open(CALLS, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["window_start", "side", "secs_left_at_call", "ask_at_call", "pay_up_to", "model_chance_at_call", "status_at_end", "went_up", "call_was_right", "kind", "reached_78c", "book_imbalance", "coinbase_buy_share", "binance_minus_coinbase", "binance_lead_5s", "spot_pressure_for_side", "top5_bid_ask_ratio", "trend_5m", "atr_1m", "target", "stop_btc", "exit_reason", "exit_bid", "profit_per_share", "profitable"])
        a = call["ask"] or 0
        fee = (US_FEE_RATE if S["us"] else FEE_RATE)
        if call["status"] in ("target", "time", "stop", "cancelled") and call.get("exit_bid") is not None:
            sell = call["exit_bid"]
            pnl = sell - a - fee * a * (1 - a) - fee * sell * (1 - sell)
        else:
            pnl = right - a - fee * a * (1 - a)
        profitable = int(pnl > 0)
        REC.append(profitable)
        if loss_streak() >= LOSS_STREAK:
            S["loss_pause_until"] = time.time() + LOSS_PAUSE
        S["last_result"] = {"ws": ws, "won": profitable, "pnl": round(pnl, 4), "side": call["side"]}
        w.writerow([ws, call["side"], call["tau"], call["ask"], call["ceiling"], round(call["p"], 4), call["status"], went_up, right, call.get("kind", "sure"), int(call.get("peak_bid", 0) >= EARLY_TARGET), call.get("imb"), call.get("flow"), call.get("bn_gap"), call.get("bn_lead"), call.get("pr"), call.get("b5"), call.get("trend5"), call.get("atr"), call.get("target"), round(call.get("stop") or 0, 2), call["status"], call.get("exit_bid"), round(pnl, 4), profitable])


OFFICIAL_DONE = os.path.join(HERE, "official_checked%s.json" % _SFX)


def backfill_official():
    """One-time fix: call rows written before v139 were scored on our own close estimate, which was wrong on ~7% of windows.
    Re-score each old row on Polymarket's official settlement, so the record (and HLP Orders' choice of trading style) is right."""
    if GOLD:
        return
    time.sleep(20)
    try:
        done = set(json.load(open(OFFICIAL_DONE)))
    except Exception:
        done = set()
    try:
        with open(CALLS, newline="") as f:
            rows = list(csv.reader(f))
    except Exception:
        return
    if len(rows) < 2:
        return
    ix = {k: i for i, k in enumerate(rows[0])}
    fixed, checked = 0, 0
    for r in rows[1:]:
        ws = r[ix["window_start"]]
        if ws in done or len(r) < len(rows[0]):
            continue
        slug = time.strftime("cpc-btc-updown-%dm-%%Y-%%m-%%d-%%H%%Mz" % MINUTES, time.gmtime(int(float(ws))))
        try:
            apt = get_json("https://gateway.polymarket.us/v1/market/slug/%s" % slug)["market"].get("assetPriceTerms") or {}
            op, cl = _num(apt.get("priceToBeat")), _num(apt.get("settlementPrice"))
        except Exception:
            op = cl = None
        time.sleep(0.3)
        if op is None or cl is None:
            continue
        checked += 1
        done.add(ws)
        went_up = int(cl >= op)
        right = went_up if r[ix["side"]] == "UP" else 1 - went_up
        if str(right) == r[ix["call_was_right"]] and str(went_up) == r[ix["went_up"]]:
            continue
        fixed += 1
        r[ix["went_up"]], r[ix["call_was_right"]] = str(went_up), str(right)
        if r[ix["exit_reason"]] not in ("target", "time", "stop", "cancelled") or r[ix["exit_bid"]] in ("", None):
            a = float(r[ix["ask_at_call"]] or 0)
            pnl = right - a - US_FEE_RATE * a * (1 - a)   # held to the end: the profit depends on the official result
            r[ix["profit_per_share"]], r[ix["profitable"]] = str(round(pnl, 4)), str(int(pnl > 0))
    if fixed:
        with CALLS_LOCK:
            try:   # rows added since we read the file are kept as they are
                with open(CALLS, newline="") as f:
                    now_rows = list(csv.reader(f))
                tmp = CALLS + ".tmp"
                with open(tmp, "w", newline="") as f:
                    csv.writer(f).writerows(rows + now_rows[len(rows):])
                os.replace(tmp, CALLS)
            except Exception as e:
                S["dbg"]["backfill_err"] = str(e)[:200]
                return
    try:
        json.dump(sorted(done), open(OFFICIAL_DONE, "w"))
    except Exception:
        pass
    S["dbg"]["backfill"] = {"checked": checked, "fixed": fixed}


PENDING = []   # gold windows waiting for Polymarket's settlement price


def settle_loop():
    """Score each finished window on Polymarket's official settlement price and price to beat (they appear ~20 s after the window ends).
    After 10 minutes without one, fall back to our own close (PAX Gold plus the gap) and note it."""
    while True:
        time.sleep(10)
        for pd_ in list(PENDING):
            close, src = None, "settlement"
            try:
                m = get_json("https://gateway.polymarket.us/v1/market/slug/%s" % pd_["slug"])["market"]
                apt, md = m.get("assetPriceTerms") or {}, m.get("metadata") or {}
                close = _num(apt.get("settlementPrice")) or _num(md.get("metals_settlement_price"))
                optb = _num(apt.get("priceToBeat")) or _num(md.get("price_to_beat"))
                if close is not None and optb is not None:
                    pd_["op"] = optb   # score on the official price to beat too
                S["dbg"]["last_settlement"] = {"slug": pd_["slug"], "settlementPrice": apt.get("settlementPrice"),
                                               "metals_settlement_price": md.get("metals_settlement_price"), "parsed": close}
            except Exception as e:
                S["dbg"]["last_settlement_err"] = str(e)
            if close is None and time.time() - pd_["t"] > 600:
                close, src = pd_["cl"], "own estimate"
            if close is None:
                continue
            PENDING.remove(pd_)
            with lock:
                keep = {k: S.get(k) for k in ("call", "jq", "snaps", "jsnaps")}
                S.update(call=pd_["call"], jq=pd_["jq"], snaps=pd_["snaps"], jsnaps=pd_["jsnaps"])
                try:
                    log_window(pd_["ws"], pd_["op"], close)
                    log_call(pd_["ws"], pd_["op"], close)
                    log_journal(pd_["ws"], pd_["op"], close)
                finally:
                    S.update(keep)
            S["dbg"]["last_scored"] = {"window": pd_["ws"], "close": close, "source": src}


def price_loop():
    while True:
        t = time.time()
        try:
            px, nsrc, spread, cbpx = fetch_price()
            S["nsrc"], S["spread"], S["px_t"] = nsrc, spread, t
            ws = int(t // WINDOW) * WINDOW
            with lock:
                if S["win"] != ws:
                    if S["win"] is not None:
                        # the close goes onto the same index as the price to beat (gold: PAX Gold runs about $20 under spot gold)
                        # our own close estimate, only used if Polymarket's settlement price never shows up: like the official one,
                        # the average of the last minute (BTC used to take one spot price at the bell, and was wrong on 11 of 86 5m call windows)
                        last = [q for tt, q in list(prices) if S["win"] + WINDOW - 60 <= tt <= S["win"] + WINDOW]
                        cl = (statistics.mean(last) if len(last) >= 20 else (S["last_price"] or px)) + (S.get("basis", 0.0) if S["us"] else 0.0)
                        if S["us"] and S.get("us_slug"):   # wait for Polymarket's own settlement price, then score (gold and BTC)
                            PENDING.append({"ws": S["win"], "op": S["open"], "cl": cl, "slug": S["us_slug"], "t": t,
                                            "call": S["call"], "jq": S.get("jq", []), "snaps": S["snaps"], "jsnaps": S.get("jsnaps", {})})
                        else:
                            log_window(S["win"], S["open"], cl)
                            log_call(S["win"], S["open"], cl)
                            log_journal(S["win"], S["open"], cl)
                    S.update(call=None, phist=[], mhist=[], jq=[], jsnaps={}, book=None, win=ws, tokens=None, up={}, down={}, snaps={}, open_manual=False, us_slug=None, us_ptb=None, us_t=0,
                             ptb=None, ev_t=0, open=(px + (S.get("basis", 0.0) if GOLD else 0.0)) if t - ws < 5 else None,
                             src="estimate" if t - ws < 5 else None)
                S["last_price"] = px
                S["errors"].pop("price", None)
            prices.append((t, px))
            if cbpx:
                cbprices.append((t, cbpx))
            pr = pressure(t)
            if pr:
                S["pr_s"] = pr["raw"] if S.get("pr_s") is None or S.get("pr_ws") != ws else 0.6 * S["pr_s"] + 0.4 * pr["raw"]
                S["pr_ws"] = ws
            c = compute(t)
            tau = c["tau"]
            if "p_raw" in c:
                S["p_s"] = c["p_raw"] if S.get("ps_ws") != ws or S.get("p_s") is None else 0.7 * S["p_s"] + 0.3 * c["p_raw"]
                S["ps_ws"] = ws
            update_call(c, t)
            if c.get("skip") is not None:
                note_skip(c["skip"]["skip"], c["skip"]["reason"], t)
            update_basis(t, ws)
            if "p_up" in c:
                for k in CHECKPOINTS:
                    if tau <= k and k not in S["snaps"] and tau > k - 8:
                        with lock:
                            S.setdefault("jsnaps", {})[k] = dict(jsnap(c, t), p_up=c["p_up"], vote=(c.get("side") if c.get("state") == "call" else "WAIT"))
                            S["snaps"][k] = (c["p_up"], S["up"].get("ask"), S["down"].get("ask"), (c.get("pressure") or {}).get("score"), ((c.get("up_gate") or {}).get("book5") or {}).get("ratio"))
        except Exception as e:
            S["errors"]["price"] = "BTC price feed: " + str(e)
        time.sleep(1)


def market_loop():
    while True:
        try:
            ws = S["win"]
            if ws and not S["us"]:
                now = time.time()
                if not S["tokens"] or (S["ptb"] is None and now - S["ev_t"] >= 4):
                    S["ev_t"] = now
                    ev = get_json("https://gamma-api.polymarket.com/events?slug=btc-updown-%dm-%d" % (MINUTES, ws))
                    e = ev[0]
                    m = e["markets"][0]
                    ids = json.loads(m["clobTokenIds"]) if isinstance(m["clobTokenIds"], str) else m["clobTokenIds"]
                    outs = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
                    tk = {o.lower(): i for o, i in zip(outs, ids)}
                    meta = e.get("eventMetadata") or m.get("eventMetadata") or {}
                    ptb = meta.get("priceToBeat")
                    with lock:
                        if S["win"] == ws:
                            S["tokens"] = tk
                            if ptb:
                                S["ptb"] = float(ptb)
                                if not S["open_manual"] and not S["us"]:
                                    S["open"], S["src"] = S["ptb"], "polymarket"
                tk = S["tokens"]
                if tk:
                    for side in ("up", "down"):
                        b = get_json("https://clob.polymarket.com/book?token_id=" + tk[side])
                        asks = [float(x["price"]) for x in b.get("asks", [])]
                        bids = [float(x["price"]) for x in b.get("bids", [])]
                        with lock:
                            S[side] = {"ask": min(asks) if asks else None, "bid": max(bids) if bids else None}
                S["errors"].pop("market", None)
        except Exception as e:
            S["errors"]["market"] = "Polymarket data: " + str(e)
        time.sleep(2)


def _num(x):
    """A price from the US API, which may come as a number, a string, or an object like {"value": "4133.50"}."""
    if isinstance(x, dict):
        for k in ("value", "amount", "price", "decimal"):
            if x.get(k) not in (None, ""):
                return _num(x[k])
        return None
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def us_find_in_list(base, ws):
    """Fallback: scan the open crypto markets for the BTC 5-minute window starting at ws."""
    data = get_json(base + ("/v1/markets?closed=false&limit=500" if GOLD else "/v1/markets?categories=crypto&closed=false&limit=500"))
    for m in data.get("markets", []):
        t = m.get("assetPriceTerms") or {}
        if str((t.get("asset") or {}).get("symbol")).lower() not in (("gold", "xau", "xauusd") if GOLD else ("btc",)) or "UP_DOWN" not in str(t.get("marketType")):
            continue
        try:
            a = datetime.fromisoformat(t["windowStart"].replace("Z", "+00:00")).timestamp()
            b = datetime.fromisoformat(t["windowEnd"].replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if abs(a - ws) < 1 and abs(b - a - WINDOW) < 1:
            return m
    raise RuntimeError("no %s %d-minute window starting at %d in the US market list" % (NAME, MINUTES, ws))


def us_step():
    """Polymarket US: read this window's price to beat and the Up/Down prices (public data, no key)."""
    base = "https://gateway.polymarket.us"
    ws = S["win"]
    if not ws or not S["us"]:
        return
    now = time.time()
    if GOLD and gold_closed(now):
        with lock:
            S["up"], S["down"] = {}, {}
        return
    slug = time.strftime(("gold" if GOLD else "btc") + "-updown-%dm-%%Y-%%m-%%d-%%H%%Mz" % MINUTES, time.gmtime(ws))
    if not S["us_slug"] or (S["us_ptb"] is None and now - S["us_t"] >= 4):
        S["us_t"] = now
        m, tried = None, []
        finders = (lambda: get_json("%s/v1/events/slug/%s" % (base, slug))["event"]["markets"][0],
                   lambda: get_json("%s/v1/market/slug/%s" % (base, slug))["market"],
                   lambda: us_find_in_list(base, ws))
        for find in finders:
            try:
                m = find()
                break
            except Exception as e:
                tried.append(str(e))
        S["dbg"]["lookup_errors"] = tried
        if m is None:
            raise RuntimeError("Could not find this window's US market. " + " | ".join(tried))
        def read_ptb(m):
            apt, md = m.get("assetPriceTerms") or {}, m.get("metadata") or {}
            return _num(apt.get("priceToBeat")) or _num(md.get("price_to_beat")) or _num(m.get("priceToBeat")), apt
        ptb, apt = read_ptb(m)
        if not ptb and m.get("slug"):   # the event listing can lag; the market's own page gets the stamped price first
            try:
                m2 = get_json("%s/v1/market/slug/%s" % (base, m["slug"]))["market"]
                p2, a2 = read_ptb(m2)
                if p2 or a2.get("pendingPriceToBeat"):
                    m, ptb, apt = m2, p2, a2
            except Exception as e:
                S["dbg"]["market_slug_err"] = str(e)
        pend = None if ptb else _num(apt.get("pendingPriceToBeat"))
        S["dbg"].update(event_slug_tried=slug, market_slug=m.get("slug"), market_status=m.get("status"),
                        assetPriceTerms=m.get("assetPriceTerms"), market_metadata=m.get("metadata"), market_keys=sorted(m.keys()),
                        ptb_parsed=ptb, ptb_pending=pend)
        with lock:
            if S["win"] == ws:
                S["us_slug"] = m.get("slug") or slug
                if ptb:
                    S["us_ptb"] = float(ptb)
                    if not S["open_manual"]:
                        S["open"], S["src"] = S["us_ptb"], "polymarket_us"
                elif pend and not S["open_manual"]:   # stamped but not yet final: show it, but no calls until it is official
                    S["open"], S["src"] = float(pend), "pending"
    if S["us_slug"]:
        try:
            d = get_json("%s/v1/markets/%s/bbo" % (base, S["us_slug"]))["marketData"]
        except RuntimeError as e:
            if "HTTP 404" not in str(e):
                raise
            # A brand-new window's market can 404 for its first seconds. Wait quietly, look the
            # market up again now and then, and only show an error if it keeps failing.
            n = S["dbg"]["bbo_404s"] = S["dbg"].get("bbo_404s", 0) + 1
            with lock:
                S["up"], S["down"] = {}, {}
            if n % 5 == 0:
                S["us_slug"] = None
            return   # never shown as an error: the page already says it is waiting for market prices
        S["dbg"]["bbo_404s"] = 0
        S["dbg"]["bbo"] = d
        ask = float((d.get("bestAsk") or {}).get("value") or 0) or None
        bid = float((d.get("bestBid") or {}).get("value") or 0) or None
        with lock:   # Up is the long side; buying Down is the same as selling Up at the bid
            S["up"] = {"ask": ask, "bid": bid}
            S["down"] = {"ask": (1 - bid) if bid else None, "bid": (1 - ask) if ask else None}
            S["mkt_t"] = time.time()
            if ask and bid:
                S.setdefault("mhist", []).append((S["mkt_t"], (ask + bid) / 2))
                del S["mhist"][:-400]
        us_book(base, S["us_slug"])


def parse_book(d):
    """Polymarket US order book for the Up contract: bids (people buying Up) and offers (people selling Up)."""
    md = d.get("marketData", d)

    def lv(arr):
        out = []
        for x in arr or []:
            px = x.get("px", x.get("price"))
            p = float(px["value"] if isinstance(px, dict) else px)
            q = float(x.get("qty", x.get("quantity", 0)) or 0)
            if q > 0:
                out.append((p, q))
        return out
    bids = sorted(lv(md.get("bids")), reverse=True)
    offers = sorted(lv(md.get("offers") or md.get("asks")))
    if not bids and not offers:
        raise RuntimeError("empty order book")
    mid = (bids[0][0] + offers[0][0]) / 2 if bids and offers else (bids or offers)[0][0]
    bq = sum(q for p, q in bids if p >= mid - 0.10)
    oq = sum(q for p, q in offers if p <= mid + 0.10)
    return {"bids": bids[:8], "offers": offers[:8], "all_bids": bids, "all_offers": offers, "mid": mid, "bq": bq, "oq": oq,
            "imb": (bq / (bq + oq)) if bq + oq else None, "t": time.time()}


def us_book(base, slug):
    paths = [S["dbg"]["book_path"]] if S["dbg"].get("book_path") else list(BOOK_PATHS)
    last = None
    for pth in paths:
        try:
            bk = parse_book(get_json(base + pth % slug))
            S["dbg"]["book_path"], S["dbg"]["book_err"] = pth, None
            with lock:
                S["book"] = bk
            return
        except Exception as e:
            last = str(e)
    S["dbg"]["book_path"] = None
    S["dbg"]["book_err"] = last
    S["book"] = None


STATUS_URLS = ("https://status.polymarketexchange.com/api/v2/summary.json", "https://status.polymarketexchange.com/api")
MAINT = {"down": False, "title": "", "detail": "", "source": "", "t": 0, "raw": None, "http5xx": 0}
BAD_WORDS = ("in_progress", "under_maintenance", "maintenance", "major_outage", "partial_outage", "identified", "investigating")


def _when(x, keys):
    for k in keys:
        v = x.get(k)
        if v:
            try:
                return float(v) if isinstance(v, (int, float)) else _iso(str(v))
            except Exception:
                pass
    return None


START_KEYS = ("scheduled_for", "starts_at", "start_at", "started_at", "start", "created_at")
END_KEYS = ("scheduled_until", "ends_at", "end_at", "end", "resolved_at")


def _scan_status(j):
    """Find an active maintenance or outage, and upcoming scheduled maintenance, in a status-page JSON,
    whatever its exact layout. Returns (active or None, [upcoming]); each is a dict with title, detail, start, end."""
    found, upcoming = [], []
    now = time.time()

    def walk(x):
        if isinstance(x, dict):
            st = str(x.get("status") or x.get("state") or x.get("impact") or "").lower()
            name = x.get("name") or x.get("title") or ""
            if name and st:
                body = ""
                ups = x.get("incident_updates") or x.get("updates") or []
                if ups and isinstance(ups, list) and isinstance(ups[0], dict):
                    body = ups[0].get("body") or ups[0].get("message") or ""
                item = {"title": str(name), "detail": str(body or x.get("description") or ""),
                        "start": _when(x, START_KEYS), "end": _when(x, END_KEYS)}
                if st in BAD_WORDS:
                    found.append(item)
                elif st == "scheduled" and item["start"] and now < item["start"] < now + 48 * 3600:
                    upcoming.append(item)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(j)
    top = (j.get("status") or {}) if isinstance(j, dict) else {}
    if not found and isinstance(top, dict) and top.get("indicator") in ("maintenance", "major", "critical"):
        found.append({"title": top.get("description") or "Polymarket US is having problems", "detail": "", "start": None, "end": None})
    found.sort(key=lambda f: (-(f["start"] is not None) - (f["end"] is not None), -len(f["detail"])))   # prefer a notice with times and an explanation
    upcoming.sort(key=lambda f: f["start"])
    return (found[0] if found else None), upcoming[:3]


def status_loop_pm():
    """Every minute: Polymarket US's public status page. Together with the market feed this drives the maintenance banner."""
    while True:
        for u in STATUS_URLS:
            try:
                j = get_json(u)
                MAINT["raw"] = u
                hit, upc = _scan_status(j)
                MAINT.update(page_down=bool(hit), page_item=hit, upcoming=upc)
                break
            except Exception as e:
                MAINT["page_err"] = str(e)
        time.sleep(60)


def maintenance(now):
    """Is Polymarket US down? From the status page, a market that isn't open, or the API failing with 5xx errors."""
    if MAINT.get("page_down"):
        it = MAINT.get("page_item") or {}
        d = it.get("detail") or ""
        return {"down": True, "title": "Polymarket US is down for maintenance", "start": it.get("start"), "end": it.get("end"),
                "detail": ((it.get("title") or "") + (": " + d if d else "")).rstrip(".") + ".", "source": "Polymarket US status page",
                "upcoming": MAINT.get("upcoming") or []}
    bbo = (S.get("dbg") or {}).get("bbo") or {}
    st = str(bbo.get("state") or bbo.get("marketState") or bbo.get("status") or "")
    if st and "OPEN" not in st.upper() and S["win"] and now - S["win"] > 20 and not (GOLD and gold_closed(now)):
        return {"down": True, "title": "Polymarket US trading is paused", "detail": "The market shows as %s." % st.replace("MARKET_STATE_", "").lower(),
                "source": "Polymarket US market data"}
    if MAINT["http5xx"] >= 10:
        return {"down": True, "title": "Polymarket US isn't responding", "detail": "Its API has returned server errors for the last %d tries. It may be down for maintenance." % MAINT["http5xx"],
                "source": "Polymarket US API"}
    return {"down": False, "upcoming": MAINT.get("upcoming") or []}


def us_loop():
    while True:
        try:
            us_step()
            S["errors"].pop("us", None)
            MAINT["http5xx"] = 0
        except Exception as e:
            S["errors"]["us"] = "Polymarket US data: " + str(e)
            if any(("HTTP %d" % c) in str(e) for c in (500, 502, 503, 504)):
                MAINT["http5xx"] += 1
            if "429" in str(e):   # told to slow down: back off
                time.sleep(5)
        time.sleep(0.5)


CANDLE_BEFORE = {10: 360, 30: 1080, 60: 2160}   # seconds of context shown before the window starts, per candle size

PATTERNS = {
    "doji": ("Doji", "neutral", "Open and close are almost the same, so buyers and sellers are evenly matched."),
    "hammer": ("Hammer", "bull", "Long lower wick after a drop: sellers pushed the price down and buyers pushed it back up."),
    "hanging_man": ("Hanging man", "bear", "Hammer shape after a rise: buyers may be running out of steam."),
    "inv_hammer": ("Inverted hammer", "bull", "Long upper wick after a drop: buyers tried to push up. It needs an up candle after it to count."),
    "shooting_star": ("Shooting star", "bear", "Long upper wick after a rise: buyers pushed up but sellers took it all back."),
    "marubozu_bull": ("Strong up candle", "bull", "Big body with almost no wicks: buyers controlled the whole candle."),
    "marubozu_bear": ("Strong down candle", "bear", "Big body with almost no wicks: sellers controlled the whole candle."),
    "engulf_bull": ("Bullish engulfing", "bull", "An up candle whose body covers the previous down candle's body, after a fall."),
    "engulf_bear": ("Bearish engulfing", "bear", "A down candle whose body covers the previous up candle's body, after a rise."),
    "harami_bull": ("Bullish harami", "bull", "A small up candle inside the previous big down candle: the fall may be slowing."),
    "harami_bear": ("Bearish harami", "bear", "A small down candle inside the previous big up candle: the rise may be slowing."),
    "morning_star": ("Morning star", "bull", "Down candle, a small indecisive candle, then a strong up candle: a possible turn up."),
    "evening_star": ("Evening star", "bear", "Up candle, a small indecisive candle, then a strong down candle: a possible turn down."),
    "soldiers": ("Three white soldiers", "bull", "Three up candles in a row, each closing higher: steady buying."),
    "crows": ("Three black crows", "bear", "Three down candles in a row, each closing lower: steady selling."),
}


cbprices = deque(maxlen=4500)   # Coinbase-only prices, used for the candlestick chart


def lw_candles(tf, now):
    """Coinbase BTC-USD candles for the chart: closed 1-minute candles from Coinbase's API, grouped into `tf`-second
    candles, then extended with live Coinbase trades for the candle that is still forming. Rows: [start, o, h, l, c]."""
    cd = {}
    for t0, o, h, l, c in STRUCT["m1"]:
        k = int(t0 // tf * tf)
        x = cd.get(k)
        if x is None:
            cd[k] = [k, o, h, l, c]
        else:
            x[2], x[3], x[4] = max(x[2], h), min(x[3], l), c
    last_end = (STRUCT["m1"][-1][0] + 60) if STRUCT["m1"] else 0
    ft = cbticks[0][0] if cbticks else None
    src = ([x for x in list(cbprices) if x[0] < ft] if ft else list(cbprices)) + list(cbticks)
    if OANDA_GOLD:
        src = list(prices)   # OANDA's own price, polled every second
    for t, px in src:
        if t < last_end or t < now - 3 * 3600:
            continue
        k = int(t // tf * tf)
        x = cd.get(k)
        if x is None:
            cd[k] = [k, px, px, px, px]
        else:
            x[2], x[3], x[4] = max(x[2], px), min(x[3], px), px
    off = S.get("basis", 0.0) if GOLD and not OANDA_GOLD else 0.0   # PAX Gold candles are shifted onto spot gold; OANDA's are drawn as they are, like TradingView
    if GOLD:
        cd = gold_smooth(cd, tf)
    return [[r[0]] + [round(v + off, 2) for v in r[1:]] for k, r in sorted(cd.items())][-150:]


def gold_smooth(cd, tf):
    """PAX Gold trades only now and then, so its trade candles jump and leave gaps. Since the script started, build candles from
    the once-a-second mid price instead; fill empty periods with flat candles; and open each candle where the last one closed."""
    pts = list(prices)
    if pts and not OANDA_GOLD:
        start = int(pts[0][0] // tf * tf) + tf   # first period fully covered by the mid price
        mids = {}
        for tt, px in pts:
            k = int(tt // tf * tf)
            if k < start:
                continue
            x = mids.get(k)
            if x is None:
                mids[k] = [k, px, px, px, px]
            else:
                x[2], x[3], x[4] = max(x[2], px), min(x[3], px), px
        for k in [k for k in cd if k >= start]:
            del cd[k]
        cd.update(mids)
    out, prev = {}, None
    for k in sorted(cd):
        r = list(cd[k])
        if prev is not None:
            g = prev[0] + tf
            while g < k and len(out) < 2000:   # quiet stretch: flat candles at the last price
                out[g] = [g, prev[4], prev[4], prev[4], prev[4]]
                g += tf
            r[1] = prev[4]
            r[2], r[3] = max(r[2], r[1]), min(r[3], r[1])
        out[k] = r
        prev = r
    return out


def build_candles(tf, ws, now):
    """OHLC candles of `tf` seconds, aligned to the window start. k=0 is the first candle of the window; negative k is before it."""
    start = ws - CANDLE_BEFORE[tf]
    cd = {}
    ft = cbticks[0][0] if cbticks else None
    src = ([x for x in list(cbprices) if x[0] < ft] if ft else list(cbprices)) + list(cbticks)   # exact trades where we have them
    for t, px in src:
        if t < start or t >= ws + WINDOW:
            continue
        k = int((t - ws) // tf)
        c = cd.get(k)
        if c is None:
            cd[k] = [k, px, px, px, px, 1]
        else:
            c[2], c[3], c[4], c[5] = max(c[2], px), min(c[3], px), px, c[5] + 1
    return [cd[k] for k in sorted(cd)]


def detect_patterns(cs, tf):
    """Classic candlestick patterns on CLOSED candles. Each candle is [k, open, high, low, close, ticks]."""
    min_n = max(3, int(tf * 0.4))
    found = []
    bull = lambda x: x[4] > x[1]
    bear = lambda x: x[4] < x[1]
    bd = lambda x: abs(x[4] - x[1])
    for i in range(len(cs)):
        k, o, h, l, c, n = cs[i]
        if n < min_n:
            continue
        recent = [x for x in cs[max(0, i - 19):i + 1] if x[5] >= min_n]
        avg = sum(x[2] - x[3] for x in recent) / len(recent)
        rng = h - l
        if avg <= 0 or rng < 0.7 * avg:
            continue           # too small a candle to mean anything
        body, top, bot = abs(c - o), max(o, c), min(o, c)
        upper, lower = h - top, bot - l

        def seq(m):            # the last m candles are all solid and back to back
            if i - m + 1 < 0:
                return False
            part = cs[i - m + 1:i + 1]
            return all(x[5] >= min_n for x in part) and all(b[0] - a[0] == 1 for a, b in zip(part, part[1:]))

        def trend(j):          # direction of the 3 candles before candle j: -1 down, +1 up, 0 unclear
            if j < 3 or not all(cs[m][5] >= min_n for m in range(j - 3, j)):
                return 0
            if any(cs[m + 1][0] - cs[m][0] != 1 for m in range(j - 3, j)):
                return 0
            mv = cs[j - 1][4] - cs[j - 3][1]
            return -1 if mv < -0.5 * avg else 1 if mv > 0.5 * avg else 0

        pid = None
        if seq(3):
            a, b, d = cs[i - 2], cs[i - 1], cs[i]
            small = bd(b) <= 0.3 * max(b[2] - b[3], 1e-9) and bd(b) <= 0.4 * max(bd(a), 1e-9)
            if all(bull(x) and bd(x) >= 0.7 * avg and x[2] - max(x[1], x[4]) <= 0.3 * bd(x) for x in (a, b, d)) \
                    and a[4] < b[4] < d[4] and a[1] <= b[1] <= a[4] and b[1] <= d[1] <= b[4]:
                pid = "soldiers"
            elif all(bear(x) and bd(x) >= 0.7 * avg and min(x[1], x[4]) - x[3] <= 0.3 * bd(x) for x in (a, b, d)) \
                    and a[4] > b[4] > d[4] and a[4] <= b[1] <= a[1] and d[1] <= b[1] and d[1] >= b[4]:
                pid = "crows"
            elif bear(a) and bd(a) >= 0.5 * avg and small and max(b[1], b[4]) <= a[4] + 0.25 * bd(a) \
                    and bull(d) and bd(d) >= 0.5 * avg and d[4] > (a[1] + a[4]) / 2 and trend(i - 2) == -1:
                pid = "morning_star"
            elif bull(a) and bd(a) >= 0.5 * avg and small and min(b[1], b[4]) >= a[4] - 0.25 * bd(a) \
                    and bear(d) and bd(d) >= 0.5 * avg and d[4] < (a[1] + a[4]) / 2 and trend(i - 2) == 1:
                pid = "evening_star"
        if pid is None and seq(2):
            p = cs[i - 1]
            if bear(p) and bull(cs[i]) and o <= p[4] and c >= p[1] and body >= 1.2 * bd(p) and body >= 0.8 * avg and bd(p) >= 0.3 * avg and trend(i - 1) == -1:
                pid = "engulf_bull"
            elif bull(p) and bear(cs[i]) and o >= p[4] and c <= p[1] and body >= 1.2 * bd(p) and body >= 0.8 * avg and bd(p) >= 0.3 * avg and trend(i - 1) == 1:
                pid = "engulf_bear"
            elif bear(p) and bd(p) >= 0.9 * avg and bull(cs[i]) and o >= p[4] and c <= p[1] and body <= 0.5 * bd(p) and trend(i - 1) == -1:
                pid = "harami_bull"
            elif bull(p) and bd(p) >= 0.9 * avg and bear(cs[i]) and o <= p[4] and c >= p[1] and body <= 0.5 * bd(p) and trend(i - 1) == 1:
                pid = "harami_bear"
        if pid is None:
            if body >= 0.95 * rng and rng >= 1.6 * avg:
                pid = "marubozu_bull" if c > o else "marubozu_bear"
            elif body <= 0.35 * rng:
                t = trend(i)
                if lower >= 2.5 * max(body, 0.02 * rng) and upper <= 0.1 * rng and t:
                    pid = "hammer" if t < 0 else "hanging_man"
                elif upper >= 2.5 * max(body, 0.02 * rng) and lower <= 0.1 * rng and t:
                    pid = "inv_hammer" if t < 0 else "shooting_star"
                elif body <= 0.06 * rng and rng >= avg:
                    pid = "doji"
        if pid:
            found.append((k, pid))
    return found


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype):
        b = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/sound/"):   # your own sound files, if present next to this script
            kind = u.path[7:]
            types = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}
            here = HERE
            for ext, ct in types.items():
                fp = os.path.join(here, "sound_%s%s" % (kind, ext))
                if kind in ("up", "down", "exit", "lag", "win") and os.path.isfile(fp):
                    data = open(fp, "rb").read()
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            if kind in DEFAULT_SOUNDS:
                data = base64.b64decode(DEFAULT_SOUNDS[kind])
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404)
            return
        if u.path.startswith("/api/") and GOLD_PORT and parse_qs(u.query).get("a", ["btc"])[0] == "gold":
            try:   # the gold market has its own engine too
                with urllib.request.urlopen("http://127.0.0.1:%d%s" % (GOLD_PORT, self.path), timeout=4) as r:
                    self.send(r.read().decode(), "application/json")
            except Exception:
                self.send(json.dumps({"asset": "gold", "minutes": 15, "wl": 900, "tau": 0, "status": "The gold engine isn't running. Restart the script.",
                                      "errors": ["gold engine not reachable"], "candles": [], "patterns": [], "ws": None, "tf": 30, "know": 0,
                                      "open": None, "price": None}), "application/json")
            return
        if u.path.startswith("/api/") and CHILD_PORT and parse_qs(u.query).get("m", [str(MINUTES)])[0] == "15":
            try:   # the 15-minute market is handled by its own engine; pass the request on
                with urllib.request.urlopen("http://127.0.0.1:%d%s" % (CHILD_PORT, self.path), timeout=4) as r:
                    self.send(r.read().decode(), "application/json")
            except Exception:
                self.send(json.dumps({"minutes": 15, "wl": 900, "tau": 0, "status": "The 15-minute engine isn't running. Restart the script.",
                                      "errors": ["15-minute engine not reachable"], "candles": [], "patterns": [], "ws": None, "tf": 10, "know": 0,
                                      "open": None, "price": None}), "application/json")
            return
        if u.path == "/api/state":
            out = compute(time.time())
            out["errors"] = [e.replace("BTC", NAME) for e in S["errors"].values()]
            try:
                tf = int(parse_qs(u.query).get("tf", ["10"])[0])
            except ValueError:
                tf = 10
            if tf not in CANDLE_BEFORE:
                tf = 10
            ws, nowt = S["win"], time.time()
            cs = build_candles(tf, ws, nowt) if ws else []
            know = int((nowt - ws) // tf) if ws else 0
            pats = []
            for k, pid in detect_patterns([c for c in cs if c[0] < know], tf)[-6:]:
                nm, bias, desc = PATTERNS[pid]
                pats.append({"k": k, "id": pid, "name": nm, "bias": bias, "desc": desc,
                             "ago": max(0, round(nowt - (ws + (k + 1) * tf)))})
            out["lw"] = lw_candles(60 if MINUTES == 5 else 180, nowt)
            out.update(ws=ws, tf=tf, know=know, patterns=pats,
                       candles=[[c[0], round(c[1], 2), round(c[2], 2), round(c[3], 2), round(c[4], 2), c[5]] for c in cs])
            self.send(json.dumps(out), "application/json")
        elif u.path in ("/api/update", "/api/quit"):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self.send(json.dumps({"ok": False, "why": "Updates and stopping only work on the computer running the bot."}), "application/json")
                return
            if u.path == "/api/quit":
                self.send(json.dumps({"ok": True}), "application/json")
                threading.Thread(target=shutdown, daemon=True).start()
                return
            g = gh_update_now()   # GitHub first; a file dropped into the bot's folder still works as a fallback
            if g.get("installed") or g.get("why") == "You're up to date." or g.get("error"):
                self.send(json.dumps(g), "application/json")
                return
            r = find_update()
            if r.get("path"):
                try:
                    install_update(r["path"])
                    r["installed"] = True
                    threading.Thread(target=restart_self, daemon=True).start()
                except Exception as e:
                    r.update(installed=False, error=str(e))
            self.send(json.dumps(r), "application/json")
        elif u.path == "/api/debug":
            self.send(json.dumps({"version": VERSION, "us_mode": S["us"], "window_start_utc": S["win"],
                                  "open_used": S["open"], "open_source": S["src"],
                                  "errors": list(S["errors"].values()), "price_feed": S.get("feed"), "websockets": WSDBG, "maintenance": dict(maintenance(time.time()), status_page_url=MAINT.get("raw"), status_page_error=MAINT.get("page_err"), http_5xx=MAINT["http5xx"]), "structure_err": STRUCT["err"], "basis": S.get("basis"), "basis_windows": len(BASIS), "recent_offsets": [round(x, 1) for x in BASIS[-10:]], "book_summary": ({k: v for k, v in (S.get("book") or {}).items() if k in ("mid", "bq", "oq", "imb")}), "ws_last": {k: [round(time.time() - v[0], 1), v[1]] for k, v in LAST.items()}, "us_data": S["dbg"]}, indent=2, default=str),
                      "application/json")
        elif u.path in ("/api/mode", "/api/open") and self.client_address[0] not in ("127.0.0.1", "::1"):
            self.send("{}", "application/json")   # viewing only from other devices: nothing there can change the dashboard
        elif u.path == "/api/mode":
            on = True   # this build is Polymarket US only
            with lock:
                S["us"] = on
                S["up"], S["down"], S["tokens"] = {}, {}, None
                S["us_slug"], S["us_ptb"], S["us_t"] = None, None, 0
                if on and not S["open_manual"]:
                    S["open"], S["src"] = None, None
                elif not on and not S["open_manual"] and S["ptb"]:
                    S["open"], S["src"] = S["ptb"], "polymarket"
            self.send("{}", "application/json")
        elif u.path == "/api/open":
            try:
                v = float(parse_qs(u.query)["v"][0])
                with lock:
                    S["open"], S["open_manual"], S["src"] = v, True, "manual"
            except Exception:
                pass
            self.send("{}", "application/json")
        else:
            self.send(PAGE.replace("VERSION_TAG", VERSION), "text/html; charset=utf-8")


# Built-in call sounds (MP3). A file named sound_up / sound_down / sound_exit / sound_lag / sound_win (.wav, .mp3, .ogg or .m4a)
# next to this script replaces the matching one.
DEFAULT_SOUNDS = {
    "up": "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MWd8iyGBZ0S8+BFMIqw0x6sAT9f+pfRfXp+v//2//SgExJ9gBw+P9EI3dpqG3GaXarL///LX1S60ogRgBFXhJNJwunUqJwrrchVcHraWtUkN7/PGIYbpZBiOOue+ot7CDTOU4kpGCHFFMQHf9HExb//+30////42b9i5jPeiu59UbJGVY4fAqv/Qc1NiRZBEgiUiGi7RwPQLiZU+KJRG1EE1Y4ZyoBSP7pphFmo30R68+fitW4ONmnkdUc0eH7uhqlTKf6lP92/87//7//6ge33EUj//9v4698bt1T84Av9vkCAdJjLgbcIAoeK54Tl/YkKeLdPgpflDcotYt7rtmCBs7SahL/fd4r1mLs4pWC3CTs07gKVmxYIbZiC5v/cRhZev26/v/////qCNcs7/Xxrv8R//IE23GnQ2YkTyUagqmktETCrL42tzayG82TQUDSIbln7g8ttQ/+98GN/W+MtFK2r4LD0JxVd5OMs0x5pru/84MlfflS3N/b////9cQhdvYFgOSit/ZS+23Psy8//7kmQtAAMhVdtp6mZUPUU7CSTHHgwhNWunrVTRAhHutMWeWte0L28wt/89/8ezErjXAAHgdPvvipFuGzBc7YbbV6V4Hwl1zBO1zcEFTRdABC7Cs3zDdHxFJs/6aFqa3ev/R/W7//0/9v/x7aTSaqTMSYwEwRjkn1ZNtDULlWKSr8key7tIfuIblAKGCCWjUnvgNXWiw0KwJGRH/sGpbTMlra0untSk5xk3/OEon1flW6fOPO+////+KzfhsDS1GrKtaOFBp15w//0f/TK65LO3JImIDITBkady8muagdVbG4PBNu2P1yEftWRCd/fZ581DyWOmfqXu2AHN1hltCDflg9A0nLIp9uW//9XTlbjieUaqQHQsw8GVPOstq4jNjDaykh2y5agxvAfOKegFw1/WlyHQs6/O9o+f3PFgCvSBG9SY73updHp/0/1///////4+34BItN6lyDhp5//1iQFQiIlsgDgqkatn4JCfnDzgjizy+8GLoNSxjZioBYOSTQNtlQoGhZ7MQMcgFXGLHziMkTaeaL2266uLi/9ff87/////+5JESoACiUlc6eg+FFPsGu09Kh4KjSVhp6ztwUck7jSWFlr/UGW+4////7cun//8v/+MVTQZfDIyIHBIzJnVi070z0hLWexVgxQWNRsY7TIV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",
    "down": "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",
    "exit": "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ZTLOGYJK3////+ZDc3///1frYWXjolE++Gw0neDxjD3FBcoxgGFO0sJQLaEbUoPYjxMVFFIM2xxGh4YgfegFqtVqq7/UK7YigPM6F+nX91P/jQPH/6/ftys8vUcIJ0FSSqH////W+EQHpm///X0m+skDRhGZxrCm1EoxKayx6lXgvfILDCg2Yy6TtPjENvRmh0LOxdb072zlpha/KT6KKvY8OnL3smGMn7hYEPFmJ6lV6H9aXZ1v1iDC+//nSM/3JBFayRKOo4VDOwxn/////1EP//yuiYSBWzFAycfhfVhWBVkUa88oqOVQLbmKOOTZAABBBsOsbn4fABFQdfDony362+zhdDdosQnKq0klf//9YKISv/99E90rqGkjHGUdHuPJYXI8r////3W4coMz/////qlC1Vewc+g1HbllhsPI3sy27yXSpZC473uM//uSRAwAAsFOW2sPU6Rdq+rNPy1izE1/XawuDtGHr+w1h7Xa1ha3IaKDklLEy2raq5MM88Li+pKuv/0CUSYBABgux51kf/b/5EH//yEs7/HxNSWScglmFQnkr/////0DZ///EVSQLCcyEAxdwb1TASaiSqeCCmK09qeqalT2DW1Srqh2mLqUaQlzdnrcxGUXFft+gF6Ljy4MIutH///7BRATzf+t+/bkUonV0zwjaIc0/////63ZxHC+////1t+ibovCg2BJWHBioDQBCG+VsStobDlMKo3bikUiDt2BVZ9ATSNeZscNANq8W+kZp/1fZR0E8dqSBAiDGv//rqpVdQ1w5yf/nTyl/Kb50kDtFZfIAgOBb/////U5gMJX////6kRcKP0QcC+7Fo8uialyvkJgsSk2whN6/A1iNRR+8GFiSitSk+jpNBSi0hFJHNs5opRm3e/t+oQVshCdt3V//9XpDL/+7Lqb+TWMFGKBIBNS8A3iSZBv///9SR0EsFl/////qKLJ7kVoT3xtOlrepDV15DR1Rwpw3niziSK7AqjeTP/7kkQOAAMEX9nrDGu0X0wK7WGqiovBOVussa6ReCeq9ZY2EiUgD4GL226xSBlTnZr0NXtpd0E+7KC+kviTjFQu7//6v6hnMF///29lOyicNJsBQy7V////ooIF8E/ASazyf////1jKa1oOhO6C0ZTSliMXeRmL9UDpoI6kCyONs8fW4naHQbIv2esqRSFwJYfVJ6JULdTekpvqUKncPL1pt97fQ5M7yoHrf//+QszMaNBFqFKSf////cwqRAvFG////+pCDWWSskJgtxhgdJvBDT8KOojUtp6VgYFksVgKhnadmASaMhzy8V8LamtullTL9/1KNAGsXHWTByP////dQ0h5S/86kpbNzd1oIFhPlwkRjiBGAKwpf////spEWIcQX//4h0DEYT2YgHUTKVB3M692bqsLBwERi07LdP5XWgBzWhuXczcyoXB4B4b/Hk4UFK39vpIBJyY8wEqbZv///UYjq3/7GCT9HTO1JIjDjCB1YTco/////Y0YSQL2Vnnf/6KosKBOaiwdSSBivi+oBxNcyByODns5E+ibiDBIzlL/+5JEDwIDD19X6eNtFl8Jyt1h6naLxX9jrCmz0YSvqz2DtqO5l3q2V8+8519gzo/rXJv6ID+a2DlBzix1Hkl//7/qWIhv/RW1T9FBbSVKnSL4jAUcRv////6zyjIHSHqk3////zhTKWNiUOb06nOOo1BrAhGmdK/UwVdLmW137RVWH4rMHDJaCuULMyxqqosKcao2q2kJO4QfORl+UAQHpiBchNRTmMr/+b/cjFKL///71RR4TjMqIAub////7oYEwNiDf/8r2qJg7D46vpu8SWw6eUjT1Z3hBFxpCnUDYz5FZhskjNqzq68IRqfyE4lVNejezgED2gOgKnKrzv//+eQAIvb/Nv601KsVQjIBDgES+AWi002////7qGtNn/////UUUWMTBTAimwSLOVnyv7Sjq9Lb+J2piy2B3dkssa3YlwmJruE/r/3JUzrqpG1a62Ehz7afzACiFQWA46b//1+kgDhCWdC///9W9GZCAmYhCBf////ZTkkEQFURQX////6cTIlViCCQClYgHKRgCjYMh/eH02T4j8X38sf+YIUg//uSRA2AAutOVmmYabRiy+rNPY2Ai3l/Xaw9rpGEL+q1hTZyURMGx7soQQF4zL9q4wbI+tP6lkwATh4OmLIYibItv///nTcvOv/rUzrXr60Ux+OlESQYQTpERos////+zxVRZ//yGiYkDk1Fi7lhjiZjoQmMwkqCFPkeole0EZwMsbhYBEFp7ldAqKZftqJovoI9tD9MKFF4yyGee1X//16zIWZKLW3/qQ/u6kzh1y6JMTi6MGUEl////6nnQcQHEsb////7JhzU4khsBbQQDl2MMHxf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CchAZaVuDGjTB4egb4GtnV/A9iGpVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVQBQZZeD2ZKrFTqBtzSFEQjRxGw9VScaXC0ak40UBE0Fo0acJBhBZMs/NWsstQyZZZMvzVpZUMmtn7KGotULC/8Cigs014FCgkDxoKtmgKKN7TRoGRQPVCzOLswkKgAUMokiyA4icesiUsiKPQSrUTj0EiJUJGwkRKtU5RpVqJG2qnynyqeKltROKWjTlMllJqTBQaJZWL//opUV/+3/VSJd/pbOxqHFURNW7/7KxootZESlNSyk9klisz0V//9kpUxBTUUzLjEwMFVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVf/7kkSgj/LnMbaRJhwwYyU3Ahhj4EAAAaQAAAAgAAA0gAAABFVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVU=",
    "lag": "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",
    "win": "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aVT41cdbs5ZZb7j+W7P7/8sseZV6SROErOCBD1+M9M5i0Mm7vxIb+OMWvN8NftOSAKAVGufgFQRBJ/BW1YiEQ91QNNqDobg0YfiFMIVg0fJINUfcxI1PQ56mt/5x35yjgAwvEkK/Wd/AsOwaxEHcOyp0q6GvPEogApxxzaAAUMpOWmjTks6UBR6EARDAYuK6C8iCIwoKhLIF40eEQ1FFZllsAa+eCbWY0WDS81q2ziS+sR2VXL6sZU8k0IMYhI3iAkwOxFphJsD9wnivYUMEzLuLC//7kmQuD/LpJaXgWHnoM0PzdQ3iSkAAAaQAAAAgAAA0gAAABIqAgAAoapZUMU9fK1PH6XYoSBEyM07D/UCvYG9cLzfAfiHZ27PRU6WMrFDAyDiQwMIRphq1TEFNRTMuMTAwVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVU=",
}

PAGE = r"""<!doctype html><html lang="en" data-style="donut"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Hole Lotta Profit</title><link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ccircle cx='50' cy='52' r='40' fill='%23d99a5e'/%3E%3Cpath d='M50 14c21 0 38 15 38 36 0 6-5 6-8 3-4-4-7 3-11 1-4-2-6 4-11 2-4-2-7 3-11 1-5-3-7 3-11 0-4-3-8 3-11 0-4-2-7 3-10-1C14 30 29 14 50 14z' fill='%23ff8fb1'/%3E%3Ccircle cx='50' cy='48' r='12' fill='%232b1b17'/%3E%3C/svg%3E">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fredoka:wght@600;700&family=Barlow+Condensed:ital,wght@0,500;0,600;0,700;0,800;1,700;1,800&family=Barlow:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500;700&family=Manrope:wght@400;500;600;700;800&family=Chakra+Petch:ital,wght@0,400;0,500;0,600;0,700;1,700&family=Space+Grotesk:wght@400;500;600;700&family=Shrikhand&family=Nunito:wght@500;600;700;800;900&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{color-scheme:dark;
--stage:#0f1a2c;--panel:#15233a;--raise:#1c2e4b;--well:#111d31;--line:#283c5c;
--ink:#edf2fa;--mute:#8d9dba;--up:#3be0a6;--dn:#ff5c72;--amber:#ffb547;--band:#6e8fd0;--on:#06121f;--focus:#9cc2ff;
--cond:"Barlow Condensed","Arial Narrow","Roboto Condensed",sans-serif;--body:"Barlow","Segoe UI",system-ui,sans-serif;
--skew:-7deg;--r:16px;--pr:12px;--vit:italic;--vs:1;--vw:800;--case:uppercase}
*{box-sizing:border-box}
html,body{background:var(--stage)}
body{margin:0;color:var(--ink);font:15px/1.5 var(--body);-webkit-font-smoothing:antialiased}
.num,.c{font-variant-numeric:tabular-nums}
.c{font-family:var(--cond)}
main{max-width:1500px;margin:0 auto;padding:14px 16px 48px}
main.one{max-width:820px}

/* top bar */
.bar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding-bottom:12px;border-bottom:1px solid var(--line)}
.mark{margin:0;font:italic 800 26px/1 var(--cond);letter-spacing:.01em;text-transform:uppercase;margin-right:auto}
.mark span{color:var(--up)}.mark b{color:var(--dn);font-weight:800}
.seg{display:inline-flex;padding:3px;border-radius:999px;background:var(--well);border:1px solid var(--line)}
.seg button{font:600 14px/1 var(--body);padding:7px 13px;border:0;border-radius:999px;background:transparent;color:var(--mute);cursor:pointer;white-space:nowrap}
.seg[hidden]{display:none}
.seg button[aria-pressed=true]{background:var(--ink);color:var(--on)}
.maint{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:6px 14px;margin:0 0 14px;padding:14px 20px;border-radius:20px;
background:repeating-linear-gradient(135deg,#ffc561 0 18px,#ffb43c 18px 36px);color:#2b1b17;border:3px solid #2b1b17;box-shadow:0 5px 0 #1c100d}
.maint[hidden]{display:none}
.mt{font:400 clamp(20px,2.6vw,30px)/1.1 "Shrikhand",var(--body)}
.md{font:700 15px/1.4 var(--body);flex-basis:100%}
.mw{font:900 clamp(16px,1.8vw,20px)/1.2 var(--body);padding:3px 12px;border-radius:999px;background:#2b1b17;color:#ffc561}
.mw:empty{display:none}
.soon{margin:0 0 14px;padding:10px 16px;border-radius:16px;border:2px dashed #ffc561;color:#ffc561;font:700 15px/1.4 var(--body)}
.soon[hidden]{display:none}
.ms{font:600 13px/1.4 var(--body);opacity:.75;margin-left:auto}
.rail{display:none}
@media(min-width:1720px){
.rail{display:flex;flex-direction:column;justify-content:space-around;align-items:center;position:fixed;top:0;bottom:0;z-index:0;pointer-events:none;
width:calc((100vw - 1500px) / 2 - 10px);padding:40px 0}
.rail::before{content:"";position:absolute;inset:0;z-index:-1;background:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='90'%3E%3Cg stroke-linecap='round' stroke-width='5'%3E%3Cline x1='10' y1='12' x2='22' y2='18' stroke='%23ff8fb1'/%3E%3Cline x1='60' y1='8' x2='64' y2='21' stroke='%237fe0b0'/%3E%3Cline x1='98' y1='30' x2='110' y2='24' stroke='%23ffc561'/%3E%3Cline x1='30' y1='55' x2='36' y2='67' stroke='%2391b8ff'/%3E%3Cline x1='78' y1='62' x2='91' y2='66' stroke='%23fff1e8'/%3E%3Cline x1='8' y1='80' x2='18' y2='72' stroke='%23ffc561'/%3E%3Cline x1='52' y1='38' x2='60' y2='44' stroke='%23c39bff'/%3E%3C/g%3E%3C/svg%3E") repeat;opacity:.3;-webkit-mask-image:linear-gradient(90deg,transparent,#000 25%,#000 75%,transparent);mask-image:linear-gradient(90deg,transparent,#000 25%,#000 75%,transparent)}
.rail.l{left:0}.rail.r{right:0}
.rail svg{pointer-events:auto;cursor:pointer;width:min(150px,70%);height:auto;filter:drop-shadow(0 8px 0 rgba(0,0,0,.35));animation:bob 7s ease-in-out infinite alternate}
.rail svg:nth-child(2n){animation-duration:8.5s;animation-delay:-3s}
.rail svg:nth-child(odd){margin-right:22%;width:min(130px,60%)}.rail svg:nth-child(even){margin-left:22%;width:min(160px,72%)}
.rail.r svg:nth-child(odd){margin-right:0;margin-left:22%}.rail.r svg:nth-child(even){margin-left:0;margin-right:22%}.rail svg:nth-child(3n){animation-duration:6s;animation-delay:-1.5s}
main{position:relative;z-index:1}}
@keyframes bob{from{transform:translateY(-8px) rotate(var(--rot))}to{transform:translateY(8px) rotate(calc(var(--rot) + 6deg))}}
.fine{font-size:12px;color:var(--mute);margin-right:auto}
:root[data-style=donut] .bar{justify-content:space-between}
.more,.tvnote{display:none!important}
.spk{position:fixed;left:0;top:0;width:12px;height:4px;border-radius:2px;pointer-events:none;z-index:50}
.winfx{position:fixed;inset:0;z-index:100;pointer-events:none;display:grid;place-items:center;overflow:hidden}
.wglow{position:absolute;left:50%;top:50%;width:min(78vmin,820px);height:min(78vmin,820px);margin:calc(min(78vmin,820px)/-2) 0 0 calc(min(78vmin,820px)/-2);border-radius:50%;background:radial-gradient(circle,rgba(28,16,13,.78) 0,rgba(28,16,13,.55) 38%,rgba(28,16,13,0) 70%)}
.wring{position:absolute;left:50%;top:50%;width:40vmin;height:40vmin;margin:-20vmin 0 0 -20vmin;border-radius:50%;border:6px solid #ffc561;opacity:0}
.wring.b{border-color:#ff8fb1;border-width:4px}
.wring.c{border-color:#7fe0b0;border-width:3px}
.winfx[hidden]{display:none}
.wrays{position:absolute;left:50%;top:50%;width:min(90vmin,940px);height:min(90vmin,940px);margin:calc(min(90vmin,940px)/-2) 0 0 calc(min(90vmin,940px)/-2);border-radius:50%;
background:repeating-conic-gradient(from 0deg,rgba(255,143,177,.22) 0deg 9deg,rgba(255,197,97,.07) 9deg 18deg);
-webkit-mask-image:radial-gradient(circle,#000 18%,transparent 68%);mask-image:radial-gradient(circle,#000 18%,transparent 68%)}
.wconf{position:absolute;inset:0;width:100%;height:100%}
.wbox{position:relative;display:flex;flex-direction:column;align-items:center}
.wdn{width:min(34vmin,340px);height:auto;filter:drop-shadow(0 14px 0 rgba(0,0,0,.45))}
.wtxt{margin-top:-2vmin;font:400 min(13vmin,150px)/1 "Shrikhand",var(--body);color:#ff8fb1;-webkit-text-stroke:min(.7vmin,7px) #1c100d;paint-order:stroke fill;text-shadow:0 9px 0 #1c100d;white-space:nowrap}
.wsub{margin-top:2vmin;padding:8px 22px;border-radius:999px;background:#2b1b17;color:#7fe0b0;font:900 min(4vmin,40px)/1.1 var(--body);border:3px solid #7fe0b0}
.wsub:empty{display:none}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.radiobox{display:inline-flex;align-items:center;gap:8px}
.quip{position:fixed;z-index:60;max-width:210px;padding:9px 12px;border-radius:16px;background:#fff7f0;color:#2b1b17;font:700 14px/1.25 var(--body);
box-shadow:0 5px 0 rgba(0,0,0,.35);pointer-events:none;opacity:0;transform:translateY(6px) scale(.9);transition:opacity .25s,transform .25s}
.quip.on{opacity:1;transform:none}
.quip::after{content:"";position:absolute;bottom:-9px;left:var(--tx,50%);width:16px;height:16px;background:#fff7f0;transform:translateX(-50%) rotate(45deg);border-radius:3px}
.upd.pend{background:var(--amber);color:#2a1410}
/* HLP Orders (the order app, port 8790) in a panel down the right side: the same page as on the phone */
.orders{position:fixed;top:12px;right:12px;bottom:12px;width:min(430px,calc(100vw - 24px));z-index:60;display:flex;flex-direction:column;background:var(--stage);border:3px solid #fffaf4;border-radius:24px;box-shadow:0 0 0 4px rgba(0,0,0,.25),0 18px 50px rgba(0,0,0,.55);overflow:hidden}
.orders[hidden]{display:none}
@media (min-width:1600px){body.ordopen main{max-width:none;margin:0 466px 0 24px}body.ordopen .rail{display:none}}
.ordx{all:unset;position:absolute;top:8px;right:8px;z-index:2;width:30px;height:30px;display:grid;place-items:center;cursor:pointer;font:800 14px/1 var(--body);color:#fff1e8;background:rgba(43,27,23,.85);border:2px solid #fffaf4;border-radius:50%;box-shadow:0 2px 8px rgba(0,0,0,.4)}
.ordx:hover{background:#ff8fb1;color:#2a1410;border-color:#ff8fb1}.ordx:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.ordbody{position:relative;flex:1;min-height:0}.ordbody{overflow:hidden}.ordbody iframe{position:absolute;top:0;left:0;bottom:0;width:100%;height:100%;border:0;background:var(--stage)}
.ordoff{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;padding:30px;text-align:center;font:600 15px/1.4 var(--body);color:var(--ink);background:var(--stage)}.ordoff[hidden]{display:none}
.upd.ord[aria-expanded=true]{background:#ff8fb1;color:#2a1410;border-color:#ff8fb1}
.upd{font:700 12px/1 var(--body);color:var(--ink);background:var(--raise);border:1px solid var(--line);border-radius:999px;padding:6px 11px;cursor:pointer;white-space:nowrap;flex:none}
.upd:hover{border-color:#ff8fb1}.upd:focus-visible{outline:2px solid var(--focus);outline-offset:2px}.upd:disabled{opacity:.7;cursor:default}
.scalp .rk{display:inline-block;font:800 11px/1 var(--body);color:#2b1b17;background:var(--amber,#ffc561);border-radius:999px;padding:3px 7px;vertical-align:middle;margin-left:4px}
.xmas{font:16px/1 var(--body);background:var(--raise);border:1px solid var(--line);border-radius:999px;width:32px;height:30px;cursor:pointer;filter:grayscale(1);opacity:.6}
.xmas[aria-pressed=true]{filter:none;opacity:1;border-color:#d6243a;box-shadow:0 0 0 2px rgba(214,36,58,.25)}
.xmas:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.radio{display:inline-flex;align-items:center;gap:8px;font:600 13px var(--body);color:var(--mute);background:var(--raise);border:1px solid var(--line);border-radius:999px;padding:5px 12px 5px 10px;cursor:pointer;max-width:260px}
.radio:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.radio .rlab{color:var(--ink)}.radio .rtxt{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:500}
.radio:not(.playing) .rtxt{display:none}.radio.playing .rlab{display:none}
.radio.playing{color:var(--ink);border-color:#ff8fb1}
.radio:not(.on) .rlab::after{content:" off";color:var(--mute)}
.eq{display:inline-flex;align-items:flex-end;gap:2px;height:12px}.eq i{width:3px;height:4px;border-radius:2px;background:var(--mute)}
.radio.playing .eq i{background:#ff8fb1;animation:eqb .9s ease-in-out infinite alternate}.radio.playing .eq i:nth-child(2){animation-delay:-.3s;background:#ffc561}.radio.playing .eq i:nth-child(3){animation-delay:-.6s;background:#7fe0b0}
@keyframes eqb{from{height:3px}to{height:12px}}
@media (prefers-reduced-motion:reduce){.radio.playing .eq i{animation:none;height:9px}}
.live{display:inline-flex;align-items:center;gap:7px;font-size:13px;color:var(--mute)}
.dot{width:9px;height:9px;border-radius:50%;background:var(--up);box-shadow:0 0 0 3px color-mix(in srgb,var(--up) 25%,transparent)}
.live.bad .dot{background:var(--dn);box-shadow:0 0 0 3px color-mix(in srgb,var(--dn) 25%,transparent)}

.panels{display:grid;grid-template-columns:minmax(0,1fr);gap:16px;margin-top:16px}
@media(min-width:1100px){main:not(.one) .panels{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}}
/* a practice market (not live) shrinks to a slim bar under the live one */
main .panels.hasmini{grid-template-columns:minmax(0,1fr)!important;grid-template-rows:minmax(0,1fr) auto}
.panel.mini{order:2;padding-top:8px!important;padding-bottom:8px!important;border-style:dashed}
.panel.mini>:not(.ph){display:none!important}
.panel.mini .ph{margin:0}
.panel.mini .ph h2::after{content:"Practice, hidden";margin-left:10px;font:700 12px/1 var(--body);color:var(--mute);vertical-align:middle}
.minb{font:700 12px/1 var(--body);color:var(--ink);background:transparent;border:2px solid var(--line);border-radius:999px;padding:5px 12px;cursor:pointer;margin-left:auto}
.minb:hover{border-color:var(--ink)}.minb:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.panel.mini .minb{border-color:#ff8fb1;color:#ff8fb1}
.panel{display:flex;flex-direction:column;background:var(--panel);border:2px solid var(--line);border-radius:var(--r);padding:14px 16px 16px;transition:border-color .35s}
.panel[hidden]{display:none}
.panel[data-call=up]{border-color:var(--up)}.panel[data-call=dn]{border-color:var(--dn)}.panel[data-call=out]{border-color:var(--amber)}

/* panel header: which market + its record */
.ph{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.ph h2{margin:0;font:800 30px/1 var(--cond);letter-spacing:.01em}
.ph h2 small{font:600 15px/1 var(--body);color:var(--mute);margin-left:8px;letter-spacing:0}
.cs{font-size:13px;color:var(--mute);padding:2px 9px;border:1px solid var(--line);border-radius:999px}
.rec{margin-left:auto;display:flex;align-items:baseline;gap:10px;font-size:13px;color:var(--mute)}
.rec .wl{font:700 26px/1 var(--cond);color:var(--ink)}
.rec .pct{font:700 18px/1 var(--cond);color:var(--up)}
.rec[hidden]{display:none}
.rec.rs{margin-left:0;padding-left:12px;border-left:1px solid rgba(255,241,232,.14)}
.rec.rs .wl{font-size:22px}.rec.rs .pct{font-size:16px;color:var(--gold,#ffc561)}
@media (max-width:1500px){.ph{gap:8px}.rec{gap:6px;font-size:12px}.rec .wl,.rec.rs .wl{font-size:18px}.rec .pct,.rec.rs .pct{font-size:14px}.rec.rs{padding-left:8px}}

/* price to beat + BTC + gap */
.facts{display:grid;grid-template-columns:1fr auto;gap:12px;margin-top:14px}
.facts .f2[hidden],.ph small[hidden],.ph .cs[hidden]{display:none}
.facts .k{font-size:13px;color:var(--mute)}
.facts .v{font:700 26px/1.1 var(--cond)}
.facts .ptb{font:800 clamp(34px,4.2vw,46px)/1 var(--cond);letter-spacing:-.005em}
.facts .r{text-align:right}
.pos{color:var(--up)}.neg{color:var(--dn)}

.banner{margin-top:12px;padding:9px 12px;border-radius:8px;font-size:14px;border:1px solid var(--dn);background:color-mix(in srgb,var(--dn) 12%,var(--panel))}
.banner[hidden]{display:none}

/* chart */
.chart{position:relative;margin-top:12px;background:var(--well);border:1px solid var(--line);border-radius:10px;padding:6px 4px 2px}
.chart canvas{display:block;width:100%;height:360px}
.chart[hidden],.tv[hidden],.tvnote[hidden]{display:none}
.tv{margin-top:12px;height:430px;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--well)}
.tv{position:relative}
.ptbtag{position:absolute;left:10px;transform:translateY(-120%);z-index:3;padding:2px 9px;border-radius:999px;font:800 12px/1.4 var(--body);background:var(--amber);color:var(--on);pointer-events:none;white-space:nowrap}
.ptbtag[hidden]{display:none}
.tvnote{margin:6px 0 0;font-size:13px;color:var(--mute)}.tvnote a{color:var(--ink)}
.lock{position:absolute;left:12px;top:10px;padding:4px 11px;border-radius:6px;font:italic 800 15px/1 var(--cond);letter-spacing:.03em;text-transform:uppercase;color:var(--on)}
.lock[hidden]{display:none}.lock[data-k=up]{background:var(--up)}.lock[data-k=dn]{background:var(--dn)}.lock[data-k=out]{background:var(--amber)}

/* the decision deck: meter, verdict plate, clock */
.dec{margin-top:14px}
.deck{display:grid;grid-template-columns:18px minmax(0,1fr) auto;gap:14px;align-items:stretch}
.meter{position:relative;border-radius:4px;background:var(--well);border:1px solid var(--line);overflow:hidden;min-height:104px}
.meter .fill{position:absolute;left:0;right:0;bottom:0;height:50%;background:var(--mute);transition:height .5s,background-color .35s}
.meter i{position:absolute;left:0;right:0;height:2px;background:var(--ink);opacity:.75}
.meter .t95{bottom:95%}.meter .t80{bottom:80%;opacity:.4}
.plate{position:relative;display:flex;flex-direction:column;justify-content:center;padding:12px 22px;border-radius:var(--pr);transform:skewX(var(--skew));
background:var(--raise);border:2px solid var(--line);transition:background-color .35s,border-color .35s}
.plate{min-width:0;overflow:hidden}
.plate>*{transform:skewX(calc(-1 * var(--skew)));min-width:0}
.vword{font-family:var(--cond);font-style:var(--vit);font-weight:var(--vw);font-size:calc(var(--vs) * clamp(46px,6vw,74px));line-height:.9;text-transform:var(--case);letter-spacing:.005em;color:var(--mute);white-space:nowrap}
.vword .g{font-style:normal;font-size:.72em;margin-right:.12em;vertical-align:.06em}
.vtag{margin-top:6px;font:600 14px/1.2 var(--body);color:var(--mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.vtag[hidden]{display:none}
.deck[data-state=up] .plate{background:var(--up);border-color:var(--up)}
.deck[data-state=dn] .plate{background:var(--dn);border-color:var(--dn)}
.deck[data-state=out] .plate{background:transparent;border-color:var(--amber)}
.deck[data-state=up] .vword,.deck[data-state=dn] .vword,.deck[data-state=up] .vtag,.deck[data-state=dn] .vtag{color:var(--on)}
.deck[data-state=out] .vword{color:var(--amber)}
.deck[data-state=chop] .plate{background:repeating-linear-gradient(135deg,var(--raise) 0 10px,var(--panel) 10px 20px);border-style:dashed}
.deck[data-state=chop] .vword{color:var(--ink)}
.deck[data-state=maybe] .plate{border-color:color-mix(in srgb,var(--ink) 35%,var(--line))}
.deck[data-state=maybe] .vtag{color:var(--ink)}
.plate.flash{animation:flash .9s ease-out}
@keyframes flash{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--ink) 70%,transparent)}100%{box-shadow:0 0 0 18px transparent}}
.clock{display:flex;flex-direction:column;justify-content:center;align-items:flex-end;min-width:118px}
.clock .k{font-size:13px;color:var(--mute)}
.tau{font:800 50px/1 var(--cond);letter-spacing:.01em}
.clock.end .tau{color:var(--amber)}
.track{width:100%;height:5px;margin-top:8px;border-radius:3px;background:var(--well);overflow:hidden}
.track i{display:block;height:100%;width:0;background:var(--ink);transition:width .5s}
.clock.end .track i{background:var(--amber)}

.press{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:center;gap:12px;margin-top:12px}
.press .pv{display:none}
.pk{font-size:13px;color:var(--mute)}
.pbar{position:relative;height:10px;border-radius:5px;background:var(--well);border:1px solid var(--line)}
.pz{position:absolute;left:50%;top:-4px;bottom:-4px;width:2px;margin-left:-1px;background:var(--mute)}
.pf{position:absolute;top:0;bottom:0;left:50%;width:0;border-radius:5px;transition:left .4s,width .4s,background-color .3s}
.pv{font:700 20px/1 var(--cond);text-align:right;white-space:nowrap}
.gate{margin:6px 0 0;font-size:13px;color:var(--mute)}.gate b{font-weight:600;color:var(--ink)}.gate .ok{color:var(--up)}.gate .no{color:var(--dn)}
.scalps{display:flex;align-items:center;gap:14px;margin-top:8px;padding:8px 14px;border-radius:var(--r);background:var(--panel);border:3px dashed var(--amber)}
.scalps[hidden],.scalp[hidden]{display:none}
.sh{margin:0;white-space:nowrap;font:400 clamp(22px,2.4vw,30px)/1 "Shrikhand",var(--cond);color:var(--amber);letter-spacing:.01em}
.sgrid{flex:1;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:10px}
.scalp{display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:6px 14px;border-radius:18px;background:var(--raise);border:2px solid var(--line)}
.scalp[data-s=up]{border-color:var(--up)}.scalp[data-s=dn]{border-color:var(--dn)}
/* marquee lights: a ring of bulbs chases round the box while a call or scalp is live */
.panel,.scalp{position:relative}
.lights{position:absolute;left:-6px;top:-6px;width:calc(100% + 12px);height:calc(100% + 12px);pointer-events:none;overflow:visible;opacity:0;transition:opacity .35s;z-index:3;--lc:var(--up)}
.lights rect{x:calc(6px - var(--bw,3px) / 2);y:calc(6px - var(--bw,3px) / 2);width:calc(100% - 12px + var(--bw,3px));height:calc(100% - 12px + var(--bw,3px));rx:calc(var(--lr,16px) - var(--bw,3px) / 2);fill:none;stroke-linecap:round}
.lights .lb{stroke:var(--lc);stroke-width:4.5;stroke-dasharray:0 14;opacity:.55}
.lights .la{stroke:#fffbe8;stroke-width:5.5;stroke-dasharray:0 42;filter:drop-shadow(0 0 3px var(--lc)) drop-shadow(0 0 6px var(--lc));animation:chase .45s steps(3) infinite}
@keyframes chase{to{stroke-dashoffset:-42}}
.panel .lights{--lr:var(--r);--bw:3px}.scalp .lights{--lr:18px;--bw:2px}
.panel[data-call=up] .lights,.panel[data-call=dn] .lights,.scalp[data-s=up] .lights,.scalp[data-s=dn] .lights{opacity:1}
.panel[data-call=dn] .lights,.scalp[data-s=dn] .lights{--lc:var(--dn)}
/* waiting: soft white lights drift slowly round the panel; amber after a call ends */
.panel:not([data-call=up]):not([data-call=dn]):not([data-call=out]){border-color:#fffaf4;box-shadow:0 0 10px rgba(255,250,244,.18)}
.panel:not([data-call=up]):not([data-call=dn]) .lights{opacity:1;--lc:#ffffff}
.panel:not([data-call=up]):not([data-call=dn]) .lights .lb{opacity:.7;stroke-width:4.6;stroke:#ffffff}
.panel:not([data-call=up]):not([data-call=dn]) .lights .la{opacity:1;stroke-width:6;stroke:#ffffff;animation-duration:2.4s;filter:drop-shadow(0 0 3px #fff) drop-shadow(0 0 7px rgba(255,255,255,.85))}
.panel[data-call=out] .lights{--lc:var(--amber)}
@media (prefers-reduced-motion:reduce){.lights .la{animation:none}}
.st{display:flex;align-items:baseline;gap:10px}
.sm{font:800 18px/1 var(--body);color:var(--mute)}
.sd{font:900 22px/1 var(--body);white-space:nowrap}
.scalp[data-s=up] .sd{color:var(--up)}.scalp[data-s=dn] .sd{color:var(--dn)}
.sc{font:900 22px/1 var(--body)}
.sn{display:flex;gap:16px;margin:0}
.sn .k{font-size:11px;color:var(--mute)}.sn .v{font:800 20px/1.1 var(--body)}
.sx{margin:0;font-size:14px;font-weight:700}.sx:empty{display:none}
.lag{margin-top:12px;padding:10px 14px;border-radius:10px;background:var(--raise);border:2px dashed var(--ink)}
.lag[hidden]{display:none}
.lag[data-s=up]{border-color:var(--up)}.lag[data-s=dn]{border-color:var(--dn)}.lag[data-s=done]{border-color:var(--line);border-style:solid}
.lh1{display:flex;justify-content:space-between;align-items:baseline;gap:10px}
.lt{font-family:var(--cond);font-style:var(--vit);font-weight:var(--vw);font-size:24px;line-height:1.1;text-transform:var(--case)}
.lag[data-s=up] .lt{color:var(--up)}.lag[data-s=dn] .lt{color:var(--dn)}
.lc{font:700 22px/1 var(--cond)}
.lx{margin:4px 0 0;font-size:14px}
.note{margin:10px 0 0;font-size:15px;line-height:1.5;color:var(--ink);max-width:72ch}
.conf{margin-top:4px;font-size:13px;color:var(--mute)}.conf[hidden]{display:none}

/* call numbers */
.calls{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;margin-top:12px;border-radius:10px;overflow:hidden;background:var(--line);border:1px solid var(--line)}
.calls[hidden]{display:none}
.calls div{background:var(--raise);padding:9px 12px;display:flex;flex-direction:column;justify-content:space-between;gap:4px}
.calls .k{font-size:12px;color:var(--mute);line-height:1.3}
.calls .v{font:700 28px/1.1 var(--cond)}
.calls .v.ok{color:var(--up)}.calls .v.bad{color:var(--dn)}.calls .v.warn{color:#ffc561}

/* tabs for the detail views */
.more{margin-top:14px;border-top:1px solid var(--line);padding-top:10px}
.more>summary{cursor:pointer;font-size:14px;font-weight:600;color:var(--mute);list-style:none}
.more>summary::-webkit-details-marker{display:none}
.more>summary::before{content:"▸ ";}.more[open]>summary::before{content:"▾ ";}
.checks{margin-top:8px}
.tabs{display:flex;gap:4px;margin-top:16px;border-bottom:1px solid var(--line);overflow-x:auto}
.tabs button{font:600 14px/1 var(--body);padding:10px 12px;border:0;border-bottom:2px solid transparent;background:none;color:var(--mute);cursor:pointer;white-space:nowrap}
.tabs button[aria-selected=true]{color:var(--ink);border-bottom-color:var(--ink)}
.tp{padding-top:12px}.tp[hidden]{display:none}
.cap{margin:10px 0 0;font-size:13px;color:var(--mute)}

.sides{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.side{padding:12px 14px;border-radius:10px;background:var(--raise);border:1.5px solid transparent}
.side.pick[data-s=up]{border-color:var(--up)}.side.pick[data-s=dn]{border-color:var(--dn)}
.side .top{display:flex;justify-content:space-between;align-items:baseline}
.side h3{margin:0;font:700 20px/1 var(--cond)}
.side[data-s=up] h3{color:var(--up)}.side[data-s=dn] h3{color:var(--dn)}
.side .ch{font:800 34px/1 var(--cond)}
dl{margin:8px 0 0}
dl div{display:flex;justify-content:space-between;padding:5px 0;border-top:1px solid var(--line)}
dt{color:var(--mute);font-size:14px}
dd{margin:0;font-weight:600}

.meta{font-size:14px;margin:0 0 8px}
.ladder{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.lh{font-size:12px;color:var(--mute);margin-bottom:4px}
.lv{position:relative;display:flex;justify-content:space-between;padding:3px 7px;font-size:13px;border-radius:4px;overflow:hidden;margin-bottom:2px}
.lv i{position:absolute;left:0;top:0;bottom:0;opacity:.25}
.lv span{position:relative}

.pats{list-style:none;margin:0;padding:0}
.pats li{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;padding:7px 0;border-top:1px solid var(--line);font-size:14px}
.pats li:first-child{border-top:0}
.tag{padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--line);color:var(--mute)}
.tag.bull{color:var(--up);border-color:var(--up)}.tag.bear{color:var(--dn);border-color:var(--dn)}
.pats .ago{color:var(--mute);font-size:13px;margin-left:auto}
.pats .d{flex-basis:100%;color:var(--mute);font-size:13px}
.rows p{margin:0;padding:8px 0;border-top:1px solid var(--line);font-size:14px}
.rows p:first-child{border-top:0;padding-top:0}
.rows b{font-weight:600}

/* settings */
details{margin-top:24px;border-top:1px solid var(--line);padding-top:14px}
summary{cursor:pointer;font-weight:600}
.opt{display:block;margin-top:14px}
.opt small{display:block;color:var(--mute);font-size:13px}
.opt input[type=checkbox]{accent-color:var(--up);margin-right:8px}
.ovrow{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}
input[type=text],select{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--well);color:var(--ink)}
input[type=text]{width:180px}
.btn{font:600 15px var(--body);padding:8px 16px;border:0;border-radius:8px;background:var(--ink);color:var(--on);cursor:pointer}
button:focus-visible,summary:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.snd{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:5;font:700 15px var(--body);padding:10px 18px;border:0;border-radius:999px;background:#ff8fb1;color:#2b1b17;cursor:pointer;box-shadow:0 6px 0 #1c100d}
.snd[hidden]{display:none}
.foot{margin:16px 0 0;font-size:13px;color:var(--mute)}

.donuthead,.ring{display:none}
:root[data-style=donut]{--stage:#2b1b17;--panel:#36231d;--raise:#442c24;--well:#2f1f1a;--line:#56392e;--ink:#fff1e8;--mute:#c9a99a;
--up:#7fe0b0;--dn:#ff6f91;--amber:#ffc561;--band:#d9a0c0;--on:#2b1b17;--focus:#ffc561;
--cond:"Nunito",system-ui,sans-serif;--body:"Nunito",system-ui,sans-serif;--skew:0deg;--r:28px;--pr:999px;--vit:normal;--vs:.86;--vw:900;--case:none}
:root[data-style=donut] .donuthead{display:flex;align-items:center;justify-content:center;gap:clamp(12px,3vw,40px);padding:calc(22px + clamp(18px,2.9vw,38px)) 16px 26px;margin:-14px -16px 16px;
background:var(--well) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='90'%3E%3Cg stroke-linecap='round' stroke-width='5'%3E%3Cline x1='10' y1='12' x2='22' y2='18' stroke='%23ff8fb1'/%3E%3Cline x1='60' y1='8' x2='64' y2='21' stroke='%237fe0b0'/%3E%3Cline x1='98' y1='30' x2='110' y2='24' stroke='%23ffc561'/%3E%3Cline x1='30' y1='55' x2='36' y2='67' stroke='%2391b8ff'/%3E%3Cline x1='78' y1='62' x2='91' y2='66' stroke='%23fff1e8'/%3E%3Cline x1='8' y1='80' x2='18' y2='72' stroke='%23ffc561'/%3E%3Cline x1='52' y1='38' x2='60' y2='44' stroke='%23c39bff'/%3E%3C/g%3E%3C/svg%3E") repeat;border-bottom:6px solid #ff8fb1;border-radius:0 0 40px 40px}
:root[data-style=donut] .dnut{width:clamp(84px,13vw,170px);height:auto;flex:none;filter:drop-shadow(0 5px 0 rgba(0,0,0,.35))}
:root[data-style=donut] .dtitle{font:700 clamp(42px,8.4vw,100px)/1 "Fredoka","Nunito",system-ui,sans-serif;font-style:normal;letter-spacing:.005em;position:relative;
 color:#1c100d;-webkit-text-stroke:.12em #1c100d;text-shadow:0 5px 0 #1c100d}
/* the pink (same top-to-bottom gradient as the Stock Scanner title) sits on a copy on top of the dark outline */
:root[data-style=donut] .dtitle::after{content:attr(data-text);position:absolute;inset:0;color:transparent;-webkit-text-stroke:0;text-shadow:none;
 background:linear-gradient(180deg,#ff95bf 22%,#ff5391 80%);-webkit-background-clip:text;background-clip:text}
:root[data-style=donut] .dsub{display:inline-block;margin-top:10px;padding:5px 14px;border-radius:999px;background:var(--stage);font:700 clamp(13px,1.6vw,17px)/1.3 var(--body);color:var(--ink)}
:root[data-style=donut] .donuthead>div{text-align:center}
:root[data-style=donut] .mark{display:none}
:root[data-style=donut] .dnut.r{transform:scaleX(-1) rotate(-12deg)}:root[data-style=donut] .dnut:not(.r){transform:rotate(-12deg)}
:root[data-style=donut] .bar{display:grid;grid-template-columns:1fr auto 1fr;justify-content:normal}
:root[data-style=donut] .bar .lefty{justify-self:start;display:flex;align-items:center;gap:12px;min-width:0}
:root[data-style=donut] .bar .fine{margin-right:0}
.assets{display:inline-flex;padding:3px;border-radius:999px;background:var(--raise);border:1px solid var(--line);flex:none}
.assets button{font:800 13px/1 var(--body);color:var(--mute);background:none;border:0;border-radius:999px;padding:6px 14px;cursor:pointer}
.assets button:hover{color:var(--ink)}
.assets button:focus-visible{outline:2px solid var(--focus);outline-offset:1px}
.assets button[aria-pressed=true][data-a=btc]{background:#ff8fb1;color:#2b1b17}
.assets button[aria-pressed=true][data-a=gold]{background:#ffc561;color:#2b1b17}
:root[data-style=donut] .bar .radiobox{justify-self:center}
:root[data-style=donut] .bar .live{justify-self:end}
:root[data-style=donut] .meter{display:none}
:root[data-style=donut] .ring{display:block;position:relative;width:112px;height:112px;align-self:center}
:root[data-style=donut] .ring svg{width:100%;height:100%;display:block}
:root[data-style=donut] .glz path{transition:fill .3s}
:root[data-style=donut] .rv{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;font:900 20px/1 var(--body);color:var(--ink)}
:root[data-style=donut] .rv .rl{font:800 11px/1 var(--body);letter-spacing:.02em}
:root[data-style=donut] .deck{grid-template-columns:112px minmax(0,1fr) auto}
:root[data-style=donut] .panel{border-width:3px}
:root[data-style=donut] .panel[data-call=up]{box-shadow:0 0 0 6px color-mix(in srgb,var(--up) 22%,transparent)}
:root[data-style=donut] .panel[data-call=dn]{box-shadow:0 0 0 6px color-mix(in srgb,var(--dn) 22%,transparent)}
:root[data-style=donut] .calls,:root[data-style=donut] .chart{border-radius:20px}
:root[data-style=donut] .lag{border-radius:20px}
@media(max-width:700px){:root[data-style=donut] .deck{grid-template-columns:84px minmax(0,1fr) auto}:root[data-style=donut] .ring{width:84px;height:84px}:root[data-style=donut] .rv{font-size:16px}
:root[data-style=donut] .donuthead{gap:10px;padding:30px 12px 18px}:root[data-style=donut]{--vs:.6}:root[data-style=donut] .clock{min-width:70px}:root[data-style=donut] .tau{font-size:34px}}
/* five looks, picked from the Style menu */
:root[data-style=terminal]{--stage:#0d0b07;--panel:#14110b;--raise:#1e1910;--well:#0f0d08;--line:#3a3020;--ink:#ffcf6b;--mute:#a88a52;
--up:#6cf08f;--dn:#ff6a4d;--amber:#ffb000;--band:#8a7a50;--on:#0d0b07;--focus:#ffe2a0;
--cond:"IBM Plex Mono",ui-monospace,monospace;--body:"IBM Plex Mono",ui-monospace,monospace;--skew:0deg;--r:2px;--pr:2px;--vit:normal;--vs:.62;--vw:700}
:root[data-style=terminal] .plate{border-width:1px}
:root[data-style=terminal] .facts .ptb{font-size:clamp(28px,3.2vw,38px)}
:root[data-style=terminal] .facts .v{font-size:22px}
:root[data-style=terminal] .panel{border-width:1px}
:root[data-style=studio]{color-scheme:light;--stage:#e8edf3;--panel:#ffffff;--raise:#f1f4f8;--well:#f7f9fb;--line:#d8dfe8;--ink:#0f1723;--mute:#5d6b7c;
--up:#08875a;--dn:#cf2f48;--amber:#b46a00;--band:#7a93c2;--on:#ffffff;--focus:#2563eb;
--cond:"Manrope",system-ui,sans-serif;--body:"Manrope",system-ui,sans-serif;--skew:0deg;--r:22px;--pr:18px;--vit:normal;--vs:.82;--vw:800;--case:none}
:root[data-style=studio] .panel{border-width:1px;box-shadow:0 1px 2px rgba(15,23,35,.06),0 8px 24px rgba(15,23,35,.06)}
:root[data-style=arcade]{--stage:#120720;--panel:#1b0c30;--raise:#281245;--well:#150927;--line:#3f2366;--ink:#f4ebff;--mute:#a58fcc;
--up:#29f0d0;--dn:#ff3d8b;--amber:#ffd23d;--band:#8a6cff;--on:#120720;--focus:#ffd23d;
--cond:"Chakra Petch",sans-serif;--body:"Chakra Petch",sans-serif;--skew:-12deg;--r:6px;--pr:4px;--vit:italic;--vs:.9;--vw:700}
:root[data-style=arcade] .deck[data-state=up] .plate{box-shadow:0 0 30px color-mix(in srgb,var(--up) 55%,transparent)}
:root[data-style=arcade] .deck[data-state=dn] .plate{box-shadow:0 0 30px color-mix(in srgb,var(--dn) 55%,transparent)}
:root[data-style=arcade] .panel[data-call=up]{box-shadow:0 0 24px color-mix(in srgb,var(--up) 30%,transparent)}
:root[data-style=arcade] .panel[data-call=dn]{box-shadow:0 0 24px color-mix(in srgb,var(--dn) 30%,transparent)}
:root[data-style=graphite]{--stage:#1c1e22;--panel:#23262b;--raise:#2b2f35;--well:#1f2226;--line:#363b42;--ink:#e8eaed;--mute:#8b929c;
--up:#5fd4a0;--dn:#f2777f;--amber:#e9b872;--band:#7f8ea3;--on:#1c1e22;--focus:#b8c4d6;
--cond:"Space Grotesk",system-ui,sans-serif;--body:"Space Grotesk",system-ui,sans-serif;--skew:0deg;--r:12px;--pr:10px;--vit:normal;--vs:.8;--vw:600;--case:none}
:root[data-style=graphite] .panel{border-width:1px}
:root[data-style=graphite] .deck[data-state=up] .plate,:root[data-style=graphite] .deck[data-state=dn] .plate{background:transparent}
:root[data-style=graphite] .deck[data-state=up] .vword,:root[data-style=graphite] .deck[data-state=up] .vtag{color:var(--up)}
:root[data-style=graphite] .deck[data-state=dn] .vword,:root[data-style=graphite] .deck[data-state=dn] .vtag{color:var(--dn)}
:root[data-style=graphite] .mark span,:root[data-style=graphite] .mark b{color:inherit}
.stylepick select{padding:6px 8px;font-size:14px;border-radius:999px}
@media(max-width:700px){
.panel{padding:12px}
.facts{grid-template-columns:1fr 1fr}.facts .f1{grid-column:1/-1}.facts .f2{text-align:left}
.dec{order:-1;margin-top:12px}.deck{grid-template-columns:14px minmax(0,1fr) auto;gap:10px}
.ph{order:-2}
.plate{padding:10px 14px}
.clock{min-width:84px}.tau{font-size:40px}
.calls{grid-template-columns:1fr 1fr}
.chart canvas{height:300px}.tv{height:360px}
.side .ch{font-size:28px}
}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
/* one screen, no scrolling, on a computer-sized window */
@media(min-width:1000px) and (min-height:620px){
html,body{height:100%;overflow:hidden}
main{height:100vh;display:flex;flex-direction:column;padding-bottom:10px}
:root[data-style=donut] .donuthead{padding:calc(10px + clamp(13px,2.6vh,30px)) 16px 14px;margin-bottom:8px;border-bottom-width:5px}
:root[data-style=donut] .dtitle{font-size:clamp(34px,6.4vh,84px)}
:root[data-style=donut] .dnut{width:clamp(60px,11.5vh,130px)}
:root[data-style=donut] .dsub{margin-top:6px;font-size:14px;padding:3px 12px}
.maint,.soon{margin-bottom:8px;padding-top:8px;padding-bottom:8px}
.bar{padding-bottom:6px}
.panels{flex:1;min-height:0;margin-top:8px}
.panel{min-height:0;overflow:hidden;overflow:clip;overflow-clip-margin:8px;padding-top:10px;padding-bottom:12px}
.facts{margin-top:8px}
.tv{flex:1;min-height:140px;height:auto;margin-top:8px}
.dec{margin-top:10px}
.calls{margin-top:8px}.calls div{padding:6px 12px}.calls .v{font-size:24px}
.press{margin-top:8px}
.tv{min-height:90px}
}
@media(min-width:1000px) and (min-height:620px) and (max-height:860px){
:root[data-style=donut]{--vs:.62}
:root[data-style=donut] .ring{width:84px;height:84px}:root[data-style=donut] .deck{grid-template-columns:84px minmax(0,1fr) auto}
:root[data-style=donut] .rv{font-size:16px}
.tau{font-size:38px}.clock{min-width:90px}
.facts .ptb{font-size:clamp(26px,3.6vh,36px)}.facts .v{font-size:20px}
.ph h2{font-size:24px}.rec .wl{font-size:20px}
.calls .v{font-size:20px}.calls .k{font-size:11px}
:root[data-style=donut] .dsub{display:none}
:root[data-style=donut] .dnut{width:64px}:root[data-style=donut] .dtitle{font-size:40px}
.tv{min-height:70px}.panel{padding-top:8px;padding-bottom:8px}.facts{margin-top:4px}.dec{margin-top:6px}.press{margin-top:6px}.calls{margin-top:6px}.calls div{padding:4px 10px}
}
@media (max-width:700px){
:root[data-style=donut] .bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px}
:root[data-style=donut] .bar .lefty{display:contents}
:root[data-style=donut] .bar .fine{order:9;flex-basis:100%;font-size:11px;text-align:center}
.scalps{flex-wrap:wrap;justify-content:center}
.scalps .sgrid{width:100%}
}
</style></head><body><main>

<div class="donuthead" aria-hidden="false">
<svg class="dnut" viewBox="0 0 100 100" aria-hidden="true"><circle cx="50" cy="52" r="40" fill="#d99a5e"/><path d="M50 14c21 0 38 15 38 36 0 6-5 6-8 3-4-4-7 3-11 1-4-2-6 4-11 2-4-2-7 3-11 1-5-3-7 3-11 0-4-3-8 3-11 0-4-2-7 3-10-1C14 30 29 14 50 14z" fill="#ff8fb1"/><circle cx="50" cy="48" r="12" fill="var(--stage)"/><g stroke-width="4" stroke-linecap="round"><line x1="30" y1="30" x2="36" y2="27" stroke="#fff1e8"/><line x1="62" y1="25" x2="67" y2="30" stroke="#7fe0b0"/><line x1="72" y1="44" x2="78" y2="41" stroke="#ffc561"/><line x1="25" y1="46" x2="28" y2="52" stroke="#91b8ff"/><line x1="45" y1="22" x2="51" y2="22" stroke="#c39bff"/></g></svg>
<div><div class="dtitle" data-text="Hole Lotta Profit">Hole Lotta Profit</div><div class="dsub" id="dsub">Fresh BTC Up or Down calls, baked every 5 and 15 minutes</div></div>
<svg class="dnut r" viewBox="0 0 100 100" aria-hidden="true"><circle cx="50" cy="52" r="40" fill="#d99a5e"/><path d="M50 14c21 0 38 15 38 36 0 6-5 6-8 3-4-4-7 3-11 1-4-2-6 4-11 2-4-2-7 3-11 1-5-3-7 3-11 0-4-3-8 3-11 0-4-2-7 3-10-1C14 30 29 14 50 14z" fill="#ff8fb1"/><circle cx="50" cy="48" r="12" fill="var(--stage)"/><g stroke-width="4" stroke-linecap="round"><line x1="30" y1="30" x2="36" y2="27" stroke="#fff1e8"/><line x1="62" y1="25" x2="67" y2="30" stroke="#7fe0b0"/><line x1="72" y1="44" x2="78" y2="41" stroke="#ffc561"/><line x1="25" y1="46" x2="28" y2="52" stroke="#91b8ff"/><line x1="45" y1="22" x2="51" y2="22" stroke="#c39bff"/></g></svg>
</div>
<div class="winfx" id="winfx" hidden aria-live="assertive"><div class="wglow"></div><div class="wrays"></div><div class="wring"></div><div class="wring b"></div><div class="wring c"></div><canvas class="wconf" id="wconf"></canvas>
<div class="wbox"><svg class="wdn" viewBox="0 0 100 100" aria-hidden="true"><circle cx="50" cy="52" r="40" fill="#d99a5e"/><path d="M50 14c21 0 38 15 38 36 0 6-5 6-8 3-4-4-7 3-11 1-4-2-6 4-11 2-4-2-7 3-11 1-5-3-7 3-11 0-4-3-8 3-11 0-4-2-7 3-10-1C14 30 29 14 50 14z" fill="#ff8fb1"/><circle cx="50" cy="48" r="12" fill="var(--stage)"/><g stroke-width="4" stroke-linecap="round"><line x1="30" y1="30" x2="36" y2="27" stroke="#fff1e8"/><line x1="62" y1="25" x2="67" y2="30" stroke="#7fe0b0"/><line x1="72" y1="44" x2="78" y2="41" stroke="#ffc561"/><line x1="25" y1="46" x2="28" y2="52" stroke="#91b8ff"/><line x1="45" y1="22" x2="51" y2="22" stroke="#c39bff"/></g></svg><div class="wtxt">Ka-ching!</div><div class="wsub" id="wsub"></div></div></div>
<div class="maint" id="maint" role="alert" hidden><b class="mt" id="mtitle">Polymarket US is down for maintenance</b><b class="mw" id="mwhen"></b></div>
<div class="soon" id="msoon" hidden></div>
<div class="rail l" id="railL" aria-hidden="true"></div><div class="rail r" id="railR" aria-hidden="true"></div>
<header class="bar">
<h1 class="mark">BTC <span>Up</span> or <b>Down</b></h1>
<div class="lefty"><div class="assets" role="group" aria-label="Market"><button type="button" data-a="btc" aria-pressed="true">BTC</button><button type="button" data-a="gold" aria-pressed="false">Gold</button></div>
<span class="fine">Signal only, never places orders. Not financial advice. VERSION_TAG</span><button type="button" class="upd" id="upd" title="Install the newest btc5_signal.py from the bot's folder">Update</button><button type="button" class="upd ord" id="ordbtn" aria-expanded="false" aria-controls="orders" title="Show HLP Orders (your order app) beside the dashboard">📈 Orders</button></div>
<div class="radiobox"><button type="button" class="radio" id="radio" aria-pressed="true" title="Turn Donut Radio on or off"><span class="eq"><i></i><i></i><i></i></span><span class="rlab">Donut Radio</span><span class="rtxt" id="rtxt">Donut Radio</span></button><button type="button" class="xmas" id="xmas" aria-pressed="false" title="Christmas music">🎄</button></div>
<div class="live" id="live"><span class="dot"></span><span id="livetxt">Connecting</span></div>
</header>

<section class="scalps" id="scalps" hidden aria-live="polite"><h2 class="sh">Quick Scalp</h2><div class="sgrid">
<article class="scalp" id="sc-5" hidden><svg class="lights" aria-hidden="true"><rect class="lb"/><rect class="la"/></svg><div class="st"><b class="sm">5 min</b><b class="sd" id="scd-5"></b><span class="sc c" id="scc-5"></span></div>
<div class="sn"><div><div class="k">Buy up to</div><div class="v c" id="scb-5"></div></div><div><div class="k">Sell at</div><div class="v c" id="scs-5"></div></div><div><div class="k">Price now</div><div class="v c" id="scp-5"></div></div></div><p class="sx" id="scx-5"></p></article>
<article class="scalp" id="sc-15" hidden><svg class="lights" aria-hidden="true"><rect class="lb"/><rect class="la"/></svg><div class="st"><b class="sm">15 min</b><b class="sd" id="scd-15"></b><span class="sc c" id="scc-15"></span></div>
<div class="sn"><div><div class="k">Buy up to</div><div class="v c" id="scb-15"></div></div><div><div class="k">Sell at</div><div class="v c" id="scs-15"></div></div><div><div class="k">Price now</div><div class="v c" id="scp-15"></div></div></div><p class="sx" id="scx-15"></p></article>
</div></section>
<div class="panels" id="panels"></div>

<template id="tpl"><section class="panel" id="panel-@" aria-label="@-minute market"><svg class="lights" aria-hidden="true"><rect class="lb"/><rect class="la"/></svg>
<div class="ph"><h2 id="h1-@">5 min<small id="winlbl-@" hidden></small></h2><span class="cs" id="cs-@" hidden></span>
<div class="rec"><span>Calls</span><b class="wl c" id="rec-@">0–0</b><b class="pct c" id="pct-@"></b><span id="strk-@" hidden></span></div><button type="button" class="minb" id="minb-@" hidden aria-expanded="true" aria-controls="panel-@">Hide</button><div class="rec rs" id="srecbox-@" title="Quick scalps: a win is a sell above the price you paid"><span>Scalps</span><b class="wl" id="srec-@">0–0</b><b class="pct" id="spct-@"></b></div></div>

<div class="facts">
<div class="f1"><div class="k">Price to beat <span id="opsrc-@"></span></div><div class="ptb c" id="op-@">–</div></div>
<div class="f2" hidden><div class="k" id="pxk-@">BTC now</div><div class="v c" id="px-@">–</div></div>
<div class="r"><div class="k">Gap</div><div class="v c" id="gap-@">–</div></div>
</div>
<div id="errs-@" class="banner" role="status" hidden></div>

<div class="chart"><span class="lock" id="lock-@" hidden></span><canvas id="chart-@" role="img" aria-label="BTC candlestick chart"></canvas></div>
<div class="tv" id="tv-@" hidden></div>
<p class="tvnote" id="tvnote-@" hidden><a href="https://www.tradingview.com/chart/?symbol=COINBASE%3ABTCUSD" target="_blank" rel="noopener">Open in TradingView</a></p>

<div class="dec">
<div class="deck" id="deck-@" data-state="wait">
<div class="ring" id="ring-@"><svg viewBox="0 0 120 120" aria-hidden="true"><circle cx="60" cy="62.5" r="44" fill="none" stroke="#1c100d" stroke-opacity=".35" stroke-width="27"/><circle cx="60" cy="60" r="44" fill="none" stroke="#d8995a" stroke-width="26"/><circle cx="60" cy="60" r="56.3" fill="none" stroke="#b9773f" stroke-width="2" opacity=".75"/><circle cx="60" cy="60" r="31.7" fill="none" stroke="#b9773f" stroke-width="2" opacity=".75"/><g class="glz" id="glz-@"></g></svg><b class="rv" id="rv-@">–</b></div>
<div class="meter" role="img" id="meter-@" aria-label="Model confidence"><div class="fill" id="fill-@"></div><i class="t80"></i><i class="t95"></i></div>
<div class="plate" id="plate-@"><div class="vword" id="verdict-@" aria-live="polite">Getting ready</div><div class="vtag" id="vtag-@" hidden></div></div>
<div class="clock" id="clock-@"><div class="k">Time left</div><div class="tau c" id="tau-@">–:––</div><div class="track"><i id="trk-@"></i></div></div>
</div>
<div class="press" id="press-@"><span class="pk">Spot pressure</span><div class="pbar" role="img" id="pbar-@" aria-label="Spot pressure"><i class="pz"></i><i class="pf" id="pf-@"></i></div><b class="pv c" id="pv-@">–</b></div>
<div class="calls" id="limits-@" hidden>
<div><div class="k">Pay up to</div><div class="v c" id="l1-@">–</div></div>
<div><div class="k">Price now</div><div class="v c" id="l2-@">–</div></div>
<div><div class="k" id="l4k-@">Hold until</div><div class="v c" id="l4-@">–</div></div>
<div><div class="k" id="l3k-@">Get out if BTC</div><div class="v c" id="l3-@">–</div></div>
</div>
</div>

<details class="more" id="more-@"><summary>Details</summary>
<p class="note" id="status-@"></p>
<div class="conf" id="conf-@" hidden></div>
<div class="checks">
<p class="gate" id="gate-@"></p>
<p class="gate" id="stc-@"></p>
<p class="gate" id="dec-@"></p>
<p class="gate" id="vol-@"></p>
<p class="gate" id="cost-@"></p>
<p class="gate" id="skp-@"></p>
</div>
<div class="tabs" role="tablist" aria-label="Details">
<button type="button" role="tab" data-t="sides" aria-selected="true">Up and Down</button>
<button type="button" role="tab" data-t="book" aria-selected="false">Order book</button>
<button type="button" role="tab" data-t="pats" aria-selected="false">Patterns</button>
<button type="button" role="tab" data-t="data" aria-selected="false">Market data</button>
</div>
<div class="tp" data-p="sides" role="tabpanel">
<div class="sides">
<article id="cu-@" class="side" data-s="up"><div class="top"><h3>▲ Up</h3><div class="ch c" id="u1-@">–</div></div>
<dl><div><dt>Price</dt><dd class="num" id="u2-@">–</dd></div><div><dt>Net profit if right</dt><dd class="num" id="u3-@">–</dd></div><div><dt>Worth paying up to</dt><dd class="num" id="u4-@">–</dd></div></dl></article>
<article id="cd-@" class="side" data-s="dn"><div class="top"><h3>▼ Down</h3><div class="ch c" id="d1-@">–</div></div>
<dl><div><dt>Price</dt><dd class="num" id="d2-@">–</dd></div><div><dt>Net profit if right</dt><dd class="num" id="d3-@">–</dd></div><div><dt>Worth paying up to</dt><dd class="num" id="d4-@">–</dd></div></dl></article>
</div>
</div>
<div class="tp" data-p="book" role="tabpanel" hidden>
<p class="meta" id="bkmeta-@">Order book not read yet.</p>
<div class="ladder"><div><div class="lh">Buyers of Up</div><div id="bkb-@"></div></div><div><div class="lh">Sellers of Up</div><div id="bko-@"></div></div></div>
</div>
<div class="tp" data-p="pats" role="tabpanel" hidden>
<ul id="pats-@" class="pats"></ul>
</div>
<div class="tp rows" data-p="data" role="tabpanel" hidden>
<p id="b5-@"></p><p id="lagstat-@"></p><p id="prparts-@"></p><p id="basis-@"></p><p id="lead-@"></p><p id="flow-@"></p>
<p id="m15note-@" hidden>15-minute market: I couldn't confirm how Polymarket US settles it. The model assumes the same final-minute average as the 5-minute market, so treat its last-minute numbers with extra caution.</p>
</div>
</details>
</section></template>

<button type="button" class="snd" id="sndon" hidden>🔈 Click to turn on sounds and radio</button>
</main><aside class="orders" id="orders" hidden aria-label="HLP Orders"><button type="button" class="ordx" id="ordx" aria-label="Close HLP Orders" title="Close (Esc)">✕</button><div class="ordbody"><iframe id="ordframe" title="HLP Orders" referrerpolicy="no-referrer"></iframe><div class="ordoff" id="ordoff" hidden><p><b>HLP Orders isn't running.</b></p><p>Start it with <b>Start HLP Orders</b> in your bot folder, and it will show up here.</p><button type="button" class="upd" id="ordretry">Try again</button></div></div></aside>
<script>
const $=id=>document.getElementById(id);
const c=x=>x==null?"–":(x*100).toFixed(x<0.1?1:0)+"¢", pc=x=>x==null?"–":Math.round(x*100)+"%";
const usd=x=>x==null?"–":"$"+x.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const mmss=t=>Math.floor(t/60)+":"+String(t%60).padStart(2,"0");
const tm=(t,sec)=>new Date(t*1000).toLocaleTimeString([],sec?{hour:"numeric",minute:"2-digit",second:"2-digit"}:{hour:"numeric",minute:"2-digit"});
const SRC={polymarket:"from Polymarket",polymarket_us:"from Polymarket US",estimate:"(estimate until the official number loads)",manual:"(your entry)"};
const STEPS=[10,15,20,25,30,40,50,75,100,150,200,300,500,750,1000,1500,2000,3000,5000];
const store=(k,v)=>{try{if(v===undefined)return localStorage.getItem(k);localStorage.setItem(k,v)}catch(e){return null}};
let actx=null;
function ac(){try{if(!actx){actx=new(window.AudioContext||window.webkitAudioContext)();actx.onstatechange=()=>soundCheck()}if(actx.state==="suspended")actx.resume()}catch(e){}return actx}
function tone(a,f,t,d,type,vol,to){const o=a.createOscillator(),g=a.createGain();o.type=type;o.frequency.setValueAtTime(f,t);if(to)o.frequency.exponentialRampToValueAtTime(to,t+d);
g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(vol,t+.012);g.gain.exponentialRampToValueAtTime(.0001,t+d);o.connect(g);g.connect(a.destination);o.start(t);o.stop(t+d+.03)}
const SND={};   // your own sound_up / sound_down / sound_exit / sound_lag files, if they sit next to the script
function loadSounds(){const a=ac();if(!a)return;[["up","up"],["dn","down"],["exit","exit"],["lag","lag"],["win","win"]].forEach(([k,f])=>{
fetch("/sound/"+f).then(r=>r.ok?r.arrayBuffer():null).then(b=>b&&a.decodeAudioData(b)).then(buf=>{if(buf)SND[k]=buf}).catch(()=>{})})}
function chime(kind){try{quipEvent(kind)}catch(e){}if(kind==="win")setTimeout(danceAll,150);duckRadio(kind==="win"?3400:2200);const a=ac();if(!a||a.state!=="running")return;
if(SND[kind]){const s=a.createBufferSource();s.buffer=SND[kind];s.connect(a.destination);s.start();return}
const t=a.currentTime+.02;
if(kind==="up"||kind==="win"){[523.25,659.25,783.99,1046.5].forEach((f,i)=>{tone(a,f,t+i*.07,.4,"triangle",.17);tone(a,f*2,t+i*.07,.22,"sine",.045)});tone(a,2093,t+.3,.6,"sine",.05,2637)}
else if(kind==="dn"){[1046.5,783.99,622.25,523.25].forEach((f,i)=>tone(a,f,t+i*.07,.4,"triangle",.17));tone(a,196,t+.3,.45,"sine",.16,98)}
else if(kind==="lag"){[880,1318.5,1760].forEach((f,i)=>tone(a,f,t+i*.09,.1,"square",.05))}
else{tone(a,659.25,t,.28,"triangle",.16);tone(a,493.88,t+.2,.45,"triangle",.16)}}
function soundCheck(){const a=ac();$("sndon").hidden=!!(a&&a.state==="running");try{radioSync()}catch(e){}}
["pointerdown","keydown"].forEach(ev=>document.addEventListener(ev,()=>{ac();setTimeout(soundCheck,60)}));
$("sndon").onclick=()=>{ac();setTimeout(()=>{soundCheck();chime("up")},60)};
setTimeout(()=>{soundCheck();loadSounds()},800);
// Donut Radio: original lo-fi music generated live in the page (no stream, nothing downloaded)
const RAD={xmas:store("rxmas")==="1",on:store("radio")!=="0",vol:50,bus:null,live:false,timer:null,song:null,step:0,next:0,bar:0,duck:1};
const RN1=["Glazed","Sprinkled","Maple","Cinnamon","Honey","Sugar","Sunny","Frosted","Boston Cream","Jelly","Rainbow","Golden"],RN2=["Morning","Drive","Rush","Bounce","Avenue","Parade","Shift","Lights","Sunrise","Counter","Rooftop","Run"];
const PROGS=[[[0,4,7,14],[7,11,14,19],[9,12,16,21],[5,9,12,17]],[[5,9,12,16],[7,11,14,19],[4,7,11,16],[9,12,16,21]],[[0,4,7,12],[5,9,12,17],[9,12,16,21],[7,11,14,19]],
[[9,12,16,21],[5,9,12,17],[0,4,7,12],[7,11,14,19]],[[0,4,7,14],[2,5,9,14],[5,9,12,17],[7,11,14,19]]];
const STABS=[[0,3,6,10,14],[2,6,10,14],[0,6,8,14],[0,3,8,11,14]],BLINES=[{0:0,3:0,6:12,8:0,10:7,14:12},{0:0,2:0,4:12,6:0,8:7,10:0,12:12,14:10},{0:0,4:0,6:7,8:12,10:0,13:5,14:7},{0:0,3:12,6:0,8:7,11:5,14:4}];
const mf=m=>440*Math.pow(2,(m-69)/12),rnd=a=>a[Math.floor(Math.random()*a.length)];
function radioBus(a){if(RAD.bus)return RAD.bus;const out=a.createGain(),lp=a.createBiquadFilter(),comp=a.createDynamicsCompressor();lp.type="lowpass";lp.frequency.value=2100;lp.Q.value=.4;
out.gain.value=0;out.connect(lp);lp.connect(comp);comp.connect(a.destination);
const len=a.sampleRate*2.2,ir=a.createBuffer(2,len,a.sampleRate);for(let c=0;c<2;c++){const d=ir.getChannelData(c);for(let i=0;i<len;i++)d[i]=(Math.random()*2-1)*Math.pow(1-i/len,3)}
const rev=a.createConvolver();rev.buffer=ir;const rs=a.createGain();rs.gain.value=.18;rs.connect(rev);rev.connect(out);
const dl=a.createDelay(1),fb=a.createGain(),ds=a.createGain();dl.delayTime.value=.42;fb.gain.value=.32;ds.gain.value=.16;ds.connect(dl);dl.connect(fb);fb.connect(dl);dl.connect(out);
const lfo=a.createOscillator(),lg=a.createGain();lfo.frequency.value=.55;lg.gain.value=3;lfo.connect(lg);lfo.start();
const nb=a.createBuffer(1,a.sampleRate*3,a.sampleRate),nd=nb.getChannelData(0);for(let i=0;i<nd.length;i++)nd[i]=(Math.random()*2-1)*.06+(Math.random()<.0007?(Math.random()*2-1)*.9:0);
const cr=a.createBufferSource(),cf=a.createBiquadFilter(),cg=a.createGain();cr.buffer=nb;cr.loop=true;cf.type="highpass";cf.frequency.value=300;cg.gain.value=.025;cr.connect(cf);cf.connect(cg);cg.connect(out);cr.start();
const wn=a.createBuffer(1,a.sampleRate,a.sampleRate),wd=wn.getChannelData(0);for(let i=0;i<wd.length;i++)wd[i]=Math.random()*2-1;
return RAD.bus={out,rs,ds,wow:lg,noise:wn,lp}}
// Christmas station: public-domain carols (all written before 1900), arranged live in the page
const CAROLS=[
{name:"Jingle Bells",bpm:124,meter:4,mel:[[4,1],[4,1],[4,2],[4,1],[4,1],[4,2],[4,1],[7,1],[0,1.5],[2,.5],[4,4],[5,1],[5,1],[5,1.5],[5,.5],[5,1],[4,1],[4,1],[4,.5],[4,.5],[4,1],[2,1],[2,1],[4,1],[2,2],[7,2],
 [4,1],[4,1],[4,2],[4,1],[4,1],[4,2],[4,1],[7,1],[0,1.5],[2,.5],[4,4],[5,1],[5,1],[5,1],[5,1],[5,1],[4,1],[4,1],[4,.5],[4,.5],[7,1],[7,1],[5,1],[2,1],[0,4]]},
{name:"We Wish You a Merry Christmas",bpm:116,meter:3,pick:1,mel:[[-5,1],[0,1],[0,.5],[2,.5],[0,.5],[-1,.5],[-3,1],[-3,1],[-3,1],[2,1],[2,.5],[4,.5],[2,.5],[0,.5],[-1,1],[-5,1],[-5,1],
 [4,1],[4,.5],[5,.5],[4,.5],[2,.5],[0,1],[-3,1],[-5,.5],[-5,.5],[-3,1],[2,1],[-1,1],[0,3]]},
{name:"Deck the Halls",bpm:120,meter:4,mel:[[7,1.5],[5,.5],[4,1],[2,1],[0,1],[2,1],[4,1],[0,1],[2,.5],[4,.5],[5,.5],[2,.5],[4,1.5],[2,.5],[0,1],[-1,1],[0,2],[null,2],[null,4],
 [7,1.5],[5,.5],[4,1],[2,1],[0,1],[2,1],[4,1],[0,1],[2,.5],[4,.5],[5,.5],[2,.5],[4,1.5],[2,.5],[0,1],[-1,1],[0,2],[null,2],[null,4]]},
{name:"Joy to the World",bpm:104,meter:4,mel:[[12,2],[11,1.5],[9,.5],[7,3],[5,1],[4,2],[2,2],[0,3],[7,1],[9,3],[9,1],[11,3],[11,1],[12,4],[null,4]]}];
function xmasSong(){const c=CAROLS[(RAD.ci=((RAD.ci==null?Math.floor(Math.random()*CAROLS.length):RAD.ci+1))%CAROLS.length)];
const st=60/c.bpm/2,ev=[],mes=2*c.meter;let i=c.pick?mes-2*c.pick:0;   // eighth-note grid; a pickup note starts late in a lead-in bar
for(const[n,d]of c.mel){if(n!=null)ev[i]=[n,d];i+=Math.round(d*2)}
const len=Math.ceil(i/mes)*mes,ch=[];
for(let m=0;m<len/mes;m++){const sc={0:0,5:0,7:0};for(let k=m*mes;k<(m+1)*mes;k++){const e=ev[k];if(!e)continue;const pc=((e[0]%12)+12)%12;
 if([0,4,7].includes(pc))sc[0]+=e[1];if([5,9,0].includes(pc))sc[5]+=e[1]*.9;if([7,11,2,5].includes(pc))sc[7]+=e[1]*.95}
 ch.push(+Object.keys(sc).reduce((a,b)=>sc[b]>sc[a]?b:a,"0"))}
const s={xmas:true,name:"🎄 "+c.name,key:rnd([53,55,52]),st,ev,len,ch,meter:c.meter,plays:0,bars:1e9};RAD.song=s;RAD.step=0;RAD.bar=0;const t=$("rtxt");if(t)t.textContent=s.name;return s}
function bell(a,B,m,t,d,v){[[1,v],[2,v*.22],[4.01,v*.05]].forEach(([mul,vv])=>{const o=a.createOscillator(),g=a.createGain();o.type="sine";o.frequency.value=mf(m)*mul;
g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(vv,t+.008);g.gain.exponentialRampToValueAtTime(vv*.35,t+.25);g.gain.setTargetAtTime(.0001,t+Math.max(d,.2),.18);
o.connect(g);g.connect(B.out);g.connect(B.rs);g.connect(B.ds);o.start(t);o.stop(t+d+1.2)})}
function pad(a,B,m,t,d,v){[-6,6].forEach(dt=>{const o=a.createOscillator(),f=a.createBiquadFilter(),g=a.createGain();o.type="sawtooth";o.frequency.value=mf(m);o.detune.value=dt;
f.type="lowpass";f.frequency.value=900;f.Q.value=.3;g.gain.setValueAtTime(.0001,t);g.gain.linearRampToValueAtTime(v,t+.35);g.gain.setValueAtTime(v,t+Math.max(.4,d-.2));g.gain.linearRampToValueAtTime(.0001,t+d+.5);
o.connect(f);f.connect(g);g.connect(B.out);g.connect(B.rs);o.start(t);o.stop(t+d+.6)})}
function pluck(a,B,m,t,v){const o=a.createOscillator(),f=a.createBiquadFilter(),g=a.createGain();o.type="triangle";o.frequency.value=mf(m);f.type="lowpass";f.frequency.value=700;
g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(v,t+.01);g.gain.exponentialRampToValueAtTime(.0001,t+.45);o.connect(f);f.connect(g);g.connect(B.out);g.connect(B.rs);o.start(t);o.stop(t+.5)}
function jingle(a,B,t,v){for(let k=0;k<3;k++)noiz(a,B,t+k*.011,v*(1-k*.25),"bandpass",3800+k*500,.07)}   // sleigh bells: a few quick shakes, kept soft
function xmasStep(a,B,t){let s=RAD.song;const i=RAD.step%s.len;if(i===0&&RAD.step>0){s.plays++;if(s.plays>=2){s=xmasSong()}}
const mes=2*s.meter,p=i%mes,m=Math.floor(i/mes),r=s.ch[m],K=s.key,T=t+(i%2?s.st*.05:0),first=s.plays===0&&m===0;
const tri=[0,4,7].map(x=>K+((r+x)%12)+(((r+x)%12)<5?12:0));
const e=s.ev[i];
if(e){bell(a,B,K+12+e[0],T,e[1]*2*s.st*.9,.12);
 if(e[1]>=1&&!first){const mel=K+12+e[0],below=tri.map(n=>n+12).concat(tri).filter(n=>n<mel-2).sort((x,y)=>y-x)[0];if(below)bell(a,B,below,T+.01,e[1]*2*s.st*.85,.04)}}   // soft harmony underneath
if(p===0)tri.forEach(n=>pad(a,B,n,T,s.st*mes,.012));                                          // warm strings hold the chord
const walk=s.meter===4?{0:0,2:7,4:12,6:7}:{0:0,2:7,4:7};
if(walk[p]!=null&&!first)pluck(a,B,K-12+r+walk[p]-(walk[p]===12?12:0)+(walk[p]===12?12:0),T,p===0?.16:.11);   // upright bass, walking root-fifth-octave
if(first&&p===0)pluck(a,B,K-12+r,T,.14);
jingle(a,B,T,(p%2?.035:.06)*(.85+Math.random()*.3));                                         // sleigh bells on every eighth
RAD.step++}
function newSong(){if(RAD.bus)RAD.bus.lp.frequency.value=RAD.xmas?4800:2100;   // Christmas: let the sleigh bells through
if(RAD.xmas)return xmasSong();const s={key:rnd([43,45,46,48,50]),prog:rnd(PROGS),bpm:100+Math.floor(Math.random()*14),bars:32,name:rnd(RN1)+" "+rnd(RN2),stab:rnd(STABS),bline:rnd(BLINES),shk:Math.random()<.6};
const PEN=[0,2,4,7,9,12,14,16];let last=4;s.motif=Array.from({length:32},(_,k)=>{if(k%2||Math.random()<(k%8===0?.1:.42))return null;last=Math.max(0,Math.min(7,last+rnd([-2,-1,-1,1,1,2,0])));return PEN[last]});
s.st=60/s.bpm/4;RAD.song=s;RAD.bar=0;RAD.step=0;const t=$("rtxt");if(t)t.textContent=s.name;return s}
function ep(a,B,m,t,d,v){[[1,"sine",v],[2,"sine",v*.08]].forEach(([mul,ty,vv])=>{const o=a.createOscillator(),g=a.createGain();o.type=ty;o.frequency.value=mf(m)*mul;o.detune.value=(Math.random()-.5)*8;B.wow.connect(o.detune);
g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(vv,t+.012);g.gain.exponentialRampToValueAtTime(vv*.45,t+.35);g.gain.setTargetAtTime(.0001,t+d,.25);
o.connect(g);g.connect(B.out);g.connect(B.rs);o.start(t);o.stop(t+d+1.4)})}
function bass(a,B,m,t,d,v){const o=a.createOscillator(),f=a.createBiquadFilter(),g=a.createGain();o.type="triangle";o.frequency.value=mf(m);f.type="lowpass";f.frequency.value=300;
g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(v,t+.02);g.gain.setTargetAtTime(.0001,t+d*.85,.08);o.connect(f);f.connect(g);g.connect(B.out);o.start(t);o.stop(t+d+.6)}
function lead(a,B,m,t,d,v){const o=a.createOscillator(),g=a.createGain();o.type="sine";o.frequency.value=mf(m);B.wow.connect(o.detune);
g.gain.setValueAtTime(.0001,t);g.gain.exponentialRampToValueAtTime(v,t+.05);g.gain.setTargetAtTime(.0001,t+d,.15);o.connect(g);g.connect(B.out);g.connect(B.ds);g.connect(B.rs);o.start(t);o.stop(t+d+1)}
function kick(a,B,t,v){const o=a.createOscillator(),g=a.createGain();o.frequency.setValueAtTime(110,t);o.frequency.exponentialRampToValueAtTime(42,t+.12);
g.gain.setValueAtTime(v,t);g.gain.exponentialRampToValueAtTime(.0001,t+.32);o.connect(g);g.connect(B.out);o.start(t);o.stop(t+.35)}
function noiz(a,B,t,v,type,fq,d){const s=a.createBufferSource(),f=a.createBiquadFilter(),g=a.createGain();s.buffer=B.noise;s.playbackRate.value=.9+Math.random()*.2;f.type=type;f.frequency.value=fq;
g.gain.setValueAtTime(v,t);g.gain.exponentialRampToValueAtTime(.0001,t+d);s.connect(f);f.connect(g);g.connect(B.out);if(type==="bandpass")g.connect(B.rs);s.start(t,Math.random()*.5);s.stop(t+d+.02)}
function radioStep(a,B,t){let s=RAD.song||newSong();if(s.xmas)return xmasStep(a,B,t);const i=RAD.step%16;if(i===0&&RAD.step>0){RAD.bar++;if(RAD.bar>=s.bars)s=newSong()}
const ch=s.prog[RAD.bar%s.prog.length],intro=RAD.bar<2,outro=RAD.bar>=s.bars-1,sw=i%2?s.st*.08:0,T=t+sw,r=s.key-12+(ch[0]%12),vn=n=>s.key+n+(n<4?12:0);
if(i===0)ch.forEach((n,k)=>ep(a,B,vn(n),T+k*.01,s.st*14,.022));
if(s.stab.includes(i)&&!outro)ch.slice(1).forEach((n,k)=>ep(a,B,vn(n)+12*(k===0&&n<5),T+k*.006,s.st*1.3,i%4===0?.04:.032));
if(!intro){const bl=s.bline[i];if(bl!=null)bass(a,B,r+bl,T,s.st*1.6,i%4===0?.26:.19)}
if(!intro&&!outro){if(i%4===0)kick(a,B,T,i===0?.44:.36);if(i===4||i===12){noiz(a,B,T,.12,"bandpass",1100,.16);noiz(a,B,T+.012,.07,"bandpass",1500,.12)}
if(i%2===0)noiz(a,B,T,(i%4?.02:.008)*(.8+Math.random()*.4),"bandpass",4200,.05);if(i%4===2&&s.shk)noiz(a,B,T,.012,"bandpass",5200,.09)}
const ph=RAD.bar%8;if(!intro&&ph>=4&&!outro){const m=s.motif[(ph%2)*16+i];if(m!=null)lead(a,B,s.key+12+m,T,s.st*1.8,.055)}
RAD.step++}
function radioTick(){const a=actx;if(!a||!RAD.live)return;const B=radioBus(a);while(RAD.next<a.currentTime+1.5){if(RAD.next<a.currentTime)RAD.next=a.currentTime+.05;radioStep(a,B,RAD.next);RAD.next+=(RAD.song||newSong()).st}}
function radioGain(){if(!RAD.bus||!actx)return;const g=RAD.bus.out.gain,t=actx.currentTime,v=RAD.live?Math.pow(RAD.vol/100,1.6)*.9*RAD.duck:0;g.cancelScheduledValues(t);g.setTargetAtTime(v,t,RAD.duck<1?.05:.6)}
function radioSync(){const a=actx,run=!!(a&&a.state==="running"),want=RAD.on&&run;const b=$("radio");if(b){b.classList.toggle("on",RAD.on);b.classList.toggle("playing",want);b.setAttribute("aria-pressed",RAD.on)}
if(want&&!RAD.live){radioBus(a);RAD.live=true;if(!RAD.song)newSong();RAD.next=a.currentTime+.1;radioTick();RAD.timer=setInterval(radioTick,250);radioGain()}
else if(!want&&RAD.live){RAD.live=false;clearInterval(RAD.timer);radioGain()}}
function duckRadio(ms){if(!RAD.live)return;RAD.duck=.25;radioGain();clearTimeout(RAD.dt);RAD.dt=setTimeout(()=>{RAD.duck=1;radioGain()},ms||2600)}
$("radio").onclick=e=>{e.stopPropagation();ac();RAD.on=!RAD.on;store("radio",RAD.on?"1":"0");setTimeout(radioSync,60)};
$("xmas").setAttribute("aria-pressed",String(RAD.xmas));
// HLP Orders panel: opens your order app's own page (same PIN, same controls as the phone) beside the dashboard
{const ORD=location.protocol+"//"+location.hostname+":8790/",pan=$("orders"),fr=$("ordframe"),off=$("ordoff"),btn=$("ordbtn");
 // hide the order app's scroll bar: measure this browser's real (unstyled) scroll bar width in a blank frame, then widen the panel's frame by exactly that much
 const sbw=(()=>{try{const f=document.createElement("iframe");f.style.cssText="position:absolute;left:-9999px;width:200px;height:200px;border:0;visibility:hidden";document.body.appendChild(f);const d=f.contentDocument;d.open();d.write('<!doctype html><div style="width:100px;height:100px;overflow:scroll"></div>');d.close();const el=d.querySelector("div"),w=el.offsetWidth-el.clientWidth;f.remove();return Math.max(0,Math.min(w,30))}catch(e){return 0}})();
 fr.style.width="calc(100% + "+sbw+"px)";
 const check=async()=>{try{await fetch(ORD+"manifest.json",{mode:"no-cors",cache:"no-store"});off.hidden=true;if(!fr.src)fr.src=ORD}catch(e){off.hidden=false}};
 const show=v=>{pan.hidden=!v;document.body.classList.toggle("ordopen",v);window.dispatchEvent(new Event("resize"));btn.setAttribute("aria-expanded",String(v));store("btc5ord",v?"1":"0");if(v)check()};
 btn.onclick=()=>show(pan.hidden);$("ordx").onclick=()=>show(false);$("ordretry").onclick=check;
 document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!pan.hidden)show(false)});
 setInterval(()=>{if(!pan.hidden&&!off.hidden)check()},10000);
 if(store("btc5ord")==="1")show(true)}
$("upd").onclick=async()=>{const b=$("upd"),say=(t,ms)=>{b.textContent=t;if(ms)setTimeout(()=>{b.textContent="Update";b.disabled=false},ms)};
const live=shown().some(m=>{const x=ST[m].s;return x&&(x.state==="call"||(x.lag&&x.lag.live))});
if(live&&!confirm("A call or scalp is live. Updating restarts the bot for about 2 seconds and it stops tracking that trade's exit. Update anyway?"))return;
b.disabled=true;say("Checking…");
try{const r=await (await fetch("/api/update",{cache:"no-store"})).json();
 if(r.installed){say("Installing "+r.found+"…");const t0=Date.now();
  const poll=async()=>{try{const d=await (await fetch("/api/debug",{cache:"no-store"})).json();if(d.version===r.found){location.reload();return}}catch(e){}
   if(Date.now()-t0<60000)setTimeout(poll,1000);else say("Restart the app to finish",6000)};setTimeout(poll,1500)}
 else if(r.ok===false)say("Only on the bot's computer",4000);
 else say(r.why==="You're up to date."?"Up to date ("+r.current+")":r.error?"Update failed":"No new version found",4000)}
catch(e){say("Update failed",4000)}};
$("xmas").onclick=e=>{e.stopPropagation();ac();RAD.xmas=!RAD.xmas;store("rxmas",RAD.xmas?"1":"0");$("xmas").setAttribute("aria-pressed",String(RAD.xmas));
RAD.song=null;newSong();if(actx)RAD.next=Math.max(RAD.next,actx.currentTime+.4);if(!RAD.on){RAD.on=true;store("radio","1")}setTimeout(radioSync,60)};
$("rtxt").textContent="Donut Radio";

const TFM={5:10,15:30,115:30};   // fixed candle size: 30 candles per window on both markets
let STYLE="donut";
function setStyle(v){STYLE=v;if(v==="broadcast")delete document.documentElement.dataset.style;else document.documentElement.dataset.style=v;try{MS.forEach(m=>{const h=$("tv-"+m);h.textContent="";delete h.dataset.on});if(CH==="tv")syncCH()}catch(e){}
document.fonts&&document.fonts.ready.then(()=>window.dispatchEvent(new Event("resize")));window.dispatchEvent(new Event("resize"))}
setStyle(STYLE);
const CH="tv";
// Coinbase BTC-USD candles drawn with TradingView's open-source Lightweight Charts: no price or time axis, and a price-to-beat line
const LW={};
function mountTV(m){const host=$("tv-"+m);if(host.dataset.on||!window.LightweightCharts)return;host.dataset.on="1";
const cs=getComputedStyle(document.documentElement),col=n=>cs.getPropertyValue(n).trim();
const ch=LightweightCharts.createChart(host,{autoSize:true,layout:{background:{type:"solid",color:col("--well")},textColor:col("--mute"),fontFamily:col("--body")},
grid:{vertLines:{visible:false},horzLines:{color:col("--line")}},rightPriceScale:{visible:false,scaleMargins:{top:.08,bottom:.08}},leftPriceScale:{visible:false},
timeScale:{visible:false,rightOffset:4,barSpacing:14},crosshair:{vertLine:{visible:false,labelVisible:false},horzLine:{labelVisible:false}},handleScroll:false,handleScale:false});
const se=ch.addCandlestickSeries({upColor:col("--up"),downColor:col("--dn"),borderVisible:false,wickUpColor:col("--up"),wickDownColor:col("--dn"),
priceLineVisible:false,lastValueVisible:false,autoscaleInfoProvider:orig=>{const r=orig(),K=LW[m]&&LW[m].K;if(!r||K==null)return r;
return{priceRange:{minValue:Math.min(r.priceRange.minValue,K),maxValue:Math.max(r.priceRange.maxValue,K)},margins:{above:12,below:12}}}});
const tag=document.createElement("div");tag.className="ptbtag";tag.hidden=true;host.appendChild(tag);
LW[m]={ch,se,line:null,K:null,tag,n:0}}
function drawLW(m,s){const L=LW[m];if(!L)return;const rows=(s.lw||[]).map(r=>({time:r[0],open:r[1],high:r[2],low:r[3],close:r[4]}));if(!rows.length)return;
const K=s.ptb_line!=null?s.ptb_line:s.open;if(K!==L.K){L.K=K;if(L.line){L.se.removePriceLine(L.line);L.line=null}
if(K!=null)L.line=L.se.createPriceLine({price:K,color:getComputedStyle(document.documentElement).getPropertyValue("--amber").trim(),lineWidth:2,lineStyle:2,axisLabelVisible:false,title:""})}
if(rows.length!==L.n){L.se.setData(rows);const N=rows.length;L.ch.timeScale().setVisibleLogicalRange({from:N-40,to:N+3});L.n=N}else L.se.update(rows[rows.length-1]);
if(K!=null){const y=L.se.priceToCoordinate(K);if(y!=null){L.tag.hidden=false;L.tag.style.top=Math.round(y)+"px";L.tag.textContent="Price to beat $"+(s.open!=null?s.open:K).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2})}else L.tag.hidden=true}}
function syncCH(){document.querySelectorAll("#chs button").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.c===CH)));
MS.forEach(m=>{const tv=CH==="tv";$("tv-"+m).hidden=!tv;$("tvnote-"+m).hidden=!tv;$("chart-"+m).parentNode.hidden=tv;if(tv)mountTV(m)});
}
const VIEW="both";
// 115 is the gold 15-minute market (Polymarket US has no 5-minute gold market)
const MS=[5,15,115],ST={5:{s:null,last:"",st:""},15:{s:null,last:"",st:""},115:{s:null,last:"",st:""}};let cur=5;const q=id=>document.getElementById(id+"-"+cur);
const NM=()=>cur===115?"Gold":"BTC";
MS.forEach(m=>$("panels").insertAdjacentHTML("beforeend",$("tpl").innerHTML.replace(/@/g,m)));
$("pxk-115").textContent="Gold now";$("chart-115").setAttribute("aria-label","Gold candlestick chart");$("panel-115").setAttribute("aria-label","Gold 15-minute market");
$("tvnote-115").querySelector("a").href="https://www.tradingview.com/chart/?symbol=OANDA%3AXAUUSD";
let ASSETV=store("btc5asset")==="gold"?"gold":"btc";
const shown=()=>ASSETV==="gold"?[115]:[5,15];
function syncM(){
document.querySelector("main").className=ASSETV==="gold"?"one":"";
MS.forEach(m=>{$("panel-"+m).hidden=!shown().includes(m)});
document.querySelectorAll(".assets button").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.a===ASSETV)));
$("dsub").textContent=ASSETV==="gold"?"Fresh Gold Up or Down calls, baked every 15 minutes":"Fresh BTC Up or Down calls, baked every 5 and 15 minutes";
$("scalps").hidden=ASSETV==="gold"||($("sc-5").hidden&&$("sc-15").hidden);
window.dispatchEvent(new Event("resize"))}
document.querySelectorAll(".assets button").forEach(b=>b.onclick=()=>{if(ASSETV===b.dataset.a)return;ASSETV=b.dataset.a;store("btc5asset",ASSETV);syncM();
shown().forEach(m=>{if(CH==="tv"){mountTV(m);if(ST[m].s){cur=m;drawLW(m,ST[m].s)}}});tick()});
syncM();syncCH();
MS.forEach(m=>{const d=$("more-"+m);if(store("btc5more"+m)==="1")d.open=true;d.ontoggle=()=>{store("btc5more"+m,d.open?"1":"0");if(d.open){cur=m;ST[m].s&&drawChart(ST[m].s)}}});
// detail tabs, one choice per market
MS.forEach(m=>{const pn=$("panel-"+m),bs=[...pn.querySelectorAll(".tabs button")];
const pick=t=>{bs.forEach(b=>b.setAttribute("aria-selected",String(b.dataset.t===t)));pn.querySelectorAll(".tp").forEach(p=>p.hidden=p.dataset.p!==t);store("btc5tab"+m,t)};
bs.forEach((b,i)=>{b.onclick=()=>pick(b.dataset.t);b.onkeydown=e=>{const d=e.key==="ArrowRight"?1:e.key==="ArrowLeft"?-1:0;if(d){const n=bs[(i+d+bs.length)%bs.length];n.focus();pick(n.dataset.t)}}});
const sv=store("btc5tab"+m);if(sv&&bs.some(b=>b.dataset.t===sv))pick(sv)});

// side rails: a column of donuts on each side of the dashboard on wide screens
(function(){const G=[["#ff8fb1","#fff1e8"],["#6b3e2e","#ffc561"],["#7fe0b0","#ff8fb1"],["#ffc561","#6b3e2e"],["#91b8ff","#fff1e8"],["#fff1e8","#ff6f91"],["#c39bff","#7fe0b0"]];
const SC=["#fff1e8","#7fe0b0","#ffc561","#91b8ff","#c39bff","#ff8fb1"];let seed=7;const rnd=()=>(seed=(seed*9301+49297)%233280)/233280;
const one=(gl,choc)=>{let sp="";for(let i=0;i<9;i++){const a=rnd()*6.283,r=20+rnd()*15,x=50+Math.cos(a)*r,y=48+Math.sin(a)*r*.92,ang=rnd()*180;
sp+='<rect x="'+(x-3.5).toFixed(1)+'" y="'+(y-1.3).toFixed(1)+'" width="7" height="2.6" rx="1.3" fill="'+SC[Math.floor(rnd()*SC.length)]+'" transform="rotate('+ang.toFixed(0)+' '+x.toFixed(1)+' '+y.toFixed(1)+')"/>'}
return '<svg viewBox="0 0 100 100" style="--rot:'+((rnd()*40-20).toFixed(0))+'deg"><circle cx="50" cy="53" r="41" fill="#d99a5e"/><circle cx="50" cy="53" r="41" fill="none" stroke="#b97a42" stroke-width="2" opacity=".5"/>'+
'<path d="M50 13c22 0 39 15 39 37 0 6-5 6-8 3-4-4-7 3-11 1-4-2-6 4-11 2-4-2-7 3-11 1-5-3-7 3-11 0-4-3-8 3-11 0-4-2-7 3-10-1C13 29 28 13 50 13z" fill="'+gl+'"/>'+
'<circle cx="50" cy="49" r="12.5" fill="#2b1b17"/><circle cx="50" cy="49" r="12.5" fill="none" stroke="#d99a5e" stroke-width="3"/>'+sp+'</svg>'};
["railL","railR"].forEach((id,k)=>{let h="";for(let i=0;i<4;i++){const g=G[(i*2+k*3)%G.length];h+=one(g[0])}$(id).innerHTML=h})})();
// click a side donut: it squashes, leaps and spins, and bursts into sprinkles
function donutPop(svg){
const r=svg.getBoundingClientRect(),cx=r.left+r.width/2,cy=r.top+r.height/2,calm=matchMedia("(prefers-reduced-motion: reduce)").matches;
svg.animate(calm?[{transform:"scale(1)"},{transform:"scale(1.12)"},{transform:"scale(1)"}]:
[{transform:"translateY(0) scale(1,1) rotate(0deg)",easing:"ease-out"},{transform:"translateY(6px) scale(1.18,.8) rotate(0deg)",offset:.12,easing:"cubic-bezier(.2,.7,.3,1)"},
{transform:"translateY(-120px) scale(.94,1.08) rotate(200deg)",offset:.5,easing:"cubic-bezier(.6,0,.8,.4)"},{transform:"translateY(0) scale(1,1) rotate(360deg)",offset:.82},
{transform:"translateY(4px) scale(1.12,.88) rotate(360deg)",offset:.9},{transform:"translateY(0) scale(1,1) rotate(360deg)"}],{duration:calm?300:1100});
const SC=["#fff1e8","#7fe0b0","#ffc561","#91b8ff","#c39bff","#ff8fb1"];
for(let i=0;i<(calm?0:26);i++){const d=document.createElement("div");d.className="spk";d.style.background=SC[i%SC.length];document.body.appendChild(d);
const a=Math.random()*Math.PI*2,v=120+Math.random()*180,dx=Math.cos(a)*v,dy=Math.sin(a)*v-140,rot=Math.random()*720-360,k=[];
for(let s=0;s<=10;s++){const u=s/10;k.push({transform:`translate(${cx+dx*u-6}px,${cy+dy*u+260*u*u-2}px) rotate(${rot*u}deg)`,opacity:u<.7?1:1-(u-.7)/.3})}
d.animate(k,{duration:900+Math.random()*500,easing:"linear"}).onfinish=()=>d.remove()}
try{const a=ac();if(a&&a.state==="running"){const t0=a.currentTime;tone(a,320,t0,.35,"sine",.18,900);tone(a,1200,t0+.32,.25,"triangle",.08,1800);tone(a,1600,t0+.38,.25,"triangle",.06,2400)}}catch(e){}}
// a winning call: every donut on the page dances in a wave, with a little sprinkle burst each
// Side donuts chat now and then about what's going on (and react at once to calls and wins)
const QUIP={t:0,last:""};
function quipLines(){const L=[],ms=shown().map(m=>[m,ST[m].s]).filter(x=>x[1]);
 for(const[m,s]of ms){const nm=m===115?"Gold":"BTC",mk=m===115?"gold":m+"-min",gap=s.price!=null&&s.open!=null?s.price-s.open:null,side=s.lean==="UP"?"Up":"Down";
  if(s.closed){L.push("Gold's closed. Even donuts need a nap. 😴");continue}
  if(s.state==="call")L.push("We've got a "+(s.side==="UP"?"Buy Up":"Buy Down")+" on the "+mk+"! 🍩","Ooh, a call on the "+mk+". Fingers crossed!");
  else if(s.state==="chop")L.push("The "+mk+" is choppy. I'm sitting this one out.","Chop, chop, chop. Not my kind of dough.");
  if(gap!=null&&s.state!=="chop"){const g="$"+Math.abs(gap).toLocaleString(undefined,{maximumFractionDigits:m===115?2:0});
   if(Math.abs(gap)>(m===115?3:80))L.push(nm+" is "+g+(gap>0?" above":" below")+" the price to beat. "+(gap>0?"Looking glazed! ✨":"Somebody hold me. 🫣"));
   else if(Math.abs(gap)<(m===115?.4:12))L.push("It's neck and neck with the price to beat on the "+mk+". 😬")}
  if(s.state==="wait"&&s.sure>=.9)L.push("I'm "+Math.round(s.sure*100)+"% on "+side+" for the "+mk+"... just not at this price.");
  else if(s.state==="wait"&&s.sure<.6)L.push("The "+mk+" could go either way. Coin-flip city. 🪙");
  if(s.tau!=null&&s.tau<45&&s.tau>3)L.push("Under a minute left on the "+mk+"!");
  const rc=s.record||{};if(rc.cur>=3&&!s.practice)L.push(rc.cur+" wins in a row! Who's a good bot? 🏆");
  if(s.lag&&s.lag.live)L.push("Quick scalp on the "+mk+"! Move fast, little donut. ⚡")}
 if(RAD.xmas&&RAD.live)L.push("Ho ho hole-y profit! 🎅","Jingle bells, Bitcoin smells... 🎶");
 L.push("Fresh donuts, fresh signals. 🍩","Patience is a sprinkle-coated virtue.","Nobody tell the bears. 🐻","Remember: small bets while we test!","I'm not saying I'm the best donut. But I'm the best donut.",
  "Watching the charts so you don't have to. 👀","Hole lotta waiting, hole lotta profit.");
 return L}
function quip(text,el){const ds=[...document.querySelectorAll(".rail svg")].filter(d=>d.getClientRects().length);if(!ds.length)return;
 document.querySelectorAll(".quip").forEach(q=>{q.classList.remove("on");setTimeout(()=>q.remove(),250)});   // one comment at a time
 const d=el||ds[Math.floor(Math.random()*ds.length)],r=d.getBoundingClientRect(),b=document.createElement("div");b.className="quip";b.setAttribute("aria-hidden","true");b.textContent=text;document.body.appendChild(b);
 const w=b.offsetWidth,h=b.offsetHeight;let x=r.left+r.width/2-w/2;x=Math.max(8,Math.min(innerWidth-w-8,x));const y=Math.max(8,r.top-h-14);
 b.style.left=x+"px";b.style.top=y+"px";b.style.setProperty("--tx",Math.max(16,Math.min(w-16,r.left+r.width/2-x))+"px");
 requestAnimationFrame(()=>b.classList.add("on"));d.animate([{transform:"none"},{transform:"translateY(-8px) rotate(-6deg)"},{transform:"none"}],{duration:450});
 setTimeout(()=>{b.classList.remove("on");setTimeout(()=>b.remove(),300)},5200);QUIP.t=Date.now()}
function quipRandom(){const L=quipLines().filter(x=>x!==QUIP.last);if(!L.length)return;const pick=Math.random()<.65?L[Math.floor(Math.random()*Math.min(L.length,Math.max(1,L.length-7)))]:L[Math.floor(Math.random()*L.length)];QUIP.last=pick;quip(pick)}
function quipEvent(kind){const T={up:["Buy Up! Let's gooo! 🚀","Up we go! Grab a sprinkle. 📈"],dn:["Buy Down! Down is the new up. 📉","Down call! Gravity's doing the work."],
 win:["KA-CHING! 💰","Winner winner, donut dinner! 🍩","That's what I'm talking about!"],exit:["Sell time! Lock it in. 🔒","Take the profit, take a bite."],lag:["Quick scalp! ⚡"]}[kind];
 if(T)setTimeout(()=>quip(T[Math.floor(Math.random()*T.length)]),kind==="win"?900:250)}
(function loop(){setTimeout(()=>{if(!document.hidden&&Date.now()-QUIP.t>15000)try{quipRandom()}catch(e){}loop()},25000+Math.random()*25000)})();
function danceAll(){const calm=matchMedia("(prefers-reduced-motion: reduce)").matches;
const ds=[...document.querySelectorAll(".rail svg"),...document.querySelectorAll(".dnut")].filter(d=>d.getClientRects().length);
ds.forEach((d,i)=>{const flip=d.classList.contains("r")?" scaleX(-1)":"",tilt=d.classList.contains("dnut")?" rotate(-12deg)":"";
const K=calm?[{transform:"scale(1)"+flip+tilt},{transform:"scale(1.1)"+flip+tilt},{transform:"scale(1)"+flip+tilt}]:
[0,1,2,3].flatMap(n=>[{transform:`translateY(0) rotate(0deg) scale(1,1)${flip}${tilt}`},{transform:`translateY(4px) rotate(${n%2?14:-14}deg) scale(1.12,.88)${flip}${tilt}`},
{transform:`translateY(-38px) rotate(${n%2?-10:10}deg) scale(.95,1.06)${flip}${tilt}`}]).concat([{transform:`translateY(0) rotate(0deg) scale(1,1)${flip}${tilt}`}]);
setTimeout(()=>{d.animate(K,{duration:calm?400:2200,easing:"ease-in-out"});if(!calm&&!d.classList.contains("dnut"))burst(d,8)},i*110)})}
function burst(svg,n){const r=svg.getBoundingClientRect(),cx=r.left+r.width/2,cy=r.top+r.height/2,SC=["#fff1e8","#7fe0b0","#ffc561","#91b8ff","#c39bff","#ff8fb1"];
for(let i=0;i<n;i++){const d=document.createElement("div");d.className="spk";d.style.background=SC[i%SC.length];document.body.appendChild(d);
const a=Math.random()*Math.PI*2,v=80+Math.random()*120,dx=Math.cos(a)*v,dy=Math.sin(a)*v-110,rot=Math.random()*720-360,k=[];
for(let s=0;s<=10;s++){const u=s/10;k.push({transform:`translate(${cx+dx*u-6}px,${cy+dy*u+220*u*u-2}px) rotate(${rot*u}deg)`,opacity:u<.7?1:1-(u-.7)/.3})}
d.animate(k,{duration:800+Math.random()*400,easing:"linear"}).onfinish=()=>d.remove()}}
["railL","railR"].forEach(id=>$(id).addEventListener("click",e=>{const s=e.target.closest("svg");if(s)donutPop(s)}));
// Christmas: a little Santa hat on every donut (header, side rails, and the big win donut)
// the confidence wheel: glaze piped round a baked donut, filling to the model's chance, with sprinkles on the frosted part
function frostGlaze(p,col){const c=60,R=44,a0=-Math.PI/2,a1=a0+Math.PI*2*Math.max(.03,Math.min(1,p)),n=Math.max(10,Math.round(150*p));
 const ro=t=>R+11.2+1.8*Math.sin(t*11)+.9*Math.sin(t*5+1),ri=t=>R-10-1.1*Math.sin(t*9+2),pt=(t,r)=>(c+Math.cos(t)*r).toFixed(2)+" "+(c+Math.sin(t)*r).toFixed(2);
 let d="";for(let i=0;i<=n;i++){const t=a0+(a1-a0)*i/n;d+=(i?"L":"M")+pt(t,ro(t))}
 const full=p>=.995;
 if(!full){const e=(ro(a1)-ri(a1))/2;d+="A"+e.toFixed(2)+" "+e.toFixed(2)+" 0 0 1 "+pt(a1,ri(a1))}else d+="Z M"+pt(a0,ri(a0));
 for(let i=full?0:n;full?i<=n:i>=0;full?i++:i--){const t=a0+(a1-a0)*i/n;d+="L"+pt(t,ri(t))}
 if(!full){const e=(ro(a0)-ri(a0))/2;d+="A"+e.toFixed(2)+" "+e.toFixed(2)+" 0 0 1 "+pt(a0,ro(a0))}d+="Z";
 const cols=["#fff6ee","#7fe0b0","#ffd966","#8fd3ff","#b98cff","#ff9a5a","#ff8fb1"],m=Math.round(18*p);let spr="",z=5;
 for(let i=0;i<m;i++){z=(z*16807)%2147483647;const t=a0+(a1-a0)*((i+.5)/m)+((z%100)/100-.5)*.12,r=R+((z%7)-3)*1.5,x=c+Math.cos(t)*r,y=c+Math.sin(t)*r;
  spr+='<rect x="'+(x-3.3).toFixed(1)+'" y="'+(y-1.1).toFixed(1)+'" width="6.6" height="2.2" rx="1.1" fill="'+cols[i%cols.length]+'" transform="rotate('+(z%180)+' '+x.toFixed(1)+' '+y.toFixed(1)+')"/>'}
 return '<path d="'+d+'" fill="'+col+'" fill-rule="evenodd" stroke="#1c100d" stroke-opacity=".2" stroke-width="1.2"/>'+
  (p>.12?'<path d="M'+pt(-2.55,R+3)+' A'+(R+3)+' '+(R+3)+' 0 0 1 '+pt(-1.95,R+3)+'" fill="none" stroke="#fff" stroke-opacity=".38" stroke-width="3.4" stroke-linecap="round"/>':"")+spr}
(function(){const NS="http://www.w3.org/2000/svg";
// frosting all the way round (like a real glazed donut) instead of only the top half; each donut keeps its own colour
const frostPath=(cx,cy,R,seed)=>{let d="";for(let i=0;i<=72;i++){const t=i/72*6.2832,r=R+1.7*Math.sin(9*t+seed)+0.9*Math.sin(5*t+seed*2);d+=(i?"L":"M")+(cx+Math.cos(t)*r).toFixed(2)+" "+(cy+Math.sin(t)*r*.97).toFixed(2)}return d+"Z"};
document.querySelectorAll(".dnut,.rail svg,.wdn").forEach((sv,k)=>{const g=[...sv.querySelectorAll(":scope > path")].find(p=>/^M50 1[34]c/.test(p.getAttribute("d")||""));if(!g)return;
 const big=sv.querySelector(":scope > circle"),cx=+big.getAttribute("cx"),cy=+big.getAttribute("cy"),R=+big.getAttribute("r");
 const holes=[...sv.querySelectorAll(":scope > circle")].filter(c=>+c.getAttribute("r")<15),hy=holes.length?+holes[0].getAttribute("cy"):cy-4;
 g.setAttribute("d",frostPath(cx,cy-1.5,R-5.5,k*1.7+.4));
 const sh=document.createElementNS(NS,"path");sh.setAttribute("d",frostPath(cx,cy-1.5,R-5.5,k*1.7+.4));sh.setAttribute("fill","none");sh.setAttribute("stroke","rgba(0,0,0,.14)");sh.setAttribute("stroke-width","1.4");sh.setAttribute("transform","translate(0 1.4)");sv.insertBefore(sh,g);
 const hi=document.createElementNS(NS,"path");hi.setAttribute("d","M"+(cx-R*.62)+" "+(cy-R*.25)+" A"+R*.66+" "+R*.66+" 0 0 1 "+(cx-R*.18)+" "+(cy-R*.66));hi.setAttribute("fill","none");hi.setAttribute("stroke","rgba(255,255,255,.35)");hi.setAttribute("stroke-width","3");hi.setAttribute("stroke-linecap","round");g.after(hi);
 holes.forEach(c=>{c.setAttribute("cy",cy-1.5);if(c.getAttribute("stroke"))c.setAttribute("stroke","rgba(0,0,0,.18)")})});

const HAT='<g class="hat"><ellipse cx="50" cy="15.5" rx="19" ry="2.6" fill="#2b1b17" opacity=".28"/>'+
'<path d="M32 10 C33 -5 45 -18 60 -21 C70 -23 78 -18 82 -10 C76 -14 70 -14 66 -10 C69 -3 69 4 68 10 Z" fill="#d6243a"/>'+
'<path d="M38 4 C42 -7 50 -15 60 -18" fill="none" stroke="#ff5a6e" stroke-width="3" stroke-linecap="round" opacity=".7"/>'+
'<rect x="29" y="5" width="42" height="10" rx="5" fill="#fff7f0"/><circle cx="35" cy="10" r="1.8" fill="#efe1d6"/><circle cx="47" cy="8.6" r="1.5" fill="#efe1d6"/><circle cx="61" cy="11" r="1.8" fill="#efe1d6"/>'+
'<circle cx="83" cy="-8" r="6.5" fill="#fff7f0"/><circle cx="81" cy="-10" r="2" fill="#ffffff"/></g>';
document.querySelectorAll(".dnut,.rail svg,.wdn").forEach(sv=>{if(sv.querySelector(".hat"))return;const g=document.createElementNS(NS,"g");g.innerHTML=HAT;const h=g.firstChild;
if(sv.classList.contains("dnut"))h.setAttribute("transform","rotate(12 50 52) translate(0 3)");   // the title donuts are tilted 12°: turn the hat back so it stands straight on top
sv.appendChild(h);sv.style.overflow="visible"})
})();
// a winning call: the ka-ching, the donut dance, and one big full-screen celebration
function celebrate(sub){chime("win");winFX(sub)}
let wfxBusy=false;
function winFX(sub){if(wfxBusy)return;wfxBusy=true;const fx=$("winfx"),box=fx.querySelector(".wbox"),dn=fx.querySelector(".wdn"),tx=fx.querySelector(".wtxt"),ry=fx.querySelector(".wrays");
$("wsub").textContent=sub||"";fx.hidden=false;const calm=matchMedia("(prefers-reduced-motion: reduce)").matches,T=3200;
const end=()=>{fx.hidden=true;wfxBusy=false};
if(calm){fx.animate([{opacity:0},{opacity:1,offset:.15},{opacity:1,offset:.8},{opacity:0}],{duration:2200}).onfinish=end;return}
fx.animate([{opacity:0},{opacity:1,offset:.04},{opacity:1,offset:.86},{opacity:0}],{duration:T,fill:"both"}).onfinish=end;
fx.querySelectorAll(".wring").forEach((r,i)=>r.animate([{transform:"scale(.3)",opacity:0},{transform:"scale(.3)",opacity:1,offset:.01},{transform:"scale(5)",opacity:0}],{duration:1100,delay:480+i*170,easing:"cubic-bezier(.2,.7,.3,1)"}));
document.querySelectorAll(".dnut").forEach((d,i)=>d.animate([{transform:"none"},{transform:"scale(1.25) rotate("+(i?"":"-")+"20deg)",offset:.3},{transform:"scale(.95)",offset:.6},{transform:"none"}],{duration:700,delay:500}));
ry.animate([{transform:"scale(.2) rotate(0deg)"},{transform:"scale(1) rotate(40deg)",offset:.25},{transform:"scale(1.1) rotate(120deg)"}],{duration:T,easing:"ease-out"});
dn.animate([{transform:"translateY(70vh) scale(.3) rotate(-540deg)"},{transform:"translateY(-4vh) scale(1.08) rotate(10deg)",offset:.18,easing:"ease-out"},
{transform:"translateY(0) scale(.96,1.04) rotate(-4deg)",offset:.26},{transform:"translateY(-2vh) scale(1) rotate(0deg)",offset:.34},
{transform:"translateY(0) scale(1)",offset:.82},{transform:"translateY(0) scale(1.6) rotate(25deg)",opacity:0}],{duration:T,easing:"ease-in-out"});
tx.animate([{transform:"scale(0) rotate(-12deg)",opacity:0},{transform:"scale(0) rotate(-12deg)",opacity:0,offset:.24},{transform:"scale(1.25) rotate(4deg)",opacity:1,offset:.32},
{transform:"scale(.95) rotate(-2deg)",offset:.37},{transform:"scale(1) rotate(0deg)",offset:.42},{transform:"scale(1.04)",offset:.6},{transform:"scale(1)",offset:.82},{transform:"scale(1.3)",opacity:0}],{duration:T});
$("wsub").animate([{transform:"translateY(30px)",opacity:0},{transform:"translateY(30px)",opacity:0,offset:.3},{transform:"translateY(0)",opacity:1,offset:.4},{opacity:1,offset:.82},{opacity:0}],{duration:T});
// sprinkle storm
const cv=$("wconf"),g=cv.getContext("2d"),W=cv.width=innerWidth,H=cv.height=innerHeight,SC=["#fff1e8","#7fe0b0","#ffc561","#91b8ff","#c39bff","#ff8fb1"];
const P=Array.from({length:220},(_,i)=>{const fromTop=i%2;return{x:fromTop?Math.random()*W:W/2+(Math.random()-.5)*120,y:fromTop?-20-Math.random()*H*.6:H/2,
vx:fromTop?(Math.random()-.5)*2:(Math.random()-.5)*26,vy:fromTop?2+Math.random()*3:-8-Math.random()*16,r:Math.random()*6.3,vr:(Math.random()-.5)*.3,c:SC[i%6],l:10+Math.random()*10}});
const t0=performance.now();(function frame(now){const el=now-t0;g.clearRect(0,0,W,H);
P.forEach(p=>{p.vy+=.35;p.vx*=.99;p.x+=p.vx;p.y+=p.vy;p.r+=p.vr;g.save();g.translate(p.x,p.y);g.rotate(p.r);g.fillStyle=p.c;g.globalAlpha=el>T-700?Math.max(0,(T-el)/700):1;
g.beginPath();g.roundRect?g.roundRect(-p.l/2,-2.5,p.l,5,2.5):g.rect(-p.l/2,-2.5,p.l,5);g.fill();g.restore()});
if(el<T)requestAnimationFrame(frame);else g.clearRect(0,0,W,H)})(t0)}
function fitV(el){el.style.fontSize="";let fs=parseFloat(getComputedStyle(el).fontSize);
while(el.scrollWidth>el.clientWidth+1&&fs>16){fs-=2;el.style.fontSize=fs+"px"}}
window.addEventListener("resize",()=>document.querySelectorAll(".vword").forEach(fitV));
document.fonts&&document.fonts.ready.then(()=>document.querySelectorAll(".vword").forEach(fitV));
function drawChart(s){
const cv=q("chart"),W=cv.clientWidth,H=cv.clientHeight;if(!W||!H)return;
const dpr=window.devicePixelRatio||1;
if(cv.width!==Math.round(W*dpr)||cv.height!==Math.round(H*dpr)){cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr)}
const g=cv.getContext("2d");g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,H);
const cs=getComputedStyle(document.documentElement),col=n=>cs.getPropertyValue(n).trim();
const up=col("--up"),dn=col("--dn"),mute=col("--mute"),line=col("--line"),bg=col("--well"),ink=col("--ink"),amber=col("--amber"),band=col("--band");
g.font="500 12px "+col("--body");g.textBaseline="alphabetic";
let cd=s.candles||[];const K=s.open,tf=s.tf||TFM[cur],bsx=0;
if(!cd.length||K==null){g.fillStyle=mute;g.textAlign="center";g.fillText("Waiting for the price to beat…",W/2,H/2);return}
const WL=s.wl||300;
const padL=8,padR=72,padT=14,padB=22,w=W-padL-padR,h=H-padT-padB;
// scrolling view: a fixed number of candle slots, with the newest candle a few slots from the right edge
const V=Math.max(24,Math.min(90,Math.floor(w/10))),RP=5,slot=w/V,k0=s.know-(V-RP-1);
cd=cd.filter(k=>k[0]>=k0);
let lo=K,hi=K;cd.forEach(k=>{lo=Math.min(lo,k[3]);hi=Math.max(hi,k[2])});
let span=Math.max(hi-lo,24);lo-=span*.1;hi+=span*.1;span=hi-lo;const R=STEPS.find(v=>span/v<=5)||span/4;
const xc=k=>padL+(k-k0+.5)*slot,xs=sec=>padL+(sec/tf-k0)*slot,y=v=>padT+h*(1-(v-lo)/span);
const halo=(t,x,yy)=>{g.lineWidth=4;g.strokeStyle=bg;g.lineJoin="round";g.strokeText(t,x,yy);g.fillText(t,x,yy)};
// grid lines every R dollars from the price to beat, labelled on the right of the plot
const gl=[];for(let i=Math.ceil((lo-K)/R);i<=Math.floor((hi-K)/R);i++)if(i)gl.push(i);
g.strokeStyle=line;g.lineWidth=1;gl.forEach(i=>{const yy=Math.round(y(K+i*R))+.5;g.beginPath();g.moveTo(padL,yy);g.lineTo(W-padR,yy);g.stroke()});
// this window, and its final minute (clipped to the visible area)
const cx0=Math.max(padL,xs(0)),cx1=Math.min(padL+w,xs(WL)),fx0=Math.max(padL,xs(WL-60)),fx1=Math.min(padL+w,xs(WL));
if(cx1>cx0){g.fillStyle=ink;g.globalAlpha=.035;g.fillRect(cx0,padT,cx1-cx0,h);g.globalAlpha=1}
if(fx1>fx0){g.globalAlpha=.09;g.fillStyle=amber;g.fillRect(fx0,padT,fx1-fx0,h);g.globalAlpha=1;
if(fx1-fx0>40&&w>420){g.fillStyle=amber;g.textAlign="right";g.fillText("settles on the final minute's average",fx1-6,padT+h-6)}}
g.strokeStyle=mute;g.globalAlpha=.6;[0,WL].forEach(t=>{const x=Math.round(xs(t))+.5;if(x>padL&&x<padL+w){g.beginPath();g.moveTo(x,padT);g.lineTo(x,padT+h);g.stroke()}});g.globalAlpha=1;
// clock-time labels along the bottom
{const pxm=60/tf*slot,st=[1,2,5,10,15,30].find(m=>m*pxm>=56)||30,t0=s.ws?s.ws:0;
g.fillStyle=mute;g.textAlign="center";
const first=Math.ceil((t0+k0*tf)/(st*60))*st*60;for(let a=first;;a+=st*60){const x=xs(a-t0);if(x>padL+w-10)break;if(x<padL+14)continue;
const lab=a===t0?"start":a===t0+WL?"end":new Date(a*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"});g.fillText(lab,x,H-6)}}
// price to beat
const y0=Math.round(y(K))+.5;g.save();g.setLineDash([6,5]);g.strokeStyle=ink;g.globalAlpha=.55;g.beginPath();g.moveTo(padL,y0);g.lineTo(W-padR,y0);g.stroke();g.restore();
g.fillStyle=mute;g.textAlign="left";halo("price to beat",padL+4,y0-6);
g.textAlign="right";gl.forEach(i=>halo((i>0?"+":"−")+"$"+Math.abs(i*R),W-padR-4,y(K+i*R)-4));
// open 1-minute fair value gap, as a band
{const F=s.structure&&s.structure.fvg;if(F){const ya=y(F.hi+bsx),yb=y(F.lo+bsx);if(yb>padT&&ya<padT+h){g.globalAlpha=.12;g.fillStyle=F.dir==="UP"?up:dn;g.fillRect(padL,Math.max(padT,ya),w,Math.min(padT+h,yb)-Math.max(padT,ya));g.globalAlpha=1;
g.fillStyle=F.dir==="UP"?up:dn;g.textAlign="left";g.font="600 11px "+col("--body");halo("1m "+(F.dir==="UP"?"bullish":"bearish")+" FVG",padL+4,Math.max(padT+11,ya+12))}}}
// candles
const bw=Math.max(2,Math.min(12,slot*.64)),cl=v=>Math.max(padT,Math.min(padT+h,y(v)));
cd.forEach(k=>{const [i,o,hi,lo,cx]=k,col2=cx>=o?up:dn,x=Math.round(xc(i))+.5;
g.globalAlpha=i===s.know?.65:1;g.strokeStyle=col2;g.fillStyle=col2;g.lineWidth=1;
g.beginPath();g.moveTo(x,cl(hi));g.lineTo(x,cl(lo));g.stroke();
const t1=cl(Math.max(o,cx)),t2=cl(Math.min(o,cx));g.fillRect(x-bw/2,t1,bw,Math.max(1.5,t2-t1));g.globalAlpha=1});
// price tags on the right edge
g.font="700 13px "+col("--cond");g.textAlign="center";
const tag=(yy,fill,txt,fg)=>{yy=Math.max(padT+9,Math.min(padT+h-9,yy));g.fillStyle=fill;g.beginPath();g.moveTo(W-padR+2,yy);g.lineTo(W-padR+9,yy-10);g.lineTo(W-2,yy-10);g.lineTo(W-2,yy+10);g.lineTo(W-padR+9,yy+10);g.closePath();g.fill();g.fillStyle=fg;g.fillText(txt,W-padR/2+4,yy+4.5)};
tag(y0,col("--raise"),"$"+Math.round(K).toLocaleString(),ink);
const last=cd.filter(k=>k[0]<=s.know).pop();
if(last){const px=last[4],ab=px>=K,gd=Math.abs(px-K);tag(y(px),ab?up:dn,(ab?"+":"−")+"$"+gd.toFixed(gd>=100?0:2),col("--on"))}
}

function renderBook(s){
const sg=v=>(v>=0?"+":"−")+"$"+Math.abs(v).toFixed(2),L=s.lead;
q("lead").innerHTML=L?"<b>Binance.US vs Coinbase</b>: "+sg(L.gap)+(L.lead!=null?". Last 5 seconds: Binance.US "+sg(L.bn_move)+", Coinbase "+sg(L.cb_move)+".":"."):"<b>Binance.US</b>: no live reading yet. If this stays blank, open /api/debug.";
q("basis").innerHTML="<b>Index gap</b>: "+(s.basis_n&&Math.abs(s.basis)>0?"Polymarket's CF Benchmarks price has run $"+Math.abs(s.basis).toFixed(0)+(s.basis>0?" above":" below")+" our exchange prices. The model corrects for it.":"learning ("+(s.basis_n||0)+" of 8 windows). No correction yet.");
const f=s.flow;q("flow").innerHTML="<b>Coinbase trade flow</b>: "+(f?Math.round(f.buy_share*100)+"% of the last "+f.secs+" seconds' volume was buyers ("+f.btc.toFixed(2)+" BTC).":"waiting for live trades.");
q("m15note").hidden=cur!==15;
const P=s.pressure,nm={flow:"trade flow (15s, 4 exchanges)",move:"10-second price move",book:"Kraken order book",lead:"Binance.US lead"};
{const B=(s.up_gate||{}).book5;q("b5").innerHTML="<b>Top-5 spot order book</b>: "+(B?B.bid.toFixed(2)+" BTC bid vs "+B.ask.toFixed(2)+" BTC asked ("+B.ratio.toFixed(2)+":1), from "+B.books.join(" and ")+". An Up call or Up lag signal needs 2:1 or more plus rising BTC.":"not readable right now, so Up calls are held back.")}
q("prparts").innerHTML="<b>Spot pressure</b>: "+(P?Object.entries(P.parts).map(([k,v])=>nm[k]+" "+(v>=0?"+":"−")+Math.abs(Math.round(v*100))).join(", ")+". Blocks a sure call when it's −35 or worse against it; an early entry needs +15 or better.":"waiting for live trades.");
const bk=s.book,meta=q("bkmeta"),B=q("bkb"),O=q("bko");B.textContent="";O.textContent="";
if(!bk){meta.textContent="The order book isn't available right now. Calls still work without it. If this stays empty, open /api/debug.";return}
const mx=Math.max(1,...bk.bids.slice(0,6).map(l=>l[1]),...bk.offers.slice(0,6).map(l=>l[1]));
const row=(host,l,cc)=>{const d=document.createElement("div"),i=document.createElement("i"),a=document.createElement("span"),b=document.createElement("span");
d.className="lv num";i.style.width=Math.round(l[1]/mx*100)+"%";i.style.background=cc;a.textContent=c(l[0]);b.textContent=Math.round(l[1]).toLocaleString()+" sh";d.append(i,a,b);host.appendChild(d)};
bk.bids.slice(0,6).forEach(l=>row(B,l,"var(--up)"));bk.offers.slice(0,6).forEach(l=>row(O,l,"var(--dn)"));
meta.textContent=(bk.imb==null?"":"Buy pressure "+Math.round(bk.imb*100)+"%: "+Math.round(bk.bq).toLocaleString()+" shares wanted vs "+Math.round(bk.oq).toLocaleString()+" offered within 10¢. ")+(s.room!=null?s.room.toLocaleString()+" shares for sale under your limit.":"")}

function renderPats(s){
const ul=q("pats"),ps=(s.patterns||[]).slice().reverse();ul.textContent="";
if(!ps.length){const li=document.createElement("li");li.style.color="var(--mute)";li.textContent="No pattern on the latest candles.";ul.appendChild(li);return}
ps.forEach(p=>{const li=document.createElement("li"),tg=document.createElement("span"),nm=document.createElement("b"),ag=document.createElement("span"),d=document.createElement("span");
tg.className="tag "+p.bias;tg.textContent=p.bias==="bull"?"Bullish":p.bias==="bear"?"Bearish":"Neutral";
nm.textContent=p.name;ag.className="ago";ag.textContent=p.ago+"s ago";d.className="d";d.textContent=p.desc;li.append(tg,nm,ag,d);ul.appendChild(li)})}

// Practice markets (not live) fold away unless you open them; your choice is remembered per market
function applyMini(m,s){const P=document.getElementById("panel-"+m),b=document.getElementById("minb-"+m);if(!P||!b)return false;
 const can=!!(s&&s.practice)&&shown().length>1,mn=can&&store("btc5open"+m)!=="1",was=P.classList.contains("mini");
 P.classList.toggle("mini",mn);b.hidden=!can;b.textContent=mn?"Show":"Hide";b.setAttribute("aria-expanded",String(!mn));
 const pn=P.parentElement,had=pn.classList.contains("hasmini");pn.classList.toggle("hasmini",!!pn.querySelector(".panel.mini"));
 if(was!==mn||had!==pn.classList.contains("hasmini"))setTimeout(()=>window.dispatchEvent(new Event("resize")),30);return mn}
document.addEventListener("click",e=>{const b=e.target.closest(".minb");if(!b)return;const m=+b.id.split("-")[1];
 store("btc5open"+m,document.getElementById("panel-"+m).classList.contains("mini")?"1":"0");applyMini(m,ST[m].s)});
function render(s){const MUTED=applyMini(cur,s);
const WL=s.wl||300,has=s.p_up!=null,st=s.state||"wait";
q("h1").firstChild.nodeValue=(cur===115?"Gold ":"")+(s.minutes||cur)+" min";q("cs").textContent=CH==="tv"?(cur===115?(s.gold_src==="oanda"?"OANDA 3m":"PAXG 3m"):cur===5?"1m":"3m")+" candles":TFM[cur]+"s candles";
if(s.ws)q("winlbl").textContent=tm(s.ws)+" to "+tm(s.ws+WL);
const rc=s.record||{w:0,l:0,pct:null,cur:0,best:0};q("rec").textContent=s.practice?"Practice":rc.w+"–"+rc.l;q("pct").textContent=s.practice?rc.w+"–"+rc.l:rc.pct==null?"":rc.pct.toFixed(1)+"%";
{const L=s.lag||{};q("srecbox").hidden=s.asset==="gold"||L.w==null;q("srec").textContent=L.practice?"Practice":(L.w||0)+"–"+(L.l||0);q("spct").textContent=L.practice?(L.w||0)+"–"+(L.l||0):L.pct==null?"":L.pct.toFixed(0)+"%";q("srecbox").title=L.practice?"Quick scalps are in practice here: tracked, not called":"Quick scalps: a win is a sell above the price you paid"}
q("strk").textContent=rc.w+rc.l?"streak "+rc.cur+", best "+rc.best:"no calls settled yet";q("strk").parentNode.title="Calls: "+(rc.w+rc.l?"current streak "+rc.cur+", best "+rc.best:"no calls settled yet");
q("op").textContent=usd(s.open);q("opsrc").textContent=s.src?SRC[s.src]||"":"";q("px").textContent=usd(s.price);
const hasGap=s.price!=null&&s.open!=null,d=hasGap?s.price-s.open:0,gp=q("gap");
gp.textContent=hasGap?(d>=0?"▲ ":"▼ ")+usd(Math.abs(d)):"–";gp.className="v c"+(hasGap?(d>=0?" pos":" neg"):"");
q("chart").setAttribute("aria-label",hasGap?"Candlestick chart. "+NM()+" is "+usd(Math.abs(d))+(d>=0?" above":" below")+" the price to beat with "+mmss(s.tau)+" left":"BTC candlestick chart");
const errs=s.errors||[];q("errs").hidden=!errs.length;q("errs").textContent=errs.join(" | ");
// clock
q("tau").textContent=mmss(s.tau);q("trk").style.width=Math.max(0,Math.min(100,(1-s.tau/WL)*100))+"%";q("clock").classList.toggle("end",s.tau<=60);
// verdict deck
const side=s.side==="UP"?"up":"dn",state=st==="call"||(st==="out"&&s.exit==="target")?side:st==="out"?"out":st==="chop"?"chop":(has&&s.maybe?"maybe":"wait");
q("deck").dataset.state=(st==="call"&&s.missed)?"out":state;$("panel-"+cur).dataset.call=st==="call"||(st==="out"&&s.exit==="target")?side:st==="out"?"out":"";
const vw=q("verdict");const vtxt=!has?"Getting ready":st==="call"?(s.missed?"Missed: don't chase":'<span class="g">'+(s.side==="UP"?"▲":"▼")+"</span>Buy "+(s.side==="UP"?"Up":"Down")):st==="out"?({target:"Take profit",time:"Sell now",stop:"Stop: sell"}[s.exit]||"Get out"):st==="chop"?"No trade":"Calculating";if(vw.dataset.t!==vtxt){vw.dataset.t=vtxt;vw.innerHTML=vtxt}fitV(vw);
const vt=q("vtag");vt.hidden=!has||st==="wait";
if(has)vt.textContent=st==="call"?pc(s.sure)+" sure, "+(s.kind==="early"?"early entry":s.kind==="value"?"value entry":"locked in"):st==="out"?({target:"Target "+c(s.target_px)+" reached",time:"Time exit",stop:"Stop hit at $"+Math.round(s.stop_px||0).toLocaleString()}[s.exit]||"Call cancelled"):st==="chop"?"Chop":st==="wait"&&s.held?(s.lean==="UP"?"Leans Up ":"Leans Down ")+pc(s.sure)+" · "+s.held:s.maybe?(s.lean==="UP"?"Up":"Down")+" not confirmed, "+pc(s.sure):"";
const leanCol=(st==="call"?s.side:s.lean)==="UP"?"var(--up)":"var(--dn)";
{const g=q("glz"),fr=has?Math.max(0,Math.min(1,s.sure)):0,gc=!has||(!s.maybe&&st==="wait")?"#f3dccf":st==="out"?"var(--amber)":st==="chop"?"#f3dccf":leanCol,gk=Math.round(fr*100)+"|"+gc;
if(g.dataset.k!==gk){g.dataset.k=gk;g.innerHTML=fr>0?frostGlaze(fr,gc):""}{const ls=st==="call"||st==="out"?(s.side||s.lean):s.lean;q("rv").innerHTML=has&&ls?'<span class="rl" style="color:'+leanCol+'">'+(ls==="UP"?"▲ Up":"▼ Down")+"</span>"+pc(s.sure):"–"}}
q("fill").style.height=has?Math.round(s.sure*100)+"%":"50%";q("fill").style.background=!has||(!s.maybe&&st==="wait")?"var(--mute)":st==="out"?"var(--amber)":leanCol;
q("meter").setAttribute("aria-label",has?"Model confidence "+pc(s.sure)+" for "+(s.lean==="UP"?"Up":"Down")+". A call needs 95%.":"Model confidence");
if(ST[cur].st!==state&&(state==="up"||state==="dn"||state==="out")){const p=q("plate");p.classList.remove("flash");void p.offsetWidth;p.classList.add("flash")}ST[cur].st=state;
const lk=q("lock");lk.hidden=!(st==="call"||st==="out");lk.textContent=st==="call"?(s.side==="UP"?"Up":"Down")+" locked":({target:"Target hit",time:"Time exit",stop:"Stopped"}[s.exit]||"Cancelled");lk.dataset.k=st==="call"||(st==="out"&&s.exit==="target")?side:"out";
{const P=s.pressure,f=q("pf"),v=q("pv");
if(P){const x=Math.max(-1,Math.min(1,P.score)),pct=Math.abs(x)*50;f.style.left=(x>=0?50:50-pct)+"%";f.style.width=pct+"%";f.style.background=x>=0?"var(--up)":"var(--dn)";
const n=Math.round(x*100);v.textContent=(n>0?"+":n<0?"−":"")+Math.abs(n)+(Math.abs(n)<15?" even":n>0?" buyers":" sellers");v.className="pv c"+(n>=15?" pos":n<=-15?" neg":"");
q("pbar").setAttribute("aria-label","Spot pressure "+n+" out of 100, "+(n>0?"buyers":"sellers")+" ahead")}
else{f.style.width="0";v.textContent="–";v.className="pv c"}}
if(cur!==115){const L=s.lag||{},card=$("sc-"+cur);
q("lagstat").innerHTML=(L.practice?"<b>Practice</b>: these quick scalps are tracked but not called. ":"")+"<b>Quick scalps</b>: "+(L.n?L.n+" so far, sell target reached in "+L.hit+" ("+Math.round(100*L.hit/L.n)+"%).":"none yet.")+" A quick scalp fires when spot breaks its 15-second high or low, or crosses the price to beat, and Polymarket's odds haven't caught up.";
if(L.live||L.outcome){card.hidden=false;const sideTxt=L.side==="UP"?"▲ Buy Up":"▼ Buy Down";
$("scd-"+cur).innerHTML=L.live?sideTxt+(L.risky?' <span class="rk">Riskier · quick flip</span>':""):(L.early?"Take profit: sell":L.outcome==="target hit"?"Target hit: sell":L.outcome==="timed out"?"Time's up: sell":"Window over");card.dataset.s=L.live?(L.side==="UP"?"up":"dn"):"done";
$("scc-"+cur).textContent=L.live?(L.buy?"Buy now":L.risky?"Flip if in":"Hold if in"):"";
$("scb-"+cur).textContent=L.live?c(L.pay):"–";$("scs-"+cur).textContent=c(L.target);
const sd=s.sides&&s.sides[L.side];$("scp-"+cur).textContent=sd?c(sd.ask):"–";
$("scx-"+cur).textContent=L.live?(L.risky?"Quick flip: sell at "+c(L.target)+", or sell at the market"+(L.flip_left!=null?" in "+L.flip_left+"s":" soon")+". Don't hold it.":"Hold until "+c(L.target)+" or the window ends."):L.early?"The odds turned before "+c(L.big_target)+", so lock in the profit at "+c(L.target)+" now.":L.outcome==="target hit"?"Target "+c(L.target)+" reached. Take the profit.":L.outcome==="timed out"?"The flip didn't reach "+c(L.target)+" in time. Sell now at the market"+(L.bid_end!=null?" (about "+c(L.bid_end)+")":"")+".":"The window ended and the scalp settled.";
if(!L.live&&(L.outcome==="target hit"||L.outcome==="timed out")&&ST[cur].lagx!==L.end_t){if(ST[cur].lagx!==undefined)chime("exit");ST[cur].lagx=L.end_t}else if(ST[cur].lagx===undefined)ST[cur].lagx=L.end_t||0;
if(L.live&&L.age<=1&&ST[cur].lagk!==s.ws+L.side+Math.floor(Date.now()/20000)){ST[cur].lagk=s.ws+L.side+Math.floor(Date.now()/20000);chime("lag")}}
else card.hidden=true;
$("scalps").hidden=ASSETV==="gold"||($("sc-5").hidden&&$("sc-15").hidden)}
{const G=s.up_gate||{},B=G.book5,M=G.mom,yn=(x,txt)=>'<span class="'+(x?"ok":"no")+'">'+(x?"✓ ":"✗ ")+txt+"</span>";
{const X=s.structure,ld=s.state==="call"?s.side:s.lean||"UP",w=ld==="UP"?"bullish":"bearish";
q("stc").innerHTML="<b>"+(ld==="UP"?"An Up":"A Down")+" vote also needs</b> "+(X?yn(X.trend===ld,"5-minute trend "+(X.trend==="FLAT"?"flat":X.trend==="UP"?"up":"down"))+" and "+
yn((X.fvg&&X.fvg.dir===ld)||(X.bos&&X.bos.dir===ld),(X.fvg&&X.fvg.dir===ld)?"1m "+w+" FVG "+X.fvg.ago+"m ago":(X.bos&&X.bos.dir===ld)?"1m "+w+" structure break "+X.bos.ago+"m ago":"1m "+w+" FVG or structure break"):yn(false,"1-minute and 5-minute candles loading"))}
{const D=s.decay,el=q("dec");if(!D){el.textContent=""}else{const lim=Math.round(D.cutoff/60)+" min";
el.innerHTML="<b>New entries in the last "+lim+"</b> "+(!D.late?"allowed now ("+mmss(Math.max(0,s.tau-D.cutoff))+" until the cutoff). After that they need ":D.need!=null&&D.dist!=null&&D.dist>D.need?yn(true,"cleared: "):yn(false,"blocked unless "))+NM()+" more than "+(D.need!=null?"$"+Math.round(D.need):"2 ATRs")+" past the price to beat (2x the 1-minute ATR"+(D.atr!=null?" of $"+Math.round(D.atr):"")+")"+(D.dist!=null?", now $"+Math.abs(Math.round(D.dist))+(D.dist>=0?" past":" short"):"")+"."}}
{const V=s.vol,C=s.costs;
q("vol").innerHTML="<b>Volatility</b> "+(V?yn(!V.chop,"1-minute ATR $"+Math.round(V.atr)+" (min $"+Math.round(V.atr_min)+") and band width "+V.bbw_pct.toFixed(2)+"% (min 0.12%)"):yn(false,"1-minute candles loading"));
q("cost").innerHTML="<b>Costs for "+(s.lean==="UP"?"Up":"Down")+"</b> "+(C&&C.edge!=null?yn(C.ok,"spread "+(C.spread*100).toFixed(1)+"¢ and fee "+(C.fee*100).toFixed(1)+"¢ against a "+(C.edge*100).toFixed(1)+"¢ edge (the fee must be 40% or less)"):yn(false,(C&&C.why)||"no market prices"))}
{const K=s.skip;q("skp").innerHTML="<b>Pre-trade check</b> "+(K?yn(!K.skip,K.skip?"skip: "+K.reason:"pass"):"")}
q("gate").innerHTML="<b>Up allowed only if</b> "+yn(B&&B.ratio>=2,"bids "+(B?B.ratio.toFixed(1)+":1":"–")+" vs asks, top 5 levels (needs 2:1)")+" and "+yn(M&&M.up,NM()+" rising over "+(M?M.secs:15)+"s"+(M?" ("+(M.move>=0?"+":"−")+"$"+Math.abs(M.move).toFixed(0)+")":""))}
q("status").textContent=s.status!=="ok"?s.status:(st==="wait"&&s.why?s.why:(s.note||""));
const cf=q("conf");cf.hidden=!(st==="call"&&s.call_t);
if(!cf.hidden)cf.textContent=(s.kind==="early"?"Early entry":s.kind==="value"?"Value entry":"Call")+" made at "+tm(s.call_t,1)+" at "+c(s.entry)+".";
const lim=q("limits");lim.hidden=st!=="call";
if(st==="call"){q("l1").textContent=c(s.ceiling);const l2=q("l2");l2.textContent=c(s.price_now);l2.className="v c "+(s.pricey?"warn":s.price_ok?"ok":"bad");
if(s.stop_px==null&&s.minutes===15&&s.cancel_at!=null){q("l3k").textContent="Get out if chance drops below";q("l3").textContent=Math.round(s.cancel_at*100)+"%"}else{q("l3k").textContent="Hard stop: "+NM()+" "+(s.side==="UP"?"below":"above");q("l3").textContent=s.stop_px==null?"–":"$"+Math.round(s.stop_px).toLocaleString()}
q("l4k").textContent=s.exit_tau?"Sell at, or at "+mmss(s.exit_tau)+" left":"Sell at, or hold to the end";q("l4").textContent=c(s.target_px)}
if(has)for(const [k,n] of [["UP","u"],["DOWN","d"]]){const r=s.sides[k];q(n+"1").textContent=pc(r.p);q(n+"2").textContent=c(r.ask);
const e=q(n+"3");e.textContent=r.ev==null?"–":(r.ev>=0?"+":"−")+Math.abs(r.ev*100).toFixed(1)+"¢";e.className="num "+(r.ev==null?"":r.ev>=0?"pos":"neg");q(n+"4").textContent=c(r.maxp)}
const cside=st==="call"?s.side:null;q("cu").classList.toggle("pick",cside==="UP");q("cd").classList.toggle("pick",cside==="DOWN");
renderPats(s);renderBook(s);
if(st==="call"||st==="out"){const key=s.ws+":"+st+":"+(s.side||"");if(key!==ST[cur].last){ST[cur].last=key;if(MUTED)return void drawChart(s);const win=st==="out"&&s.exit==="target";if(win)ST[cur].winws=s.ws;if(win)celebrate(s.target_px&&s.entry?"Sold at "+c(s.target_px)+", +"+Math.round((s.target_px-s.entry)*100)+"¢ a share":"Target hit");else chime(st==="call"?(s.side==="UP"?"up":"dn"):"exit")}}
{const R=s.last_result;if(R&&R.won&&ST[cur].seenres!==R.ws){if(ST[cur].seenres!==undefined&&ST[cur].winws!==R.ws&&!MUTED)celebrate(R.pnl!=null?"+"+Math.round(R.pnl*100)+"¢ a share after fees":"");ST[cur].winws=R.ws}if(R)ST[cur].seenres=R.ws;else if(ST[cur].seenres===undefined)ST[cur].seenres=null}
drawChart(s);if(CH==="tv"){mountTV(cur);drawLW(cur,s)}}

function label(s){const st=s.state||"wait";if(s.lag&&s.lag.live)return "⚡Scalp "+(s.lag.side==="UP"?"Up":"Down");return s.p_up==null?"…":st==="call"?(s.side==="UP"?"Buy Up":"Buy Down"):st==="out"?"Sell":st==="chop"?"No trade":"Calculating"}
let busy=false;
async function tick(){if(busy)return;busy=true;try{await tick0()}finally{busy=false}}
async function tick0(){
const res=await Promise.all(shown().map(m=>fetch(m===115?"/api/state?tf=30&m=15&a=gold":"/api/state?tf="+TFM[m]+"&m="+m).then(r=>r.json()).then(s=>({m,s}),()=>({m,s:null}))));
let bad=false,off=false;const parts=[];
res.forEach(({m,s})=>{cur=m;
if(!s){off=true;const e=q("errs");e.hidden=false;e.textContent="Lost contact with btc5_signal.py. Check that it's still running.";return}
ST[m].s=s;try{render(s)}catch(e){console.error(e)}
if((s.errors||[]).length)bad=true;parts.push((m===115?"Gold 15m":m+"m")+" "+label(s)+" "+mmss(s.tau))});
const ok=res.find(r=>r.s);
// auto-update: once the bot restarts on a new version, reload the page onto it; the Update button shows what's coming
if(ok&&ok.s.version&&ok.s.version!=="VERSION_TAG"){location.reload();return}
{const g=ok&&ok.s.gh,u=$("upd");if(g&&u&&!u.disabled){u.title="Updates from GitHub ("+g.state+(g.remote?", latest "+g.remote:"")+"). Click to update now.";
 if(g.state==="available"&&g.remote){u.textContent="Update to "+g.remote;u.classList.add("pend")}else if(g.state==="installing"){u.textContent="Updating…"}else{u.textContent="Update";u.classList.remove("pend")}}}
{const M=(ok&&ok.s.maint)||{};$("maint").hidden=!M.down;
const tz=x=>{try{return new Intl.DateTimeFormat([],{timeZoneName:"short"}).formatToParts(new Date(x*1000)).find(p=>p.type==="timeZoneName").value}catch(e){return ""}},hm=x=>new Date(x*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}),
day=x=>{const d=new Date(x*1000),n=new Date();return d.toDateString()===n.toDateString()?"":d.toLocaleDateString([],{weekday:"short"})+" "},
left=x=>{const m=Math.round((x*1000-Date.now())/60000);return m<=0?"any minute now":m<60?"in "+m+" min":"in "+Math.floor(m/60)+" h "+(m%60)+" min"};
if(M.down){$("mtitle").textContent="Polymarket US is down for maintenance";
$("mwhen").textContent=M.start&&M.end?day(M.start)+hm(M.start)+" to "+hm(M.end)+" "+tz(M.end):M.end?"Until "+day(M.end)+hm(M.end)+" "+tz(M.end):M.start?"Since "+day(M.start)+hm(M.start)+" "+tz(M.start):"";
}
const U=(M.upcoming||[])[0],so=$("msoon");so.hidden=!U||M.down;
if(U&&!M.down)so.textContent="Scheduled maintenance: "+day(U.start)+hm(U.start)+(U.end?" to "+hm(U.end):"")+" "+tz(U.start)+" ("+left(U.start)+"). "+U.title+"."}
$("live").className="live"+(bad||off?" bad":"");$("livetxt").textContent=off?"Offline":bad?"Problem":"Live, "+((ok&&ok.s.feed)||"polling");
document.title=parts.length?parts.join(" | "):(ASSETV==="gold"?"Gold signals":"BTC signals")}
window.addEventListener("resize",()=>{MS.forEach(m=>{if(ST[m].s&&shown().includes(m)){cur=m;drawChart(ST[m].s)}})});
tick();setInterval(tick,500);
</script></body></html>"""

def status_line(s, m):
    """One line: [Spot] | [Contract odds] | [Fair value] | [Vote] | [Confidence] | [Hold/exit target]."""
    if s and (s.get("maint") or {}).get("down"):
        mt_ = s["maint"]
        win_ = ""
        if mt_.get("start") or mt_.get("end"):
            f_ = lambda x: time.strftime("%I:%M %p", time.localtime(x)).lstrip("0") if x else "?"
            win_ = " (%s to %s %s)" % (f_(mt_.get("start")), f_(mt_.get("end")), time.strftime("%Z", time.localtime(mt_.get("end") or mt_.get("start"))))
        return "%2dm  POLYMARKET US DOWN%s. %s Calls paused." % (m, win_, mt_.get("detail") or "")
    if not s or s.get("p_up") is None:
        return "%2dm  %s" % (m, (s or {}).get("status", "starting...") if s else "15-minute engine not reachable")
    st, side, lean = s.get("state", "wait"), s.get("side"), s.get("lean")
    c = lambda x: "--" if x is None else "%d¢" % round(x * 100)
    up = (s.get("sides") or {}).get("UP", {})
    dn = (s.get("sides") or {}).get("DOWN", {})
    pick = side if st in ("call", "out") else lean
    fair = s["p_up"] if pick == "UP" else 1 - s["p_up"]
    if st == "call":
        vote = side
        tgt = "Sell %s%s, stop BTC %s $%s" % (c(s.get("target_px")), (" or at %s left" % mmss_s(s["exit_tau"])) if s.get("exit_tau") else "",
                                              "<" if side == "UP" else ">", format(round(s.get("stop_px") or 0), ","))
        if not s.get("price_ok"):
            tgt = "Wait for %s or less. " % c(s.get("ceiling")) + tgt
    elif st == "out":
        vote = "EXIT"
        tgt = {"target": "SELL NOW: target hit", "time": "SELL NOW: time exit", "stop": "SELL NOW: stop hit"}.get(s.get("exit"), "SELL NOW: call cancelled")
    else:
        vote = "WAIT"
        tgt = "chop, no trade" if st == "chop" else "-"
    parts = ["%2dm %s left" % (m, mmss_s(s.get("tau", 0))),
             "BTC $%s" % format(s["price"], ",.2f") if s.get("price") else "BTC --",
             "Odds Up %s / Down %s" % (c(up.get("ask")), c(dn.get("ask"))),
             "Fair %s %s" % ("Up" if pick == "UP" else "Down", c(fair)),
             "Vote: %s" % vote,
             "Conf %d%%" % round((s.get("sure") or 0) * 100),
             tgt]
    return " | ".join(parts), vote


def status_loop():
    """Rewrites the status lines in the terminal once a second (5-minute line, then 15-minute)."""
    tty = sys.stdout.isatty()
    if os.name == "nt":
        os.system("")   # turns on colour codes in the Windows terminal
    col = {"UP": "\x1b[1;32m", "DOWN": "\x1b[1;31m", "EXIT": "\x1b[1;33m", "WAIT": "\x1b[2m"}
    drawn = 0
    seen = {5: 0, 15: 0, "g": 0}
    skipcol = "\x1b[33m"
    while True:
        lines, logs = [], []
        try:
            for m in (5, 15, "g"):
                if m == "g":
                    if not GOLD_PORT:
                        continue
                    try:
                        with urllib.request.urlopen("http://127.0.0.1:%d/api/state?tf=30&m=15&a=gold" % GOLD_PORT, timeout=2) as r:
                            s = json.loads(r.read())
                    except Exception:
                        s = None
                    for n, ln in (s or {}).get("skiplog", []):
                        if n > seen["g"]:
                            seen["g"] = n
                            logs.append("Gold " + ln)
                    r = status_line(s, 15) if s else " 15m  gold engine not reachable"
                    lines.append("Gold" + (r[0] if isinstance(r, tuple) else r))
                    continue
                if m == MINUTES:
                    s = compute(time.time())
                elif CHILD_PORT:
                    try:
                        with urllib.request.urlopen("http://127.0.0.1:%d/api/state?tf=30&m=15" % CHILD_PORT, timeout=2) as r:
                            s = json.loads(r.read())
                    except Exception:
                        s = None
                else:
                    continue
                for n, ln in (s or {}).get("skiplog", []):   # pre-trade skip reasons, printed once each
                    if n > seen[m]:
                        seen[m] = n
                        logs.append(ln)
                r = status_line(s, m)
                if isinstance(r, tuple):
                    txt, vote = r
                    if tty:
                        txt = txt.replace("Vote: " + vote, "Vote: " + col.get(vote, "") + vote + "\x1b[0m")
                    lines.append(txt)
                else:
                    lines.append(r)
        except Exception as e:
            lines = ["status error: %s" % e]
        if tty:
            logs = [(skipcol + ln + "\x1b[0m") if " SKIP " in ln else ln for ln in logs]
            out = ("\x1b[%dF" % drawn if drawn else "") + "".join("\x1b[2K" + ln + "\n" for ln in logs + lines)
            sys.stdout.write(out)
            drawn = len(lines)
        else:
            for ln in logs:
                sys.stdout.write(ln + "\n")
            if time.time() % 10 < 1.2:
                sys.stdout.write(" || ".join(lines) + "\n")
        sys.stdout.flush()
        time.sleep(1)


def report():
    """python3 btc5_signal.py --report : how often were the model's percentages right?"""
    if os.path.exists(CALLS):
        rows = list(csv.DictReader(open(CALLS)))
        if rows:
            right = sum(int(r["call_was_right"]) for r in rows)
            res = []
            for r in rows:
                try:
                    a = float(r["ask_at_call"])
                except ValueError:
                    continue
                res.append(int(r["call_was_right"]) - a - US_FEE_RATE * a * (1 - a))
            ear = [r for r in rows if r.get("kind") == "early"]
            if ear:
                hit = sum(int(r.get("reached_78c") or 0) for r in ear)
                print("Early entries: %d. The side's price reached %d%% or more afterwards in %d of them (%.0f%%).\n" % (len(ear), round(EARLY_TARGET * 100), hit, 100.0 * hit / len(ear)))
            print("Calls made: %d. Right: %d (%.0f%%). Cancelled before the end: %d." % (
                len(rows), right, 100.0 * right / len(rows), sum(r["status_at_end"] == "cancelled" for r in rows)))
            xr = [r for r in rows if r.get("profit_per_share") not in (None, "")]
            if xr:
                pp = [float(r["profit_per_share"]) for r in xr]
                print("With the exit plan (target, time exit, hard stop), fees both ways where you sell early: %d calls, %d profitable (%.0f%%), %+.1f cents per share on average."
                      % (len(xr), sum(int(r["profitable"]) for r in xr), 100.0 * sum(int(r["profitable"]) for r in xr) / len(xr), 100 * sum(pp) / len(pp)))
                for reason in ("target", "time", "stop", "cancelled", "active"):
                    sub = [float(r["profit_per_share"]) for r in xr if r["exit_reason"] == reason]
                    if sub:
                        print("  %-22s %4d calls, %+.1f cents per share" % ({"target": "sell target reached", "time": "time exit", "stop": "hard stop", "cancelled": "model cancelled", "active": "held to the end"}[reason] + ":", len(sub), 100 * sum(sub) / len(sub)))
                print("")
            if res:
                print("If you had bought each call at its price when it was made and held to the end, after fees: %+.1f cents per share on average.\n" % (100 * sum(res) / len(res)))
    if os.path.exists(JOURNAL):
        jr = list(csv.DictReader(open(JOURNAL)))
        sig = [r for r in jr if r["event"] in ("CALL", "LAG") and r.get("pnl_with_exit_plan")]
        def table(rows, keyf, title):
            g = {}
            for r in rows:
                k = keyf(r)
                if k is not None:
                    g.setdefault(k, []).append(r)
            if not g:
                return
            print(title)
            for k in sorted(g):
                v = g[k]
                won = sum(int(r["vote_won"]) for r in v if r.get("vote_won") not in (None, ""))
                pn = [float(r["pnl_with_exit_plan"]) for r in v if r.get("pnl_with_exit_plan")]
                print("  %-16s %4d   side won %3.0f%%   %s" % (k, len(v), 100.0 * won / len(v),
                      ("avg %+.1f¢/share" % (100 * sum(pn) / len(pn))) if pn else "checkpoint"))
        def volb(r):
            try:
                a = float(r["atr_pct"])
            except (TypeError, ValueError):
                return None
            return "ATR <0.05%" if a < 0.05 else "ATR 0.05-0.10%" if a < 0.10 else "ATR >0.10%"
        hr = lambda r: "%02d:00-%02d:59" % (int(r["hour_local"]), int(r["hour_local"])) if r.get("hour_local") not in (None, "") else None
        if sig:
            table(sig, hr, "Signals (calls and lag) by hour of day:      count")
            table(sig, volb, "Signals by 1-minute volatility:             count")
        cp = [r for r in jr if r["event"] == "CHECKPOINT"]
        if cp:
            table(cp, hr, "Model's lean at checkpoints, by hour (how often the leaning side won):")
            table(cp, volb, "Model's lean at checkpoints, by volatility:")
        print("")
    if os.path.exists(LAG_LOG):
        lr = list(csv.DictReader(open(LAG_LOG)))
        if lr:
            hit = [r for r in lr if r["outcome"] == "target hit"]
            res = []
            for r in lr:
                a = float(r["ask_at_signal"])
                sell = float(r["target"]) if r["outcome"] == "target hit" else float(r["bid_at_end"] or 0)
                res.append(sell - a - US_FEE_RATE * a * (1 - a) - US_FEE_RATE * sell * (1 - sell))
            print("Lag signals: %d. The sell target was reached in %d (%.0f%%); spot fell back in %d; timed out in %d." % (
                len(lr), len(hit), 100.0 * len(hit) / len(lr), sum(r["outcome"] == "spot fell back" for r in lr), sum(r["outcome"] == "timed out" for r in lr)))
            print("If you had bought each at its ask the moment it fired and sold at the target or at the end (fees both ways): %+.1f cents per share on average." % (100 * sum(res) / len(res)))
            print("  Real fills will be worse: you'd act a few seconds after the signal, and faster traders close these gaps first.\n")
    if os.path.exists(PR_LOG):
        pb = {"sellers strong (-100 to -30)": [], "mixed (-30 to +30)": [], "buyers strong (+30 to +100)": []}
        for r in csv.DictReader(open(PR_LOG)):
            sc, up = float(r["spot_pressure"]), int(r["went_up"])
            pb["sellers strong (-100 to -30)" if sc <= -0.3 else "buyers strong (+30 to +100)" if sc >= 0.3 else "mixed (-30 to +30)"].append(up)
        print("Spot pressure at the checkpoints, and how often BTC finished above the price to beat:")
        for k, v in pb.items():
            if v:
                print("  %-30s %5d times, finished Up %.0f%%" % (k + ":", len(v), 100.0 * sum(v) / len(v)))
        print("  If pressure means something, the first line should be well under 50%% and the last well over.\n")
        rb = {"bids 2:1 or more": [], "in between": [], "asks 2:1 or more": []}
        for r in csv.DictReader(open(PR_LOG)):
            try:
                ra = float(r.get("top5_bid_ask_ratio") or "")
            except ValueError:
                continue
            rb["bids 2:1 or more" if ra >= 2 else "asks 2:1 or more" if ra <= 0.5 else "in between"].append(int(r["went_up"]))
        if any(rb.values()):
            print("Top-5 spot order book at the checkpoints, and how often BTC finished Up:")
            for k, v in rb.items():
                if v:
                    print("  %-20s %5d times, finished Up %.0f%%" % (k + ":", len(v), 100.0 * sum(v) / len(v)))
            print("")
    if not os.path.exists(LOG):
        raise SystemExit("No signals.csv yet. Let the dashboard run for a while first.")
    bins = [(0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 0.95), (0.95, 1.01)]
    rows = {k: [] for k in bins}
    for r in csv.DictReader(open(LOG)):
        p, up = float(r["p_up"]), int(r["went_up"])
        sure, win = max(p, 1 - p), (up if p >= 0.5 else 1 - up)
        for lo, hi in bins:
            if lo <= sure < hi:
                rows[(lo, hi)].append((sure, win))
    print("Model said      Times   Model's average   Actually right")
    for (lo, hi), v in rows.items():
        if v:
            print("%3d%% to %3d%%    %5d   %14.0f%%   %13.0f%%" % (lo * 100, min(hi, 1) * 100, len(v),
                  100 * sum(x[0] for x in v) / len(v), 100 * sum(x[1] for x in v) / len(v)))
    print("\nIf you had bought the side the model favored at the price shown (held to the end, after fees):")
    eb = {"edge below 0": [], "edge 0 to 5¢": [], "edge 5 to 10¢": [], "edge 10¢ or more": []}
    for r in csv.DictReader(open(LOG)):
        p, up = float(r["p_up"]), int(r["went_up"])
        side_up = p >= 0.5
        ask = r["up_ask"] if side_up else r["down_ask"]
        if not ask or ask == "None":
            continue
        ask, ps = float(ask), max(p, 1 - p)
        win = up if side_up else 1 - up
        fee = US_FEE_RATE * ask * (1 - ask)
        edge = ps - ask - fee
        k = "edge below 0" if edge < 0 else "edge 0 to 5¢" if edge < 0.05 else "edge 5 to 10¢" if edge < 0.10 else "edge 10¢ or more"
        eb[k].append(win - ask - fee)
    for k, v in eb.items():
        if v:
            print("  model %-18s %5d times, average result %+.1f¢ per share" % (k + ":", len(v), 100 * sum(v) / len(v)))
    print("(Right/wrong is judged from the exchange prices, not Polymarket's official settlement, so treat it as approximate.)")


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
        raise SystemExit
    load_rec()
    if loss_streak() >= LOSS_STREAK and S.get("_last_call_ws"):
        S["loss_pause_until"] = S["_last_call_ws"] + WINDOW + LOSS_PAUSE
    load_basis()
    load_lags()
    start_ws()
    threading.Thread(target=price_loop, daemon=True).start()
    threading.Thread(target=settle_loop, daemon=True).start()
    threading.Thread(target=backfill_official, daemon=True).start()
    threading.Thread(target=market_loop, daemon=True).start()
    threading.Thread(target=us_loop, daemon=True).start()
    threading.Thread(target=lag_loop, daemon=True).start()
    threading.Thread(target=struct_loop, daemon=True).start()
    if not IS_CHILD:
        threading.Thread(target=gh_loop, daemon=True).start()   # auto-update from GitHub
    threading.Thread(target=status_loop_pm, daemon=True).start()
    print("Running %s (version %s, %d-minute market)" % (sys.executable if FROZEN else os.path.abspath(__file__), VERSION, MINUTES))
    if not IS_CHILD:
        print("Gold price and chart: " + ("OANDA XAU/USD (%s)" % ("live account" if "fxtrade" in OANDA_API else "demo account") if OANDA_TOKEN else
              "PAX Gold. To use OANDA's XAU/USD (TradingView's OANDA:XAUUSD), save a free OANDA demo account's API token in %s and restart." % OANDA_TOKEN_FILE))
    if IS_CHILD:
        ppid = os.getppid()

        def parent_alive():
            if os.name != "nt":
                return os.getppid() == ppid
            try:   # Windows keeps reporting the old parent id after it exits, so ask Windows whether that process is still running
                import ctypes
                k = ctypes.windll.kernel32
                h = k.OpenProcess(0x00100000, False, ppid)   # SYNCHRONIZE
                if not h:
                    return False
                alive = k.WaitForSingleObject(h, 0) == 0x102   # WAIT_TIMEOUT: still running
                k.CloseHandle(h)
                return alive
            except Exception:
                return True

        def watch():   # stop when the main copy stops
            while parent_alive():
                time.sleep(2)
            os._exit(0)
        threading.Thread(target=watch, daemon=True).start()
        ThreadingHTTPServer(("127.0.0.1", int(_arg("--port", 0))), H).serve_forever()
        raise SystemExit
    server = None
    if "--wait-port" in sys.argv:   # restarting after an update: give the old copy a moment to let go of the port
        for _ in range(30):
            try:
                so = socket.socket(); so.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                so.bind(("0.0.0.0" if PHONE else "127.0.0.1", PORT)); so.close()
                break
            except OSError:
                time.sleep(0.5)
    for port in range(PORT, PORT + 15):   # if an old copy still holds the port, use the next free one
        try:
            server = ThreadingHTTPServer(("0.0.0.0" if PHONE else "127.0.0.1", port), H)
            break
        except OSError:
            print("Port %d is busy (an old copy may still be running); trying the next one..." % port)
    if server is None:
        raise SystemExit("No free port found. Close any old copies of this script and try again.")
    try:   # tells the desktop app which port to open
        with open(os.path.join(HERE, "app_port.txt"), "w") as f:
            f.write(str(port))
    except Exception:
        pass
    if MINUTES == 5:
        import socket, subprocess, atexit
        try:
            so = socket.socket(); so.bind(("127.0.0.1", 0)); cport = so.getsockname()[1]; so.close()
            proc = subprocess.Popen(ENGINE_CMD + ["--minutes", "15", "--child", "--port", str(cport)], creationflags=0x08000000 if os.name == "nt" else 0,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            atexit.register(proc.terminate)
            CHILD_PORT = cport
            CHILD_PROCS.append(proc)
        except Exception as e:
            print("Could not start the 15-minute engine:", e)
        try:
            so = socket.socket(); so.bind(("127.0.0.1", 0)); gport = so.getsockname()[1]; so.close()
            gproc = subprocess.Popen(ENGINE_CMD + ["--asset", "gold", "--minutes", "15", "--child", "--port", str(gport)], creationflags=0x08000000 if os.name == "nt" else 0,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            atexit.register(gproc.terminate)
            GOLD_PORT = gport
            CHILD_PROCS.append(gproc)
        except Exception as e:
            print("Could not start the gold engine:", e)
    print("Open http://localhost:%d in your browser. Ctrl+C to stop." % port)
    if PHONE:
        ips = set()
        try:
            for fam, _, _, _, sa in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ips.add(sa[0])
            so = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); so.connect(("10.255.255.255", 1)); ips.add(so.getsockname()[0]); so.close()
        except Exception:
            pass
        ips = sorted(i for i in ips if not i.startswith("127."))
        print("On your phone, open: " + ("  or  ".join("http://%s:%d" % (i, port) for i in ips) if ips else "http://<this computer's IP address>:%d" % port))
        print("(Same Wi-Fi works at home. Away from home, use Tailscale's address for this computer, which starts with 100.)")
    print()
    if "--quiet" not in sys.argv:
        threading.Thread(target=status_loop, daemon=True).start()
    server.serve_forever()
