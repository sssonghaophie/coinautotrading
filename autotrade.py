"""
Bitget BTCUSDT USDT-M futures live bot (DEBUG VER.)
Strategy: same as backtest "bullish gap" long-only strategy,
but with risk_per_trade = 5% and RR = 1:6.

- Timeframe: 15m
- Symbol: BTCUSDT_UMCBL (USDT-M perpetual futures on Bitget v1 mix API)
- Long-only.
- Reference pattern (same as backtest):

  prev_high_2 = high of candle i-2
  gap_pct    = (low[i] / prev_high_2) - 1

  If gap_pct >= 0.18% (0.0018), candle i becomes a "reference bar"
  and we place a limit BUY at its low.

- Stop loss price: prev_high_2 (high of candle i-2).  ← 그대로 유지
- Take profit price: entry + (entry - stop) * 6  (risk:reward = 1:6).
- Dynamic leverage / position size:
    We target risk_per_trade = 5% of account equity.
    Let sl_pct = abs(entry - stop) / entry.
    Desired leverage L_raw = risk_per_trade / sl_pct.
    We clamp leverage to MAX_LEVERAGE, and set notional = equity * L.
    Position size = notional / entry_price.
- If a new reference bar appears while the entry order is still not filled,
  we cancel the previous entry order and place a new one for the new setup.
- Fees, affiliate payback, yearly re-deposit etc. are NOT implemented here.

!!! IMPORTANT !!!
- This is example code. Use it at your own risk.
- Test thoroughly on DEMO account or with tiny size before real money.
- Read Bitget API docs and python-bitget docs to understand parameters.
"""

import time
import math
from dataclasses import dataclass
from typing import Optional, List, Dict, Any

from pybitget import Client  # pip install python-bitget


# ============== USER CONFIG ===================

SYMBOL = "BTCUSUSDT_UMCBL"  # 수정 필요하면 여기만 바꿔도 됨
SYMBOL = "BTCUSDT_UMCBL"    # Bitget futures symbol (v1 mix API)
MARGIN_COIN = "USDT"        # Margin coin for BTCUSDT_UMCBL
PRODUCT_TYPE = "UMCBL"      # USDT-M futures product type (for some account APIs)

GRANULARITY = "15m"         # 15-minute candles
CHECK_INTERVAL_SEC = 10     # main loop sleep interval (초마다 루프 한 번)

GAP_THRESHOLD = 0.0018      # 0.18% as decimal
RISK_PER_TRADE = 0.05       # ✅ risk 5% of equity per trade
MAX_LEVERAGE = 80           # cap leverage like backtest

# ✅ 최소 주문 금액 관련 상수/체크 제거 완료

# ===============================================


@dataclass
class StrategyState:
    last_signal_ts: Optional[int] = None      # timestamp(ms) of last processed reference candle
    entry_order_id: Optional[str] = None
    position_open: bool = False
    entry_price: Optional[float] = None
    sl_price: Optional[float] = None
    tp_price: Optional[float] = None
    position_size: Optional[float] = None


def get_recent_candles(client: Client, symbol: str, granularity: str, lookback_minutes: int = 60) -> List[List[str]]:
    """
    Fetch recent futures candles using python-bitget.

    네 환경에서는 mix_get_candles 반환값이
    그냥 [[ts, open, high, low, close, vol_base, vol_quote], ...] 형태의 리스트일 수 있으니
    dict / list 두 케이스 모두 처리.

    + 각 스텝마다 print 로 확인 가능.
    """
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - lookback_minutes * 60 * 1000

    print(f"\n[STEP] Fetching candles: symbol={symbol}, granularity={granularity}, "
          f"start_ms={start_ms}, end_ms={now_ms}")
    raw = client.mix_get_candles(symbol, granularity, start_ms, now_ms)
    print(f"[DEBUG] raw candles response type: {type(raw)}")

    # 1) dict 형태 처리
    if isinstance(raw, dict):
        if "data" in raw:
            candles = raw["data"]
            print(f"[DEBUG] Detected dict response with 'data'. #candles={len(candles)}")
        else:
            print(f"[ERROR] Unexpected dict candle response (no 'data'): {raw}")
            raise RuntimeError(f"Unexpected candle response (dict without 'data'): {raw}")

    # 2) 리스트 형태 처리
    elif isinstance(raw, list):
        candles = raw
        print(f"[DEBUG] Detected list response. #candles={len(candles)}")

    else:
        print(f"[ERROR] Unexpected candle response type: {type(raw)} -> {raw}")
        raise RuntimeError(f"Unexpected candle response type: {type(raw)} -> {raw}")

    if not candles:
        print(f"[ERROR] No candles returned.")
        raise RuntimeError(f"No candles returned: {raw}")

    # timestamp 기준으로 오래된 순 정렬
    candles_sorted = sorted(candles, key=lambda x: int(x[0]))
    first_ts = int(candles_sorted[0][0])
    last_ts = int(candles_sorted[-1][0])
    print(f"[INFO] Candles sorted. First ts={first_ts}, Last ts={last_ts}, Count={len(candles_sorted)}")
    return candles_sorted


def parse_candle(candle: List[str]) -> Dict[str, Any]:
    """
    Convert raw candle list to dict with numeric fields.
    candle: [timestamp_ms, open, high, low, close, vol_base, vol_quote]
    """
    return {
        "ts": int(candle[0]),
        "open": float(candle[1]),
        "high": float(candle[2]),
        "low": float(candle[3]),
        "close": float(candle[4]),
        "vol_base": float(candle[5]),
        "vol_quote": float(candle[6]),
    }


def detect_bullish_gap_signal(candles: List[List[str]], last_signal_ts: Optional[int]) -> Optional[Dict[str, Any]]:
    """
    Implement the same bullish gap logic as the backtest:

    prev_high_2 = high of candle i-2
    gap_pct = (low[i] / prev_high_2) - 1

    If gap_pct >= GAP_THRESHOLD, candle i is reference.

    We only return a new signal when we see a *new* reference candle
    (timestamp different from last_signal_ts).

    SL은 예전과 동일하게 prev_high_2 를 사용한다.
    """
    print("[STEP] Detecting bullish gap signal...")
    if len(candles) < 3:
        print("[INFO] Not enough candles (need >=3).")
        return None

    c0 = parse_candle(candles[-3])  # i-2
    c1 = parse_candle(candles[-2])  # i-1 (unused, for debug)
    c2 = parse_candle(candles[-1])  # i   (reference candidate)

    print(f"[DEBUG] Candle i-2 ts={c0['ts']} high={c0['high']}")
    print(f"[DEBUG] Candle i-1 ts={c1['ts']} high={c1['high']} low={c1['low']}")
    print(f"[DEBUG] Candle i   ts={c2['ts']} low={c2['low']}")

    prev_high_2 = c0["high"]
    ref_low = c2["low"]

    if prev_high_2 <= 0:
        print("[WARN] prev_high_2 <= 0, skip.")
        return None

    gap_pct = ref_low / prev_high_2 - 1.0
    print(f"[DEBUG] gap_pct = (low_i / high_i-2 - 1) = {gap_pct*100:.4f}% (threshold={GAP_THRESHOLD*100:.4f}%)")

    if gap_pct >= GAP_THRESHOLD:
        if last_signal_ts is None or c2["ts"] != last_signal_ts:
            print("[SIGNAL] New bullish gap reference candle detected.")
            sl_price = prev_high_2  # SL = i-2 봉 high
            print(f"[DEBUG] SL price (prev_high_2) = {sl_price}")

            return {
                "ref_ts": c2["ts"],
                "entry_price": ref_low,
                "sl_price": sl_price,
                "gap_pct": gap_pct,
            }
        else:
            print("[INFO] Bullish gap, but same candle as last_signal_ts. No new signal.")
    else:
        print("[INFO] gap_pct below threshold. No signal.")

    return None


def get_equity_usdt(client: Client) -> float:
    """
    Get account equity in USDT for the given symbol/margin coin.
    Uses mix_get_account(symbol, marginCoin).
    """
    print("[STEP] Fetching account equity...")
    data = client.mix_get_account(SYMBOL, MARGIN_COIN)
    print(f"[DEBUG] mix_get_account raw: {data}")

    if not data or "data" not in data:
        raise RuntimeError(f"Failed to fetch account info: {data}")

    info = data["data"]
    equity = float(info.get("equity", "0"))
    print(f"[INFO] Current equity (USDT): {equity}")
    return equity


def adjust_leverage(client: Client, leverage: int):
    """
    Adjust leverage for the symbol.
    """
    leverage = max(1, min(int(leverage), MAX_LEVERAGE))
    print(f"[STEP] Adjusting leverage to {leverage}x for {SYMBOL}...")
    try:
        resp = client.mix_adjust_leverage(SYMBOL, MARGIN_COIN, leverage, holdSide="long")
        print(f"[DEBUG] mix_adjust_leverage response: {resp}")
    except Exception as e:
        print(f"[WARN] Failed to adjust leverage: {e}")
    else:
        print(f"[INFO] Leverage set to {leverage}x (or attempted).")


def cancel_open_orders_for_symbol(client: Client):
    """
    Cancel all open orders for this symbol.
    """
    print("[STEP] Checking open orders to cancel...")
    data = client.mix_get_open_order(SYMBOL)
    print(f"[DEBUG] mix_get_open_order raw: {data}")

    if not data or "data" not in data:
        print("[INFO] No open orders data (or unexpected format).")
        return

    open_orders = data["data"]
    if not open_orders:
        print("[INFO] No open orders to cancel.")
        return

    print(f"[INFO] Cancelling {len(open_orders)} open orders on {SYMBOL} ...")
    for o in open_orders:
        order_id = o.get("orderId")
        try:
            resp = client.mix_cancel_order(SYMBOL, MARGIN_COIN, order_id)
            print(f"  - cancelled order {order_id}, resp={resp}")
        except Exception as e:
            print(f"[WARN] Failed to cancel order {order_id}: {e}")


def compute_position_size(equity: float, entry_price: float, sl_price: float) -> (float, int):
    """
    Compute dynamic leverage and position size to risk ~5% of equity.
    Returns (size, leverage_int).

    sl_pct * leverage ≈ RISK_PER_TRADE 가 되도록 leverage/size 를 맞춘다.
    """
    print("[STEP] Computing position size & leverage...")
    print(f"[DEBUG] equity={equity}, entry_price={entry_price}, sl_price={sl_price}")

    sl_pct = abs(entry_price - sl_price) / entry_price
    print(f"[DEBUG] sl_pct (distance to SL) = {sl_pct*100:.4f}%")

    if sl_pct <= 0:
        print("[WARN] sl_pct <= 0, invalid SL distance. size=0.")
        return 0.0, 1

    raw_leverage = RISK_PER_TRADE / sl_pct
    leverage = min(raw_leverage, MAX_LEVERAGE)

    print(f"[DEBUG] raw_leverage={raw_leverage:.4f}, capped leverage={leverage:.4f}")

    notional = equity * leverage
    print(f"[DEBUG] notional (equity * lev) = {notional}")

    # ✅ 최소 notional 체크 제거: 거래소에서 틀어지면 그건 응답 보고 별도 처리
    size = notional / entry_price
    # Bitget quantity precision for BTCUSDT_UMCBL is usually 3 decimals, be safe
    size = math.floor(size * 1000) / 1000.0
    print(f"[INFO] Computed size={size}, leverage_int={int(leverage)}")

    if size <= 0:
        print("[WARN] size <= 0 after flooring, skipping.")
        return 0.0, int(leverage)

    return size, int(leverage)


def place_entry_limit_with_tpsl(client: Client, signal: Dict[str, Any], state: StrategyState):
    """
    Place limit long entry order at reference low with attached TP/SL.

    - SL: signal["sl_price"] = prev_high_2
    - TP: R:R = 1:6 → entry + (entry - sl) * 6
    """
    print("[STEP] Placing entry limit with TP/SL...")
    entry_price = signal["entry_price"]
    sl_price = signal["sl_price"]

    equity = get_equity_usdt(client)
    size, lev = compute_position_size(equity, entry_price, sl_price)
    if size <= 0:
        print("[WARN] Computed size is too small; skipping signal.")
        return

    # Adjust leverage
    adjust_leverage(client, lev)

    # Compute TP price: R:R = 1:6
    tp_price = entry_price + (entry_price - sl_price) * 6.0
    print(f"[DEBUG] TP price computed = {tp_price}")

    params = {
        "symbol": SYMBOL,
        "marginCoin": MARGIN_COIN,
        "size": str(size),
        "side": "open_long",
        "orderType": "limit",
        "price": str(entry_price),
        "timeInForceValue": "normal",
        # Attach TP/SL to the position on fill
        "presetTakeProfitPrice": str(tp_price),
        "presetStopLossPrice": str(sl_price),
    }

    print(f"[SIGNAL] Bullish gap detected. entry={entry_price:.2f}, sl={sl_price:.2f}, "
          f"tp={tp_price:.2f}, size={size}, lev={lev}x")
    print(f"[DEBUG] mix_place_order params: {params}")
    resp = client.mix_place_order(**params)
    print(f"[DEBUG] mix_place_order response: {resp}")

    if resp and "data" in resp and resp["data"]:
        order_id = resp["data"].get("orderId")
    else:
        order_id = resp.get("orderId") if isinstance(resp, dict) else None

    print(f"[INFO] New entry order_id={order_id}")
    state.entry_order_id = order_id
    state.entry_price = entry_price
    state.sl_price = sl_price
    state.tp_price = tp_price
    state.position_size = size
    state.position_open = False
    state.last_signal_ts = signal["ref_ts"]


def has_open_position(client: Client) -> bool:
    """
    Check if we currently hold a long position on the symbol.
    """
    print("[STEP] Checking current position...")
    data = client.mix_get_single_position(SYMBOL, MARGIN_COIN)
    print(f"[DEBUG] mix_get_single_position raw: {data}")

    if not data or "data" not in data:
        print("[INFO] No position data or unexpected format. Assume no position.")
        return False

    pos = data["data"]
    try:
        total = float(pos.get("total", "0"))
    except Exception:
        total = 0.0

    print(f"[INFO] Position total={total}")
    return total > 0


def main_loop():
    client = Client(API_KEY, API_SECRET, passphrase=API_PASSPHRASE)
    state = StrategyState()

    print("=== Bitget BTCUSDT 15m Bullish Gap Bot (LONG-only, DEBUG MODE) ===")
    print("!! WARNING: Use DEMO account first, and understand the risks.\n")

    while True:
        loop_start_ts = int(time.time())
        print("\n" + "="*60)
        print(f"[LOOP] New iteration at {loop_start_ts} (unix time)")

        try:
            # 1) 캔들 가져오기
            candles = get_recent_candles(client, SYMBOL, GRANULARITY, lookback_minutes=60)

            # 2) 신호 감지
            signal = detect_bullish_gap_signal(candles, state.last_signal_ts)

            # 3) 포지션 상태 확인
            position_now = has_open_position(client)
            print(f"[INFO] position_now={position_now}, state.position_open={state.position_open}")

            if position_now and not state.position_open:
                print("[INFO] Detected that position has opened (entry filled).")
                state.position_open = True
            elif not position_now and state.position_open:
                print("[INFO] Detected that position has closed (TP/SL or manual).")
                state.position_open = False
                state.entry_order_id = None
                state.entry_price = None
                state.sl_price = None
                state.tp_price = None
                state.position_size = None

            # 4) 포지션이 없고, 새로운 신호가 있다면 → 이전 엔트리 주문 취소 후 새 주문
            if not state.position_open and signal is not None:
                print("[DECISION] No open position AND new signal -> cancel old orders + place new entry.")
                cancel_open_orders_for_symbol(client)
                place_entry_limit_with_tpsl(client, signal, state)
            else:
                if signal is None:
                    print("[DECISION] No new signal this iteration.")
                else:
                    print("[DECISION] Signal exists but position is already open. No new order.")

            print(f"[SLEEP] Sleeping for {CHECK_INTERVAL_SEC} seconds...\n")
            time.sleep(CHECK_INTERVAL_SEC)

        except KeyboardInterrupt:
            print("\n[EXIT] Stopped by user.")
            break
        except Exception as e:
            print(f"[ERROR] Exception in main loop: {e}")
            print(f"[SLEEP] Sleeping 5 seconds after error...")
            time.sleep(5)


if __name__ == "__main__":
    main_loop()
