import json
from collections import Counter
from urllib.parse import urlsplit
from pathlib import Path

def canon(url):
    return urlsplit(url).netloc

url_counts: Counter[str] = Counter()
parsed = 0
for hjname in Path(".").glob("*"):
    with hjname.open() as f:
        try:
            hj = json.load(f)
            parsed += 1
            url = hj.get("url", "")
            url_counts[canon(url)] += 1
            for vouch in hj.get("vouches", []):
                url_counts[canon(vouch.get("url", ""))] += 1
        except Exception as e:
            print(f"{hjname}: {e}") 

print(f"Parsed {parsed} files")
print(f"Found {len(url_counts)} URLs")
for url, count in url_counts.most_common(40):
    print(f"   {url}: {count}")
