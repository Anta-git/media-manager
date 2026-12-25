"""The Library's search language, for example: (cat or dog) -type:video width>=1920

    either  = both ("or" both)*
    both    = negated (["and"] negated)*
    negated = ("-" | "not") negated | "(" either ")" | term
    term    = tag | field operator value

A recursive descent parser turns the text into one SQL expression. Everything
the user typed is passed as a parameter, never as SQL.
"""
import re
from . import rules

ALIASES = {"type": "kind", "fav": "favorite", "size": "size_mb", "length": "duration", "file": "name", "extension": "ext"}
FIELDS = {*rules.TEXT, *rules.NUMBER, "tag"}
PARTIAL = {"name", "folder", "camera"}          # name:cat means the name contains "cat"
OPERATORS = {":": "is", "=": "is", "!=": "is not", ">=": "at least", "<=": "at most", "~": "contains"}
MAX_TOKENS = 200
_TERM = re.compile(r"([a-z_]+)(>=|<=|!=|[:=<>~])(.*)", re.I | re.S)


def tokenize(text):
    """Yield (kind, value, position). Kinds: ( ) - and or not word quoted."""
    i, out = 0, []
    while i < len(text):
        c, start = text[i], i
        if c.isspace():
            i += 1
            continue
        if c in "()":
            out.append((c, c, start))
            i += 1
        elif c == "-" and i + 1 < len(text) and not text[i + 1].isspace():
            out.append(("-", c, start))
            i += 1
        else:
            word, depth, quoted = "", 0, c == '"'
            while i < len(text) and not text[i].isspace():
                if text[i] == '"':
                    end = text.find('"', i + 1)
                    if end < 0:
                        raise ValueError(f"The quote at character {i + 1} is never closed")
                    word += text[i + 1:end]
                    i = end + 1
                    continue
                # Many tags contain brackets, as in miku_(vocaloid): those belong to the word.
                if text[i] == ")" and not depth:
                    break
                depth += (text[i] == "(") - (text[i] == ")")
                word += text[i]
                i += 1
            low = word.lower()
            out.append(("quoted" if quoted else low if low in ("and", "or", "not") else "word", word, start))
        if len(out) > MAX_TOKENS:
            raise ValueError("That search is too long")
    return out


class Parser:
    def __init__(self, text):
        self.tokens, self.at = tokenize(text), 0

    def peek(self):
        return self.tokens[self.at][0] if self.at < len(self.tokens) else None

    def next(self):
        self.at += 1
        return self.tokens[self.at - 1]

    def parse(self):
        result = self.either()
        if self.peek():
            raise ValueError(f"Unexpected ) at character {self.tokens[self.at][2] + 1}")
        return result

    def either(self):
        parts = [self.both()]
        while self.peek() == "or":
            self.next()
            parts.append(self.both())
        return join(" OR ", parts)

    def both(self):
        parts = [self.negated()]
        while self.peek() not in (None, "or", ")"):
            if self.peek() == "and":
                self.next()
            parts.append(self.negated())
        return join(" AND ", parts)

    def negated(self):
        flip = False
        while self.peek() in ("-", "not"):
            self.next()
            flip = not flip
        sql, args = self.group() if self.peek() == "(" else self.term()
        # A missing value is NULL, which NOT would leave NULL. "Not a wide one" should include unknown widths.
        return (f"NOT COALESCE({sql},0)", args) if flip else (sql, args)

    def group(self):
        start = self.next()[2]
        result = self.either()
        if self.peek() != ")":
            raise ValueError(f"The ( at character {start + 1} is never closed")
        self.next()
        return result

    def term(self):
        if self.peek() not in ("word", "quoted"):
            where = f"at character {self.tokens[self.at][2] + 1}" if self.peek() else "at the end"
            raise ValueError(f"Something is missing {where}. Expected a tag or a field such as year:2023")
        kind, word, start = self.next()
        m = _TERM.fullmatch(word) if kind == "word" else None
        field = m and ALIASES.get(m[1].lower(), m[1].lower())
        if m and field not in FIELDS and m[2] != ":":           # with ":" it may be a tag, such as re:zero
            raise ValueError(f"Unknown field: {m[1]}. Try width, height, size, length, year, type, source or rating")
        if not m or field not in FIELDS:
            return rules.compile_one({"field": "tag", "op": "is", "value": word})
        if m[2] in "<>":
            sql, args = rules.compile_one({"field": field, "op": "at least" if m[2] == "<" else "at most", "value": m[3]})
            return f"(NOT {sql})", args
        op = "contains" if m[2] == ":" and field in PARTIAL else OPERATORS[m[2]]
        return rules.compile_one({"field": field, "op": op, "value": m[3]})


def join(word, parts):
    if len(parts) == 1:
        return parts[0]
    return "(" + word.join(p[0] for p in parts) + ")", [a for p in parts for a in p[1]]


def compile(text):
    return Parser(text).parse()
