#!/usr/bin/env python3
"""Publish the Fatigue Index as a light page plus data files.

build.py writes all the data to data/fatigue_data.json. By mid-season that is
too big to inline in one page (16 MB artifact limit), so it goes out as

    slim/fatigue-index.html                 the live page, pointing at this data
    slim/fatigue-data/core.json             everything but the big blocks below
    slim/fatigue-data/series.json           per-player match series
    slim/fatigue-data/injuries.json         per-player injury history
    slim/fatigue-data/prematch.json         day-before-each-game scores
    slim/fatigue-data/snapshots-YYYY-MM.json   weekly snapshots, one file a month

The page itself (markup, CSS, JS, the loader) is edited on GitHub: it is taken
from fatigue-index.html in the local clone, which update_all.sh pulls first, and
only its fdata-parts block (file list + data version) changes. push_to_github.sh
runs this again after its own pull, so an edit made during a run is kept too.
(3 Dec 2026; before that the page came from template.html here.)

Per-player snapshot fields the page never reads are dropped (checked against the
page JS on every run -- a field that starts being read is kept automatically).
Numbers are not rounded: build.py already writes them at display precision and
several feed further arithmetic.

    python slim_publish.py            # -> slim/
"""
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "data/fatigue_data.json"
PAGE = HERE.parents[1] / "fatigue-index-dashboards/fatigue-index.html"
OUT = HERE / "slim"
DATA_DIR = "fatigue-data"
LIMIT = 16_777_216
# snapshot player fields build.py writes that the page has never read; each is
# only dropped while the page JS still doesn't mention it
DROP = ["season_all_min", "sprint_acwr", "resp_score", "top_speed", "inj_score", "phys_cov"]

PARTS = re.compile(r'(<script id="fdata-parts" type="application/json">).*?(</script>)', re.S)


def dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"))


def main():
    html = PAGE.read_text(encoding="utf-8")
    if len(PARTS.findall(html)) != 1 or "loadFatigueData()" not in html:
        sys.exit(f'{PAGE.name} needs one <script id="fdata-parts"> block and its loader')
    data = json.loads(SRC.read_text(encoding="utf-8"))
    js = PARTS.sub("", html)

    drop = [k for k in DROP if not re.search(r"[.'\"\[]" + re.escape(k) + r"\b", js)]
    kept = sorted(set(DROP) - set(drop))
    if kept:
        print(f"page JS now reads {kept}; keeping them")
    for rows in [data.get("players", [])] + [s["players"] for s in data.get("snapshots", {}).values()]:
        for r in rows:
            for k in drop:
                r.pop(k, None)

    files = {}
    by_month = {}
    for d, s in data.pop("snapshots", {}).items():
        by_month.setdefault(d[:7], {})[d] = s
    for mon, snaps in by_month.items():
        files[f"snapshots-{mon}.json"] = {"snapshots": snaps}
    files["series.json"] = {"series": data.pop("series", {})}
    files["injuries.json"] = {"injuries": data.pop("injuries", {})}
    files["prematch.json"] = {"prematch_hist": data.pop("prematch_hist", {})}
    core = dumps(data)

    texts = {"core.json": core, **{n: dumps(o) for n, o in files.items()}}
    v = hashlib.sha1("".join(texts[n] for n in sorted(texts)).encode()).hexdigest()[:10]
    parts = {"v": v, "core": f"{DATA_DIR}/core.json", "parts": [f"{DATA_DIR}/{n}" for n in files]}

    page = PARTS.sub(lambda m: m.group(1) + dumps(parts) + m.group(2), html)

    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / DATA_DIR).mkdir(parents=True)
    (OUT / "fatigue-index.html").write_text(page, encoding="utf-8")
    sizes = {"fatigue-index.html": len(page.encode())}
    for n, t in texts.items():
        (OUT / DATA_DIR / n).write_text(t, encoding="utf-8")
        sizes[f"{DATA_DIR}/{n}"] = len(t.encode())
    for n, b in sizes.items():
        print(f"{b:>11,}  {n}")
        if b > LIMIT * 0.9:
            sys.exit(f"{n} is within 10% of the 16 MB per-file limit -- split it further")
    print(f"{sum(sizes.values()):>11,}  total ({len(sizes)} files)  v={v}")


if __name__ == "__main__":
    main()
