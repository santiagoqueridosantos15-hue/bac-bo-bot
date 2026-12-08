import asyncio
import json
import os
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ==============================================================================
# 1. CONFIGURAÇÕES (PREENCHE AQUI)
# ==============================================================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "9159942900:AAGHZ-PNWVRkW_FbrVYkXkn1USmnN1mgdLs")
MARKET_API_KEY = os.getenv("MARKET_API_KEY", "1ca96b400f134caabe5b4afcf4313e1f")
MARKET_API_BASE_URL = os.getenv("MARKET_API_BASE_URL", "https://api.exemplo.com/v1")
NEWS_API_KEY = os.getenv("NEWS_API_KEY", "")  # Opcional (NewsAPI)

SYMBOL = "XAUUSD"
CHECK_INTERVAL_SECONDS = 60  # Respeita o limite de pedidos da tua API gratuita
MIN_CONFIDENCE = 75          # Pontuação mínima (0 a 100) para enviar sinal
NEWS_BUFFER_MINUTES = 20     # Janela de bloqueio antes/depois de notícias USD High
SIGNALS_FILE = "signals_xauusd.json"

active_chats: set[int] = set()
bot_paused: bool = False


# ==============================================================================
# 2. PERSISTÊNCIA DE SINAIS (WIN / LOSS AUTOMÁTICO)
# ==============================================================================
def load_signals() -> list[dict]:
    if not os.path.exists(SIGNALS_FILE):
        return []
    try:
        with open(SIGNALS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_signals(signals: list[dict]) -> None:
    with open(SIGNALS_FILE, "w", encoding="utf-8") as f:
        json.dump(signals, f, indent=2, ensure_ascii=False)


# ==============================================================================
# 3. DADOS DE MERCADO (ADAPTA O PARSING AO JSON DA TUA API)
# ==============================================================================
def fetch_candles_df(timeframe: str, limit: int = 220) -> pd.DataFrame | None:
    """
    Busca velas OHLCV (open, high, low, close) para o XAUUSD no timeframe indicado
    (ex.: '5min', '15min', '1h') e devolve um DataFrame ordenado cronologicamente.
    Adapta o URL, query params e leitura JSON ao formato exato da tua API.
    """
    try:
        url = f"{MARKET_API_BASE_URL}/time_series"
        params = {
            "symbol": SYMBOL,
            "interval": timeframe,
            "outputsize": limit,
            "apikey": MARKET_API_KEY,
        }
        resp = requests.get(url, params=params, timeout=12)
        resp.raise_for_status()
        payload = resp.json()

        # Exemplo genérico: tenta ler lista em 'values' ou 'data'
        rows = payload.get("values") or payload.get("data") or []
        if not rows:
            return None

        df = pd.DataFrame(rows)
        rename_map = {
            "datetime": "time",
            "t": "time",
            "o": "open",
            "h": "high",
            "l": "low",
            "c": "close",
            "v": "volume",
        }
        df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})

        for col in ["open", "high", "low", "close"]:
            if col not in df.columns:
                return None
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        if len(df) < 60:
            return None

        # Se vier da mais recente para a mais antiga, inverte para ordem cronológica
        if "time" in df.columns and len(df) > 1:
            try:
                t0 = pd.to_datetime(df["time"].iloc[0])
                t1 = pd.to_datetime(df["time"].iloc[-1])
                if t0 > t1:
                    df = df.iloc[::-1].reset_index(drop=True)
            except Exception:
                pass

        return df
    except Exception as e:
        print(f"[ERRO MERCADO {timeframe}] {e}")
        return None


# ==============================================================================
# 4. FILTRO DE NOTÍCIAS
# ==============================================================================
def get_upcoming_high_impact_usd_events() -> list[dict]:
    """
    Liga aqui a uma fonte de calendário económico se quiseres.
    Formato esperado:
    [{"title": "CPI y/y", "currency": "USD", "impact": "High", "time_utc": datetime(...)}]
    """
    return []


def check_economic_calendar(events: list[dict], buffer_minutes: int = NEWS_BUFFER_MINUTES) -> tuple[bool, str]:
    now = datetime.now(timezone.utc)
    for ev in events:
        if ev.get("currency") != "USD" or ev.get("impact") != "High":
            continue
        ev_time = ev.get("time_utc")
        if isinstance(ev_time, datetime):
            if ev_time.tzinfo is None:
                ev_time = ev_time.replace(tzinfo=timezone.utc)
            if abs((ev_time - now).total_seconds()) <= buffer_minutes * 60:
                return False, f"Notícia USD alto impacto: {ev.get('title', 'Evento')}"
    return True, "Calendário limpo"


def fetch_gold_headlines(news_api_key: str) -> list[str]:
    if not news_api_key:
        return []
    try:
        url = (
            "https://newsapi.org/v2/everything?"
            "q=(gold OR XAUUSD OR Federal Reserve OR inflation)&"
            "language=en&sortBy=publishedAt&pageSize=3&"
            f"apiKey={news_api_key}"
        )
        r = requests.get(url, timeout=8)
        r.raise_for_status()
        articles = r.json().get("articles", [])
        return [a["title"] for a in articles if a.get("title")]
    except Exception:
        return []


# ==============================================================================
# 5. INDICADORES E ESTRATÉGIAS TÉCNICAS
# ==============================================================================
def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["ema_20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema_50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema_200"] = df["close"].ewm(span=200, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))

    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift()).abs()
    low_close = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()

    return df


def strategy_macro_trend(df_h1: pd.DataFrame) -> dict:
    last = df_h1.iloc[-1]
    if pd.notna(last["ema_200"]):
        if last["close"] > last["ema_20"] > last["ema_50"] > last["ema_200"]:
            return {"bias": "BUY", "score": 30, "reason": "H1 em tendência de alta (EMA 20>50>200)"}
        if last["close"] < last["ema_20"] < last["ema_50"] < last["ema_200"]:
            return {"bias": "SELL", "score": 30, "reason": "H1 em tendência de baixa (EMA 20<50<200)"}
    # Fallback caso tenha menos de 200 velas no histórico
    if last["close"] > last["ema_20"] > last["ema_50"]:
        return {"bias": "BUY", "score": 25, "reason": "H1 em alta (EMA 20>50)"}
    if last["close"] < last["ema_20"] < last["ema_50"]:
        return {"bias": "SELL", "score": 25, "reason": "H1 em baixa (EMA 20<50)"}
    return {"bias": "NEUTRAL", "score": 0, "reason": "H1 sem tendência definida"}


def strategy_structure_liquidity(df_m15: pd.DataFrame) -> dict:
    recent = df_m15.iloc[-25:-2]
    prev = df_m15.iloc[-2]
    curr = df_m15.iloc[-1]

    swing_high = recent["high"].max()
    swing_low = recent["low"].min()

    if prev["low"] < swing_low and curr["close"] > swing_low and curr["close"] > curr["open"]:
        return {"bias": "BUY", "score": 25, "reason": f"Varredura liquidez M15 abaixo de {swing_low:.2f} com rejeição BUY"}
    if prev["high"] > swing_high and curr["close"] < swing_high and curr["close"] < curr["open"]:
        return {"bias": "SELL", "score": 25, "reason": f"Varredura liquidez M15 acima de {swing_high:.2f} com rejeição SELL"}

    return {"bias": "NEUTRAL", "score": 0, "reason": "Sem varredura de liquidez em M15"}


def strategy_pullback_momentum(df_m5: pd.DataFrame) -> dict:
    prev = df_m5.iloc[-2]
    curr = df_m5.iloc[-1]

    if pd.isna(curr["rsi"]):
        return {"bias": "NEUTRAL", "score": 0, "reason": "RSI indisponível"}

    if prev["low"] <= prev["ema_20"] and curr["close"] > curr["ema_20"] and 45 <= curr["rsi"] <= 68:
        return {"bias": "BUY", "score": 25, "reason": f"Pullback EMA20 M5 com RSI {curr['rsi']:.1f}"}
    if prev["high"] >= prev["ema_20"] and curr["close"] < curr["ema_20"] and 32 <= curr["rsi"] <= 55:
        return {"bias": "SELL", "score": 25, "reason": f"Pullback EMA20 M5 com RSI {curr['rsi']:.1f}"}

    return {"bias": "NEUTRAL", "score": 0, "reason": "Sem gatilho de pullback em M5"}


def strategy_volatility_filter(df_m5: pd.DataFrame) -> dict:
    curr = df_m5.iloc[-1]
    atr_mean = df_m5["atr"].iloc[-30:].mean()

    if pd.isna(curr["atr"]) or pd.isna(atr_mean) or atr_mean == 0:
        return {"bias": "BLOCK", "score": 0, "reason": "ATR indisponível"}

    ratio = curr["atr"] / atr_mean
    if ratio < 0.65:
        return {"bias": "BLOCK", "score": 0, "reason": "Volatilidade muito baixa (mercado parado)"}
    if ratio > 2.4:
        return {"bias": "BLOCK", "score": 0, "reason": "Volatilidade extrema (risco de estalo)"}

    return {"bias": "OK", "score": 20, "reason": f"Volatilidade saudável (ATR {curr['atr']:.2f})"}


# ==============================================================================
# 6. CÉREBRO CENTRAL DE DECISÃO
# ==============================================================================
def analyze_market(df_h1: pd.DataFrame, df_m15: pd.DataFrame, df_m5: pd.DataFrame) -> dict | None:
    events = get_upcoming_high_impact_usd_events()
    safe_news, _ = check_economic_calendar(events)
    if not safe_news:
        return None

    df_h1 = compute_indicators(df_h1)
    df_m15 = compute_indicators(df_m15)
    df_m5 = compute_indicators(df_m5)

    vol = strategy_volatility_filter(df_m5)
    if vol["bias"] == "BLOCK":
        return None

    s_h1 = strategy_macro_trend(df_h1)
    s_m15 = strategy_structure_liquidity(df_m15)
    s_m5 = strategy_pullback_momentum(df_m5)

    if s_h1["bias"] == "NEUTRAL":
        return None

    side = s_h1["bias"]
    score = s_h1["score"] + vol["score"]
    reasons = [s_h1["reason"], vol["reason"]]

    if s_m15["bias"] == side:
        score += s_m15["score"]
        reasons.append(s_m15["reason"])
    elif s_m15["bias"] != "NEUTRAL":
        score -= 20

    if s_m5["bias"] == side:
        score += s_m5["score"]
        reasons.append(s_m5["reason"])
    elif s_m5["bias"] != "NEUTRAL":
        score -= 15

    if score < MIN_CONFIDENCE:
        return None

    entry = float(df_m5.iloc[-1]["close"])
    atr_m15 = float(df_m15.iloc[-1]["atr"])
    sl_dist = max(atr_m15 * 1.5, 2.5)
    tp_dist = sl_dist * 2.0

    if side == "BUY":
        sl = round(entry - sl_dist, 2)
        tp = round(entry + tp_dist, 2)
    else:
        sl = round(entry + sl_dist, 2)
        tp = round(entry - tp_dist, 2)

    return {
        "id": int(time.time()),
        "symbol": SYMBOL,
        "side": side,
        "confidence": min(score, 100),
        "entry": round(entry, 2),
        "sl": sl,
        "tp": tp,
        "rr": "1:2",
        "reasons": reasons,
        "headlines": fetch_gold_headlines(NEWS_API_KEY),
        "status": "OPEN",
        "created_at": int(time.time()),
    }


# ==============================================================================
# 7. LOOP AUTOMÁTICO E COMANDOS TELEGRAM
# ==============================================================================
async def broadcast(app: Application, text: str) -> None:
    for chat_id in list(active_chats):
        try:
            await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")
        except Exception as e:
            print(f"[ERRO TELEGRAM {chat_id}] {e}")


async def monitor_loop(app: Application) -> None:
    while True:
        if not bot_paused and active_chats:
            df_h1 = fetch_candles_df("1h", limit=220)
            df_m15 = fetch_candles_df("15min", limit=120)
            df_m5 = fetch_candles_df("5min", limit=120)

            if df_h1 is not None and df_m15 is not None and df_m5 is not None:
                current_price = float(df_m5.iloc[-1]["close"])
                signals = load_signals()
                changed = False

                # 1. Atualizar sinais abertos (WIN / LOSS)
                for sig in signals:
                    if sig["status"] != "OPEN":
                        continue

                    if sig["side"] == "BUY":
                        if current_price >= sig["tp"]:
                            sig["status"] = "WIN"
                            sig["closed_price"] = round(current_price, 2)
                            changed = True
                            await broadcast(
                                app,
                                f"✅ *WIN — {sig['symbol']} (BUY)*\n"
                                f"Entrada: `{sig['entry']}` | TP: `{sig['tp']}`\n"
                                f"Preço: `{current_price:.2f}`",
                            )
                        elif current_price <= sig["sl"]:
                            sig["status"] = "LOSS"
                            sig["closed_price"] = round(current_price, 2)
                            changed = True
                            await broadcast(
                                app,
                                f"❌ *LOSS — {sig['symbol']} (BUY)*\n"
                                f"Entrada: `{sig['entry']}` | SL: `{sig['sl']}`\n"
                                f"Preço: `{current_price:.2f}`",
                            )

                    elif sig["side"] == "SELL":
                        if current_price <= sig["tp"]:
                            sig["status"] = "WIN"
                            sig["closed_price"] = round(current_price, 2)
                            changed = True
                            await broadcast(
                                app,
                                f"✅ *WIN — {sig['symbol']} (SELL)*\n"
                                f"Entrada: `{sig['entry']}` | TP: `{sig['tp']}`\n"
                                f"Preço: `{current_price:.2f}`",
                            )
                        elif current_price >= sig["sl"]:
                            sig["status"] = "LOSS"
                            sig["closed_price"] = round(current_price, 2)
                            changed = True
                            await broadcast(
                                app,
                                f"❌ *LOSS — {sig['symbol']} (SELL)*\n"
                                f"Entrada: `{sig['entry']}` | SL: `{sig['sl']}`\n"
                                f"Preço: `{current_price:.2f}`",
                            )

                # 2. Procurar novo sinal se não houver sinal aberto no ativo
                has_open = any(s["status"] == "OPEN" and s["symbol"] == SYMBOL for s in signals)
                if not has_open:
                    new_sig = analyze_market(df_h1, df_m15, df_m5)
                    if new_sig:
                        signals.append(new_sig)
                        changed = True
                        reasons_txt = "\n".join(f"• {r}" for r in new_sig["reasons"])
                        news_txt = ""
                        if new_sig["headlines"]:
                            news_txt = "\n*Manchetes:*\n" + "\n".join(f"◦ {h}" for h in new_sig["headlines"])

                        await broadcast(
                            app,
                            f"🚨 *SINAL XAUUSD — {new_sig['side']}* (Confiança: *{new_sig['confidence']}/100*)\n"
                            f"Entrada: `{new_sig['entry']}`\n"
                            f"SL: `{new_sig['sl']}` | TP: `{new_sig['tp']}` *(R:R {new_sig['rr']})*\n\n"
                            f"*Análise:*\n{reasons_txt}{news_txt}",
                        )

                if changed:
                    save_signals(signals)

        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global bot_paused
    bot_paused = False
    active_chats.add(update.effective_chat.id)
    await update.message.reply_text(
        "🟢 Robô *XAUUSD* ligado e a correr em automático.\n"
        "Comandos: `/status`, `/stats`, `/pausar`, `/start`",
        parse_mode="Markdown",
    )


async def pause_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global bot_paused
    bot_paused = True
    await update.message.reply_text("⏸️ Robô pausado. Usa `/start` para retomar.")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    signals = load_signals()
    open_sigs = [s for s in signals if s["status"] == "OPEN"]
    estado = "PAUSADO" if bot_paused else "ATIVO"
    await update.message.reply_text(
        f"📡 *Estado:* *{estado}*\n"
        f"• Ativo: `{SYMBOL}`\n"
        f"• Sinais abertos: *{len(open_sigs)}*\n"
        f"• Confiança mínima: *{MIN_CONFIDENCE}/100*",
        parse_mode="Markdown",
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    signals = load_signals()
    wins = sum(1 for s in signals if s["status"] == "WIN")
    losses = sum(1 for s in signals if s["status"] == "LOSS")
    open_count = sum(1 for s in signals if s["status"] == "OPEN")
    total = wins + losses
    winrate = (wins / total * 100) if total > 0 else 0.0
    await update.message.reply_text(
        f"📊 *Resultados {SYMBOL}*\n"
        f"• WIN: *{wins}*\n"
        f"• LOSS: *{losses}*\n"
        f"• Abertos: *{open_count}*\n"
        f"• Winrate: *{winrate:.1f}%*",
        parse_mode="Markdown",
    )


async def post_init(app: Application) -> None:
    app.create_task(monitor_loop(app))


def main() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("pausar", pause_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.run_polling()


if __name__ == "__main__":
    main()
