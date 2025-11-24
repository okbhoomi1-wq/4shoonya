import sys
import os
import time
import queue
import threading
import logging
import datetime
import requests
import json
import csv
from pathlib import Path
from queue import Queue
import pandas as pd
import polars as pl
import numpy as np

src_path = os.path.join(os.path.dirname(__file__), "src")
sys.path.append(src_path)

from config_loader import load_config
from shoonya_api_connector import ShoonyaAPI
from symbol_generator import generate_trading_symbols
from bar_aggregator import BarAggregator
from risk_manager import RiskManager
from strategy_loader import StrategyLoader
from data_logger import ParquetDataLogger
from strategies import rsi_strategy, smart_money_strategy

token_to_info = {}
TELEGRAM_CONFIG = {}
daily_trade_map = {}

# --- STATE MANAGEMENT ---
STATE_FILE = "data_sto/daily_state.json"
LOG_FILE = "data_sto/trade_log.csv"
POS_FILE = "data_sto/position/live_positions.json"
PANIC_FILE = "data_sto/panic.signal"  # 🚨 NEW TRIGGER FILE


def load_state():
    global daily_trade_map
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                data = json.load(f)
                if data.get('date') == str(datetime.date.today()):
                    daily_trade_map = data.get('counts', {})
        except Exception:
            pass


def save_state():
    try:
        data = {'date': str(datetime.date.today()), 'counts': daily_trade_map}
        with open(STATE_FILE, 'w') as f:
            json.dump(data, f)
    except Exception:
        pass


def log_trade_csv(action, symbol, qty, price, strategy, pnl=0):
    file_exists = os.path.isfile(LOG_FILE)
    try:
        with open(LOG_FILE, 'a', newline='') as f:
            writer = csv.writer(f)
            if not file_exists: writer.writerow(['Timestamp', 'Symbol', 'Action', 'Qty', 'Price', 'Strategy', 'PnL'])
            writer.writerow(
                [datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), symbol, action, qty, price, strategy,
                 f"{pnl:.2f}"])
    except Exception:
        pass


def send_telegram(message):
    try:
        token = TELEGRAM_CONFIG.get('token')
        chat_id = TELEGRAM_CONFIG.get('chat_id')
        if not token or not chat_id: return
        requests.get(f"https://api.telegram.org/bot{token}/sendMessage?chat_id={chat_id}&text={message}", timeout=5)
    except:
        pass


def refresh_config(risk_manager, strategy_loader):
    log = logging.getLogger(__name__)

    def safe_get(row, col, default, dtype=float):
        try:
            val = row.iloc[0].get(col, default)
            if pd.isna(val) or val == '': return default
            if dtype == int: return int(float(val))
            return float(val)
        except:
            return default

    try:
        risk_manager.load_from_excel()
        strategy_loader.load_from_excel()
        df = load_config("symbol_config")
        df.columns = df.columns.str.strip().str.lower()

        updates = 0
        for token, info in token_to_info.items():
            base = info.get('base_symbol')
            row = df.loc[df['symbol'] == base]
            if not row.empty:
                info['entry_vwap_buff'] = safe_get(row, 'entry_vwap_buff', 0.0005, float)
                info['entry_oi_thresh'] = safe_get(row, 'entry_oi_thresh', 1000, int)
                info['entry_tv_max'] = safe_get(row, 'entry_tv_max', 0.90, float)
                info['exit_vwap_buff'] = safe_get(row, 'exit_vwap_buff', 0.002, float)
                info['exit_target_pct'] = safe_get(row, 'exit_target_pct', 0.0, float)
                info['trade_qty'] = safe_get(row, 'trade_qty', 1, int)
                info['max_trades'] = safe_get(row, 'max_trades', 3, int)
                et_str = str(row.iloc[0].get('exit_time', '15:15:00'))
                try:
                    info['exit_time'] = datetime.datetime.strptime(et_str, "%H:%M:%S").time()
                except:
                    pass
                updates += 1
        log.info(f"♻️ Config Refreshed: Updated params for {updates} symbols.")
    except Exception as e:
        log.error(f"❌ Hot Reload Failed: {e}")


# ✅ UPDATED: SAFETY MONITOR WITH PANIC LISTENER
def start_safety_monitor(api, symbol_buffers):
    log = logging.getLogger(__name__)
    log.info("🛡️ Safety Monitor Active (Listening for PANIC signals)")

    def monitor_loop():
        while True:
            time.sleep(1)
            try:
                # 1. CHECK FOR PANIC SIGNAL
                if os.path.exists(PANIC_FILE):
                    log.critical("🚨 PANIC SIGNAL RECEIVED! FLATTENING ALL POSITIONS.")
                    send_telegram("🚨 PANIC TRIGGERED! Squaring off everything...")

                    try:
                        positions = api.get_positions()
                        if positions and isinstance(positions, list):
                            for p in positions:
                                qty = int(p.get('netqty', 0))
                                sym = p['tsym']
                                if qty != 0:
                                    # Determine Side (Close Buy if Long, Close Sell if Short)
                                    side = 'S' if qty > 0 else 'B'
                                    log.warning(f"🚨 Panic Closing {sym} (Qty: {abs(qty)})")
                                    api.place_order(side, sym, quantity=abs(qty))
                                    log_trade_csv(side, sym, abs(qty), 0, 'PANIC_EXIT', 0)

                        # Remove Trigger File
                        os.remove(PANIC_FILE)
                        send_telegram("✅ All Panic Orders Placed. System Paused.")

                    except Exception as e:
                        log.error(f"Panic Fail: {e}")
                        send_telegram(f"❌ Panic Fail: {e}")

                # 2. NORMAL STOP LOSS CHECK
                if not os.path.exists(POS_FILE): continue
                with open(POS_FILE, 'r') as f:
                    positions = json.load(f)
                if not positions: continue

                for p in positions:
                    if int(p.get('netqty', 0)) > 0:
                        symbol = p['tsym'];
                        qty = int(p['netqty']);
                        avg_price = float(p['netavgprc'])

                        ltp = 0
                        if symbol in symbol_buffers and len(symbol_buffers[symbol]) > 0:
                            ltp = symbol_buffers[symbol][-1]['close']
                        else:
                            ltp = float(p.get('lp', avg_price))

                        if ltp == 0: continue

                        token_id = next((k for k, v in token_to_info.items() if v['trading_symbol'] == symbol), None)
                        if not token_id: continue

                        sl_pct = token_to_info[token_id]['risk_sl_pct']
                        if sl_pct <= 0: continue

                        stop_price = avg_price * (1 - sl_pct)
                        if ltp < stop_price:
                            log.warning(f"🚨 HARD STOP HIT: {symbol} @ {ltp}")
                            api.place_order('S', symbol, quantity=qty)
                            send_telegram(f"🚨 HARD STOP: {symbol} @ {ltp}")
                            log_trade_csv('SELL', symbol, qty, ltp, 'HARD_STOP', (ltp - avg_price) * qty)

            except Exception as e:
                log.error(f"Safety Monitor Error: {e}")

    t = threading.Thread(target=monitor_loop, daemon=True)
    t.start()


def start_position_tracker(api, save_dir):
    save_path = Path(save_dir) / "live_positions.json"
    Path(save_dir).mkdir(parents=True, exist_ok=True)

    def tracker_loop():
        while True:
            try:
                pos = api.get_positions()
                data = [pos] if isinstance(pos, dict) else (pos if pos else [])
                with open(save_path, 'w') as f:
                    json.dump(data, f)
            except:
                pass
            time.sleep(5)

    t = threading.Thread(target=tracker_loop, daemon=True)
    t.start()
    log = logging.getLogger(__name__)
    log.info(f"📊 Position Tracker Started")


def run_application():
    log = logging.getLogger(__name__)
    log.info("MULTI-STRATEGY PARALLEL SYSTEM STARTED")

    all_cfg = load_config()
    if not all_cfg: return
    project_cfg = all_cfg["project_config"]

    data_storage_path = project_cfg.loc[project_cfg["parameter"] == "data_storage_path", "value"].iloc[0]
    Path(data_storage_path).mkdir(parents=True, exist_ok=True)
    load_state()

    def get_param(df, key, default):
        row = df.loc[df["parameter"] == key]
        return row.iloc[0]["value"] if not row.empty else default

    bar_interval = int(get_param(project_cfg, "bar_interval_seconds", 1))
    no_bar_batch = int(get_param(project_cfg, "no_bar_batch", 50))
    historical_bars = int(get_param(project_cfg, "historical_bars", 10))

    start_time_str = str(get_param(project_cfg, "start_time", "09:15:00"))
    end_time_str = str(get_param(project_cfg, "end_time", "15:30:00"))
    TELEGRAM_CONFIG['token'] = str(get_param(project_cfg, "telegram_token", ""))
    TELEGRAM_CONFIG['chat_id'] = str(get_param(project_cfg, "telegram_chat_id", ""))
    try:
        market_start = datetime.datetime.strptime(start_time_str, "%H:%M:%S").time()
        market_end = datetime.datetime.strptime(end_time_str, "%H:%M:%S").time()
    except:
        market_start = datetime.time(9, 15); market_end = datetime.time(15, 30)

    active_strategies_raw = get_param(project_cfg, "active_strategies", "momentum")
    active_strategies = [s.strip() for s in active_strategies_raw.split(",") if s.strip()]
    log.info(f"ACTIVE STRATEGIES → {', '.join(active_strategies)}")

    tick_queue = Queue(maxsize=20000)
    api = ShoonyaAPI(tick_queue=tick_queue)
    if not api.login(): return
    log.info("API Login Success")
    send_telegram("🤖 Algo System Started")

    start_position_tracker(api, "data_sto/position")
    symbol_df = generate_trading_symbols(api=api)
    if symbol_df.empty: return

    global token_to_info
    token_to_info = {}
    for _, row in symbol_df.iterrows():
        t = str(row.get('token'))
        if pd.notna(t):
            try:
                et = datetime.datetime.strptime(str(row.get('exit_time', '15:15:00')), "%H:%M:%S").time()
            except:
                et = datetime.time(15, 15)
            token_to_info[t] = {
                'trading_symbol': row['trading_symbol'], 'base_symbol': row['base_symbol'],
                'expiry_dt': row['expiry'], 'strike_price': row['strike_price'], 'option_type': row['option_types'],
                'no_itm_st': int(row.get('no_itm_st', 2)), 'no_otm_st': int(row.get('no_otm_st', 2)),
                'aggregation_time': int(row.get('aggregation_time', 5)),
                'entry_vwap_buff': float(row.get('entry_vwap_buff', 0.0005)),
                'entry_oi_thresh': int(row.get('entry_oi_thresh', 1000)),
                'entry_tv_max': float(row.get('entry_tv_max', 0.90)),
                'exit_vwap_buff': float(row.get('exit_vwap_buff', 0.002)),
                'risk_sl_pct': float(row.get('risk_sl_pct', 0.0)),
                'exit_time': et, 'trade_qty': int(row.get('trade_qty', 1)), 'max_trades': int(row.get('max_trades', 3))
            }

    if not api.start_websocket(): return
    api.subscribe_to_tokens(
        [f"{r['exchange']}|{int(r['token'])}" for _, r in symbol_df.iterrows() if pd.notna(r.get('token'))])

    risk = RiskManager(api=api);
    risk.load_from_excel()
    strategy_loader = StrategyLoader();
    strategy_loader.load_from_excel()

    bar_queue = Queue(maxsize=5000);
    save_queue = Queue(maxsize=10000)
    live_dir = Path(data_storage_path) / f"LiveFeed-{datetime.datetime.now():%Y-%m-%d}"
    live_dir.mkdir(parents=True, exist_ok=True)

    aggregator = BarAggregator(tick_queue, bar_queue, bar_interval_seconds=bar_interval, enrichment_map=token_to_info,
                               api=api)
    threading.Thread(target=aggregator.run, daemon=True).start()
    data_logger = ParquetDataLogger(save_queue, save_path=live_dir, batch_size=no_bar_batch)
    threading.Thread(target=data_logger.run, daemon=True).start()

    symbol_buffers = {row['trading_symbol']: [] for _, row in symbol_df.iterrows()}

    # ✅ START SAFETY MONITOR
    start_safety_monitor(api, symbol_buffers)

    def strategy_worker(strategy_name):
        params = strategy_loader.strategies.get(strategy_name, {})
        log.info(f"Strategy Thread STARTED → {strategy_name.upper()}")
        while True:
            try:
                now = datetime.datetime.now().time()
                if not (market_start <= now <= market_end): time.sleep(60); continue

                # Check Panic Flag locally to stop new trades immediately
                if os.path.exists(PANIC_FILE):
                    time.sleep(1)
                    continue

                bar = bar_queue.get(timeout=5)
                symbol = bar.get('trading_symbol')
                token = str(bar.get('token'))

                if token in token_to_info:
                    if now >= token_to_info[token]['exit_time']:
                        pass  # Time exit handled by manual or Safety Monitor logic if needed

                symbol_buffers[symbol].append(bar)
                if len(symbol_buffers[symbol]) > 1000: symbol_buffers[symbol] = symbol_buffers[symbol][-1000:]
                df = pd.DataFrame(symbol_buffers[symbol])
                buy, sell = False, False

                if strategy_name == 'momentum':
                    buy, sell = rsi_strategy(df, params)
                    if buy and risk.can_place_order(symbol, 'B'):
                        qty = token_to_info.get(token, {}).get('trade_qty', 1)
                        log.info(f"[MOMENTUM] BUY → {symbol}")
                        if api.place_order('B', symbol, quantity=qty):
                            send_telegram(f"🚀 MOMENTUM BUY: {symbol}")
                            log_trade_csv('BUY', symbol, qty, bar['close'], 'MOMENTUM')

                elif strategy_name == 'smart_money':
                    base = bar.get('base_symbol')
                    if base in symbol_buffers and len(symbol_buffers[base]) > 0:
                        spot = symbol_buffers[base][-1]['close']
                        if spot > 0:
                            buy_list, sell_list = smart_money_strategy(symbol_buffers, token_to_info, base, spot)

                            for s in buy_list:
                                cur_t = daily_trade_map.get(s, 0)
                                s_tk = next((k for k, v in token_to_info.items() if v['trading_symbol'] == s), None)
                                max_t = token_to_info[s_tk]['max_trades'] if s_tk else 3
                                if cur_t >= max_t: continue
                                if s_tk and now >= token_to_info[s_tk]['exit_time']: continue

                                if risk.can_place_order(s, 'B'):
                                    qty = token_to_info[s_tk]['trade_qty'] if s_tk else 1
                                    log.info(f"[SMART_MONEY] 🚀 BUY → {s}")
                                    if api.place_order('B', s, quantity=qty):
                                        send_telegram(f"🚀 BUY: {s} @ {spot}")
                                        daily_trade_map[s] = cur_t + 1
                                        save_state()
                                        log_trade_csv('BUY', s, qty, symbol_buffers[s][-1]['close'], 'SMART_MONEY')

                            if sell_list:
                                try:
                                    if os.path.exists(POS_FILE):
                                        with open(POS_FILE, 'r') as f:
                                            positions = json.load(f)
                                    else:
                                        positions = []

                                    for s in sell_list:
                                        for p in positions:
                                            if p['tsym'] == s and int(p['netqty']) > 0:
                                                qty = int(p['netqty'])
                                                log.info(f"[SMART_MONEY] 🔻 EXITING → {s}")
                                                if api.place_order('S', s, quantity=qty):
                                                    send_telegram(f"🔻 EXIT: {s}")
                                                    entry_prc = float(p.get('netavgprc', 0))
                                                    exit_prc = symbol_buffers[s][-1]['close']
                                                    log_trade_csv('SELL', s, qty, exit_prc, 'SMART_MONEY',
                                                                  (exit_prc - entry_prc) * qty)
                                except:
                                    pass
                save_queue.put(bar)
            except queue.Empty:
                continue
            except Exception as e:
                log.error(f"[{strategy_name}] Error: {e}")

    for strat in active_strategies:
        t = threading.Thread(target=strategy_worker, args=(strat,), daemon=True)
        t.start()
        time.sleep(0.1)

    log.info("ALL STRATEGIES RUNNING IN PARALLEL")
    try:
        while True:
            time.sleep(60)
            refresh_config(risk, strategy_loader)
    except KeyboardInterrupt:
        aggregator.stop();
        data_logger.stop()
        send_telegram("🛑 Algo System Stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    run_application()