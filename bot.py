import asyncio
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pandas as pd
import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ==============================================================================
# 1. CONFIGURAÇÕES
# ==============================================================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "9159942900:AAFK5JM4h7r-sFfDlErSj0iNijN8-cJFLyE").strip()
MARKET_API_KEY = os.getenv("MARKET_API_KEY", "1ca96b400f134caabe5b4afcf4313e1f").strip()
MARKET_API_BASE_URL = os.getenv("MARKET_API_BASE_URL", "https://api.twelvedata.com").strip()

DEFAULT_FEEDS = [
    "https://feeds.marketwatch.com/marketwatch/marketpulse/",
    "https://www.investing.com/rss/news_25.rss",
    "https://www.cnbc.com/id/10000664/device/rss/rss.html",
]
NEWS_FEED_URLS = [
    u.strip()
    for u in os.getenv("NEWS_FEED_URLS", ",".join(DEFAULT_FEEDS)).split(",")
    if u.strip()
]

SYMBOL_TD = "XAU/USD"
INTERVAL_TD = "1h"
OUTPUT_SIZE = 220

CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "90"))
MIN_CONFIDENCE = int(os.getenv("MIN_CONFIDENCE", "62"))
MIN_STRATEGIES_ALIGNED = int(os.getenv("MIN_STRATEGIES_ALIGNED", "2"))
MAX_RSI_BUY = float(os.getenv("MAX_RSI_BUY", "68.0"))
MIN_RSI_SELL = float(os.getenv("MIN_RSI_SELL", "32.0"))
SIGNAL_COOLDOWN_SECONDS = int(os.getenv("SIGNAL_COOLDOWN_SECONDS", "3600"))
PORT = int(os.getenv("PORT", "10000"))

STATE_FILE = "bot_state_pro.json"

HIGH_IMPACT_KEYWORDS = [
    "fomc", "powell", "fed ", "federal reserve", "cpi", "inflation",
    "nonfarm", "non-farm", "payroll", "nfp", "interest rate", "rate hike",
    "rate cut", "gdp", "pce", "war", "missile", "strike", "sanction",
    "central bank", "geopolitical", "treasury yield",
]

BULLISH_GOLD_WORDS = [
    "rate cut", "dovish", "cooling inflation", "weaker dollar",
    "dollar falls", "safe haven", "geopolitical tension", "war",
    "central bank buying", "yields fall", "stagflation",
]

BEARISH_GOLD_WORDS = [
    "rate hike", "hawkish", "hot inflation", "stronger dollar",
    "dollar rises", "yields surge", "strong jobs", "strong payroll",
]


# ==============================================================================
# 2. SERVIDOR WEB (PORTA 10000 - RESPONDE 200 A GET E HEAD)
# ==============================================================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"OK - XAU/USD Bot Alive"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        body = b"OK - XAU/USD Bot Alive"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_web_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"[WEB] Servidor HTTP ativo na porta {PORT} (GET/HEAD -> 200)", flush=True)
    server.serve_forever()


# ==============================================================================
# 3. ESTADO
# ==============================================================================
def load_state():
    default = {
        "paused": False,
        "news_block_enabled": True,
        "subscribers": [],
        "signals_sent": 0,
        "last_signal_time": None,
        "last_signal_key": None,
        "last_side_timestamps": {"COMPRA (BUY)": 0.0, "VENDA (SELL)": 0.0},
        "last_check": None,
        "last_error": None,
        "last_report": None,
        "last_news": [],
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                default.update(data)
                if not isinstance(default.get("last_side_timestamps"), dict):
                    default["last_side_timestamps"] = {"COMPRA (BUY)": 0.0, "VENDA (SELL)": 0.0}
        except Exception:
            pass
    return default


def save_state(st):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2, default=str)
    except Exception as e:
        print(f"[ERRO guardar estado] {e}", flush=True)


state = load_state()


# ==============================================================================
# 4. MERCADO (TWELVE DATA)
# ==============================================================================
def fetch_candles() -> pd.DataFrame:
    if not MARKET_API_KEY or "COLA_AQUI" in MARKET_API_KEY:
        raise RuntimeError("MARKET_API_KEY não configurada.")

    url = f"{MARKET_API_BASE_URL.rstrip('/')}/time_series"
    params = {
        "symbol": SYMBOL_TD,
        "interval": INTERVAL_TD,
        "outputsize": OUTPUT_SIZE,
        "apikey": MARKET_API_KEY,
    }
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()

    if isinstance(data, dict) and data.get("status") == "error":
        raise RuntimeError(data.get("message", "Erro na Twelve Data"))

    values = data.get("values") if isinstance(data, dict) else None
    if not values or len(values) < 60:
        raise RuntimeError("Dados insuficientes na Twelve Data")

    df = pd.DataFrame(values)
    df["datetime"] = pd.to_datetime(df["datetime"])
    df = df.sort_values("datetime").reset_index(drop=True)
    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return df


# ==============================================================================
# 5. NOTÍCIAS E MACRO
# ==============================================================================
def _clean_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "").strip()


def fetch_and_score_news() -> dict:
    headlines = []
    high_impact_hits = []
    bull_hits = 0
    bear_hits = 0

    for feed_url in NEWS_FEED_URLS:
        try:
            r = requests.get(
                feed_url,
                timeout=12,
                headers={"User-Agent": "Mozilla/5.0 XAUUSD-Quant-Monitor/1.0"},
            )
            r.raise_for_status()
            root = ET.fromstring(r.content)

            for item in root.findall(".//item")[:8]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                title = _clean_html(title_el.text if title_el is not None else "")
                if not title:
                    continue

                pub_str = pub_el.text.strip() if (pub_el is not None and pub_el.text) else ""
                is_recent = True
                if pub_str:
                    try:
                        dt = parsedate_to_datetime(pub_str)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
                        is_recent = age_hours <= 6.0
                    except Exception:
                        is_recent = True

                low_t = title.lower()
                is_hi = any(k in low_t for k in HIGH_IMPACT_KEYWORDS)
                b_cnt = sum(1 for w in BULLISH_GOLD_WORDS if w in low_t)
                s_cnt = sum(1 for w in BEARISH_GOLD_WORDS if w in low_t)

                if is_recent and is_hi:
                    high_impact_hits.append(title)
                if is_recent:
                    bull_hits += b_cnt
                    bear_hits += s_cnt

                tag = (
                    "🔴 ALTO IMPACTO"
                    if (is_recent and is_hi)
                    else ("🟢 Ouro+" if b_cnt > s_cnt else ("🔻 Ouro-" if s_cnt > b_cnt else "⚪ Neutro"))
                )
                headlines.append({"title": title, "tag": tag, "recent": is_recent})
        except Exception:
            continue

    net_sentiment = bull_hits - bear_hits
    if net_sentiment >= 2:
        bias = "BULLISH (favorável XAU)"
        buy_adj, sell_adj = 8, -8
    elif net_sentiment <= -2:
        bias = "BEARISH (pressão XAU)"
        buy_adj, sell_adj = -8, 8
    else:
        bias = "NEUTRO"
        buy_adj, sell_adj = 0, 0

    return {
        "headlines": headlines[:10],
        "high_impact_count": len(high_impact_hits),
        "high_impact_titles": high_impact_hits[:4],
        "net_sentiment": net_sentiment,
        "bias": bias,
        "buy_adj": buy_adj,
        "sell_adj": sell_adj,
    }


# ==============================================================================
# 6. MOTOR MULTI-ESTRATÉGIA
# ==============================================================================
def get_market_session(now_utc: datetime) -> str:
    h = now_utc.hour
    if 13 <= h < 21:
        return "Nova Iorque / Sobreposição"
    if 7 <= h < 13:
        return "Londres"
    if 0 <= h < 7:
        return "Ásia / Sydney"
    return "Pós-NY"


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50)


def run_full_analysis(df: pd.DataFrame, news_info: dict) -> dict:
    close = df["close"]
    open_p = df["open"]
    high = df["high"]
    low = df["low"]

    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    ema200 = close.ewm(span=200, adjust=False).mean()

    rsi = compute_rsi(close, 14)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    macd_sig = macd.ewm(span=9, adjust=False).mean()
    macd_hist = macd - macd_sig

    bb_mid = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    bb_upper = bb_mid + 2.0 * bb_std
    bb_lower = bb_mid - 2.0 * bb_std

    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.rolling(14).mean()

    recent_high = float(high.iloc[-21:-1].max())
    recent_low = float(low.iloc[-21:-1].min())

    price = float(close.iloc[-1])
    open_now = float(open_p.iloc[-1])
    low_now = float(low.iloc[-1])
    high_now = float(high.iloc[-1])
    e20_now, e20_prev = float(ema20.iloc[-1]), float(ema20.iloc[-2])
    e50_now, e50_prev = float(ema50.iloc[-1]), float(ema50.iloc[-2])
    e200_now = float(ema200.iloc[-1])
    rsi_now, rsi_prev = float(rsi.iloc[-1]), float(rsi.iloc[-2])
    hist_now, hist_prev = float(macd_hist.iloc[-1]), float(macd_hist.iloc[-2])
    macd_now, sig_now = float(macd.iloc[-1]), float(macd_sig.iloc[-1])

    bb_up_now = float(bb_upper.iloc[-1]) if pd.notna(bb_upper.iloc[-1]) else price + 2.0
    bb_lo_now = float(bb_lower.iloc[-1]) if pd.notna(bb_lower.iloc[-1]) else price - 2.0
    atr_val = float(atr.iloc[-1]) if pd.notna(atr.iloc[-1]) and atr.iloc[-1] > 0 else max(price * 0.0015, 0.8)

    # Estratégia 1: Tendência de EMAs
    s1_buy = s1_sell = 0
    if e20_now > e50_now:
        s1_buy += 15
    else:
        s1_sell += 15
    if price > e200_now:
        s1_buy += 10
    else:
        s1_sell += 10
    if (e20_prev <= e50_prev and e20_now > e50_now) or (price > e20_now and e20_now > e50_now > e200_now):
        s1_buy += 10
    if (e20_prev >= e50_prev and e20_now < e50_now) or (price < e20_now and e20_now < e50_now < e200_now):
        s1_sell += 10

    # Estratégia 2: RSI + MACD
    s2_buy = s2_sell = 0
    if rsi_now < 32 or (rsi_prev < 40 and rsi_now > rsi_prev and e20_now > e50_now):
        s2_buy += 15
    elif 45 <= rsi_now <= 68 and e20_now > e50_now:
        s2_buy += 10

    if rsi_now > 68 or (rsi_prev > 60 and rsi_now < rsi_prev and e20_now < e50_now):
        s2_sell += 15
    elif 32 <= rsi_now <= 55 and e20_now < e50_now:
        s2_sell += 10

    if hist_now > 0 and hist_now >= hist_prev:
        s2_buy += 15
    elif macd_now > sig_now:
        s2_buy += 8

    if hist_now < 0 and hist_now <= hist_prev:
        s2_sell += 15
    elif macd_now < sig_now:
        s2_sell += 8

    # Estratégia 3: Bandas de Bollinger
    s3_buy = s3_sell = 0
    if price <= bb_lo_now * 1.0005 and rsi_now < 45:
        s3_buy += 15
    elif price > float(bb_mid.iloc[-1]) and e20_now > e50_now:
        s3_buy += 10

    if price >= bb_up_now * 0.9995 and rsi_now > 55:
        s3_sell += 15
    elif price < float(bb_mid.iloc[-1]) and e20_now < e50_now:
        s3_sell += 10

    # Estratégia 4: Estrutura (Máximos/Mínimos recentes)
    s4_buy = s4_sell = 0
    if price > recent_high:
        s4_buy += 15
    elif abs(price - recent_low) <= atr_val * 0.4 and rsi_now < 45:
        s4_buy += 12

    if price < recent_low:
        s4_sell += 15
    elif abs(recent_high - price) <= atr_val * 0.4 and rsi_now > 55:
        s4_sell += 12

    # Estratégia 5 (Opção B): Pullback às EMAs 20/50 + Momentum
    s5_buy = s5_sell = 0
    near_ema20_buy = abs(price - e20_now) <= atr_val * 0.65 or abs(low_now - e20_now) <= atr_val * 0.45
    near_ema50_buy = abs(price - e50_now) <= atr_val * 0.65 or abs(low_now - e50_now) <= atr_val * 0.45
    if e20_now > e50_now and (near_ema20_buy or near_ema50_buy):
        if price >= open_now and rsi_now < MAX_RSI_BUY:
            s5_buy += 15
        elif rsi_now < MAX_RSI_BUY and (hist_now >= hist_prev or macd_now > sig_now):
            s5_buy += 12

    near_ema20_sell = abs(price - e20_now) <= atr_val * 0.65 or abs(high_now - e20_now) <= atr_val * 0.45
    near_ema50_sell = abs(price - e50_now) <= atr_val * 0.65 or abs(high_now - e50_now) <= atr_val * 0.45
    if e20_now < e50_now and (near_ema20_sell or near_ema50_sell):
        if price <= open_now and rsi_now > MIN_RSI_SELL:
            s5_sell += 15
        elif rsi_now > MIN_RSI_SELL and (hist_now <= hist_prev or macd_now < sig_now):
            s5_sell += 12

    strategies_buy = sum(1 for v in [s1_buy, s2_buy, s3_buy, s4_buy, s5_buy] if v >= 12)
    strategies_sell = sum(1 for v in [s1_sell, s2_sell, s3_sell, s4_sell, s5_sell] if v >= 12)

    buy_score = max(0, min(99, s1_buy + s2_buy + s3_buy + s4_buy + s5_buy + news_info["buy_adj"]))
    sell_score = max(0, min(99, s1_sell + s2_sell + s3_sell + s4_sell + s5_sell + news_info["sell_adj"]))

    session_name = get_market_session(datetime.now(timezone.utc))
    news_blocked = bool(state.get("news_block_enabled", True) and news_info["high_impact_count"] > 0)

    signal = None
    if not news_blocked:
        if (
            buy_score >= MIN_CONFIDENCE
            and strategies_buy >= MIN_STRATEGIES_ALIGNED
            and buy_score > sell_score
            and rsi_now < MAX_RSI_BUY
        ):
            signal = {
                "side": "COMPRA (BUY)",
                "confidence": buy_score,
                "aligned": f"{strategies_buy}/5 estratégias",
                "price": round(price, 2),
                "sl": round(price - atr_val * 1.5, 2),
                "tp1": round(price + atr_val * 1.5, 2),
                "tp2": round(price + atr_val * 2.8, 2),
                "tp3": round(price + atr_val * 4.2, 2),
            }
        elif (
            sell_score >= MIN_CONFIDENCE
            and strategies_sell >= MIN_STRATEGIES_ALIGNED
            and sell_score > buy_score
            and rsi_now > MIN_RSI_SELL
        ):
            signal = {
                "side": "VENDA (SELL)",
                "confidence": sell_score,
                "aligned": f"{strategies_sell}/5 estratégias",
                "price": round(price, 2),
                "sl": round(price + atr_val * 1.5, 2),
                "tp1": round(price - atr_val * 1.5, 2),
                "tp2": round(price - atr_val * 2.8, 2),
                "tp3": round(price - atr_val * 4.2, 2),
            }

    return {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "price": round(price, 2),
        "session": session_name,
        "ema20": round(e20_now, 2),
        "ema50": round(e50_now, 2),
        "ema200": round(e200_now, 2),
        "rsi": round(rsi_now, 1),
        "macd_hist": round(hist_now, 4),
        "atr": round(atr_val, 2),
        "bb_upper": round(bb_up_now, 2),
        "bb_lower": round(bb_lo_now, 2),
        "buy_score": buy_score,
        "sell_score": sell_score,
        "strategies_buy": strategies_buy,
        "strategies_sell": strategies_sell,
        "news_blocked": news_blocked,
        "news_bias": news_info["bias"],
        "high_impact_count": news_info["high_impact_count"],
        "signal": signal,
    }


# ==============================================================================
# 7. COMANDOS TELEGRAM
# ==============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id not in state["subscribers"]:
        state["subscribers"].append(chat_id)
        save_state(state)

    msg = (
        f"⚡ <b>XAU/USD PRO BOT ATIVO</b>\n\n"
        f"• Par / TF: <b>{SYMBOL_TD}</b> ({INTERVAL_TD})\n"
        f"• Confiança mínima: <b>{MIN_CONFIDENCE}%</b> ({MIN_STRATEGIES_ALIGNED}/5 estratégias)\n"
        f"• Filtro alto impacto: <b>{'LIGADO' if state['news_block_enabled'] else 'DESLIGADO'}</b>\n\n"
        f"/analise — Raio-X completo\n"
        f"/noticias — Radar de notícias\n"
        f"/filtro — Ligar/desligar bloqueio por notícias\n"
        f"/pausar — Pausar/retomar sinais\n"
        f"/status — Estado do bot\n"
        f"/stats — Estatísticas"
    )
    await update.message.reply_text(msg, parse_mode="HTML")


async def cmd_analise(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔍 A analisar XAU/USD e notícias...", parse_mode="HTML")
    try:
        df = fetch_candles()
        news_info = fetch_and_score_news()
        rep = run_full_analysis(df, news_info)
        state["last_report"] = rep
        state["last_news"] = news_info["headlines"]
        state["last_error"] = None
        save_state(state)

        alerta = "🛑 <b>BLOQUEADO POR NOTÍCIA DE ALTO IMPACTO</b>\n" if rep["news_blocked"] else ""
        msg = (
            f"📊 <b>RAIO-X — {SYMBOL_TD}</b>\n"
            f"{alerta}"
            f"• Preço: <b>{rep['price']}</b> | Sessão: <b>{rep['session']}</b>\n"
            f"• EMAs: 20=<b>{rep['ema20']}</b> | 50=<b>{rep['ema50']}</b> | 200=<b>{rep['ema200']}</b>\n"
            f"• RSI(14): <b>{rep['rsi']}</b> | MACD Hist: <b>{rep['macd_hist']}</b>\n"
            f"• ATR(14): <b>{rep['atr']}</b> | BB: <code>{rep['bb_lower']} - {rep['bb_upper']}</code>\n"
            f"• Notícias: <b>{rep['news_bias']}</b> (Alto impacto: <b>{rep['high_impact_count']}</b>)\n\n"
            f"📈 COMPRA: <b>{rep['buy_score']}%</b> ({rep['strategies_buy']}/5)\n"
            f"📉 VENDA: <b>{rep['sell_score']}%</b> ({rep['strategies_sell']}/5)\n"
            f"🕒 <code>{rep['timestamp']}</code>"
        )
        await update.message.reply_text(msg, parse_mode="HTML")
    except Exception as e:
        state["last_error"] = str(e)[:150]
        save_state(state)
        await update.message.reply_text(f"❌ Erro: <code>{str(e)[:180]}</code>", parse_mode="HTML")


async def cmd_noticias(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        info = fetch_and_score_news()
        state["last_news"] = info["headlines"]
        save_state(state)
        linhas = [
            f"📰 <b>NOTÍCIAS & MACRO</b>",
            f"• Viés: <b>{info['bias']}</b> | Alto impacto (6h): <b>{info['high_impact_count']}</b>\n",
        ]
        for h in info["headlines"][:7]:
            linhas.append(f"{h['tag']} — {h['title']}")
        await update.message.reply_text("\n".join(linhas), parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"❌ Erro notícias: <code>{str(e)[:150]}</code>", parse_mode="HTML")


async def cmd_filtro(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state["news_block_enabled"] = not state.get("news_block_enabled", True)
    save_state(state)
    txt = "🛡️ Filtro alto impacto <b>LIGADO</b>." if state["news_block_enabled"] else "⚠️ Filtro alto impacto <b>DESLIGADO</b>."
    await update.message.reply_text(txt, parse_mode="HTML")


async def cmd_pausar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state["paused"] = not state.get("paused", False)
    save_state(state)
    txt = "⏸️ Sinais <b>PAUSADOS</b>." if state["paused"] else "▶️ Sinais <b>ATIVOS</b>."
    await update.message.reply_text(txt, parse_mode="HTML")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rep = state.get("last_report") or {}
    msg = (
        f"⚙️ <b>STATUS</b>\n"
        f"• Sinais: <b>{'PAUSADOS' if state['paused'] else 'ATIVOS'}</b>\n"
        f"• Filtro notícias: <b>{'ON' if state['news_block_enabled'] else 'OFF'}</b>\n"
        f"• Último ciclo: <code>{state['last_check'] or 'A iniciar'}</code>\n"
        f"• Último preço: <b>{rep.get('price', 'N/D')}</b>\n"
        f"• Último erro: <code>{state['last_error'] or 'Nenhum'}</code>"
    )
    await update.message.reply_text(msg, parse_mode="HTML")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        f"📈 <b>ESTATÍSTICAS</b>\n"
        f"• Assinantes: <b>{len(state['subscribers'])}</b>\n"
        f"• Sinais enviados: <b>{state['signals_sent']}</b>\n"
        f"• Último sinal: <code>{state['last_signal_time'] or 'Ainda nenhum'}</code>"
    )
    await update.message.reply_text(msg, parse_mode="HTML")


# ==============================================================================
# 8. CICLO AUTOMÁTICO
# ==============================================================================
def monitor_loop(bot_instance, loop: asyncio.AbstractEventLoop):
    time.sleep(5)
    while True:
        now_ts = time.time()
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        state["last_check"] = now_str

        if not state.get("paused", False) and state.get("subscribers"):
            try:
                df = fetch_candles()
                news_info = fetch_and_score_news()
                rep = run_full_analysis(df, news_info)
                state["last_report"] = rep
                state["last_news"] = news_info["headlines"]
                state["last_error"] = None

                sig = rep.get("signal")
                if sig:
                    side = sig["side"]
                    side_ts_map = state.setdefault("last_side_timestamps", {})
                    last_side_ts = float(side_ts_map.get(side, 0.0) or 0.0)
                    sig_key = f"{side}_{rep['timestamp'][:13]}"
                    if sig_key != state.get("last_signal_key") and (now_ts - last_side_ts) >= SIGNAL_COOLDOWN_SECONDS:
                        msg = (
                            f"🚨 <b>SINAL {side} — {SYMBOL_TD}</b>\n\n"
                            f"• Entrada: <b>{sig['price']}</b>\n"
                            f"• SL: <b>{sig['sl']}</b>\n"
                            f"• TP1: <b>{sig['tp1']}</b> | TP2: <b>{sig['tp2']}</b> | TP3: <b>{sig['tp3']}</b>\n"
                            f"• Confiança: <b>{sig['confidence']}%</b> ({sig['aligned']})\n"
                            f"• RSI: <b>{rep['rsi']}</b> | ATR: <b>{rep['atr']}</b>\n"
                            f"• Sessão: <b>{rep['session']}</b>\n"
                            f"• Notícias: <b>{rep['news_bias']}</b>"
                        )
                        for cid in list(state["subscribers"]):
                            try:
                                fut = asyncio.run_coroutine_threadsafe(
                                    bot_instance.send_message(chat_id=cid, text=msg, parse_mode="HTML"),
                                    loop,
                                )
                                fut.result(timeout=15)
                            except Exception as e:
                                print(f"[ERRO enviar Telegram {cid}] {e}", flush=True)

                        state["signals_sent"] = int(state.get("signals_sent", 0)) + 1
                        state["last_signal_time"] = now_str
                        state["last_signal_key"] = sig_key
                        side_ts_map[side] = now_ts
            except Exception as e:
                state["last_error"] = str(e)[:150]
                print(f"[ERRO ciclo] {e}", flush=True)

        save_state(state)
        time.sleep(CHECK_INTERVAL_SECONDS)


async def _post_init(app: Application):
    loop = asyncio.get_running_loop()
    threading.Thread(target=monitor_loop, args=(app.bot, loop), daemon=True).start()
    print("[TELEGRAM] Polling iniciado e loop de análise ativo.", flush=True)


def main():
    if not TELEGRAM_TOKEN or "COLA_AQUI" in TELEGRAM_TOKEN:
        print("[ERRO] TELEGRAM_TOKEN em falta! Preenche no bot.py ou nas Environment Variables do Render.", flush=True)
        while True:
            time.sleep(60)

    threading.Thread(target=start_web_server, daemon=True).start()

    app = Application.builder().token(TELEGRAM_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("analise", cmd_analise))
    app.add_handler(CommandHandler("noticias", cmd_noticias))
    app.add_handler(CommandHandler("filtro", cmd_filtro))
    app.add_handler(CommandHandler("pausar", cmd_pausar))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("stats", cmd_stats))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
