from flask import Blueprint, jsonify, render_template, request, Response,stream_with_context
import pandas as pd
import yfinance as yf
import numpy as np
import requests
import statistics
import json

from portfolio_base import Portfolio_Base

# ---------------------------------------------------------
# Database connection
# ---------------------------------------------------------
pb = Portfolio_Base(db="./DB/scanner.db")

# ---------------------------------------------------------
# Blueprint
# ---------------------------------------------------------
scanner_bp = Blueprint("scanner_bp", __name__)

# ---------------------------------------------------------
# Retrieve S&P 500 tickers from Wikipedia
# ---------------------------------------------------------
def get_sp500_tickers():
    url = "https://www.slickcharts.com/sp500"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }

    response = requests.get(url, headers=headers)
    response.raise_for_status()
    tables = pd.read_html(response.text)
    df = tables[0]

    tickers = df["Symbol"].tolist()
    tickers = [t.replace(".", "-") for t in tickers]
    return tickers

# ---------------------------------------------------------
# Get 3 months of OHLC + volume from yfinance
# ---------------------------------------------------------
def get_stock_history(symbol):
    try:
        df = yf.download(symbol, period="3mo", interval="1d", progress=False)
    except Exception:
        print(f"RETURNING NONE AFTER yf.download")
        return None

    if df is None or df.empty:
        print("RETURNING NONE WHEN DF is empty")
        return None
    # Flatten multi-index columns if present
    df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]

    # Strip whitespace
    df.columns = [str(c).strip() for c in df.columns]

    # Ensure Close exists
    if "Close" not in df.columns:
        if "Adj Close" in df.columns:
            df["Close"] = df["Adj Close"]
        else:
            return None

    # Convert numeric columns
    numeric_cols = ["Open", "High", "Low", "Close", "Adj Close", "Volume"]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.reset_index()
    return df

# ---------------------------------------------------------
# Compute 25‑day median percentage variance
# ---------------------------------------------------------
def compute_median_variance(df):
    if "Close" not in df.columns:
        return None

    closes = df["Close"].astype(float).to_numpy().flatten()

    if len(closes) < 2:
        return None

    pct_changes = ((closes[1:] - closes[:-1]) / closes[:-1]) * 100

    return float(statistics.median(pct_changes))

# ---------------------------------------------------------
# Scanner logic
# ---------------------------------------------------------
def sp500_scanner():
    tickers = get_sp500_tickers()
    results = []

    for symbol in tickers:
        try:
            df = get_stock_history(symbol)
            if df is None or len(df) < 25:
                continue

            last25 = df.tail(25)
            median_var = compute_median_variance(last25)
            if median_var is None:
                continue

            last_row = df.iloc[-1]

            price = float(last_row["Close"])
            open_price = float(last_row["Open"])

            percent_change = ((price - open_price) / open_price) * 100

            year_high = float(df["High"].max())
            year_low = float(df["Low"].min())

            results.append({
                "symbol": symbol,
                "price": round(price, 2),
                "percent_change": round(percent_change, 2),
                "year_high": round(year_high, 2),
                "year_low": round(year_low, 2),
                "median_variance": round(median_var, 4)
            })

        except Exception:
            continue
    results.sort(key=lambda x: x["median_variance"])
    return results

# ---------------------------------------------------------
# Chart data (candlesticks + volume + median line)
# ---------------------------------------------------------
@scanner_bp.route("/chart-data/<ticker>")
def chart_data(ticker):
    df = get_stock_history(ticker)
    if df is None or len(df) < 25:
        return jsonify([])

    # FIX: compute rolling median on full dataset
    df["median_25"] = df["Close"].rolling(25).median()

    # FIX: now slice AFTER rolling median is computed
    last25 = df.tail(25).copy()

    candles = []
    median_list = []

    for _, row in last25.iterrows():
        date_str = row["Date"].strftime("%Y-%m-%d")

        candles.append({
            "date": date_str,
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
            "volume": int(row["Volume"])
        })

        # Now ALL 25 rows have valid median values — no NaN
        median_list.append({
            "date": date_str,
            "value": float(row["median_25"])
        })

    return jsonify({
        "symbol": ticker,
        "candles": candles,
        "median_25": median_list
    })

# ---------------------------------------------------------
# Trade saving
# ---------------------------------------------------------
def save_trade(symbol, qty, price, trade_type, trade_date):
    sql = """
        INSERT INTO trades (symbol, qty, price, trade_type, trade_date)
        VALUES (?, ?, ?, ?, ?)
    """
    pb.exec_statement(sql, (symbol, qty, price, trade_type, trade_date))

# ---------------------------------------------------------
# Account balance saving
# ---------------------------------------------------------
def save_account_balance(balance, update_date):
    sql = """
        INSERT INTO account_balance (balance, update_date)
        VALUES (?, ?)
    """
    pb.exec_statement(sql, (balance, update_date))

# ---------------------------------------------------------
# Portfolio summary
# ---------------------------------------------------------
def get_portfolio_summary():
    sql_trades = "SELECT symbol, qty, price, trade_type, trade_date FROM trades"
    sql_balance = "SELECT balance, update_date FROM account_balance ORDER BY update_date DESC LIMIT 1"

    trades = pb.exec_statement(sql_trades)
    balance = pb.exec_statement(sql_balance)

    return {
        "trades": trades if trades else [],
        "latest_balance": balance[0] if balance else {"balance": 0, "update_date": None}
    }

# ---------------------------------------------------------
# Routes
# ---------------------------------------------------------
@scanner_bp.route("/scanner")
def scanner_page():
    return render_template("scanner.html")

@scanner_bp.route("/tickers")
def scanner_tickers():
    return jsonify(sp500_scanner())

# ---------------------------------------------------------
# Trade execution endpoint
# ---------------------------------------------------------
@scanner_bp.route("/trade", methods=["POST"])
def trade():
    data = request.json
    save_trade(
        data["symbol"],
        data["qty"],
        data["price"],
        data["trade_type"],
        data["trade_date"]
    )
    return jsonify({"status": "success", "message": "Trade saved"})

# ---------------------------------------------------------
# Account balance update endpoint
# ---------------------------------------------------------
@scanner_bp.route("/balance", methods=["POST"])
def balance():
    data = request.json
    save_account_balance(
        data["balance"],
        data["update_date"]
    )
    return jsonify({"status": "success", "message": "Balance updated"})

@scanner_bp.route('/scanner-progress')
def scanner_progress():

    def generate():
        tickers = get_sp500_tickers()
        total = len(tickers)

        if total == 0:
            yield "data: 100\n\n"
            return

        results = []

        for i, symbol in enumerate(tickers):
            try:
                df = get_stock_history(symbol)
                if df is None or len(df) < 25:
                    continue

                last25 = df.tail(25)
                median_var = compute_median_variance(last25)
                if median_var is None:
                    continue

                last_row = df.iloc[-1]

                price = float(last_row["Close"])
                open_price = float(last_row["Open"])
                percent_change = ((price - open_price) / open_price) * 100

                year_high = float(df["High"].max())
                year_low = float(df["Low"].min())

                results.append({
                    "symbol": symbol,
                    "price": round(price, 2),
                    "percent_change": round(percent_change, 2),
                    "year_high": round(year_high, 2),
                    "year_low": round(year_low, 2),
                    "median_variance": round(median_var, 4)
                })

            except Exception:
                continue

            # STREAM PROGRESS
            percent = int((i + 1) / total * 100)
            yield f"data: {percent}\n\n"

            # Prevent buffering
            time.sleep(0.01)

        # Final sorted results (same as sp500_scanner)
        results.sort(key=lambda x: x["median_variance"])

        # Send final results as JSON
        yield f"data: {json.dumps(results)}\n\n"

    return Response(stream_with_context(generate()),
                    mimetype='text/event-stream')
# ---------------------------------------------------------
# Portfolio summary endpoint
# ---------------------------------------------------------
@scanner_bp.route("/portfolio")
def portfolio():
    sql_trades = """
        SELECT symbol, qty, price, trade_type, trade_date
        FROM trades
        ORDER BY trade_date ASC
    """

    sql_balance = """
        SELECT balance, update_date
        FROM account_balance
        ORDER BY update_date DESC
        LIMIT 1
    """

    trades = pb.exec_statement(sql_trades)
    balance = pb.exec_statement(sql_balance)

    # Convert SQLite tuples → dicts
    trades_dicts = [
        {
            "symbol": t[0],
            "qty": float(t[1]),
            "price": float(t[2]),
            "trade_type": t[3],
            "trade_date": t[4]
        }
        for t in trades
    ]

    # Convert balance tuple → dict
    if balance:
        latest_balance = {
            "balance": float(balance[0][0]),
            "update_date": balance[0][1]
        }
    else:
        latest_balance = {"balance": 0.0, "update_date": None}

    return jsonify({
        "trades": trades_dicts,
        "latest_balance": latest_balance
    })

@scanner_bp.route("/reset-portfolio", methods=["POST"])
def reset_portfolio():
    pb.exec_statement("DELETE FROM trades")
    pb.exec_statement("DELETE FROM account_balance")
    return jsonify({"status": "success", "message": "Portfolio reset"})