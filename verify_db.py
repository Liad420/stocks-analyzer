"""Verify scanner_results.db contents (multi-pattern schema)."""
import sqlite3
import collections

conn = sqlite3.connect(
    r"c:\Users\Liad\Desktop\STOCKS ANALYZER\scanner_results.db")
tables = [r[0] for r in conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")]
print("tables:", tables)
counts = collections.Counter(
    r[0] for r in conn.execute(
        "SELECT pattern FROM relevant_patterns ORDER BY id"))
print("rows per pattern:", dict(counts))
total = conn.execute("SELECT COUNT(*) FROM relevant_patterns").fetchone()[0]
print("total rows:", total)
for row in conn.execute(
        "SELECT date_scanned, ticker, price, pattern, status "
        "FROM relevant_patterns ORDER BY id DESC LIMIT 6"):
    print(row)
conn.close()
