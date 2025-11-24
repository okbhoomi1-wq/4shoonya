import sys
import re
import pandas as pd
import polars as pl
import logging
import datetime
from pathlib import Path

try:
    from strategy_loader import StrategyLoader
    from config_loader import load_config
    from strategies import rsi_strategy, smart_money_strategy
except ImportError as e:
    print(f"❌ Critical Import Error: {e}");
    sys.exit(1)

logging.basicConfig(level=logging.INFO, format='%(message)s')
log = logging.getLogger("Backtest")


def parse_symbol_metadata(filename):
    name = filename.upper()
    meta = {'base_symbol': 'UNKNOWN', 'option_type': 'XX', 'strike_price': 0.0, 'expiry_dt': None}
    match = re.match(r"^([A-Z]+)(\d{2}[A-Z]{3}\d{2})([CP])(\d+(\.\d+)?)$", name)
    if match:
        meta['base_symbol'] = match.group(1)
        meta['expiry_dt'] = match.group(2)
        meta['option_type'] = 'CE' if match.group(3) == 'C' else 'PE'
        meta['strike_price'] = float(match.group(4))
    elif "FUT" in name or name.endswith("F"):
        meta['option_type'] = 'FUT';
        meta['base_symbol'] = name.replace("F", "")
    elif "EQ" in name:
        meta['option_type'] = 'EQ';
        meta['base_symbol'] = name.split("-")[0]
    return meta


def load_excel_params(base_symbol):
    try:
        df = load_config("symbol_config")
        df.columns = df.columns.str.strip().str.lower()
        row = df.loc[df['symbol'] == base_symbol]
        if not row.empty:
            return {
                'no_itm_st': int(row.iloc[0].get('no_itm_st', 2)),
                'no_otm_st': int(row.iloc[0].get('no_otm_st', 2)),
                'aggregation_time': int(row.iloc[0].get('aggregation_time', 5)),
                'entry_vwap_buff': float(row.iloc[0].get('entry_vwap_buff', 0.0005)),
                'entry_oi_thresh': int(row.iloc[0].get('entry_oi_thresh', 1000)),
                'entry_tv_max': float(row.iloc[0].get('entry_tv_max', 0.90)),
                'exit_vwap_buff': float(row.iloc[0].get('exit_vwap_buff', 0.002)),
                'exit_target_pct': float(row.iloc[0].get('exit_target_pct', 0.0)),
                'risk_sl_pct': float(row.iloc[0].get('risk_sl_pct', 0.0)),
                'exit_time': str(row.iloc[0].get('exit_time', '15:15:00'))
            }
    except:
        pass
    return {'no_itm_st': 2, 'no_otm_st': 2, 'aggregation_time': 5, 'entry_vwap_buff': 0.0005, 'entry_oi_thresh': 1000,
            'entry_tv_max': 0.9, 'exit_vwap_buff': 0.002, 'exit_target_pct': 0.0, 'risk_sl_pct': 0.0,
            'exit_time': '15:15:00'}


def load_raw_data(file_path):
    try:
        df = pl.read_parquet(file_path).sort("ts_epoch"); return df.to_pandas()
    except:
        return None


def run_backtest(file_path, strategy_name):
    symbol = file_path.stem
    print(f"\n🔎 Testing: {symbol}")
    df = load_raw_data(file_path)
    if df is None or df.empty: return 0.0

    meta = parse_symbol_metadata(symbol)
    excel_params = load_excel_params(meta['base_symbol'])

    token_info = {'99999': {
        'trading_symbol': symbol, 'base_symbol': meta['base_symbol'], 'strike_price': meta['strike_price'],
        'option_type': meta['option_type'],
        'no_itm_st': excel_params['no_itm_st'], 'no_otm_st': excel_params['no_otm_st'],
        'aggregation_time': excel_params['aggregation_time'],
        'entry_vwap_buff': excel_params['entry_vwap_buff'], 'entry_oi_thresh': excel_params['entry_oi_thresh'],
        'entry_tv_max': excel_params['entry_tv_max'],
        'exit_vwap_buff': excel_params['exit_vwap_buff'], 'exit_target_pct': excel_params['exit_target_pct'],
        'risk_sl_pct': excel_params['risk_sl_pct']
    }}

    # Parse exit time
    try:
        exit_time_obj = datetime.datetime.strptime(excel_params['exit_time'], "%H:%M:%S").time()
    except:
        exit_time_obj = datetime.time(15, 15)

    agg_minutes = excel_params['aggregation_time']
    required_rows = agg_minutes * 60
    if len(df) < required_rows + 10:
        print(f"   ⚠️ Not enough data. Need {required_rows} rows, have {len(df)}.")
        return 0.0

    position = 0;
    entry_price = 0.0;
    total_pnl = 0.0;
    trades = 0;
    step_size = 1

    for i in range(required_rows, len(df), step_size):
        buffer_df = df.iloc[i - required_rows: i + 1].copy()
        current_bar = buffer_df.iloc[-1]
        current_price = current_bar['close']

        # Extract time from bar timestamp (ts_epoch)
        if 'ts_epoch' in current_bar:
            bar_time = datetime.datetime.fromtimestamp(current_bar['ts_epoch']).time()
        else:
            bar_time = datetime.time(10, 0)  # Fallback

        # ✅ 1. CHECK TIME EXIT
        if position == 1 and bar_time >= exit_time_obj:
            pnl = current_price - entry_price;
            total_pnl += pnl;
            position = 0;
            trades += 1
            print(f"      [{current_bar.get('ts_human', i)}] ⏰ TIME EXIT @ {current_price} | PnL: {pnl:.2f}")
            continue  # Move to next bar

        # Strategy Execution
        mock_buffer = {symbol: buffer_df[['close', 'day_volume', 'open_interest', 'token']].to_dict('records')}
        for record in mock_buffer[symbol]: record['token'] = '99999'

        buy_signal = False
        if strategy_name == 'smart_money':
            mock_spot = meta['strike_price'] if meta['strike_price'] > 0 else current_price
            buy_list, _ = smart_money_strategy(mock_buffer, token_info, meta['base_symbol'], mock_spot)
            if symbol in buy_list: buy_signal = True

        elif strategy_name == 'momentum':
            params = {'period': 14, 'buy_threshold': 30, 'sell_threshold': 70}
            buy_signal, _ = rsi_strategy(buffer_df, params)

        # Buy Logic (Only if before exit time)
        if position == 0 and buy_signal and bar_time < exit_time_obj:
            position = 1;
            entry_price = current_price
            print(f"      [{current_bar.get('ts_human', i)}] BUY  @ {current_price}")

        elif position == 1:
            should_sell = False
            if strategy_name == 'smart_money':
                df_win = buffer_df
                df_win['bar_vol'] = df_win['day_volume'].diff().fillna(0)
                df_win['val'] = df_win['close'] * df_win['bar_vol']
                vwap = df_win['val'].sum() / df_win['bar_vol'].sum() if df_win['bar_vol'].sum() > 0 else 0

                # Modular Exit Logic
                exit_buff = excel_params['exit_vwap_buff']
                if current_price < vwap * (1 - exit_buff): should_sell = True

            if should_sell:
                pnl = current_price - entry_price;
                total_pnl += pnl;
                position = 0;
                trades += 1
                print(f"      [{current_bar.get('ts_human', i)}] SELL @ {current_price} | PnL: {pnl:.2f}")

    if position != 0:
        pnl = df.iloc[-1]['close'] - entry_price;
        total_pnl += pnl;
        trades += 1
        print(f"      [END] CLOSE @ {df.iloc[-1]['close']} | PnL: {pnl:.2f}")

    print(f"   ✅ Result: {trades} Trades | P&L: {total_pnl:.2f}")
    return total_pnl


def main():
    print("🚀 STARTING BACKTEST (MODULAR + EXIT TIME)\n")
    data_dir = Path("data_sto/live_feeds")
    files = list(data_dir.rglob("*.parquet"))
    if not files: return
    total = 0.0
    for f in files: total += run_backtest(f, strategy_name='smart_money')
    print("-" * 40);
    print(f"💰 TOTAL SYSTEM P&L: {total:.2f}")


if __name__ == "__main__": main()