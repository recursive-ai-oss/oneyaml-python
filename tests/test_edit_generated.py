"""Generated streams and edits: every accepted edit is read back, the target holds what was
written and everything else is what it was.

The generator keeps its own tree of each stream, so what a document means after an edit is
worked out from that tree and never from the library. Streams have block and flow collections,
block scalars, anchors, aliases, local tags, and indented comments before ``---``."""

import random

import pytest

import oneyaml
from oneyaml import (
    Block,
    DoubleQuoted,
    Flow,
    Folded,
    Literal,
    Plain,
    SingleQuoted,
    Tagged,
    YAMLError,
)


class Node:
    """``value`` is a str or int, a list of nodes, or a list of ``[key, node]``; an alias holds
    the node it names, so it follows an edit of that node."""

    def __init__(self, kind, value, anchor=None, tag=None):
        self.kind, self.value, self.anchor, self.tag = kind, value, anchor, tag
        self.keep = False  # written as a keep block scalar
        self.bare = False  # a flow pair with no braces: "[? ]"


def data(node):
    """What the node means, mappings as lists of pairs so that their order counts."""
    if node.kind == "alias":
        return data(node.value)
    if node.kind == "map":
        out = ("map", [(k, data(v)) for k, v in node.value])
    elif node.kind == "seq":
        out = ("seq", [data(v) for v in node.value])
    else:
        out = node.value
    return (node.tag, out) if node.tag else out


def read(value):
    """A loaded value in the form ``data`` gives."""
    if isinstance(value, Tagged):
        return (value.tag, read(value.value))
    if isinstance(value, dict):
        return ("map", [(k, read(v)) for k, v in value.items()])
    if isinstance(value, list):
        return ("seq", [read(v) for v in value])
    return value


def built(value):
    """The node a written value becomes."""
    value = getattr(value, "value", value) if type(value).__module__ == "oneyaml._styles" else value
    if isinstance(value, dict):
        return Node("map", [[k, built(v)] for k, v in value.items()])
    if isinstance(value, list):
        return Node("seq", [built(v) for v in value])
    return Node("scalar", value)


def plain(value):
    node = built(value)
    if node.kind == "map":
        return {k: plain(v) for k, v in value_of(value).items()}
    if node.kind == "seq":
        return [plain(v) for v in value_of(value)]
    return node.value


def value_of(value):
    return value.value if type(value).__module__ == "oneyaml._styles" else value


# ---- the generator -----------------------------------------------------------------------------

BLOCKS = [("|", "x\ny\n"), ("|-", "x\ny"), ("|+", "x\ny\n\n"), (">", "x y\n"), (">-", "x y")]


class Writer:
    def __init__(self, rng):
        self.rng = rng
        self.names = 0
        self.anchored = []  # complete nodes an alias may name
        self.ends_block = 0  # the content indentation of a block scalar the lines end in

    def key(self):
        self.names += 1
        return f"k{self.names}"

    def node(self, depth, flow):
        rng = self.rng
        if self.anchored and rng.random() < 0.08:
            return Node("alias", rng.choice(self.anchored))
        kinds = ["scalar"] * 4 + (["map", "seq"] if depth < 3 else [])
        kind = "map" if depth == 0 else rng.choice(kinds)
        if kind == "map":
            node = Node(kind, [[self.key(), self.node(depth + 1, flow)] for _ in self.size()])
        elif kind == "seq":
            node = Node(kind, [self.node(depth + 1, flow) for _ in self.size()])
        else:
            node = Node(kind, rng.choice(["v", "w w", "a: b", "12", 7, "two\nlines\n"]))
        if depth:
            pick = rng.random()
            if pick < 0.08:
                self.names += 1
                node.anchor = f"a{self.names}"
                self.anchored.append(node)
            elif pick < 0.14 and not isinstance(node.value, int):
                node.tag = "!t"
        return node

    def size(self):
        return range(self.rng.randint(1, 3))

    def flow(self, node):
        props = "".join(p + " " for p in (node.anchor and "&" + node.anchor, node.tag) if p)
        if node.kind == "alias":
            return "*" + node.value.anchor
        if node.bare:
            return "? "
        if node.kind == "map":
            # An explicit key with nothing after its "?": an edit must not write against it.
            if self.rng.random() < 0.15 and all(k is not None for k, _ in node.value):
                at = self.rng.choice([len(node.value), self.rng.randint(0, len(node.value))])
                node.value.insert(at, [None, Node("scalar", None)])
            entries = ("? " if k is None else f"{k}: {self.flow(v)}" for k, v in node.value)
            return props + "{" + ", ".join(entries) + "}"
        if node.kind == "seq":
            if self.rng.random() < 0.1:
                pair = Node("map", [[None, Node("scalar", None)]])
                pair.bare = True
                node.value.append(pair)
            return props + "[" + ", ".join(self.flow(v) for v in node.value) + "]"
        return props + self.scalar(node.value)

    def scalar(self, value):
        if isinstance(value, int):
            return str(value)
        if value == "12" or "\n" in value or ": " in value:
            return '"' + value.replace("\n", "\\n") + '"'
        return value

    def block(self, node, indent, out):
        """The lines of a block collection."""
        pad = " " * indent
        for key, child in node.value if node.kind == "map" else [(None, v) for v in node.value]:
            if self.rng.random() < 0.08:
                out.append(f"{pad}# above")
            lead = f"{pad}-" if key is None else f"{pad}{key}:"
            self.ends_block = 0
            if child.kind in ("map", "seq") and self.rng.random() < 0.75:
                props = "".join(
                    " " + p for p in (child.anchor and "&" + child.anchor, child.tag) if p
                )
                out.append(lead + props)
                self.block(child, indent + 2, out)
            elif child.kind == "scalar" and self.rng.random() < 0.2:
                header, text = self.rng.choice(BLOCKS)
                child.value = text
                child.keep = header == "|+"
                props = "".join(
                    " " + p for p in (child.anchor and "&" + child.anchor, child.tag) if p
                )
                out.append(f"{lead}{props} {header}")
                body = text.rstrip("\n").replace("x y", "x\ny" if header[0] == ">" else "x y")
                if header[0] == ">":
                    body = "x\ny"  # folded: the two lines read as one, joined by a space
                out.extend(f"{pad}  {line}" for line in body.split("\n"))
                if header == "|+":
                    out.append("")
                self.ends_block = indent + 2
            else:
                comment = "  # c" if self.rng.random() < 0.1 else ""
                out.append(f"{lead} {self.flow(child)}{comment}")


def stream(rng):
    """``(text, roots)``: one to three documents."""
    writer = Writer(rng)
    text, roots = "", []
    count = rng.choice([1, 2, 2, 3])
    for i in range(count):
        writer.anchored = []
        root = writer.node(0, False)
        lines: list[str] = []
        writer.block(root, 0, lines)
        if i:
            text += "---\n"
        text += "\n".join(lines) + "\n"
        if i + 1 < count and rng.random() < 0.8:
            if rng.random() < 0.3 and not writer.ends_block:
                text += "\n"
            # (indented as deep as a block scalar before it, the line would be its content)
            indents = [n for n in (1, 2, 2, 4, 6) if n < (writer.ends_block or 9)]
            text += " " * rng.choice(indents) + "# before the marker\n"
        roots.append(root)
    return text, roots


# ---- edits -------------------------------------------------------------------------------------

NEW = [
    "n",
    3,
    "a\nb\n",
    "a\nb",
    "",
    Literal("l\nm\n"),
    Literal("one"),
    Folded("f g\n"),
    Folded(" x\ny\n"),
    SingleQuoted("s"),
    DoubleQuoted("d"),
    Plain("p"),
    Flow([1, "a\nb\n"]),
    Block({"q": "a\nb\n"}),
    {"q": "r", "s": "a\nb\n"},
    ["a\nb\n"],
    [],
    {},
]


def places(node, path=()):
    """``(path, node)`` for every node reached without going through an alias."""
    yield path, node
    if node.kind == "map":
        for k, v in node.value:
            yield from places(v, (*path, k))
    elif node.kind == "seq":
        for i, v in enumerate(node.value):
            yield from places(v, (*path, i))


def ends_keep(node):
    """Whether a collection's last line is that of a keep block scalar."""
    if node.kind not in ("map", "seq") or not node.value:
        return False
    while node.kind in ("map", "seq") and node.value:
        node = node.value[-1] if node.kind == "seq" else node.value[-1][1]
    return node.keep


def assign(old, value):
    """``old`` takes the written ``value`` in place: its anchor stays, and so does a local tag
    of a scalar that a string replaces."""
    new = built(value)
    if not (old.kind == "scalar" and new.kind == "scalar" and isinstance(new.value, str)):
        old.tag = None
    old.kind, old.value = new.kind, new.value


def pointer(path):
    return "".join(f"/{step}" for step in path)


def edit(rng, doc, roots):
    """Choose an edit; returns ``(description, run, note)``: ``run`` makes it in the document
    and ``note`` in the tree."""
    d = rng.randrange(len(roots))
    nodes = list(places(roots[d]))
    collections = [(p, n) for p, n in nodes if n.kind in ("map", "seq")]
    value = rng.choice(NEW)

    def view(path):
        node = doc.documents[d]
        for step in path:
            node = node[step]
        return node

    kind = rng.choice(["set", "set", "add", "add", "insert", "delete", "patch", "merge"])
    path, node = rng.choice(nodes[1:] if kind in ("set", "delete") else collections)
    # A collection that ends in a keep block scalar owns the blank lines behind it: what takes
    # its place has to end its own last line. Too rare a meeting to leave to chance.
    keeps = [(p, n) for p, n in nodes[1:] if ends_keep(n)]
    if keeps and rng.random() < 0.5:
        kind = "set"
        path, node = rng.choice(keeps)
        value = rng.choice(["a\nb\n", "a\nb"])
    if kind == "set":
        parent = dict(nodes)[path[:-1]]
        old = parent.value[path[-1]] if parent.kind == "seq" else dict(parent.value)[path[-1]]

        def note():
            if old.kind == "alias":  # the alias itself is replaced
                new = built(value)
                old.kind, old.value = new.kind, new.value
            else:
                assign(old, value)

        return (kind, d, path, value), lambda: view(path[:-1]).__setitem__(path[-1], value), note
    if kind == "delete":
        parent = dict(nodes)[path[:-1]]

        def note():
            if parent.kind == "seq":
                del parent.value[path[-1]]
            else:
                parent.value[:] = [pair for pair in parent.value if pair[0] != path[-1]]

        return (kind, d, path), lambda: view(path[:-1]).__delitem__(path[-1]), note
    if kind == "add":
        if node.kind == "seq":
            run = lambda: view(path).append(value)  # noqa: E731
            return (kind, d, path, value), run, lambda: node.value.append(built(value))
        run = lambda: view(path).__setitem__("new", value)  # noqa: E731
        return (kind, d, path, value), run, lambda: node.value.append(["new", built(value)])
    if kind == "insert":
        at = rng.randint(0, len(node.value))
        if node.kind == "seq":
            run = lambda: view(path).insert(at, value)  # noqa: E731
            return (kind, d, path, at, value), run, lambda: node.value.insert(at, built(value))
        run = lambda: view(path).insert(at, "new", value)  # noqa: E731
        return (kind, d, path, at, value), run, lambda: node.value.insert(at, ["new", built(value)])
    if kind == "merge":
        patch = {"new": plain(value)}
        if node.kind != "map" or path:
            path, node = (), roots[d]

        def note():
            node.value.append(["new", built(plain(value))])

        run = lambda: doc.documents[d].merge_patch(patch)  # noqa: E731
        return (kind, d, patch), run, note
    # A patch: add, copy or move one node to the end of a collection.
    op = rng.choice(["add", "copy", "move"])
    target = f"{pointer(path)}/{'-' if node.kind == 'seq' else 'new'}"

    def append(child):
        node.value.append(child if node.kind == "seq" else ["new", child])

    def append_after_removal(child):
        """The path of a move is read once the source is gone (RFC 6902 section 4.4): an item
        removed before it shifts which node it names."""
        to = roots[d]
        for step in path:
            to = to.value if to.kind == "alias" else to
            to = to.value[step] if to.kind == "seq" else dict(to.value)[step]
        if to.kind == "seq":
            to.value.append(child)
            return
        name = "-" if node.kind == "seq" else "new"
        to.value[:] = [pair for pair in to.value if pair[0] != name] + [[name, child]]

    if op == "add":
        ops = [{"op": "add", "path": target, "value": plain(value)}]

        def note():
            append(built(plain(value)))

    else:
        source, moved = rng.choice(nodes[1:])
        if path[: len(source)] == source or any(
            n.kind == "alias" or n.anchor for _, n in places(moved)
        ):
            return None
        ops = [{"op": op, "from": pointer(source), "path": target}]
        parent = dict(nodes)[source[:-1]]
        if op == "move" and parent is node:
            return None

        def note():
            if op == "move":
                if parent.kind == "seq":
                    del parent.value[source[-1]]
                else:
                    parent.value[:] = [p for p in parent.value if p[0] != source[-1]]
                append_after_removal(copied(moved))
            else:
                append(copied(moved))

    return (op, d, ops), lambda: doc.documents[d].patch(ops), note


def copied(node):
    if node.kind == "map":
        return Node("map", [[k, copied(v)] for k, v in node.value], tag=node.tag)
    if node.kind == "seq":
        return Node("seq", [copied(v) for v in node.value], tag=node.tag)
    return Node(node.kind, node.value, tag=node.tag)


def meaning(text):
    return [read(v) for v in oneyaml.loads_all(text)]


def unterminated(rng, text, roots):
    """The stream without its final line break. Where the last document is a block mapping or
    sequence, it mostly gets one more entry first, a block scalar, so that one ends the text. A
    block scalar the text ends in has no break at the end of its value. The entry may be that
    scalar as a key, whose empty value follows it; and a comment may be the last line instead,
    which leaves every value its breaks."""
    root = roots[-1]
    if rng.random() < 0.15:
        return text + "# last", roots
    last = text.rsplit("---\n", 1)[-1].rstrip("\n").split("\n")
    top = [line for line in last if line and line[0] not in " #"]
    block_style = root.kind in ("map", "seq") and top and top[-1][0] not in "[{&!"
    if block_style and rng.random() < 0.7:
        header = rng.choice(["|", "|+", ">"])
        entry = Node("scalar", "x y" if header == ">" else "x\ny")
        key = rng.random() < 0.3
        if key:  # the scalar is a key, and its value is written as nothing
            name, entry = entry.value, Node("scalar", None)
        if root.kind == "seq":
            text += f"- ? {header}\n    x\n    y" if key else f"- {header}\n  x\n  y"
            root.value.append(Node("map", [[name, entry]]) if key else entry)
        elif key:
            text += f"? {header}\n  x\n  y"
            root.value.append([name, entry])
        else:
            text += f"z: {header}\n  x\n  y"
            root.value.append(["z", entry])
        return text, roots
    text = text.rstrip("\n")
    node = root
    while node.kind in ("map", "seq") and node.value:
        node = node.value[-1] if node.kind == "seq" else node.value[-1][1]
    lines = text.split("\n")
    # A block scalar ends the text: its last line is content, not the entry or a comment.
    in_block = node.kind == "scalar" and lines[-1].strip() in ("x", "y", "x y")
    if in_block and isinstance(node.value, str):
        node.value = node.value.rstrip("\n")
    return text, roots


def check(seed, ended=True):
    """One stream and one edit of it; whether the edit was made."""
    rng = random.Random(seed)
    text, roots = stream(rng)
    if not ended:
        text, roots = unterminated(rng, text, roots)
    assert meaning(text) == [data(r) for r in roots], f"seed {seed}: the generator: {text!r}"
    doc = oneyaml.parse(text)
    chosen = edit(rng, doc, roots)
    if chosen is None:
        return False
    what, run, note = chosen
    try:
        run()
    except YAMLError:
        assert str(doc) == text, (seed, what, text)
        return False
    note()
    out = str(doc)
    try:
        got = meaning(out)
    except YAMLError as exc:
        raise AssertionError((seed, what, text, out, str(exc))) from None
    assert got == [data(r) for r in roots], (seed, what, text, out)
    return True


def run_seeds(start, count, ended=True):
    made = sum(check(seed, ended) for seed in range(start, start + count))
    assert made > count // 2, f"only {made} of {count} edits were made"


@pytest.mark.parametrize("start", [0, 500])
def test_an_accepted_edit_changes_only_its_target(api, start):
    run_seeds(start, 500)


@pytest.mark.parametrize("start", [0, 500])
def test_an_edit_of_a_stream_without_a_final_break_changes_only_its_target(api, start):
    run_seeds(start, 500, ended=False)


@pytest.mark.slow
@pytest.mark.parametrize("start", range(10_000, 90_000, 5_000))
def test_an_accepted_edit_changes_only_its_target_over_many_streams(api, start):
    run_seeds(start, 5_000)


def test_an_anchor_that_is_used_survives_a_set_over_a_tagged_scalar(api):
    doc = oneyaml.parse("a: !l &x v\nb: *x\n")
    doc["a"] = 1
    assert oneyaml.loads(str(doc)) == {"a": 1, "b": 1}
