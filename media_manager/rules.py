"""Conditions, sorting rules and destination folders."""
import json, re
from . import db

DEFAULT_RULES = [
    {"name": "Memes (taught)", "folder": "Memes/{year}",
     "conditions": [{"field": "category", "op": "is", "value": "memes"}]},
    {"name": "Videos", "folder": "Videos/{rating}/{year}",
     "conditions": [{"field": "kind", "op": "is", "value": "video"}, {"field": "tagged", "op": "is", "value": "yes"}]},
    {"name": "Memes", "folder": "Memes/{year}",
     "conditions": [{"field": "tag", "op": "is",
                     "value": "meme, fake_screenshot, fake_phone_screenshot, text_focus, wall_of_text"},
                    {"field": "category", "op": "is not", "value": "art"}]},
    {"name": "Realistic", "folder": "Realistic/{rating}/{year}",
     "conditions": [{"field": "tag", "op": "is", "value": "realistic, photorealistic"}]},
    {"name": "Mature art", "folder": "Art Mature/{character}/{year}",
     "conditions": [{"field": "rating", "op": "is", "value": "explicit, questionable"}]},
    {"name": "Art", "folder": "Art/{character}/{year}",
     "conditions": [{"field": "tag", "op": "is", 
                     "value": "solo, no_humans, scenery, long_hair, short_hair, looking_at_viewer, smile, open_mouth, monochrome, "
                              "simple_background, white_background, multiple_boys, holding, hat, comic"}]},
]
TEXT = {"kind": "f.kind", "source": "f.source", "rating": "COALESCE(f.rating,'none')", "ext": "f.ext",
        "category": "COALESCE(f.category,'none')", "character": "COALESCE(f.character,'none')",
        "name": "f.name", "folder": "f.folder", "camera": "COALESCE(f.camera,'none')",
        "date_source": "f.date_source",
        "favorite": "CASE f.favorite WHEN 1 THEN 'yes' ELSE 'no' END",
        "tagged": "CASE f.tagged WHEN 1 THEN 'yes' ELSE 'no' END",
        "orientation": "CASE WHEN f.width IS NULL THEN 'unknown' WHEN f.width>f.height*1.05 THEN 'landscape' "
                       "WHEN f.height>f.width*1.05 THEN 'portrait' ELSE 'square' END"}
NUMBER = {"year": "CAST(substr(f.taken,1,4) AS INTEGER)", "width": "f.width", "height": "f.height",
          "duration": "f.duration", "size_mb": "f.size/1048576.0"}
OPS = {"is", "is not", "contains", "at least", "at most"}
TOKENS = {"year", "month", "day", "source", "kind", "ext", "rating", "category", "character", "orientation", "camera"}


def compile_conditions(conditions):
    """Turn conditions (all must hold) into a parameterised SQL expression."""
    sql, args = ["f.missing=0"], []
    for c in conditions:
        part, values = compile_one(c)
        sql.append(part)
        args += values
    return " AND ".join(sql), args


def compile_one(c):
    field, op, raw = c.get("field"), c.get("op"), str(c.get("value", "")).strip()
    if op not in OPS:
        raise ValueError(f"Unknown comparison: {op}")
    if field == "query":
        from . import query              # it builds on this module
        return query.compile(raw)
    vals = [v.strip().lower() for v in raw.split(",") if v.strip()]
    if not vals:
        raise ValueError(f"'{field}' needs a value")
    marks = ",".join("?" * len(vals))
    if field == "tag":
        vals = [v.replace(" ", "_") for v in vals]
        if op in ("at least", "at most"):
            raise ValueError(f"'{op}' does not work with tags")
        test = f"t.name IN ({marks})" if op != "contains" else "(" + " OR ".join(["instr(t.name,?)>0"] * len(vals)) + ")"
        return ("NOT " if op == "is not" else "") + ("EXISTS(SELECT 1 FROM file_tags ft JOIN tags t ON t.id=ft.tag_id "
                                                     f"WHERE ft.file_id=f.id AND {test})"), vals
    if field in NUMBER:
        try:
            vals = [float(v) for v in vals]
        except ValueError:
            raise ValueError(f"'{field}' needs a number")
        if op == "contains":
            raise ValueError(f"'contains' does not work with {field}")
        if op in ("at least", "at most"):
            return f"{NUMBER[field]}{'>=' if op == 'at least' else '<='}?", vals[:1]
        return f"{NUMBER[field]} {'NOT IN' if op == 'is not' else 'IN'} ({marks})", vals
    if field in TEXT:
        e = f"lower({TEXT[field]})"
        if op in ("at least", "at most"):
            raise ValueError(f"'{op}' does not work with {field}")
        if op == "contains":
            return "(" + " OR ".join([f"instr({e},?)>0"] * len(vals)) + ")", vals
        return f"{e} {'NOT IN' if op == 'is not' else 'IN'} ({marks})", vals
    raise ValueError(f"Unknown field: {field}")


_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.I)


def clean(part):
    """Make one folder name safe for Windows."""
    part = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", part).strip(" .")[:80].strip(" .")
    return "_" + part if _RESERVED.fullmatch(part) else part


def folder_for(template, row):
    taken = row["taken"] or ""
    w, h = row["width"], row["height"]
    values = {"year": taken[:4], "month": taken[:7], "day": taken[:10], "source": row["source"], "kind": row["kind"],
              "ext": row["ext"], "rating": row["rating"], "category": row["category"], "camera": row["camera"],
              "character": (row["character"] or "").replace("_", " "),
              "orientation": "" if not w or not h else "landscape" if w > h * 1.05 else "portrait" if h > w * 1.05 else "square"}
    parts = []
    for piece in re.split(r"[\\/]+", template):
        # Values are cleaned after substitution, so a tag containing "/" cannot add folders.
        piece = re.sub(r"\{(\w+)\}", lambda m: values.get(m[1]) or "Unknown", piece)
        piece = clean(piece)
        if piece:
            parts.append(piece)
    return parts


def validate(rules):
    for r in rules:
        if not str(r.get("name", "")).strip():
            raise ValueError("Every rule needs a name")
        if not r.get("conditions"):
            raise ValueError(f"Rule '{r['name']}' needs at least one condition")
        compile_conditions(r["conditions"])
        bad = set(re.findall(r"\{(\w+)\}", r.get("folder", ""))) - TOKENS
        if bad:
            raise ValueError(f"Rule '{r['name']}' uses unknown placeholder {{{bad.pop()}}}")
        if not [p for p in re.split(r"[\\/]+", r.get("folder", "")) if clean(p)]:
            raise ValueError(f"Rule '{r['name']}' needs a folder")


def load():
    row = db.connect().execute("SELECT value FROM settings WHERE key='rules'").fetchone()
    return json.loads(row[0]) if row else DEFAULT_RULES


def save(rules):
    validate(rules)
    with db.write_lock, db.connect() as con:
        con.execute("INSERT OR REPLACE INTO settings VALUES('rules',?)", (json.dumps(rules),))


def assign(rules):
    """First matching rule wins. Yields (rule, row)."""
    con, taken = db.connect(), set()
    for r in rules:
        where, args = compile_conditions(r["conditions"])
        for row in con.execute(f"SELECT f.* FROM files f WHERE {where} AND f.error IS NULL ORDER BY f.id", args):
            if row["id"] not in taken:
                taken.add(row["id"])
                yield r, row
