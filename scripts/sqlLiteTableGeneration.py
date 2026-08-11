import sqlite3

conn = sqlite3.connect("legal_rag.db")
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE chunks (
    id TEXT PRIMARY KEY,
    number TEXT,
    parent_id TEXT,
    title TEXT,
    text TEXT,
    level INTEGER,
    path TEXT
)
""")

conn.commit()
conn.close()