"""One-off / resumable: save the current full wikitext of every known (non-deleted) draft
to data/text/. Existing files are kept, so it only fills gaps.  Usage: python3 fetch_text.py"""
import json, os, sys
from collect import DATA, page_states, save_text, text_path

known = json.load(open(os.path.join(DATA, "drafts.json")))
todo = [r for r in known.values()
        if not r["status"].startswith("deleted") and not os.path.exists(text_path(r["title"]))]
print(len(todo), "drafts to fetch", file=sys.stderr)
got = 0
for i in range(0, len(todo), 50):
    chunk = todo[i:i + 50]
    names = {(r.get("current_title") or r["title"]): r for r in chunk}
    states = page_states(list(names))
    for t, r in names.items():
        st = states.get(t)
        if st and not st["missing"] and save_text(r["title"], st["text"]):
            got += 1
    print(f"{min(i + 50, len(todo))}/{len(todo)} saved {got}", file=sys.stderr, flush=True)
