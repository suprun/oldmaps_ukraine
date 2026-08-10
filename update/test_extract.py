import urllib.request
import re
import sys

sys.stdout.reconfigure(encoding='utf-8')

req = urllib.request.Request('https://oldmaps.com.ua/', headers={'User-Agent': 'Mozilla/5.0'})
with urllib.request.urlopen(req) as resp:
    html = resp.read().decode('utf-8')

print("Total HTML length:", len(html))

grid_match = re.search(r'class=["\']locations-grid["\']>(.*)', html, re.DOTALL | re.IGNORECASE)
if grid_match:
    grid_html = grid_match.group(1)
    print("Found locations-grid!")
    
    # Find all location cards or links
    # Let's inspect the cards HTML
    card_pattern = re.compile(
        r'<div\s+class=["\']location-card["\']>(.*?)</div>\s*</div>',
        re.DOTALL | re.IGNORECASE
    )
    matches = card_pattern.findall(grid_html)
    print(f"Found {len(matches)} location cards")
    for i, m in enumerate(matches[:10]):
        print(f"\n--- Card {i+1} ---")
        print(m.strip())
