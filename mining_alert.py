#!/usr/bin/env python3
"""
mining-alert: avisa de cuando conviene minar BTC o BCH (mismo hardware SHA-256).

Compara los BTC/dia por TH/s de cada coin, como hace WhatToMine:
    ingresos = bloques/dia por TH/s x recompensa media por bloque
    bloques/dia por TH/s = 1e12 * 86400 / (dificultad * 2^32)
BCH se pasa a BTC con el precio BCH/BTC y se le descuenta la comision de la
conversion automatica de ViaBTC (~0,2%). La electricidad se cancela porque la
maquina es la misma.

Decision con banda muerta (histeresis) y mediana de las ultimas muestras, porque
la dificultad de BCH se ajusta bloque a bloque y es ruidosa:
  - Si se esta en BTC: pasa a BCH cuando la ventaja (mediana) >= ENTER_BCH_PCT.
  - Si se esta en BCH: vuelve a BTC cuando la ventaja (mediana) <= EXIT_BCH_PCT.
La mediana ignora picos aislados de una sola muestra.
Entre ambos umbrales no avisa.

Uso:
    python3 mining_alert.py            # ejecucion normal (la del workflow)
    python3 mining_alert.py --dry-run  # no envia Telegram ni guarda estado
    python3 mining_alert.py --probe    # comprueba cada API y sale
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from statistics import median
from zoneinfo import ZoneInfo

# ---------------- Configuracion ----------------
STATE_FILE = "mining_state.json"

CONVERSION_FEE = 0.002      # ViaBTC auto-conversion BCH->BTC (~0,2% segun tu historial)
BTC_POOL_FEE = 0.0          # comision de la pool minando BTC (revisar en ViaBTC)
BCH_POOL_FEE = 0.0          # comision de la pool minando BCH (revisar en ViaBTC)
BCH_BLOCK_SUBSIDY = 3.125   # BCH tras el halving de 2024. Revisar en el siguiente (~2028)
BTC_REWARD_BLOCKS = 144     # ventana (~1 dia) para la recompensa media de BTC incl. fees

ENTER_BCH_PCT = 1.0         # BCH debe superar a BTC en >= 1% (tras comisiones) para avisar
EXIT_BCH_PCT = 0.2          # vuelve a BTC cuando la ventaja de BCH baja de 0,2%
SMOOTH_SAMPLES = 6          # muestras horarias para la mediana (~6 h)
MIN_SAMPLES = 3             # minimas muestras antes de poder cambiar de recomendacion
MAX_SAMPLES_KEPT = 48
MAX_PLAUSIBLE_MARGIN_PCT = 25.0  # un margen BCH/BTC mayor (en valor absoluto) se toma como dato erroneo de alguna API
FAILS_BEFORE_ALERT = 6      # fallos de datos seguidos antes de avisar por Telegram

MINER_THS = 580.0           # solo para mostrar la diferencia estimada en BTC/dia
SHORT_MESSAGES = True       # True: el aviso es solo "Mina BTC" / "Mina BCH". False: con ventaja y cifras

TWO_32 = 2 ** 32
UA = {"User-Agent": "mining-alert/1.0"}


# ---------------- Red ----------------
def http_get(url, timeout=20, retries=3, retry_delay=5):
    last = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode()
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        print(f"Aviso: fallo GET {url} (intento {attempt}/{retries}): {last}")
        if attempt < retries:
            time.sleep(retry_delay * attempt)
    raise last


def get_json(url, **kw):
    return json.loads(http_get(url, **kw))


def first_ok(label, fetchers):
    """Prueba cada fuente en orden y devuelve (valor, nombre_fuente)."""
    errors = []
    for name, fn in fetchers:
        try:
            return fn(), name
        except Exception as e:
            errors.append(f"{name}: {e}")
            print(f"Aviso: {label} fallo con {name} ({e})")
    raise RuntimeError(f"{label}: todas las fuentes fallaron -> " + " | ".join(errors))


# ---------------- Fuentes de datos ----------------
def btc_difficulty_mempool():
    d = get_json("https://mempool.space/api/v1/mining/hashrate/3d")
    return float(d["currentDifficulty"])


def btc_difficulty_blockchair():
    d = get_json("https://api.blockchair.com/bitcoin/stats")
    return float(d["data"]["difficulty"])


def btc_avg_reward_mempool():
    """Recompensa media por bloque (subsidio + comisiones) en BTC, ultimos ~144 bloques."""
    d = get_json(f"https://mempool.space/api/v1/mining/reward-stats/{BTC_REWARD_BLOCKS}")
    blocks = int(d["endBlock"]) - int(d["startBlock"]) + 1
    return float(d["totalReward"]) / blocks / 1e8


def btc_avg_reward_fallback():
    """Sin mempool.space: subsidio actual + sin comisiones (conservador)."""
    return 3.125


def bch_difficulty_blockchair():
    d = get_json("https://api.blockchair.com/bitcoin-cash/stats")
    return float(d["data"]["difficulty"])


def bch_btc_price_coingecko():
    d = get_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin-cash&vs_currencies=btc")
    return float(d["bitcoin-cash"]["btc"])


def bch_btc_price_kraken():
    d = get_json("https://api.kraken.com/0/public/Ticker?pair=BCHXBT")
    res = next(iter(d["result"].values()))
    return float(res["c"][0])


def gather_inputs():
    btc_diff, s1 = first_ok("dificultad BTC", [
        ("mempool.space", btc_difficulty_mempool),
        ("blockchair", btc_difficulty_blockchair),
    ])
    btc_reward, s2 = first_ok("recompensa BTC", [
        ("mempool.space", btc_avg_reward_mempool),
        ("subsidio fijo", btc_avg_reward_fallback),
    ])
    bch_diff, s3 = first_ok("dificultad BCH", [("blockchair", bch_difficulty_blockchair)])
    price, s4 = first_ok("precio BCH/BTC", [
        ("coingecko", bch_btc_price_coingecko),
        ("kraken", bch_btc_price_kraken),
    ])
    # Un cero o un valor negativo de una API (error raro de la fuente) no es un
    # dato valido: se trata como fallo de datos y no como un calculo roto.
    for label, value in (("dificultad BTC", btc_diff), ("recompensa BTC", btc_reward),
                         ("dificultad BCH", bch_diff), ("precio BCH/BTC", price)):
        if not value > 0:
            raise RuntimeError(f"{label} no válida ({value})")
    return {
        "btc_diff": btc_diff, "btc_reward": btc_reward,
        "bch_diff": bch_diff, "bch_btc_price": price,
        "sources": f"BTC dif:{s1} rec:{s2} | BCH dif:{s3} | precio:{s4}",
    }


# ---------------- Calculo ----------------
def revenue_btc_per_th_day(diff, reward):
    return 1e12 * 86400 / (diff * TWO_32) * reward


def compute_margin(inp):
    """Ventaja de BCH sobre BTC en %, tras comisiones de pool y conversion."""
    btc = revenue_btc_per_th_day(inp["btc_diff"], inp["btc_reward"]) * (1 - BTC_POOL_FEE)
    bch = (revenue_btc_per_th_day(inp["bch_diff"], BCH_BLOCK_SUBSIDY)
           * inp["bch_btc_price"] * (1 - BCH_POOL_FEE) * (1 - CONVERSION_FEE))
    return (bch / btc - 1) * 100, btc, bch


# ---------------- Decision (pura, testeable) ----------------
def decide(current, samples):
    """
    current: 'BTC' | 'BCH' | None. samples: lista de margenes (% a favor de BCH).
    Devuelve (nuevo_estado, cambio: bool).
    """
    recent = samples[-SMOOTH_SAMPLES:]
    avg = median(recent)
    if current is None:
        return ("BCH" if avg >= ENTER_BCH_PCT else "BTC"), True
    if len(recent) < MIN_SAMPLES:
        return current, False
    if current == "BTC" and avg >= ENTER_BCH_PCT and samples[-1] >= ENTER_BCH_PCT:
        return "BCH", True
    if current == "BCH" and avg <= EXIT_BCH_PCT:
        return "BTC", True
    return current, False


# ---------------- Estado ----------------
def load_state():
    """
    Estado guardado. Si no existe es la primera vez; si existe pero esta
    vacio, corrupto o no es un diccionario se avisa en el log y se empieza de
    cero (volvera a mandar el "estado inicial" y reconstruye las muestras).
    """
    s = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                s = json.load(f)
            if not isinstance(s, dict):
                raise ValueError(f"se esperaba un diccionario y es {type(s).__name__}")
        except ValueError as e:
            print(f"Aviso: {STATE_FILE} está corrupto ({e}), se empieza de cero")
            s = {}
    s.setdefault("current", None)
    s.setdefault("samples", [])
    s.setdefault("fails", 0)
    s.setdefault("fail_alerted", False)
    s.setdefault("pinned_id", None)
    s.setdefault("pin_bootstrap", False)
    if not isinstance(s["samples"], list):
        s["samples"] = []
    return s


def save_state(s):
    """Escribe el estado entero o nada (temporal + renombrado)."""
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------------- Telegram ----------------
def send_telegram(msg, retries=3):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("Sin credenciales de Telegram, mensaje no enviado:\n" + msg)
        return None
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode()
    last = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(url, data=data, timeout=20) as r:
                body = r.read().decode()
            try:
                return json.loads(body)["result"]["message_id"]
            except Exception:
                return None
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        print(f"Aviso: fallo al enviar a Telegram (intento {attempt}/{retries}): {last}")
        if attempt < retries:
            time.sleep(3 * attempt)
    raise last


def build_message(new_state, avg, last, btc, bch, initial=False, head=None):
    diff_btc_day = abs(bch - btc) * MINER_THS
    if SHORT_MESSAGES:
        return f"⛏️ Mina {new_state}"
    if head:
        pass
    elif initial:
        head = f"⛏️ Estado inicial: mejor minar {new_state}"
    elif new_state == "BCH":
        head = "⛏️ Mina BCH"
    else:
        head = "⛏️ Vuelve a BTC"
    lines = [
        head,
        f"Ventaja de BCH sobre BTC: {avg:+.1f}% (mediana {min(len(last), SMOOTH_SAMPLES)}h), ahora {last[-1]:+.1f}%",
        f"BTC {btc * MINER_THS:.6f} vs BCH {bch * MINER_THS:.6f} BTC/dia ({MINER_THS:.0f} TH/s)",
        f"Diferencia: {diff_btc_day:.6f} BTC/dia",
        f"(BCH ya con -{CONVERSION_FEE * 100:.1f}% de conversion)",
        f"{datetime.now(ZoneInfo('Europe/Madrid')):%d/%m %H:%M}",
    ]
    return "\n".join(lines)


# ---------------- Mensaje fijado ----------------
def tg_call(method, **params):
    """Llamada a la API de Telegram. No imprime la URL (lleva el token)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=UA), timeout=20) as r:
            return json.loads(r.read().decode())["result"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Telegram {method}: HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"Telegram {method}: {type(e).__name__}") from None


def pin_recommendation(state, message_id):
    """
    Fija el mensaje de la recomendacion actual arriba del chat y desfija el
    anterior (el que fijo este mismo bot). Si algo falla no rompe el bot: el
    aviso ya salio y solo se pierde el fijado.
    """
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not message_id or not chat_id or not os.environ.get("TELEGRAM_BOT_TOKEN"):
        return
    old = state.get("pinned_id")
    if old and old != message_id:
        try:
            tg_call("unpinChatMessage", chat_id=chat_id, message_id=old)
        except Exception as e:
            print(f"Aviso: no se pudo desfijar el mensaje anterior ({e})")
    try:
        tg_call("pinChatMessage", chat_id=chat_id, message_id=message_id, disable_notification="true")
        state["pinned_id"] = message_id
    except Exception as e:
        print(f"Aviso: no se pudo fijar el mensaje ({e})")


# ---------------- Main ----------------
def probe():
    print("== Probe de APIs ==")
    ok = True
    for name, fn in [
        ("BTC dificultad mempool.space", btc_difficulty_mempool),
        ("BTC dificultad blockchair", btc_difficulty_blockchair),
        ("BTC recompensa media mempool.space", btc_avg_reward_mempool),
        ("BCH dificultad blockchair", bch_difficulty_blockchair),
        ("BCH/BTC precio coingecko", bch_btc_price_coingecko),
        ("BCH/BTC precio kraken", bch_btc_price_kraken),
    ]:
        try:
            print(f"OK   {name}: {fn()}")
        except Exception as e:
            ok = False
            print(f"FAIL {name}: {e}")
    try:
        inp = gather_inputs()
        m, btc, bch = compute_margin(inp)
        print(f"\nCalculo completo: ventaja BCH {m:+.2f}% | BTC {btc*MINER_THS:.6f} | BCH {bch*MINER_THS:.6f} BTC/dia ({MINER_THS:.0f} TH/s)")
        print("Fuentes:", inp["sources"])
        print("Compara con WhatToMine: BTC ~", f"{btc*MINER_THS:.6f}", "BTC/dia.")
    except Exception as e:
        ok = False
        print(f"\nFAIL calculo completo: {e}")
    return 0 if ok else 1


def main():
    dry = "--dry-run" in sys.argv
    if "--probe" in sys.argv:
        sys.exit(probe())

    state = load_state()
    try:
        inp = gather_inputs()
        margin, btc, bch = compute_margin(inp)
        if abs(margin) > MAX_PLAUSIBLE_MARGIN_PCT:
            raise RuntimeError(
                f"margen BCH/BTC irreal ({margin:+.1f}%), probable dato erróneo de una API. {inp['sources']}"
            )
    except Exception as e:
        state["fails"] += 1
        print(f"Datos no disponibles ({state['fails']} seguidos): {e}")
        if state["fails"] >= FAILS_BEFORE_ALERT and not state["fail_alerted"] and not dry:
            send_telegram(f"⚠️ mining-alert: {state['fails']} ejecuciones seguidas sin poder leer datos de dificultad o precio.")
            state["fail_alerted"] = True
        if not dry:
            save_state(state)
        return

    state["fails"] = 0
    state["fail_alerted"] = False

    state["samples"].append(round(margin, 4))
    state["samples"] = state["samples"][-MAX_SAMPLES_KEPT:]
    recent = state["samples"][-SMOOTH_SAMPLES:]
    avg = median(recent)

    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC | ventaja BCH {margin:+.2f}% | mediana {avg:+.2f}% | actual: {state['current']}")
    print("Fuentes:", inp["sources"])

    new_state, changed = decide(state["current"], state["samples"])
    if changed:
        initial = state["current"] is None
        msg = build_message(new_state, avg, state["samples"], btc, bch, initial=initial)
        print("AVISO:\n" + msg)
        if not dry:
            pin_recommendation(state, send_telegram(msg))
            state["pin_bootstrap"] = True
        state["current"] = new_state
    elif state["current"] and not state.get("pin_bootstrap"):
        # Una sola vez: si ya habia recomendacion pero nunca se fijo nada,
        # se manda el estado actual y se fija, para tener el mensaje arriba.
        msg = build_message(state["current"], avg, state["samples"], btc, bch,
                            head=f"⛏️ Estado actual: mina {state['current']}")
        print("FIJADO INICIAL:\n" + msg)
        if not dry:
            pin_recommendation(state, send_telegram(msg))
            state["pin_bootstrap"] = True

    if not dry:
        save_state(state)


if __name__ == "__main__":
    main()
