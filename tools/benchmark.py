"""Time searches on a made-up library: python tools/benchmark.py [files]"""
import os, statistics, sys, tempfile, time
from pathlib import Path

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        os.environ["MEDIA_MANAGER_DATA"] = tmp                      # never touches the real library
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import numpy as np
        from media_manager import db, server
        n, rng = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000, np.random.default_rng(0)
        db.init()
        con = db.connect()
        with con:
            con.executemany("INSERT INTO tags VALUES(?,?)", [(i, f"tag{i}") for i in range(2000)])
            for start in range(0, n, 5000):
                ids = range(start + 1, min(start + 5000, n) + 1)
                e = rng.normal(size=(len(ids), 1024))
                e = (e / np.linalg.norm(e, axis=1, keepdims=True)).astype(np.float16)
                con.executemany("INSERT INTO files(id,path,name,kind,width,height,size,taken,tagged,embedding) VALUES(?,?,?,'image',?,1000,1,?,1,?)",
                                [(i, str(i), str(i), 500 + i % 2000, f"{2010 + i % 15}-01-01", v.tobytes()) for i, v in zip(ids, e)])
                con.executemany("INSERT OR IGNORE INTO file_tags VALUES(?,?,0.9)",
                                [(i, int(t)) for i in ids for t in 2000 * rng.random(25) ** 3])
        print(f"{n:,} files, {con.execute('SELECT COUNT(*) FROM file_tags').fetchone()[0]:,} tags")
        search = [{"field": "query", "op": "is", "value": "(tag1 or tag2) -tag3 width>=1000 year>2015"}]
        for name, q in (("first similarity search", {"similar": 1}), ("similarity search", {"similar": 2}),
                        ("similarity within a text search", {"similar": 2, "conditions": search}), ("text search", {"conditions": search})):
            times = []
            for _ in range(1 if name.startswith("first") else 7):
                t = time.perf_counter()
                server.files(q)
                times.append((time.perf_counter() - t) * 1000)
            print(f"{name}: {statistics.median(times):,.0f} ms")
        db.close()
