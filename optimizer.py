import sys
import pandas as pd
import polars as pl
import itertools
import logging
import time
from pathlib import Path

# Reuse logic from your existing modules
try:
    from strategies import smart_money_strategy
    from backtest_runner import parse_symbol_metadata, load_raw_data
except ImportError:
    print("❌ Run this script from the same folder as strategies.py and backtest_runner.py")
    sys.exit(1)

# Setup Logging (Only show critical errors to keep console clean)
logging.basicConfig(level=logging.CRITICAL)


def test_combination(files_data, params):
    """
    Runs the strategy on pre-loaded data with a specific set of parameters.
    """
    total_pnl = 0.0
    total_trades = 0
    win_trades = 0

    # Unpack Params
    agg_time = params['agg_time']
    entry_buff = params['entry_buff']
    oi_thresh = params['oi_thresh']
    exit_buff = params['exit_buff']
    target_pct = params['target_pct']

    # Loop through pre-loaded data files
    for symbol, df, meta in files_data:
        if len(df) < (agg_time * 60) + 10: continue

        # Mock Token Info (The "Rulebook" for this specific run)
        token_info = {'99999': {
            'base_symbol': meta['base_symbol'],
            'strike_price': meta['strike_price'],
            'option_type': meta['option_type'],
            # --- OPTIMIZATION PARAMS ---
            'no_itm_st': 2, 'no_otm_st': 2,  # Standard Battle Zone
            'aggregation_time': agg_time,
            'entry_vwap_buff': entry_buff,
            'entry_oi_thresh': oi_thresh,
            'entry_tv_max': 0.90,  # Standard Safety
            'exit_vwap_buff': exit_buff,
            'exit_target_pct': target_pct
        }}

        # Backtest Loop (Simplified for Speed)
        position = 0
        entry_price = 0.0

        # We skip seconds to speed up optimization (e.g., check every 5 seconds)
        step = 5
        required_rows = agg_time * 60

        for i in range(required_rows, len(df), step):
            buffer_df = df.iloc[i - required_rows: i + 1].copy()
            curr_price = buffer_df.iloc[-1]['close']

            # Prepare Data for Strategy
            mock_buffer = {symbol: buffer_df[['close', 'day_volume', 'open_interest', 'token']].to_dict('records')}
            for r in mock_buffer[symbol]: r['token'] = '99999'

            buy_list, sell_list = smart_money_strategy(mock_buffer, token_info, meta['base_symbol'],
                                                       meta['strike_price'])

            buy_sig = symbol in buy_list
            sell_sig = symbol in sell_list  # This covers VWAP trend exit

            # Execution Logic
            if position == 0 and buy_sig:
                position = 1
                entry_price = curr_price

            elif position == 1:
                pnl = 0.0
                sold = False

                # 1. Check Target Profit (Scalping Mode)
                if target_pct > 0 and curr_price >= entry_price * (1 + target_pct):
                    pnl = curr_price - entry_price
                    sold = True

                # 2. Check Strategy Exit (Trend Reversal)
                elif sell_sig:
                    pnl = curr_price - entry_price
                    sold = True

                if sold:
                    total_pnl += pnl
                    total_trades += 1
                    if pnl > 0: win_trades += 1
                    position = 0

        # Force close at end of file
        if position == 1:
            pnl = df.iloc[-1]['close'] - entry_price
            total_pnl += pnl
            total_trades += 1
            if pnl > 0: win_trades += 1

    return total_pnl, total_trades, win_trades


def main():
    print("\n🚀 STARTING FULL-SPECTRUM OPTIMIZER")
    print("   This will stress-test your strategy to find the perfect settings.\n")

    # 1. LOAD DATA ONCE (To save time)
    data_dir = Path("data_sto/live_feeds")
    files = list(data_dir.rglob("*.parquet"))
    if not files:
        print("❌ No data found. Collect data with main.py first.");
        return

    print(f"📂 Loading {len(files)} files into RAM...", end="")
    files_data = []
    for f in files:
        df = load_raw_data(f)
        if df is not None and not df.empty:
            meta = parse_symbol_metadata(f.stem)
            files_data.append((f.stem, df, meta))
    print(" Done.\n")

    # 2. DEFINE THE SEARCH GRID
    # Edit these lists to expand/shrink your search
    param_grid = {
        # Core Timeframe: 3min scalp vs 5min trend
        'agg_time': [3, 5],

        # Entry: How picky to be?
        'entry_buff': [0.0000, 0.0005, 0.0010],  # 0%, 0.05%, 0.1%
        'oi_thresh': [500, 1500, 3000],  # Crowd vs Institution

        # Exit: How tight to trail?
        'exit_buff': [0.001, 0.002, 0.003],  # 0.1%, 0.2%, 0.3%

        # Scalping: Take fixed profit?
        'target_pct': [0.0, 0.10, 0.20]  # 0=Ride Trend, 10%, 20%
    }

    # Generate all combinations
    keys, values = zip(*param_grid.items())
    combinations = [dict(zip(keys, v)) for v in itertools.product(*values)]

    print(f"🔬 Testing {len(combinations)} Strategies. Please wait...")
    start_time = time.time()

    results = []

    for i, params in enumerate(combinations):
        # Visual progress bar
        pct = (i + 1) / len(combinations) * 100
        print(f"   [{'#' * int(pct // 5):<20}] {pct:.1f}% | Testing: {params}", end="\r")

        pnl, trades, wins = test_combination(files_data, params)

        win_rate = (wins / trades * 100) if trades > 0 else 0

        # Score: We prefer High P&L, but penalize low trade count (overfitting)
        score = pnl if trades > 3 else 0

        results.append({
            **params,
            "Total Trades": trades,
            "Win Rate": f"{win_rate:.1f}%",
            "Net P&L": round(pnl, 2),
            "_score": score
        })

    print("\n" * 2)
    print("✅ OPTIMIZATION COMPLETE")
    print("-" * 80)

    # 3. DISPLAY RESULTS
    df_res = pd.DataFrame(results).sort_values(by="_score", ascending=False)

    # Drop the internal score column for display
    display_df = df_res.drop(columns=["_score"]).head(10)
    print(display_df.to_string(index=False))
    print("-" * 80)

    best = df_res.iloc[0]
    print(f"\n🏆 BEST CONFIGURATION (Copy to Excel 'symbol_config'):")
    print(f"   • aggregation_time : {int(best['agg_time'])}")
    print(f"   • entry_vwap_buff  : {best['entry_buff']}")
    print(f"   • entry_oi_thresh  : {int(best['oi_thresh'])}")
    print(f"   • exit_vwap_buff   : {best['exit_buff']}")
    print(f"   • exit_target_pct  : {best['target_pct']}")

    print(f"\n💰 Expected Result: ₹{best['Net P&L']} profit over {int(best['Total Trades'])} trades.")


if __name__ == "__main__":
    main()