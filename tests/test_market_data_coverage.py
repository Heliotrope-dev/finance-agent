from datetime import datetime

import pandas as pd

import data_sources as ds


def test_limit_fallback_requires_exact_limit_and_requested_session(monkeypatch):
    def quote(code, price, limit, pct, timestamp):
        fields = [""] * 49
        for index, value in {
            1: "测试股", 2: code, 3: price, 30: timestamp, 32: pct, 48: limit,
        }.items():
            fields[index] = value
        return 'v_sz' + code + '="' + "~".join(fields) + '";'

    class Response:
        content = "\n".join([
            quote("300663", "6.38", "6.38", "-19.95", "20261202155645"),
            quote("300044", "4.10", "4.00", "-19.00", "20261202155645"),
            quote("000056", "2.00", "2.00", "-10.00", "20261201150000"),
            quote("000826", "0.00", "0.00", "-100.0", "20261202150000"),
        ]).encode("gbk")

        def raise_for_status(self):
            pass

        def json(self):
            return [{"symbol": symbol} for symbol in
                    ("sz300663", "sz300044", "sz000056", "sz000826")]

    ds._confirmed_limit_quotes.clear()
    monkeypatch.setattr(ds.requests, "get", lambda *args, **kwargs: Response())
    monkeypatch.setattr(ds, "get_limit_pool", lambda *args: pd.DataFrame())
    try:
        confirmed = ds.get_limit_pool_overview("down", "20261202", 1)
        assert confirmed["代码"].tolist() == ["300663"]
        assert confirmed.attrs["quote_fallback"]
        assert ds.get_limit_pool_overview("down", "20261202", 0).empty
    finally:
        ds._confirmed_limit_quotes.clear()


def test_etf_flow_ignores_summary_and_unreported_days(monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 2, 3, tzinfo=tz)

    class Response:
        text = """
        <table>
          <tr><th>Trading Date</th><th>IBIT</th><th>Total</th></tr>
          <tr><td>30 Nov 2026</td><td>11.0</td><td>11.0</td></tr>
          <tr><td>02 Dec 2026</td><td>-</td><td>-</td></tr>
          <tr><td>01 Dec 2026</td><td>3.0</td><td>(1,234.5)</td></tr>
          <tr><td>Maximum</td><td>900</td><td>6,000.0</td></tr>
        </table>
        """

        def raise_for_status(self):
            pass

    monkeypatch.setattr(ds, "datetime", FixedDateTime)
    monkeypatch.setattr(ds.requests, "get", lambda *args, **kwargs: Response())
    assert ds._btc_etf_flow() == {
        "ETF净流": "净流出 $1,234.5M",
        "ETF统计日期": "2026-12-01",
        "ETF来源": "Farside Investors",
    }


def test_beijing_board_uses_its_own_quote_symbol_and_sina_history(monkeypatch):
    assert ds._tencent_symbol("920092", "A") == "bj920092"
    assert ds._tencent_symbol("900901", "A") == "sh900901"

    dates = pd.to_datetime(["2026-11-30", "2026-12-01", "2026-12-02"])
    history = pd.DataFrame({
        "日期": dates, "开盘": [2, 3, 1], "最高": [4, 8, 4],
        "最低": [1, 2, 1], "收盘": [3, 6, 3], "成交量": [20, 30, 40],
    })
    monkeypatch.setattr(ds, "_fetch_history_sina", lambda *_: history)
    ds.get_stock_history.clear()
    try:
        weekly = ds.get_stock_history("920092", "20261130", "20261202", frequency="w")
        assert weekly.to_dict("records") == [
            {"日期": dates[-1], "开盘": 2, "最高": 8, "最低": 1, "收盘": 3, "成交量": 90}
        ]
    finally:
        ds.get_stock_history.clear()
