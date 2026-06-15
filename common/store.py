"""
SQLite 기반 데이터 저장소.

테이블 구조:
  candles          - 원본 캔들 (모든 전략이 공유)
  strategy_runs    - 전략 실행 기록 및 파라미터
  signals          - 전략별 매매 신호
  trades           - 전략별 거래 결과
"""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pandas as pd

DB_PATH = Path(__file__).parent.parent / "data" / "trade.db"


@contextmanager
def get_conn(db_path: Path = DB_PATH):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path = DB_PATH):
    """테이블이 없으면 생성한다."""
    db_path.parent.mkdir(exist_ok=True)
    with get_conn(db_path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS candles (
                id        INTEGER PRIMARY KEY,
                market    TEXT    NOT NULL,
                unit      TEXT    NOT NULL,
                time      TEXT    NOT NULL,
                open      REAL    NOT NULL,
                high      REAL    NOT NULL,
                low       REAL    NOT NULL,
                close     REAL    NOT NULL,
                volume    REAL    NOT NULL,
                UNIQUE (market, unit, time)
            );

            CREATE TABLE IF NOT EXISTS strategy_runs (
                id         INTEGER PRIMARY KEY,
                name       TEXT    NOT NULL,
                market     TEXT    NOT NULL,
                unit       TEXT    NOT NULL,
                params     TEXT    NOT NULL,
                run_at     TEXT    DEFAULT (datetime('now','localtime')),
                total_trades   INTEGER,
                win_rate       REAL,
                total_return   REAL,
                mdd            REAL
            );

            CREATE TABLE IF NOT EXISTS signals (
                id         INTEGER PRIMARY KEY,
                run_id     INTEGER NOT NULL REFERENCES strategy_runs(id),
                time       TEXT    NOT NULL,
                signal     TEXT    NOT NULL,
                price      REAL    NOT NULL,
                remark     TEXT
            );

            CREATE TABLE IF NOT EXISTS trades (
                id         INTEGER PRIMARY KEY,
                run_id     INTEGER NOT NULL REFERENCES strategy_runs(id),
                entry_time TEXT    NOT NULL,
                exit_time  TEXT,
                entry_price REAL   NOT NULL,
                exit_price  REAL,
                pnl_pct    REAL,
                result     TEXT
            );
        """)
    print(f"[DB] 초기화 완료 -> {db_path}")


# ──────────────────────────────────────────────
# 캔들 저장 / 조회
# ──────────────────────────────────────────────

def save_candles(df: pd.DataFrame, market: str, unit: str, db_path: Path = DB_PATH):
    """캔들 DataFrame을 candles 테이블에 upsert한다."""
    records = [
        (market, unit, row["date"], row["open"], row["high"],
         row["low"], row["close"], row["volume"])
        for _, row in df.iterrows()
    ]
    with get_conn(db_path) as conn:
        conn.executemany("""
            INSERT OR IGNORE INTO candles (market, unit, time, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, records)
    print(f"[DB] 캔들 {len(records)}개 저장 (market={market}, unit={unit})")


def load_candles(market: str, unit: str, db_path: Path = DB_PATH,
                 start: str = None, end: str = None) -> pd.DataFrame:
    """
    candles 테이블에서 DataFrame으로 읽어온다.
    start/end: "YYYY-MM-DD" 형식으로 날짜 범위 필터링 (없으면 전체)
    """
    query = ("SELECT time, open, high, low, close, volume FROM candles "
             "WHERE market=? AND unit=?")
    params: list = [market, unit]
    if start:
        query += " AND time >= ?"
        params.append(start)
    if end:
        query += " AND time <= ?"
        params.append(end + "T23:59:59" if "T" not in end else end)
    query += " ORDER BY time"

    with get_conn(db_path) as conn:
        df = pd.read_sql_query(query, conn, params=params)
    df["time"] = pd.to_datetime(df["time"])
    df = df.rename(columns={"time": "date"})
    return df


# ──────────────────────────────────────────────
# 전략 실행 기록
# ──────────────────────────────────────────────

def create_run(name: str, market: str, unit: str, params: dict,
               db_path: Path = DB_PATH) -> int:
    """strategy_runs에 새 행을 추가하고 run_id를 돌려준다."""
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO strategy_runs (name, market, unit, params) VALUES (?, ?, ?, ?)",
            (name, market, unit, json.dumps(params, ensure_ascii=False))
        )
        return cur.lastrowid


def update_run_result(run_id: int, total_trades: int, win_rate: float,
                      total_return: float, mdd: float, db_path: Path = DB_PATH):
    with get_conn(db_path) as conn:
        conn.execute("""
            UPDATE strategy_runs
            SET total_trades=?, win_rate=?, total_return=?, mdd=?
            WHERE id=?
        """, (total_trades, win_rate, total_return, mdd, run_id))


def save_signals(run_id: int, signals: list[dict], db_path: Path = DB_PATH):
    """signals: [{"time": ..., "signal": "BUY"|"SELL", "price": ..., "remark": ...}]"""
    records = [(run_id, s["time"], s["signal"], s["price"], s.get("remark")) for s in signals]
    with get_conn(db_path) as conn:
        conn.executemany(
            "INSERT INTO signals (run_id, time, signal, price, remark) VALUES (?,?,?,?,?)",
            records
        )


def save_trades(run_id: int, trades: list[dict], db_path: Path = DB_PATH):
    """trades: [{"entry_time", "exit_time", "entry_price", "exit_price", "pnl_pct", "result"}]"""
    records = [
        (run_id, t["entry_time"], t.get("exit_time"), t["entry_price"],
         t.get("exit_price"), t.get("pnl_pct"), t.get("result"))
        for t in trades
    ]
    with get_conn(db_path) as conn:
        conn.executemany("""
            INSERT INTO trades (run_id, entry_time, exit_time, entry_price, exit_price, pnl_pct, result)
            VALUES (?,?,?,?,?,?,?)
        """, records)


# ──────────────────────────────────────────────
# 조회 유틸
# ──────────────────────────────────────────────

def list_runs(db_path: Path = DB_PATH) -> pd.DataFrame:
    with get_conn(db_path) as conn:
        return pd.read_sql_query(
            "SELECT id, name, market, unit, params, run_at, "
            "total_trades, win_rate, total_return, mdd FROM strategy_runs ORDER BY id DESC",
            conn
        )


def load_trades(run_id: int, db_path: Path = DB_PATH) -> pd.DataFrame:
    with get_conn(db_path) as conn:
        return pd.read_sql_query(
            "SELECT * FROM trades WHERE run_id=? ORDER BY entry_time",
            conn, params=(run_id,)
        )


if __name__ == "__main__":
    init_db()
