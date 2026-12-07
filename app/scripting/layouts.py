"""A tab as a script: the cards of a tab and where they sit, written as the ``ampersift.workspace`` calls that build the same tab again.

``tab_script`` is pure (data in, text out); ``workspace.layout_script`` and the tab menu *Export layout as script...* feed it from the window.
"""
from __future__ import annotations

import ast
import datetime
import json
import keyword
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: cards that are not exported: their content is the user's own text (a script), not a layout
SKIPPED_TYPES = ("scripts",)
#: keys of a card's saved options that the generated call does not repeat (``title`` is its own argument, ``script_tag`` is set by ``panel``)
OWN_KEYS = ("title", "script_tag")
#: parameters of ``workspace.panel`` itself: an option of a card with such a name goes through ``**{...}``
RESERVED = ("panel_type", "tab")
MAX_VALUE_CHARS = 4000


def _plain(value: Any) -> Tuple[bool, Any]:
    """``(True, value)`` when ``value`` survives a JSON round trip unchanged (what a saved card holds), else ``(False, None)``."""
    try:
        back = json.loads(json.dumps(value))
    except (TypeError, ValueError):
        return False, None
    return True, back


def unique_titles(panels: Sequence[Dict[str, Any]], default_titles: Dict[str, str]) -> List[str]:
    """The title of every card, made different from the others of the tab (a script finds a card again by its type and title)."""
    seen: Dict[str, int] = {}
    out: List[str] = []
    for p in panels:
        base = str((p.get("config") or {}).get("title") or default_titles.get(p["type"], p["type"]))
        seen[base] = seen.get(base, 0) + 1
        out.append(base if seen[base] == 1 else f"{base} {seen[base]}")
    return out


def _call(name: str, ptype: str, title: str, config: Dict[str, Any]) -> List[str]:
    """``add("w_gauge", tab=tab, title="...", keys=[...], window_s=30)``, one option to a line when it would be too long."""
    args = ["tab=tab", f"title={title!r}"]
    extra: Dict[str, Any] = {}
    skipped: List[str] = []
    for key, value in config.items():
        if key in OWN_KEYS:
            continue
        ok, plain = _plain(value)
        if not ok or len(repr(plain)) > MAX_VALUE_CHARS:
            skipped.append(key)
        elif key.isidentifier() and not keyword.iskeyword(key) and key not in RESERVED:
            args.append(f"{key}={plain!r}")
        else:
            extra[key] = plain
    if extra:
        args.append(f"**{extra!r}")
    line = f"{name}({ptype!r}, " + ", ".join(args) + ")"
    out = [line] if len(line) <= 150 else [f"{name}({ptype!r},"] + [f"    {a}," for a in args] + [")"]
    if skipped:
        out.append(f"# not exported (not plain data or too long): {', '.join(skipped)}")
    return out


def tab_script(tab_name: str, panels: Sequence[Dict[str, Any]], rects: Optional[Dict[str, Sequence[float]]] = None,
               default_titles: Optional[Dict[str, str]] = None, today: Optional[str] = None) -> str:
    """The source of a script that builds the tab ``tab_name``.

    ``panels``: ``[{"id", "type", "config"}]`` (what ``WorkspaceTab.state()`` holds); ``rects``: ``{panel id: (x, y, w, h)}`` shares of the tab
    (``WorkspaceTab.panel_rects()``; empty: no arrangement is written); ``default_titles``: ``{type: the card's default title}``.
    """
    default_titles = default_titles or {}
    kept = [p for p in panels if p["type"] not in SKIPPED_TYPES]
    skipped = [p["type"] for p in panels if p["type"] in SKIPPED_TYPES]
    titles = unique_titles(kept, default_titles)
    stamp = today or datetime.date.today().isoformat()
    lines = [
        f'"""The tab {tab_name!r}: {len(kept)} card{"" if len(kept) == 1 else "s"}, exported from Ampersift on {stamp} (tab menu > Export layout as script).',
        "",
        "Run it to build the tab; run it again and the cards are found again by their type and title, not added once more. Change a title or an",
        "option, delete a line, paste the lines into a script of your own. Sources and channels are named as they were when it was exported (ids):",
        "give a card the ones of your bench with keys=[...] / source=...  ``ap.workspace.arrange`` places the cards: a card's rectangle is",
        '(left, top, width, height) as shares of the tab, so (0, 0, 1, 0.6) is the top 60 % over the full width.',
        '"""',
        "import ampersift as ap",
        "",
        f"TAB = {tab_name!r}                      # made the first time, found again at every run; \"\" = the tab this script is in",
        "",
        "tab = ap.workspace.tab(TAB)",
        "add = ap.workspace.panel               # the card of that type and title the tab already has, else a new one",
    ]
    if skipped:
        lines.append(f"# not exported: {len(skipped)} Scripts card{'s' if len(skipped) > 1 else ''} (the text of a script is not a layout)")
    lines.append("")
    for p, title in zip(kept, titles):
        lines += _call("add", p["type"], title, p.get("config") or {})
    shown = {p["id"]: t for p, t in zip(kept, titles) if rects and p["id"] in rects}
    # A card that is not rebuilt (the Scripts editor) still holds its place: named by its type, used when the tab has such a card (the exported
    # script usually runs in it) and ignored when it has not - without it the others would fill its space or it would be pushed below them.
    held: Dict[str, Sequence[float]] = {}
    for p in panels:
        if p["type"] in SKIPPED_TYPES and rects and p["id"] in rects and p["type"] not in held:
            held[p["type"]] = rects[p["id"]]
    if shown:
        lines += ["", "ap.workspace.arrange(tab, {"]
        for p, title in zip(kept, titles):
            if p["id"] in shown:
                x, y, w, h = (round(float(v), 3) for v in rects[p["id"]])       # type: ignore[index]
                lines.append(f"    {title!r}: ({x:g}, {y:g}, {w:g}, {h:g}),")
        for ptype, rect in held.items():
            x, y, w, h = (round(float(v), 3) for v in rect)
            lines.append(f"    {ptype!r}: ({x:g}, {y:g}, {w:g}, {h:g}),         # the {ptype} card of this tab, if it has one (not rebuilt here)")
        lines.append("}" + (", missing=\"ignore\")" if held else ")"))
    else:
        lines += ["", "# (the tab was not on screen or had no cards to measure: no arrangement was written - ap.workspace.arrange(tab, {title: (x, y, w, h)}) places cards)"]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------------------ the layout of a script
# A script that builds its own tab calls ``ap.workspace.arrange(tab, {card: (left, top, width, height), ...})``. After the user has moved the cards
# by hand, the Scripts card (Layout > Save the tab's layout into this script) and ``workspace.layout_into`` write the new rectangles into that
# dict - the one place the arrangement lives - or, in a script that has no ``arrange`` yet, add a call.

def _parse(text: str) -> ast.Module:
    try:
        return ast.parse(text)
    except SyntaxError as exc:
        raise ValueError(f"the script has a syntax error at line {exc.lineno}, so the place of the layout cannot be found: {exc.msg}") from None


def _is_workspace_call(node: ast.AST, name: str) -> bool:
    f = getattr(node, "func", None)
    return isinstance(f, ast.Attribute) and f.attr == name and isinstance(f.value, ast.Attribute) and f.value.attr == "workspace"


def _arrange_dict(tree: ast.Module) -> Optional[Tuple[ast.Call, ast.Dict]]:
    """The first ``<ap>.workspace.arrange(tab, {...})`` of the script whose layout is a dict written out in the call."""
    found = []
    for node in ast.walk(tree):
        if _is_workspace_call(node, "arrange"):
            arg = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "layout"), None)
            if isinstance(arg, ast.Dict):
                found.append((node.lineno, node.col_offset, node, arg))
    found.sort(key=lambda f: (f[0], f[1]))
    return (found[0][2], found[0][3]) if found else None


def _alias(tree: ast.Module) -> str:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "ampersift":
                    return a.asname or "ampersift"
    return "ap"


def arrange_keys(text: str) -> List[Any]:
    """The cards the script's ``arrange`` dict names, in the order written (a key that is not a plain string is ``None``); empty when the script
    has no such dict."""
    found = _arrange_dict(_parse(text))
    if found is None:
        return []
    return [ast.literal_eval(k) if isinstance(k, ast.Constant) else None for k in found[1].keys]


def script_tab_name(text: str) -> Optional[str]:
    """The tab a script builds: its ``TAB = "name"`` setting, else the first ``workspace.tab("name")``; ``""`` is the tab the script runs in;
    None when the script does not say."""
    tree = _parse(text)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TAB" for t in node.targets) \
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    calls = sorted((n for n in ast.walk(tree) if _is_workspace_call(n, "tab") and n.args and isinstance(n.args[0], ast.Constant)
                    and isinstance(n.args[0].value, str)), key=lambda n: (n.lineno, n.col_offset))
    return calls[0].args[0].value if calls else None


def _offsets(text: str) -> List[int]:
    return [0] + [m.end() for m in re.finditer(r"\r\n|\r|\n", text)]


def _offset(text: str, starts: List[int], lineno: int, col: int) -> int:
    """The character index of a position of ``ast`` (a line and a column counted in UTF-8 bytes)."""
    line_start = starts[lineno - 1]
    end = starts[lineno] if lineno < len(starts) else len(text)
    return line_start + len(text[line_start:end].encode("utf-8")[:col].decode("utf-8", errors="ignore"))


def _key_text(key: Any, quote: str) -> str:
    return repr(key) if quote == "'" else json.dumps(str(key), ensure_ascii=False)


def _dict_text(entries: Sequence[Tuple[Any, Sequence[float]]], quote: str, indent: str, closing: str) -> str:
    rows = []
    for key, rect in entries:
        x, y, w, h = (round(float(v), 3) for v in rect)
        rows.append(f"{indent}{_key_text(key, quote)}: ({x:g}, {y:g}, {w:g}, {h:g}),")
    return "{\n" + "\n".join(rows) + f"\n{closing}}}"


def _leading(line: str) -> str:
    return line[:len(line) - len(line.lstrip())]


def store_layout(text: str, entries: Sequence[Tuple[Any, Sequence[float]]], tab_name: str = "") -> Tuple[str, str]:
    """``text`` with ``entries`` - ``[(card, (left, top, width, height))]`` - as the layout it arranges: the dict of its ``workspace.arrange`` call is
    replaced (the call, its other arguments and everything else stay as they are); a script without such a call gets one, just before its
    first loop at the top level (so a script that runs until stopped applies it), else at the end. Returns ``(new text, "updated" | "added")``."""
    if not entries:
        raise ValueError("no cards to write")
    tree = _parse(text)
    starts = _offsets(text)
    lines = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    found = _arrange_dict(tree)
    if found is not None:
        call, node = found
        first = node.keys[0] if node.keys and node.keys[0] is not None else None
        quote = "'" if first is not None and text[_offset(text, starts, first.lineno, first.col_offset):][:1] == "'" else '"'
        base = _leading(lines[node.lineno - 1])
        indent = _leading(lines[first.lineno - 1]) if first is not None and first.lineno > node.lineno else base + "    "
        a = _offset(text, starts, node.lineno, node.col_offset)
        b = _offset(text, starts, node.end_lineno, node.end_col_offset)
        return text[:a] + _dict_text(entries, quote, indent, base) + text[b:], "updated"
    alias = _alias(tree)
    has_tab_var = any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "tab" for t in n.targets) for n in tree.body)
    has_TAB = any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TAB" for t in n.targets) for n in tree.body)
    tab_expr = "tab" if has_tab_var else f"{alias}.workspace.tab(TAB)" if has_TAB else f"{alias}.workspace.tab({tab_name!r})"
    block = ("# Where the cards sit: (left, top, width, height) as shares of the tab (Layout > Save the tab's layout into this script).\n"
             f"{alias}.workspace.arrange({tab_expr}, {_dict_text(entries, chr(34), '    ', '')}, missing=\"ignore\")")
    loop = next((n for n in tree.body if isinstance(n, (ast.While, ast.For, ast.AsyncFor))), None)
    if loop is not None:
        at = starts[loop.lineno - 1]
        return text[:at] + block + "\n\n" + text[at:], "added"
    return text.rstrip("\r\n") + "\n\n" + block + "\n", "added"
