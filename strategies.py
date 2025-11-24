import logging
import pandas as pd
import numpy as np

log = logging.getLogger(__name__)


def rsi_strategy(df, params):
    closes = df['close'].values
    delta = np.diff(closes)
    gain = np.where(delta > 0, delta, 0)
    loss = np.where(delta < 0, -delta, 0)

    period = int(params.get('period', 14))
    avg_gain = np.mean(gain[-period:])
    avg_loss = np.mean(loss[-period:])

    rs = avg_gain / avg_loss if avg_loss != 0 else 0
    rsi = 100 - (100 / (1 + rs)) if rs != 0 else 100

    return rsi < params['buy_threshold'], rsi > params['sell_threshold']


def calculate_greeks(price, strike, spot, opt_type):
    if opt_type == 'CE':
        intrinsic = max(0, spot - strike)
    else:
        intrinsic = max(0, strike - spot)
    time_value = max(0, price - intrinsic)
    return intrinsic, time_value


def smart_money_strategy(symbol_buffers, token_to_info, active_base, underlying_spot):
    buy_signals = []
    sell_signals = []

    config_info = None
    for t_info in token_to_info.values():
        if t_info.get('base_symbol') == active_base:
            config_info = t_info
            break

    if not config_info: return [], []

    # CORE
    no_itm = config_info.get('no_itm_st', 2)
    no_otm = config_info.get('no_otm_st', 2)
    agg_minutes = config_info.get('aggregation_time', 5)
    if agg_minutes <= 0: agg_minutes = 5

    # MODULAR
    entry_vwap_buff = config_info.get('entry_vwap_buff', 0.0005)
    entry_oi_thresh = config_info.get('entry_oi_thresh', 1000)
    entry_tv_max = config_info.get('entry_tv_max', 0.90)
    exit_vwap_buff = config_info.get('exit_vwap_buff', 0.002)

    strike_gap = 50 if 'NIFTY' in active_base else (100 if 'BANK' in active_base else 25)
    atm_strike = round(underlying_spot / strike_gap) * strike_gap
    zone_range = max(no_itm, no_otm) * strike_gap

    for sym, buffer in symbol_buffers.items():
        if not buffer: continue
        token = str(buffer[-1].get('token'))
        info = token_to_info.get(token)
        if not info or info.get('base_symbol') != active_base: continue

        strike = float(info.get('strike_price', 0))
        opt_type = info.get('option_type')

        if not (atm_strike - zone_range <= strike <= atm_strike + zone_range):
            continue

        required_bars = agg_minutes * 60
        if len(buffer) < 30: continue

        start_idx = max(0, len(buffer) - required_bars)
        df_window = pd.DataFrame(buffer[start_idx:])
        df_window['bar_vol'] = df_window['day_volume'].diff().fillna(0)
        df_window['money_flow'] = df_window['close'] * df_window['bar_vol']

        total_volume = df_window['bar_vol'].sum()
        total_value = df_window['money_flow'].sum()

        if total_volume == 0: continue
        interval_vwap = total_value / total_volume

        current_price = buffer[-1]['close']
        current_oi = buffer[-1]['open_interest']
        start_oi = buffer[start_idx]['open_interest']
        oi_change = current_oi - start_oi

        intrinsic, time_val = calculate_greeks(current_price, strike, underlying_spot, opt_type)

        # ENTRY
        trend_ok = current_price > (interval_vwap * (1 + entry_vwap_buff))
        oi_ok = (oi_change > entry_oi_thresh)
        tv_ratio = time_val / current_price if current_price > 0 else 1.0
        value_ok = (tv_ratio <= entry_tv_max)

        if trend_ok and oi_ok and value_ok:
            log.info(f"🧐 {sym} BUY SIGNAL | P:{current_price} > VWAP:{interval_vwap:.2f}")
            buy_signals.append(sym)

        # EXIT
        exit_signal = current_price < (interval_vwap * (1 - exit_vwap_buff))
        if exit_signal:
            log.info(f"🔻 {sym} EXIT SIGNAL | P:{current_price} < VWAP:{interval_vwap:.2f}")
            sell_signals.append(sym)

    return buy_signals, sell_signals