"""How the cards of a tab sit next to each other, as numbers: ``(x, y, w, h)`` shares of the area the cards fill (0..1), and the nesting of
splits that puts docks there. No Qt in here - ``WorkspaceTab.panel_rects`` measures the docks, ``WorkspaceTab.arrange_panels`` builds them."""
from __future__ import annotations

from typing import Dict, List, Tuple, Union

Rect = Tuple[float, float, float, float]
#: a card id, or ``("cols" | "rows", first, second)``: ``cols`` puts ``first`` left of ``second``, ``rows`` puts it above
Node = Union[str, tuple]

TOLERANCE = 0.03             # how far apart two cards that touch may be (the gap between docks is a few pixels)


def cut_tree(rects: Dict[str, Rect], eps: float = TOLERANCE) -> Node:
    """The nesting of splits that gives every card its place: a straight cut through the whole area that no card crosses, then the same in
    both halves. Cards that overlap (tabbed docks) or that no straight cut separates are laid out one after the other, left to right."""
    if not rects:
        raise ValueError("no cards to arrange")
    ids = sorted(rects, key=lambda k: (round(rects[k][1], 2), rects[k][0]))          # reading order
    return _split(ids, rects, eps)


def _split(ids: List[str], rects: Dict[str, Rect], eps: float) -> Node:
    if len(ids) == 1:
        return ids[0]
    for kind, axis, size in (("rows", 1, 3), ("cols", 0, 2)):
        for cut in sorted({rects[i][axis] + rects[i][size] for i in ids}):
            first = [i for i in ids if rects[i][axis] + rects[i][size] / 2 < cut]
            second = [i for i in ids if i not in first]
            if first and second and all(rects[i][axis] + rects[i][size] <= cut + eps for i in first) \
                    and all(rects[i][axis] >= cut - eps for i in second):
                return (kind, _split(first, rects, eps), _split(second, rects, eps))
    return ("cols", ids[0], _split(ids[1:], rects, eps))


def first_leaf(node: Node) -> str:
    while not isinstance(node, str):
        node = node[1]
    return node


def leaves(node: Node) -> List[str]:
    return [node] if isinstance(node, str) else leaves(node[1]) + leaves(node[2])


def flatten(node: Node) -> Node:
    """The same tree with nested splits of one kind merged into a row or a column of several cards: ``("cols", [a, b, c])``."""
    if isinstance(node, str):
        return node
    kind, a, b = node
    kids: list = []
    for child in (flatten(a), flatten(b)):
        if not isinstance(child, str) and child[0] == kind:
            kids += child[1]
        else:
            kids.append(child)
    return (kind, kids)


def _first(node: Node) -> str:
    while not isinstance(node, str):
        node = node[1][0]
    return node


def _leaves(node: Node) -> List[str]:
    return [node] if isinstance(node, str) else [leaf for kid in node[1] for leaf in _leaves(kid)]


def splits(node: Node, rects: Dict[str, Rect]) -> List[Tuple[List[str], str, List[float]]]:
    """Every row and column of the tree, outermost first: ``(first card of each part, kind, share of each part)`` - the cards of one row are
    set to their sizes in one go (resizing them two at a time leaves the others where they were). ``node`` is a ``cut_tree`` result."""
    out: List[Tuple[List[str], str, List[float]]] = []

    def walk(n: Node) -> None:
        if isinstance(n, str):
            return
        kind, kids = n
        axis = 0 if kind == "cols" else 1
        sizes = [extent_of(_leaves(k), rects, axis) for k in kids]
        total = sum(sizes)
        out.append(([_first(k) for k in kids], kind, [v / total for v in sizes]))
        for k in kids:
            walk(k)
    walk(flatten(node))
    return out


def extent_of(ids: List[str], rects: Dict[str, Rect], axis: int) -> float:
    lo = min(rects[i][axis] for i in ids)
    hi = max(rects[i][axis] + rects[i][axis + 2] for i in ids)
    return max(hi - lo, 1e-6)


def round_rects(rects: Dict[str, Rect], ndigits: int = 3) -> Dict[str, Rect]:
    return {k: tuple(round(float(v), ndigits) for v in r) for k, r in rects.items()}  # type: ignore[misc]


def to_shares(pixels: Dict[str, Tuple[int, int, int, int]]) -> Dict[str, Rect]:
    """``{id: (x, y, w, h)}`` in pixels -> shares of the bounding box of all of them."""
    if not pixels:
        return {}
    x0 = min(r[0] for r in pixels.values())
    y0 = min(r[1] for r in pixels.values())
    w = max(r[0] + r[2] for r in pixels.values()) - x0
    h = max(r[1] + r[3] for r in pixels.values()) - y0
    if w <= 0 or h <= 0:
        return {}
    return round_rects({k: ((r[0] - x0) / w, (r[1] - y0) / h, r[2] / w, r[3] / h) for k, r in pixels.items()})
