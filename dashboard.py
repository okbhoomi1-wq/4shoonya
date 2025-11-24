import streamlit as st
import pandas as pd
import polars as pl
import plotly.graph_objects as go
import time
import json
from pathlib import Path
from config_loader import load_config

# --- PAGE CONFIG ---
st.set_page_config(
    page_title="Algo Monitor",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed"
)

# --- CUSTOM CSS (Professional & Compact) ---
st.markdown("""
    <style>
        /* Compact Top Padding */
        .block-container {
            padding-top: 2rem !important; 
            padding-bottom: 2rem !important;
        }
        /* Professional Font Sizes (Not too big) */
        h1 { font-size: 1.8rem !important; font-weight: 600; margin-bottom: 0.5rem; }
        h2 { font-size: 1.5rem !important; font-weight: 500; }
        h3 { font-size: 1.2rem !important; font-weight: 500; }
        p, div, label { font-size: 0.95rem !important; }

        /* Styled Buttons */
        div.stButton > button:first-child {
            border-radius: 4px;
            height: 2.4em;
            width: 100%; 
        }
    </style>
""", unsafe_allow_html=True)

# --- MAIN HEADING ---
st.title("🤖 Live Algo Trading Monitor")

# --- DATA PATHS ---
data_dir = Path("data_sto/live_feeds")
pos_file = Path("data_sto/position/live_positions.json")
log_file = Path("data_sto/trade_log.csv")

# --- LOAD CONFIG (GLOBAL) ---
try:
    project_cfg = load_config("project_config")
    risk_cfg = load_config("risk_rules")


    def get_cfg_val(df, param):
        try:
            return df.loc[df['parameter'] == param]['value'].values[0]
        except:
            return "N/A"


    active_strats = get_cfg_val(project_cfg, 'active_strategies')
    start_time = get_cfg_val(project_cfg, 'start_time')
    end_time = get_cfg_val(project_cfg, 'end_time')
except:
    pass

# --- TABS ---
# Order: Market -> Raw -> Pos -> Hist -> System
tab_market, tab_raw, tab_pos, tab_hist, tab_sys = st.tabs([
    "📊 Live Market",
    "📝 Raw Data & Table",
    "💼 Positions",
    "📜 History Performance",
    "⚙️ System Control"
])

# =========================================================
# TAB 1: LIVE MARKET (Charts)
# =========================================================
with tab_market:
    if not data_dir.exists():
        st.error("Data directory not found.")
    else:
        parquet_files = list(data_dir.rglob("*.parquet"))
        if not parquet_files:
            st.info("Waiting for live data streams...")
        else:
            # Toolbar
            symbol_names = sorted([f.stem for f in parquet_files])
            col1, col2, col3 = st.columns([2, 6, 1])
            with col1:
                selected_symbol = st.selectbox("Select Symbol", symbol_names, label_visibility="collapsed")
            with col3:
                if st.button("Refresh"): st.rerun()

            if selected_symbol:
                file_path = next(f for f in parquet_files if f.stem == selected_symbol)
                try:
                    # Load Data (Last 500 candles)
                    df = pl.read_parquet(file_path).sort("ts_epoch").tail(500).to_pandas()
                    if not df.empty:
                        last = df.iloc[-1];
                        prev = df.iloc[-2] if len(df) > 1 else last
                        change = last['close'] - prev['close']
                        pct = (change / prev['close']) * 100 if prev['close'] != 0 else 0

                        # Metrics Strip
                        m1, m2, m3, m4 = st.columns(4)
                        m1.metric("Price", f"{last['close']:.2f}", f"{pct:.2f}%")
                        m2.metric("Volume", f"{last.get('day_volume', 0):,}")
                        m3.metric("OI", f"{last.get('open_interest', 0):,}")
                        m4.metric("OI Change", f"{int(last.get('open_interest', 0) - prev.get('open_interest', 0)):,}")

                        # Chart
                        fig = go.Figure()
                        fig.add_trace(go.Candlestick(x=pd.to_datetime(df['ts_epoch'], unit='s'),
                                                     open=df['open'], high=df['high'], low=df['low'], close=df['close'],
                                                     name='Price'))

                        if 'day_volume' in df.columns:
                            df['bar_vol'] = df['day_volume'].diff().fillna(0)
                            df['cum_pv'] = (df['close'] * df['bar_vol']).cumsum()
                            df['cum_vol'] = df['bar_vol'].cumsum()
                            # Safe VWAP
                            df['vwap'] = df.apply(
                                lambda x: x['cum_pv'] / x['cum_vol'] if x['cum_vol'] > 0 else x['close'], axis=1)
                            fig.add_trace(go.Scatter(x=pd.to_datetime(df['ts_epoch'], unit='s'), y=df['vwap'],
                                                     mode='lines', name='VWAP', line=dict(color='orange', width=1)))

                        fig.update_layout(height=550, margin=dict(l=10, r=10, t=10, b=10),
                                          xaxis_rangeslider_visible=False, template="plotly_white")
                        st.plotly_chart(fig, use_container_width=True)
                    else:
                        st.warning("No data available for this symbol.")
                except Exception as e:
                    st.error(f"Error loading chart: {e}")

# =========================================================
# TAB 2: RAW & DATA TABLE
# =========================================================
with tab_raw:
    if parquet_files:
        sel_raw = st.selectbox("Select Symbol", symbol_names, key="raw_sym", label_visibility="collapsed")
        if sel_raw:
            file_path = next(f for f in parquet_files if f.stem == sel_raw)
            try:
                df = pl.read_parquet(file_path).sort("ts_epoch", descending=True).head(1000).to_pandas()
                st.dataframe(df, use_container_width=True, hide_index=True)
            except:
                st.error("Could not read file.")
    else:
        st.info("No data files found.")

# =========================================================
# TAB 3: POSITIONS
# =========================================================
with tab_pos:
    if pos_file.exists():
        try:
            with open(pos_file, 'r') as f:
                pos_data = json.load(f)
            if pos_data and isinstance(pos_data, list):
                open_positions = [p for p in pos_data if int(p.get('netqty', 0)) != 0]

                if open_positions:
                    pos_rows = []
                    total_pnl = 0.0
                    for p in open_positions:
                        sym = p['tsym'];
                        qty = int(p['netqty']);
                        avg = float(p['netavgprc'])
                        ltp = float(p.get('lp', avg))

                        # Try live price fetch
                        pq = data_dir / f"{sym}.parquet"
                        if pq.exists():
                            try:
                                ltp = pl.read_parquet(pq).sort("ts_epoch").tail(1)['close'][0]
                            except:
                                pass

                        pnl = (ltp - avg) * qty
                        total_pnl += pnl
                        pos_rows.append({
                            "Symbol": sym, "Qty": qty, "Avg Price": round(avg, 2),
                            "LTP": round(ltp, 2), "P&L": round(pnl, 2)
                        })

                    st.metric("Total Unrealized P&L", f"₹{total_pnl:,.2f}", delta=round(total_pnl, 2))
                    st.dataframe(pd.DataFrame(pos_rows), use_container_width=True, hide_index=True)
                else:
                    st.info("No open positions.")
            else:
                st.info("Position data is empty.")
        except:
            st.error("Error reading positions file.")
    else:
        st.warning("Position file not found (Engine not started?).")

# =========================================================
# TAB 4: HISTORY PERFORMANCE
# =========================================================
with tab_hist:
    if log_file.exists():
        try:
            logs = pd.read_csv(log_file)
            if not logs.empty:
                exits = logs[logs['Action'] == 'SELL']

                if not exits.empty:
                    t_trades = len(exits)
                    t_pnl = exits['PnL'].sum()
                    win_rate = (len(exits[exits['PnL'] > 0]) / t_trades * 100)

                    c1, c2, c3 = st.columns(3)
                    c1.metric("Closed Trades", t_trades)
                    c2.metric("Net Realized P&L", f"₹{t_pnl:,.2f}", delta=round(t_pnl, 2))
                    c3.metric("Win Rate", f"{win_rate:.1f}%")

                st.markdown("#### Trade Log")
                st.dataframe(logs.sort_index(ascending=False), use_container_width=True, hide_index=True)
            else:
                st.info("Trade log is empty.")
        except:
            st.error("Error reading trade log.")
    else:
        st.info("No trade history available yet.")

# =========================================================
# TAB 5: SYSTEM CONTROL
# =========================================================
with tab_sys:
    c_main, c_risk = st.columns([1, 2])

    with c_main:
        st.subheader("Main Control")
        st.info(f"**Active Strategies:** {active_strats}")
        st.text(f"Market Hours: {start_time} — {end_time}")

        st.markdown("---")
        st.markdown("### 🚨 Panic Button")
        col_panic, col_msg = st.columns([1, 2])
        with col_panic:
            if st.button("🔥 CLOSE ALL", type="primary"):
                with open("data_sto/panic.signal", "w") as f: f.write("TRIGGER")
                st.toast("🚨 PANIC SIGNAL SENT!", icon="🔥")
        with col_msg:
            st.caption("Force exit all positions immediately.")

    with c_risk:
        st.subheader("Risk Configuration")
        try:
            st.dataframe(risk_cfg, use_container_width=True, hide_index=True)
        except:
            st.write("Risk config unavailable")

# Auto Refresh every 5s
time.sleep(5)
st.rerun()