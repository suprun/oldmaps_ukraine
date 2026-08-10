import sqlite3
import sys

sys.stdout.reconfigure(encoding='utf-8')

conn = sqlite3.connect('data/oldmaps.gpkg')
c = conn.cursor()

print("=== ALL PAGES IN DATA/OLDMAPS.GPKG ===")
c.execute("SELECT name, page_url, layers_count FROM pages ORDER BY order_index ASC")
for row in c.fetchall():
    print(f"Name: {row[0]!r} | URL: {row[1]} | Layers: {row[2]}")

print("\n=== SERVICE OR BAD PAGES ===")
c.execute("SELECT name, page_url FROM pages WHERE page_url LIKE '%blog%' OR page_url LIKE '%instruction%' OR name LIKE 'Перейти до%' OR name LIKE 'Про проект%' OR name LIKE 'Підтримка%' OR name LIKE 'Форма%' OR name LIKE 'Як користуватися%'")
bad_pages = c.fetchall()
print(f"Found {len(bad_pages)} bad pages:")
for bp in bad_pages:
    print(f"  {bp[0]!r} -> {bp[1]}")

conn.close()
