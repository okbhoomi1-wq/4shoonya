import pandas as pd
import math
import logging
import datetime
from config_loader import load_config
from shoonya_api_connector import ShoonyaAPI

log = logging.getLogger(__name__)


def format_expiry(expiry_date_str, fmt="%d%b%y"):
    try:
        expiry_date = pd.to_datetime(expiry_date_str)
        return expiry_date.strftime(fmt).upper()
    except Exception:
        return str(expiry_date_str).upper()


def generate_trading_symbols(api: ShoonyaAPI):
    log.info("🧩 Starting symbol generation (Full Production Mode)")

    all_cfg = load_config()
    if all_cfg is None:
        raise FileNotFoundError("❌ Excel configuration could not be loaded.")

    project_cfg = all_cfg["project_config"]
    symbol_cfg = all_cfg["symbol_config"]

    project_cfg.columns = project_cfg.columns.str.strip().str.lower()
    symbol_cfg.columns = symbol_cfg.columns.str.strip().str.lower()

    feed_row = project_cfg.loc[project_cfg["parameter"].str.lower().str.strip() == "feed_symbol_key"]
    if feed_row.empty:
        raise ValueError("❌ 'feed_symbol_key' not found in project_config sheet.")
    feed_value = str(feed_row.iloc[0]["value"]).strip("[]").replace("'", "")
    feed_list = [x.strip() for x in feed_value.split(",") if x.strip()]

    fmt_row = project_cfg.loc[project_cfg["parameter"].str.lower().str.strip() == "option_expiry_format"]
    expiry_fmt = "%d%b%y" if fmt_row.empty else str(fmt_row.iloc[0]["value"])

    col_key = "variable_name" if "variable_name" in symbol_cfg.columns else "parameter"
    symbol_cfg[col_key] = symbol_cfg[col_key].astype(str).str.strip()
    filtered_symbols = symbol_cfg[symbol_cfg[col_key].isin(feed_list)]

    spot_map = {}
    for _, spot_row in symbol_cfg.iterrows():
        opt_type = str(spot_row.get('option_types', '')).upper()
        if opt_type in ["SPOT", "EQUITY"]:
            base_symbol = spot_row.get('symbol', '').upper()
            token_symbol = str(int(spot_row.get('token_symbol', 0)))
            exchange = spot_row.get('underlying_exchange', 'NSE')
            spot_map[base_symbol] = (token_symbol, exchange)

    generated_rows = []
    spot_cache = {}

    def safe_float(v, default=0.0):
        try:
            return float(v)
        except:
            return default

    def safe_int(v, default=0):
        try:
            return int(float(v))
        except:
            return default

    for _, row in filtered_symbols.iterrows():
        try:
            variable_name = row.get(col_key)
            base_symbol = row.get('symbol', '').upper()
            opt_type = str(row.get('option_types', '')).upper()
            underlying_exchange = row.get('underlying_exchange', 'NSE')
            token_symbol = str(row.get('token_symbol', '0')).split('.')[0]
            expiry_date_str = row.get('expiry_dt')
            strike_gap = safe_float(row.get('strike_gap'))
            no_strikes = safe_int(row.get('no_strikes'))
            expiry_fmt_str = format_expiry(expiry_date_str, expiry_fmt)

            # --- 1. STRATEGY PARAMS ---
            no_itm_st = safe_int(row.get('no_itm_st'), 2)
            no_otm_st = safe_int(row.get('no_otm_st'), 2)
            aggregation_time = safe_int(row.get('aggregation_time'), 5)

            # --- 2. FINE-TUNING PARAMS ---
            entry_vwap_buff = safe_float(row.get('entry_vwap_buff'), 0.0005)
            entry_oi_thresh = safe_int(row.get('entry_oi_thresh'), 1000)
            entry_tv_max = safe_float(row.get('entry_tv_max'), 0.90)

            # --- 3. EXIT PARAMS ---
            exit_vwap_buff = safe_float(row.get('exit_vwap_buff'), 0.002)
            exit_target_pct = safe_float(row.get('exit_target_pct'), 0.0)
            risk_sl_pct = safe_float(row.get('risk_sl_pct'), 0.0)

            # --- 4. TIME & MONEY MANAGEMENT (NEW) ---
            trade_qty = safe_int(row.get('trade_qty'), 1)  # Default 1 qty
            max_trades = safe_int(row.get('max_trades'), 3)  # Default 3 trades/day

            exit_time_str = str(row.get('exit_time', '15:15:00'))
            try:
                pd.to_datetime(exit_time_str).strftime('%H:%M:%S')
            except:
                exit_time_str = '15:15:00'

            if opt_type in ["FUTURE", "CE", "PE"]:
                if base_symbol in spot_map:
                    token_symbol, spot_exchange = spot_map[base_symbol]
                    underlying_exchange = 'NFO'
                else:
                    continue
            else:
                spot_exchange = underlying_exchange

            spot_key = f"{spot_exchange}:{token_symbol}"
            if spot_key not in spot_cache:
                spot_data = api.get_quotes(exchange=spot_exchange, token=token_symbol)
                spot_price = safe_float(spot_data.get('lp') if spot_data else 0.0)
                spot_cache[spot_key] = spot_price
            spot_price = spot_cache[spot_key]

            rows = []

            # Common Data Block
            common_data = {
                "variable_name": variable_name, "base_symbol": base_symbol,
                "exchange": underlying_exchange, "spot_price": spot_price,
                "no_itm_st": no_itm_st, "no_otm_st": no_otm_st, "aggregation_time": aggregation_time,
                "entry_vwap_buff": entry_vwap_buff, "entry_oi_thresh": entry_oi_thresh, "entry_tv_max": entry_tv_max,
                "exit_vwap_buff": exit_vwap_buff, "exit_target_pct": exit_target_pct, "risk_sl_pct": risk_sl_pct,
                "exit_time": exit_time_str,
                "trade_qty": trade_qty, "max_trades": max_trades  # ✅ Attached
            }

            if opt_type in ["CE", "PE"]:
                if no_strikes > 0 and strike_gap > 0 and spot_price > 0:
                    atm_strike = math.floor(spot_price / strike_gap) * strike_gap
                    strikes = [atm_strike + i * strike_gap for i in range(-no_strikes, no_strikes + 1)]
                    side_to_process = 'C' if opt_type == "CE" else 'P'

                    for strike in strikes:
                        strike_str = str(int(strike)) if strike == int(strike) else str(strike)
                        tradingsymbol = f"{base_symbol}{expiry_fmt_str}{side_to_process}{strike_str}"

                        row_data = common_data.copy()
                        row_data.update({
                            "trading_symbol": tradingsymbol,
                            "option_types": opt_type,
                            "expiry": expiry_fmt_str,
                            "strike_price": strike
                        })
                        rows.append(row_data)

            elif opt_type == "FUTURE":
                tradingsymbol = f"{base_symbol}{expiry_fmt_str}F"
                row_data = common_data.copy()
                row_data.update({
                    "trading_symbol": tradingsymbol, "option_types": "FUTURE",
                    "expiry": expiry_fmt_str, "no_itm_st": 0, "no_otm_st": 0
                })
                rows.append(row_data)

            elif opt_type in ["EQUITY", "SPOT"]:
                tradingsymbol = f"{base_symbol}-EQ" if opt_type == "EQUITY" else base_symbol
                row_data = common_data.copy()
                row_data.update({
                    "trading_symbol": tradingsymbol, "option_types": opt_type,
                    "expiry": None, "no_itm_st": 0, "no_otm_st": 0
                })
                rows.append(row_data)

            generated_rows.extend(rows)

        except Exception as e:
            log.exception(f"Error processing {row.get('variable_name')}: {e}")

    resolved_rows = []
    for row in generated_rows:
        tradingsymbol = row["trading_symbol"]
        exchange = row.get("exchange", "NFO")
        try:
            token_data = api.searchscrip(exchange=exchange, searchtext=tradingsymbol)
            if token_data and "values" in token_data:
                match = next((v for v in token_data["values"] if v["tsym"] == tradingsymbol), None)
                if match:
                    row["token"] = match["token"]
            resolved_rows.append(row)
        except Exception:
            resolved_rows.append(row)

    df_out = pd.DataFrame(resolved_rows)

    # Ensure all columns exist (including new ones)
    req_cols = ['no_itm_st', 'no_otm_st', 'aggregation_time', 'entry_vwap_buff', 'entry_oi_thresh',
                'entry_tv_max', 'exit_vwap_buff', 'exit_target_pct', 'risk_sl_pct', 'exit_time',
                'trade_qty', 'max_trades']

    for col in req_cols:
        if col not in df_out.columns: df_out[col] = 0

    log.info(f"✅ Generated {len(df_out)} symbols with Money Management params.")
    try:
        df_out.to_excel("data_sto/generated_symbols.xlsx", index=False)
    except:
        pass

    return df_out