import sqlite3
conn = sqlite3.connect('data/harvest.db')
result = conn.execute('SELECT sql FROM sqlite_master WHERE type="table" AND name="papers"').fetchone()
if result:
    print(result[0])
else:
    print("Table 'papers' not found")
    
# Also show all tables
print("\nAll tables:")
for row in conn.execute('SELECT name FROM sqlite_master WHERE type="table"').fetchall():
    print(f"  {row[0]}")