import base64, http.client, json, os, random, shutil, sqlite3, subprocess, sys, tempfile, threading, unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="media-manager-test-"))
os.environ["MEDIA_MANAGER_DATA"] = str(TMP / "data")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from PIL import Image, ImageDraw
from media_manager import actions, backup, db, dupes, media, mover, problems, query, rules, scanner, server, similar, sources, tagger


def tearDownModule():
    db.close()
    shutil.rmtree(TMP, ignore_errors=True)


def twitter_name(when):
    n = (int(when.timestamp() * 1000) - sources.TWITTER_EPOCH_MS) << 22 | 5 << 12 | 3
    return base64.urlsafe_b64encode(n.to_bytes(8, "big") + b"abc").decode()[:15]


class FakeModel:
    """Red pictures are memes, blue ones mature art of a character."""
    names = ["general", "sensitive", "questionable", "explicit", "meme", "scenery", "some/one:x"]
    cat = np.array([9, 9, 9, 9, 0, 0, 4])

    def __call__(self, x):
        p, e = np.zeros((len(x), 7), np.float32), np.zeros((len(x), 8), np.float32)
        for i, a in enumerate(x.astype(np.float32)):
            red = a[2].mean() > a[0].mean()       # channels are BGR
            p[i, [0, 4] if red else [3, 5, 6]] = 0.95
            e[i, 0 if red else 1] = 1
            e[i, 2:] = np.random.default_rng(int(abs(a.sum()))).normal(0, 0.05, 6)
        return p, e


class Base(unittest.TestCase):
    def setUp(self):
        db.close()
        shutil.rmtree(TMP / "data", ignore_errors=True)
        db.init()
        similar.reset()
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.src, self.out = self.dir / "in", self.dir / "out"
        self.src.mkdir()

    def pic(self, name, color="red", fmt=None, folder=None, **kw):
        p = (folder or self.src) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), color).save(p, fmt, **kw)
        return p

    def do(self, fn, *a):
        j = server.Job("t")
        j.result = fn(*a, j)
        return j

    def rows(self, sql="SELECT * FROM files ORDER BY path"):
        return db.connect().execute(sql).fetchall()

    def snapshot(self, root):
        return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}

    def plan(self, rs):
        self.do(mover.make_plan, str(self.out), rs)
        return self.rows("SELECT MAX(id) FROM batches")[0][0]


ALL = [{"name": "all", "folder": "{source}/{year}", "conditions": [{"field": "width", "op": "at least", "value": "1"}]}]


class Names(unittest.TestCase):
    def test_known_formats(self):
        when = datetime(2021, 6, 15, 12)
        ms = int(when.timestamp() * 1000)
        t = twitter_name(when)
        tweet = str((ms - sources.TWITTER_EPOCH_MS) << 22)
        for name in (f"{t}.jpg", f"{t}.jpg_large", f"{t} (1).png", f"{t}-orig.jpg", f"{t}_large.jpg", f"{tweet}_1.jpg", f"user-{tweet}.mp4"):
            self.assertEqual(sources.identify(name), ("Twitter", when), name)
        for name in (f"{ms}.jpg", f"{ms}000.webm", f"{ms}s.jpg", f"{ms} - Copy.png"):
            self.assertEqual(sources.identify(name), ("Timestamped", when), name)

    def test_real_twitter_key(self):
        # A media key in the form Twitter really issues: early 2020.
        s, d = sources.identify("EPUpPmWU8AAvYqk.jpg")
        self.assertEqual((s, d.year), ("Twitter", 2020))

    def test_no_false_positives(self):
        for name in ("holiday-picture.jpg", "MyBirthdayParty.png", "abcdefghijklmno.jpg", "9999999999999.jpg", "123.jpg", "", "20211399.jpg", "a" * 300):
            self.assertIsNone(sources.identify(name)[0], name)

    def test_other(self):
        self.assertEqual(sources.identify("12345678_p0.png")[0], "Pixiv")
        self.assertEqual(sources.identify("Screenshot 2023-04-05 101112.png"), ("Screenshot", datetime(2023, 4, 5)))


class Scan(Base):
    def test_scan_formats_and_resume(self):
        for n, f in (("a.jpg", None), ("b.png", None), ("c.webp", None), ("d.avif", None), ("e.jpg_large", "JPEG"), ("f.jpg", "PNG"), ("ünï 猫.png", None)):
            self.pic(n, fmt=f)
        Image.new("RGB", (32, 32), "red").save(self.src / "g.gif", save_all=True, append_images=[Image.new("RGB", (32, 32), "blue")])
        (self.src / "broken.jpg").write_bytes(b"not an image")
        (self.src / "notes.txt").write_text("x")
        ex = Image.Exif(); ex[0x010F] = "Canon"; ex[0x0110] = "R5"; ex[0x0112] = 6
        ex.get_ifd(0x8769)[0x9003] = "2019:02:03 04:05:06"
        self.pic("photo.jpg", exif=ex)
        before = self.snapshot(self.src)
        j = self.do(scanner.scan, str(self.src))
        self.assertEqual((j.done, j.errors), (10, 1))
        self.assertEqual(self.snapshot(self.src), before)
        r = {x["name"]: x for x in self.rows()}
        self.assertEqual(r["g.gif"]["kind"], "animation")
        self.assertEqual((r["photo.jpg"]["width"], r["photo.jpg"]["taken"], r["photo.jpg"]["camera"], r["photo.jpg"]["source"]),
                         (48, "2019-02-03 04:05:06", "Canon R5", "Camera"))
        self.assertIsNotNone(r["broken.jpg"]["error"])
        self.assertEqual(self.do(scanner.scan, str(self.src)).done, 0)
        (self.src / "a.jpg").unlink()
        self.do(scanner.scan, str(self.src))
        self.assertEqual(self.rows("SELECT name FROM files WHERE missing=1")[0][0], "a.jpg")

    def test_sibling_folder_not_marked_missing(self):
        self.pic("x.png", folder=self.dir / "in2")
        self.do(scanner.scan, str(self.dir / "in2"))
        self.do(scanner.scan, str(self.src))
        self.assertEqual(self.rows()[0]["missing"], 0)

    def test_video(self):
        v = self.src / "clip.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=160x120:d=4:r=10", "-pix_fmt", "yuv420p", str(v)], check=True)
        self.do(scanner.scan, str(self.src))
        r = self.rows()[0]
        self.assertEqual((r["kind"], r["width"], round(r["duration"])), ("video", 160, 4))
        self.assertEqual(len(media.frames(str(v), "video", r["duration"])), 4)
        media.thumbnail(str(v), "video", 4, self.dir / "t.jpg")
        self.assertTrue((self.dir / "t.jpg").exists())


class OldLibraries(Base):
    def test_retired_source_names_are_replaced(self):
        for name in ("1577836800000.png", "holiday.png", "12345678_p0.png"):
            self.pic(name)
        self.do(scanner.scan, str(self.src))
        with db.connect() as con:
            con.execute("UPDATE files SET source='Old name' WHERE source<>'Pixiv'")
        self.assertEqual(scanner.refresh_sources(), 2)
        self.assertEqual({r["name"]: r["source"] for r in self.rows()},
                         {"1577836800000.png": "Timestamped", "holiday.png": "Unknown", "12345678_p0.png": "Pixiv"})
        self.assertEqual(scanner.refresh_sources(), 0)


class Rules(Base):
    def test_bad_rules_rejected(self):
        for c, folder in (({"field": "size", "op": "is", "value": "1"}, "x"), ({"field": "year", "op": "is", "value": "abc"}, "x"),
                          ({"field": "tag", "op": "is", "value": ""}, "x"), ({"field": "kind", "op": "is", "value": "image"}, "{nope}"),
                          ({"field": "kind", "op": "is", "value": "image"}, "../..")):
            with self.assertRaises(ValueError):
                rules.validate([{"name": "r", "folder": folder, "conditions": [c]}])
        rules.validate(rules.DEFAULT_RULES)

    @unittest.skipUnless((db.MODEL_DIR / "selected_tags.csv").exists(), "model not downloaded")
    def test_default_rules_use_tags_the_model_knows(self):
        import csv
        with open(db.MODEL_DIR / "selected_tags.csv", encoding="utf-8") as f:
            known = {r["name"].lower() for r in csv.DictReader(f)}
        used = {t.strip() for r in rules.DEFAULT_RULES for c in r["conditions"] if c["field"] == "tag" for t in c["value"].split(",")}
        self.assertEqual(used - known, set())

    def test_folder_names_are_safe(self):
        row = {"taken": "2020-01-02", "source": "x", "kind": "image", "ext": "png", "rating": None, "category": "../../evil", "camera": "CON",
               "character": "a/b:c_(d)?.", "width": 1, "height": 2}
        self.assertEqual(rules.folder_for("{category}/{character}/{camera}/{rating}/{orientation}/{month}", row),
                         ["evil", "abc (d)", "_CON", "Unknown", "portrait", "2020-01"])


class Move(Base):
    def test_move_undo_roundtrip_with_collisions(self):
        self.pic("same.png", "red", folder=self.src / "a"); self.pic("same.png", "blue", folder=self.src / "b")
        self.pic("same.png", "green", folder=self.out / "Unknown" / str(datetime.now().year))
        before, theirs = self.snapshot(self.src), self.snapshot(self.out)
        self.do(scanner.scan, str(self.src))
        b = self.plan(ALL)
        self.assertEqual(self.snapshot(self.src), before)
        self.assertEqual(self.do(mover.apply, b).errors, 0)
        self.assertEqual(self.snapshot(self.src), {})
        self.assertEqual(sorted(Path(p).name for p in self.snapshot(self.out)), ["same (2).png", "same (3).png", "same.png"])
        self.assertEqual(self.do(scanner.scan, str(self.out)).done, 1)      # moved files are recognised
        with self.assertRaises(ValueError):
            self.do(mover.apply, b)
        self.do(mover.undo, b)
        self.assertEqual(self.snapshot(self.src), before)
        self.assertEqual(self.snapshot(self.out), theirs)

    def test_gather_everything_into_one_folder(self):
        for i, folder in enumerate(("a", "b/deep", "c")):
            self.pic("same.jpg", (i * 90, 0, 0), folder=self.src / folder)
        self.pic("extra.png", folder=self.dir / "other source")
        self.pic("SAME.jpg", "green", folder=self.out)                    # already there, and never scanned
        self.pic("sorted.png", folder=self.out / "Memes")
        self.pic("here.png", folder=self.out)
        (self.src / "junk.jpg").write_bytes(b"<html>")
        for d in (self.src, self.dir / "other source", self.out / "Memes"):
            self.do(scanner.scan, str(d))
        before = self.snapshot(self.dir)
        def moves():
            return {(Path(r["src"]).name, Path(r["dst"]).relative_to(self.out).as_posix()) for r in self.rows(
                "SELECT src,dst FROM moves WHERE batch_id=(SELECT MAX(id) FROM batches)")}
        base = {("same.jpg", "same (2).jpg"), ("same.jpg", "same (3).jpg"), ("same.jpg", "same (4).jpg"), ("extra.png", "extra.png")}
        j = self.do(mover.gather_plan, str(self.out), False, False)
        self.assertEqual(moves(), base)
        self.assertIn("1 left in its subfolders", j.result)
        self.do(mover.gather_plan, str(self.out), True, True)
        self.assertEqual(moves(), base | {("sorted.png", "sorted.png"), ("junk.jpg", "junk.jpg")})
        p = server.plan({})
        self.assertEqual((p["flat"], p["total"], len(p["groups"])), (True, 6, 6))
        self.assertEqual(self.snapshot(self.dir), before)
        self.assertEqual(self.do(mover.apply, p["id"]).errors, 0)
        self.assertEqual(sorted(x[0] for x in self.snapshot(self.dir).values()), sorted(x[0] for x in before.values()))
        self.assertEqual(self.do(mover.gather_plan, str(self.out), True, True).result, "0 files to move, 6 already in place")
        self.do(mover.undo, p["id"])
        self.assertEqual(self.snapshot(self.dir), before)

    def test_gather_does_not_confuse_similar_folder_names(self):
        self.pic("x.png", folder=self.dir / "out2")
        self.do(scanner.scan, str(self.dir / "out2"))
        self.assertIn("1 files to move", self.do(mover.gather_plan, str(self.out), False, False).result)

    def test_bad_destinations_are_refused(self):
        a = self.pic("a.png")
        for d in ("", "relative", str(a), next(f"{c}:\\x" for c in "QZYXWV" if not os.path.exists(f"{c}:\\"))):
            with self.assertRaises(ValueError):
                self.do(mover.gather_plan, d, False, False)

    def test_changed_file_and_late_collision_are_skipped(self):
        a, c = self.pic("a.png"), self.pic("c.png")
        self.do(scanner.scan, str(self.src))
        b = self.plan(ALL)
        a.write_bytes(b"edited since")
        dst = Path(self.rows("SELECT dst FROM moves WHERE src LIKE '%c.png'")[0][0])
        dst.parent.mkdir(parents=True); dst.write_bytes(b"precious")
        self.assertEqual(self.do(mover.apply, b).errors, 2)
        self.assertEqual((a.read_bytes(), dst.read_bytes(), c.exists()), (b"edited since", b"precious", True))

    def test_undo_never_overwrites(self):
        a = self.pic("a.png")
        self.do(scanner.scan, str(self.src)); b = self.plan(ALL); self.do(mover.apply, b)
        a.write_bytes(b"new file")
        self.assertEqual(self.do(mover.undo, b).errors, 1)
        self.assertEqual(a.read_bytes(), b"new file")
        a.unlink()
        self.assertEqual(self.do(mover.undo, b).errors, 0)
        self.assertTrue(a.exists())

    def test_cross_drive_copy_is_verified(self):
        a = self.pic("a.png"); data = a.read_bytes()
        with mock.patch.object(mover, "_same_drive", return_value=False):
            with mock.patch.object(mover, "_sha", side_effect=[b"1", b"2"]), self.assertRaises(OSError):
                mover.transfer(str(a), str(self.out / "a.png"))
            self.assertEqual((a.read_bytes(), list(self.out.iterdir())), (data, []))
            mover.transfer(str(a), str(self.out / "a.png"))
        self.assertEqual((a.exists(), (self.out / "a.png").read_bytes()), (False, data))

    def test_crash_recovery(self):
        a, c = self.pic("a.png"), self.pic("c.png")
        self.do(scanner.scan, str(self.src)); b = self.plan(ALL)
        con = db.connect()
        with con:
            con.execute("UPDATE moves SET status='moving'"); con.execute("UPDATE batches SET status='applied'")
        dst = self.rows("SELECT dst FROM moves WHERE src LIKE '%a.png'")[0][0]
        mover.transfer(str(a), dst)              # moved, but the journal never heard
        mover.recover()
        self.assertEqual([r[0] for r in self.rows("SELECT status FROM moves ORDER BY src")], ["done", "failed"])
        self.do(mover.undo, b)
        self.assertTrue(a.exists() and c.exists())

    def test_long_paths(self):
        self.pic("n" * 100 + ".png")
        self.do(scanner.scan, str(self.src))
        b = self.plan([{**ALL[0], "folder": "/".join(["d" * 70] * 3)}])
        self.assertEqual(self.do(mover.apply, b).errors, 0)
        self.assertEqual(self.do(mover.undo, b).errors, 0)

    def test_stop_midway_then_undo(self):
        for i in range(6): self.pic(f"{i}.png")
        before = self.snapshot(self.src)
        self.do(scanner.scan, str(self.src)); b = self.plan(ALL)
        j, real = server.Job("t"), mover.transfer
        def stop_after(*a):
            real(*a); j.cancelled = j.done >= 2
        with mock.patch.object(mover, "transfer", stop_after): mover.apply(b, j)
        self.assertEqual(j.done, 3)
        self.do(mover.undo, b)
        self.assertEqual(self.snapshot(self.src), before)


class Tagging(Base):
    def test_tag_teach_and_default_rules(self):
        for i in range(12):
            self.pic(f"m{i}.png", (200 + i, 0, 0)); self.pic(f"a{i}.png", (0, 0, 200 + i))
        (self.src / "t.png").write_bytes((self.src / "m0.png").read_bytes()[:60])   # header fine, data cut off
        self.do(scanner.scan, str(self.src))
        j = server.Job("t")
        tagger.run(j, FakeModel)
        self.assertEqual([x["name"] for x in self.rows() if x["error"]], ["t.png"])
        self.assertEqual(sum(x["tagged"] for x in self.rows()), 24)
        r = {x["name"]: x for x in self.rows()}
        self.assertEqual((r["a0.png"]["rating"], r["a0.png"]["character"], r["m0.png"]["rating"]), ("explicit", "some/one:x", "general"))
        server.teach({"ids": [r[f"m{i}.png"]["id"] for i in range(5)], "category": "Memes"})
        server.teach({"ids": [r[f"a{i}.png"]["id"] for i in range(5)], "category": "Art"})
        self.do(tagger.learn)
        meme = {"field": "tag", "op": "is", "value": "meme"}
        self.assertEqual(server.tag_counts({}), [["meme", 12], ["scenery", 12], ["some/one:x", 12]])
        self.assertEqual(server.tag_counts({"conditions": [meme]}), [["meme", 12]])
        with db.connect() as con:
            con.execute("UPDATE files SET missing=1 WHERE name='m0.png'")
        self.assertEqual(server.tag_counts({"conditions": [meme]}), [["meme", 11]])
        with db.connect() as con:
            con.execute("UPDATE files SET missing=0")
        cats = {x["name"]: x["category"] for x in self.rows() if not x["error"]}
        self.assertTrue(all(c == ("Memes" if n[0] == "m" else "Art") for n, c in cats.items()), cats)
        self.plan(rules.DEFAULT_RULES)
        self.assertEqual({str(Path(x["dst"]).parent.parent.relative_to(self.out)) for x in self.rows("SELECT dst FROM moves")},
                         {"Memes", os.path.join("Art Mature", "someonex")})


class Dupes(Base):
    def drawing(self, seed=1):
        r = np.random.default_rng(seed)
        im = Image.new("RGB", (900, 1200), tuple(int(v) for v in r.integers(120, 255, 3)))
        d = ImageDraw.Draw(im)
        for x, y, s, *c in r.integers((0, 0, 40, 0, 0, 0), (900, 1200, 250, 255, 255, 255), (30, 6)).tolist():
            d.ellipse((x - s, y - s, x + s, y + s), fill=tuple(c), outline="black", width=5)
        return im

    def save(self, im, name, **kw):
        p = self.src / name
        p.parent.mkdir(exist_ok=True, parents=True)
        im.save(p, **kw)
        return p

    def find(self):
        self.do(scanner.scan, str(self.src))
        self.do(dupes.find)
        out = {}
        for r in self.rows("SELECT d.*,f.name FROM dupes d JOIN files f ON f.id=d.file_id ORDER BY f.name"):
            out.setdefault(r["group_id"], [set(), None])[0].add(r["name"])
            if r["keep"]:
                out[r["group_id"]][1] = r["name"]
        return sorted((sorted(g), k) for g, k in out.values())

    def test_copies_grouped_and_best_kept(self):
        im = self.drawing()
        a = self.save(im, "orig.png")
        shutil.copy(a, self.src / "same.png")
        self.save(im, "quality.jpg", quality=70)
        self.save(im.resize((540, 720), Image.LANCZOS), "small.jpg", quality=85)
        self.save(im.resize((630, 840), Image.BICUBIC), "medium.webp", quality=85)
        self.save(self.drawing(2), "other.png")
        self.assertEqual(self.find(), [(["medium.webp", "orig.png", "quality.jpg", "same.png", "small.jpg"], "orig.png")])

    def test_slight_changes_are_never_matched(self):
        im = self.drawing()
        self.save(im, "a.png")
        def edited(name, draw, **kw):
            x = im.copy(); draw(x, ImageDraw.Draw(x)); self.save(x, name, **kw)
            self.save(x.resize((600, 800), Image.LANCZOS), "small-" + name.split(".")[0] + ".jpg", quality=85)
        edited("mole.png", lambda x, d: d.ellipse((400, 500, 409, 509), fill="black", outline="white"))
        edited("text.jpg", lambda x, d: d.text((300, 900), "@artist", fill="red", font_size=22), quality=85)
        edited("tint.png", lambda x, d: x.paste(Image.blend(x.crop((200, 200, 400, 400)), Image.new("RGB", (200, 200), "red"), .15), (200, 200)))
        edited("mirror.png", lambda x, d: x.paste(x.transpose(Image.FLIP_LEFT_RIGHT)))
        self.save(im.crop((0, 0, 900, 1180)), "crop.png")
        self.save(im.convert("L"), "grey.png")
        cut = im.convert("RGBA"); cut.putalpha(Image.new("L", im.size, 255)); cut.paste((255, 255, 255, 0), (0, 0, 60, 60)); self.save(cut, "transparent.png")
        for g, _ in self.find():        # each edit may only match its own smaller copy
            self.assertEqual(len({n.replace("small-", "").split(".")[0] for n in g}), 1, g)
            self.assertEqual(len(g), 2, g)

    def test_animations_need_identical_files(self):
        a, b, c = (self.drawing(i).resize((90, 120)) for i in (1, 2, 3))
        a.save(self.src / "1.gif", save_all=True, append_images=[b])
        a.save(self.src / "2.gif", save_all=True, append_images=[c])
        a.save(self.src / "still.png")
        shutil.copy(self.src / "1.gif", self.src / "3.gif")
        self.assertEqual([g for g, _ in self.find()], [["1.gif", "3.gif"]])

    def test_flat_and_high_depth_pictures(self):
        for n, v in (("w1", 255), ("w2", 249), ("w3", 243)):
            Image.new("RGB", (400, 400), (v,) * 3).save(self.src / f"{n}.png")
        for n, v in (("d1", 40000), ("d2", 50000)):
            Image.fromarray(np.full((400, 400), v, np.uint16)).save(self.src / f"{n}.png")
        self.assertEqual(self.find(), [])

    def test_chains_are_not_trusted(self):
        rows = [{"id": i, "width": 9 - i, "height": 9, "size": 1, "source": "x", "taken": "", "path": "p"} for i in range(3)]
        out = dupes._star(rows, {(0, 1): 1, (1, 2): 1}, lambda a, b: True)
        self.assertEqual([(k["id"], [m["id"] for m in ms]) for k, ms in out], [(0, [1])])

    def test_delete_is_guarded(self):
        im = self.drawing()
        for n in "abcd":
            self.save(im, n + ".png")
        self.find()
        g = dupes.view({})["groups"][0]
        keep = next(f for f in g["files"] if f["keep"])
        with self.assertRaises(ValueError):
            dupes.mark({"group": g["id"], "file": keep["id"], "keep": False})
        with self.assertRaises(ValueError):
            self.do(dupes.delete, "all", 99)
        extra = [Path(f["path"]) for f in g["files"] if not f["keep"]]
        extra[0].write_bytes(b"changed since")
        binned = []
        def fake(p):
            binned.append(Path(p)); os.remove(p)
        with mock.patch.object(dupes, "recycle", fake):
            j = self.do(dupes.delete, "all", 3)
            self.assertEqual((j.errors, sorted(binned)), (1, sorted(extra[1:])))
            Path(keep["path"]).unlink()                      # the kept copy vanished
            self.save(im, extra[0].name); self.do(scanner.scan, str(extra[0].parent)); binned.clear()
            with db.connect() as con:
                con.execute("UPDATE files SET missing=0")     # pretend nobody noticed
            self.do(dupes.delete, "all", dupes.view({})["marked"])
            self.assertEqual(binned, [])
        self.assertEqual(sum(b["deleted"] for b in dupes.log({})), 2)

    def test_same_file_through_two_paths_is_not_deleted(self):
        a = self.save(self.drawing(), "a.png")
        os.link(a, self.src / "b.png")
        self.find()
        with mock.patch.object(dupes, "recycle") as r:
            self.assertEqual(self.do(dupes.delete, "all", 1).errors, 1)
            r.assert_not_called()


class Problems(Base):
    def test_reasons_recheck_and_removal(self):
        good = self.pic("good.png")
        noise = Image.fromarray(np.random.default_rng(1).integers(0, 255, (300, 300, 3), np.uint8))
        noise.save(self.src / "cut.png")
        (self.src / "cut.png").write_bytes((self.src / "cut.png").read_bytes()[:90000])
        for name, data in (("page.jpg", b"<!DOCTYPE html><html><title>404 &amp; <b>gone</b></title></html>"), ("s3.png", b"<?xml version='1.0'?><Error><Code>NoSuchKey</Code></Error>"),
                           ("note.jpg", b'{"error": "rate limited"}'), ("empty.png", b""), ("zeros.jpg", bytes(200000)), ("junk.jpg", bytes(range(256)) * 9),
                           ("movie.jpg", b"\x1aE\xdf\xa3" + bytes(range(200))), ("broken.mp4", b"\0\0\0\x18ftypmp42" + bytes(300))):
            (self.src / name).write_bytes(data)
        self.do(scanner.scan, str(self.src))
        tagger.run(server.Job("t"), FakeModel)               # finds the picture that is cut off
        v = problems.view({})
        got = {f["name"]: (g["key"], f["detail"]) for g in v["groups"] for f in g["files"]}
        self.assertEqual({k: x[0] for k, x in got.items()}, {
            "page.jpg": "webpage", "s3.png": "webpage", "note.jpg": "text", "empty.png": "empty", "zeros.jpg": "blank",
            "junk.jpg": "unknown", "movie.jpg": "wrongtype", "broken.mp4": "damaged", "cut.png": "damaged"})
        self.assertEqual((got["page.jpg"][1], got["s3.png"][1]), ("Page says: 404 & gone", "Page says: NoSuchKey"))
        self.assertEqual((v["total"], problems.count()), (9, 9))
        self.assertEqual(problems.view({}), v)               # remembered reasons read the same
        ids = {f["name"]: f["id"] for g in v["groups"] for f in g["files"]}
        shutil.copy(good, self.src / "empty.png")            # replaced with a working download
        (self.src / "zeros.jpg").unlink()
        self.do(problems.recheck, list(ids.values()))
        left = {r["name"] for r in _chosen_names()}
        self.assertEqual(left, set(got) - {"empty.png", "zeros.jpg"})
        good_id = self.rows("SELECT id FROM files WHERE name='good.png'")[0][0]
        (self.src / "note.jpg").write_bytes(b"changed")
        binned = []
        def fake(p):
            binned.append(Path(p).name); os.remove(p)
        with mock.patch.object(dupes, "recycle", fake):
            j = self.do(problems.remove, [ids["page.jpg"], ids["note.jpg"], ids["empty.png"], good_id])
        self.assertEqual((binned, j.errors, good.exists()), (["page.jpg"], 1, True))
        self.assertEqual(problems.count(), 6)

    def test_duplicate_search_reports_damaged_files(self):
        noise = Image.fromarray(np.random.default_rng(1).integers(0, 255, (300, 300, 3), np.uint8))
        noise.save(self.src / "cut.jpg")
        (self.src / "cut.jpg").write_bytes((self.src / "cut.jpg").read_bytes()[:20000])
        self.do(scanner.scan, str(self.src))
        self.assertEqual(problems.count(), 0)
        self.assertIn("1 unreadable", self.do(dupes.find).result)
        self.assertEqual(problems.count(), 1)

    def test_older_library_is_upgraded(self):
        con = db.connect()
        with con:
            con.execute("ALTER TABLE files DROP COLUMN problem")
            con.execute("ALTER TABLE files DROP COLUMN favorite")
        db.init(); db.init()
        self.assertEqual(problems.view({})["total"], 0)


def _chosen_names():
    return db.connect().execute("SELECT name FROM files WHERE missing=0 AND error IS NOT NULL").fetchall()


class Actions(Base):
    def setUp(self):
        super().setUp()
        for n in "abc":
            self.pic(f"{n} ünï.png")
        self.do(scanner.scan, str(self.src))
        self.id = {r["name"][0]: r["id"] for r in self.rows()}

    def test_open_uses_the_right_file_and_reports_missing_ones(self):
        with mock.patch.object(os, "startfile") as s:
            actions.open_file({"id": self.id["a"]})
            s.assert_called_once_with(str(self.src / "a ünï.png"))
            (self.src / "b ünï.png").unlink()
            for i in (self.id["b"], 9999):
                with self.assertRaises(ValueError):
                    actions.open_file({"id": i})

    def test_delete(self):
        a, b, c = (self.src / f"{n} ünï.png" for n in "abc")
        a.write_bytes(b"edited after the scan")          # still what the user is looking at
        with mock.patch.object(dupes, "recycle", os.remove):
            server.delete_now({"id": self.id["a"]})
            self.assertEqual((a.exists(), b.exists(), server.files({})["total"]), (False, True, 2))
            b.unlink()
            with self.assertRaises(ValueError):
                server.delete_now({"id": self.id["b"]})
            j = self.do(actions.delete, [self.id["b"], self.id["c"], self.id["c"], 9999])
            self.assertEqual((j.done, j.errors, c.exists()), (2, 1, False))

    def test_rename(self):
        a = self.src / "a ünï.png"
        self.plan(ALL)
        with db.connect() as con:                           # pretend an earlier sort put it here
            con.execute("UPDATE moves SET status='done',dst=? WHERE file_id=?", (str(a), self.id["a"]))
        for bad in ("", "  ", "x/y", "..\\up", "what?", "CON", "b ünï"):
            with self.assertRaises(ValueError, msg=bad):
                server.rename({"id": self.id["a"], "name": bad})
        self.assertTrue(a.exists())
        server.rename({"id": self.id["a"], "name": "New 猫.v2"})
        new = self.src / "New 猫.v2.png"
        self.assertEqual((a.exists(), new.exists()), (False, True))
        self.assertEqual(actions.path_of(self.id["a"]), str(new))
        self.assertEqual(self.rows(f"SELECT dst FROM moves WHERE file_id={self.id['a']}")[0][0], str(new))
        server.rename({"id": self.id["a"], "name": "NEW 猫.v2"})      # only the capitals change
        self.assertIn("NEW 猫.v2.png", os.listdir(self.src))
        self.assertEqual(self.do(scanner.scan, str(self.src)).done, 0)

    def test_move_selection_and_undo(self):
        self.pic("a ünï.png", "blue", folder=self.out)
        before = self.snapshot(self.dir)
        j = self.do(mover.move_to, [self.id["a"], self.id["b"], self.id["b"]], str(self.out))
        self.assertEqual((j.done, j.errors, j.result), (2, 0, "2 files moved"))
        self.assertEqual(sorted(os.listdir(self.out)), ["a ünï (2).png", "a ünï.png", "b ünï.png"])
        self.assertEqual(os.listdir(self.src), ["c ünï.png"])
        self.assertIn("1 already in place", self.do(mover.move_to, [self.id["b"]], str(self.out)).result)
        with self.assertRaises(ValueError):
            self.do(mover.move_to, [self.id["c"]], "nowhere")
        self.do(mover.undo, self.rows("SELECT id FROM batches WHERE status='applied'")[0][0])
        self.assertEqual(self.snapshot(self.dir), before)

    def test_favorites_survive_rescans_and_moves(self):
        server.favorite({"ids": [self.id["a"], self.id["b"]], "on": True})
        server.favorite({"ids": [self.id["b"]], "on": False})
        q = {"conditions": [{"field": "favorite", "op": "is", "value": "yes"}]}
        self.assertEqual([f["id"] for f in server.files(q)["files"]], [self.id["a"]])
        self.pic("a ünï.png", "blue")                        # edited, so the scan reads it again
        self.do(scanner.scan, str(self.src))
        self.do(mover.move_to, [self.id["a"]], str(self.out))
        self.assertEqual([f["id"] for f in server.files(q)["files"]], [self.id["a"]])

    def test_delete_waits_for_moves(self):
        busy = server.Job("Moving files")
        with mock.patch.object(server, "job", busy), mock.patch.object(dupes, "recycle") as r:
            with self.assertRaises(ValueError):
                server.delete_now({"id": self.id["a"]})
            r.assert_not_called()

    def test_file_in_use_is_kept_and_explained(self):
        with open(self.src / "a ünï.png", "rb"):
            with self.assertRaisesRegex(ValueError, "another program is using"):
                server.delete_now({"id": self.id["a"]})
        self.assertTrue((self.src / "a ünï.png").exists())
        self.assertEqual(server.files({})["total"], 3)


class Browsing(Base):
    def test_saved_searches(self):
        cats = [{"field": "tag", "op": "is", "value": "cat"}]
        server.save_search({"name": "Zebra", "conditions": cats, "sort": "random"})
        server.save_search({"name": "cats", "conditions": cats, "sort": "bogus"})
        self.assertEqual([(s["name"], s["sort"]) for s in server.searches()], [("cats", "newest"), ("Zebra", "random")])
        server.save_search({"name": "CATS", "conditions": cats * 2})
        self.assertEqual([(s["name"], len(s["conditions"])) for s in server.searches()], [("CATS", 2), ("Zebra", 1)])
        for bad in ({"name": " ", "conditions": cats}, {"name": "x", "conditions": [{"field": "nope", "op": "is", "value": "1"}]}):
            with self.assertRaises(ValueError):
                server.save_search(bad)
        server.save_search({"name": "cats"})
        self.assertEqual([s["name"] for s in server.searches()], ["Zebra"])

    def test_daily_backup(self):
        self.pic("a.png")
        self.do(scanner.scan, str(self.src))                 # still in the write-ahead log
        folder = TMP / "data" / "backups"
        folder.mkdir()
        for d in ("2020-01-01", "2020-01-02", "2020-01-03"):
            (folder / f"library-{d}.db").write_bytes(b"old")
        (folder / "my own copy.db").write_bytes(b"mine")
        made = backup.daily()
        con = sqlite3.connect(made)
        self.assertEqual(con.execute("SELECT name FROM files").fetchall(), [("a.png",)])
        con.close()
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["library-2020-01-02.db", "library-2020-01-03.db", made.name, "my own copy.db"])
        self.assertIsNone(backup.daily())

    def test_failed_backup_keeps_the_old_ones(self):
        db.close()
        folder = TMP / "data" / "backups"
        folder.mkdir()
        (folder / "library-2020-01-01.db").write_bytes(b"old")
        for f in (TMP / "data").glob("library.db*"):
            f.unlink()
        (TMP / "data" / "library.db").write_bytes(b"this is not a database" * 100)
        with self.assertRaises(sqlite3.Error):
            backup.daily()
        self.assertEqual([p.name for p in folder.iterdir()], ["library-2020-01-01.db"])
        (TMP / "data" / "library.db").unlink()

    def test_random_order_covers_everything_once(self):
        with db.connect() as con:
            con.executemany("INSERT INTO files(id,path,name) VALUES(?,?,'x')", [(i, str(i)) for i in range(1, 501)])
        def order(seed):
            return [f["id"] for o in range(0, 600, 120) for f in server.files({"sort": "random", "seed": seed, "offset": o})["files"]]
        a, b = order(1), order(987654321)
        self.assertEqual((sorted(a), sorted(b)), (list(range(1, 501)),) * 2)
        self.assertEqual(a, order(1))
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, sorted(a))


class Search(Base):
    def setUp(self):
        super().setUp()
        rng = random.Random(4)
        self.files = [{"id": i, "tags": {t for t in ("cat", "dog", "miku_(vocaloid)", "re:zero") if rng.random() < .4},
                       "width": rng.choice([None, 500, 1920, 4000]), "year": rng.choice([2019, 2023]),
                       "kind": rng.choice(["image", "video"])} for i in range(1, 121)]
        with db.connect() as con:
            con.executemany("INSERT INTO tags(name) VALUES(?)", [("cat",), ("dog",), ("miku_(vocaloid)",), ("re:zero",)])
            for f in self.files:
                con.execute("INSERT INTO files(id,path,name,kind,width,taken) VALUES(?,?,?,?,?,?)",
                            (f["id"], f"C:/x/{f['id']}.png", f"{f['id']}.png", f["kind"], f["width"], f"{f['year']}-05-01"))
                con.executemany("INSERT INTO file_tags SELECT ?,id,0.9 FROM tags WHERE name=?", [(f["id"], t) for t in f["tags"]])

    def found(self, text):
        sql, args = query.compile(text)
        return {r[0] for r in db.connect().execute(f"SELECT f.id FROM files f WHERE {sql}", args)}

    def matching(self, test):
        return {f["id"] for f in self.files if test(f)}

    def test_operators_and_precedence(self):
        for text, test in {
            "cat dog": lambda f: {"cat", "dog"} <= f["tags"],
            "cat or dog type:video": lambda f: "cat" in f["tags"] or ("dog" in f["tags"] and f["kind"] == "video"),
            "(cat OR dog) AND type=video": lambda f: f["tags"] & {"cat", "dog"} and f["kind"] == "video",
            "-(cat or dog)": lambda f: not f["tags"] & {"cat", "dog"},
            "not not cat": lambda f: "cat" in f["tags"],
            "(miku_(vocaloid))": lambda f: "miku_(vocaloid)" in f["tags"],
            '"Miku (vocaloid)" re:zero': lambda f: {"miku_(vocaloid)", "re:zero"} <= f["tags"],
            "width>1920": lambda f: (f["width"] or 0) > 1920,
            "width<1920": lambda f: f["width"] == 500,
            "-width>=1920": lambda f: f["width"] in (None, 500),
            "year!=2023 name:1": lambda f: f["year"] != 2023 and "1" in str(f["id"]),
            "type:video,image": lambda f: True,
        }.items():
            with self.subTest(text):
                self.assertEqual(self.found(text), self.matching(test))

    def test_random_searches_agree_with_plain_python(self):
        """Build random expressions next to an equivalent Python test, and compare what each one finds."""
        rng = random.Random(11)
        leaves = [("cat", lambda f: "cat" in f["tags"]), ("dog", lambda f: "dog" in f["tags"]),
                  ("miku_(vocaloid)", lambda f: "miku_(vocaloid)" in f["tags"]), ("type:video", lambda f: f["kind"] == "video"),
                  ("width>=1920", lambda f: (f["width"] or 0) >= 1920), ("year:2019", lambda f: f["year"] == 2019)]

        def build(depth):
            pick = rng.randrange(4) if depth else 3
            if pick == 3:
                return rng.choice(leaves)
            (a, x), (b, y) = build(depth - 1), build(depth - 1)
            if pick == 0:
                return rng.choice(["-({})", "not ({})"]).format(a), lambda f: not x(f)
            if pick == 1:
                return f"({a} or {b})", lambda f: x(f) or y(f)
            return rng.choice(["({} {})", "({} and {})"]).format(a, b), lambda f: x(f) and y(f)
        for _ in range(300):
            text, test = build(4)
            self.assertEqual(self.found(text), self.matching(test), text)

    def test_mistakes_are_explained(self):
        for text, message in {"(cat": "The ( at character 1", "cat)": "Unexpected ) at character 4", '"cat': "quote at character 1", "cat or": "at the end",
                              "": "at the end", "()": "at character 2", "widht>5": "Unknown field: widht", "width>big": "needs a number",
                              "year:": "needs a value", "cat " * 300: "too long", "(" * 199: "missing"}.items():
            with self.subTest(text[:20]), self.assertRaises(ValueError) as e:
                query.compile(text)
            self.assertIn(message, str(e.exception))
        self.assertEqual(self.found('''"x'); DROP TABLE files; --"'''), set())
        self.assertEqual(len(self.rows()), 120)

    def test_works_as_a_filter_everywhere(self):
        cond = [{"field": "query", "op": "is", "value": "cat or dog"}]
        want = self.matching(lambda f: f["tags"] & {"cat", "dog"})
        self.assertEqual({f["id"] for f in server.files({"conditions": cond})["files"]}, want)
        self.assertEqual(dict(server.tag_counts({"conditions": cond}))["cat"], len(self.matching(lambda f: "cat" in f["tags"])))
        self.assertEqual(server.save_search({"name": "pets", "conditions": cond})[0]["conditions"], cond)

    def embed(self, vectors):
        with db.connect() as con:
            con.executemany("UPDATE files SET tagged=1,embedding=? WHERE id=?",
                            [((v / np.linalg.norm(v)).astype(np.float16).tobytes(), i) for i, v in vectors.items()])
        similar.reset()

    def test_similar_files_nearest_first(self):
        rng = np.random.default_rng(1)
        v = {f["id"]: rng.normal(size=32) for f in self.files if f["id"] != 50}      # 50 was never tagged
        self.embed(v)
        unit = {i: x / np.linalg.norm(x) for i, x in v.items()}
        want = sorted((i for i in v if i != 7), key=lambda i: -unit[i] @ unit[7])
        r = server.files({"similar": 7})
        self.assertEqual((r["total"], [f["id"] for f in r["files"]][:20]), (118, want[:20]))
        self.assertAlmostEqual(r["files"][0]["score"], float(unit[want[0]] @ unit[7]), places=2)
        cats = self.matching(lambda f: "cat" in f["tags"])
        r = server.files({"similar": 7, "conditions": [{"field": "tag", "op": "is", "value": "cat"}]})
        self.assertEqual([f["id"] for f in r["files"]], [i for i in want if i in cats])
        self.assertEqual(server.files({"similar": 7, "offset": 500})["files"], [])
        with self.assertRaisesRegex(ValueError, "has not looked"):
            server.files({"similar": 50})
        v[want[-1]] = v[7]                                    # retagged: the furthest is now identical
        self.embed(v)
        self.assertEqual(server.files({"similar": 7})["files"][0]["id"], want[-1])


class Web(Base):
    def setUp(self):
        super().setUp()
        self.srv = server.Server(("127.0.0.1", 0), server.Handler)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def req(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request(method, path, json.dumps(body or {}) if method == "POST" else None, headers)
        r = c.getresponse(); data = r.read(); c.close()
        return r, data

    def test_other_sites_are_refused(self):
        self.assertEqual(self.req("POST", "/api/stats")[0].status, 403)
        self.assertEqual(self.req("POST", "/api/stats", **{"X-Token": server.TOKEN, "Host": "evil.example"})[0].status, 403)
        self.assertEqual(self.req("GET", "/", Host="evil.example")[0].status, 403)

    def test_api_and_ranges(self):
        p = self.pic("a.png")
        self.do(scanner.scan, str(self.src))
        i = self.rows()[0]["id"]
        r, d = self.req("POST", "/api/files", {"conditions": [{"field": "kind", "op": "is", "value": "image"}]}, **{"X-Token": server.TOKEN})
        self.assertEqual((r.status, json.loads(d)["total"]), (200, 1))
        self.assertEqual(self.req("GET", f"/thumb/{i}")[1][:2], b"\xff\xd8")
        tag = self.req("GET", f"/thumb/{i}")[0].headers["ETag"]
        self.assertEqual(self.req("GET", f"/thumb/{i}", **{"If-None-Match": tag})[0].status, 304)
        with db.connect() as con:
            con.execute("UPDATE files SET mtime_ns=mtime_ns+1")
        self.assertEqual(self.req("GET", f"/thumb/{i}", **{"If-None-Match": tag})[0].status, 200)
        r, d = self.req("GET", f"/media/{i}", Range="bytes=2-5")
        self.assertEqual((r.status, d), (206, p.read_bytes()[2:6]))
        self.assertEqual(self.req("GET", f"/media/{i}", **{"Sec-Fetch-Site": "cross-site"})[0].status, 404)
        self.assertEqual(self.req("GET", "/media/999")[0].status, 404)


if __name__ == "__main__":
    unittest.main()
