import sqlite3
conn = sqlite3.connect('data/harvest.db')
print('Tables:', [row[0] for row in conn.execute('SELECT name FROM sqlite_master WHERE type="table"')])
print('Count:', conn.execute('SELECT COUNT(*) FROM papers').fetchone()[0])