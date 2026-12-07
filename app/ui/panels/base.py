"""Common panel behaviour: sync-group selector, header toolbar, (de)serialisation."""
from __future__ import annotations

import uuid
from typing import Callable, Dict, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ..context import AppContext
from ..exportimg import copy_widget_image, save_widget_image


class Panel(QtWidgets.QWidget):
    panel_type = "base"
    default_title = "Panel"
    show_sync_state = False            # title bar shows "(Synchronized)" / "(Independent)"
    has_header = True                  # compact toolbar under the title
    has_title_bar = True               # False: the card is only its content (its options are on a right click)
    script_tag = ""                    # the name a script gave the card (ampersift.workspace.panel): how it finds it again, saved with it
    title_changed = QtCore.pyqtSignal(str)
    close_requested = QtCore.pyqtSignal()
    duplicate_requested = QtCore.pyqtSignal()
    sync_state_changed = QtCore.pyqtSignal()

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__()
        self.ctx = ctx
        self.setMinimumSize(90, 60)               # panels shrink freely; toolbars overflow into a chevron
        self.setObjectName("cardSurface")          # the card paints its whole area (title bar + body share one colour)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        self.panel_id = panel_id or f"{self.panel_type}-{uuid.uuid4().hex[:6]}"
        self._options: list = []                      # (kind, menu text, action or builder, flat): see add_toggle
        self.sync_group = ""
        self._title = self.default_title
        self._root = QtWidgets.QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(0)
        self.header = QtWidgets.QToolBar(self)      # parented: an unparented toolbar flashes up as its own window when made visible
        self.header.setIconSize(QtCore.QSize(12, 12))
        self.header.setMovable(False)
        self.header.setVisible(self.has_header)
        self._root.addWidget(self.header)
        # The sync selector is a free widget: the dock's title bar displays it (see PanelDock)
        self.sync_combo = QtWidgets.QComboBox()
        self.sync_combo.setToolTip("Synchronisation group: panels in the same group share zoom/pan, cursor and selection.\n"
                                   "'Independent' keeps this panel on its own.")
        self._fill_sync_combo()
        self.sync_combo.currentIndexChanged.connect(self._sync_combo_changed)
        ctx.bus.groups_changed.connect(self._fill_sync_combo)
        self.extra_title_widgets: list = []            # buttons the card's title bar shows left of copy / minimize / maximize
        for key, fn in (("Ctrl+Alt+C", self.copy_image), ("Ctrl+Alt+S", self.save_image)):
            QtGui.QShortcut(QtGui.QKeySequence(key), self, activated=fn,
                            context=QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)

    # -- title ---------------------------------------------------------------
    @property
    def title(self) -> str:
        return self._title

    def set_title(self, t: str) -> None:
        if t != self._title:
            self._title = t
            self.title_changed.emit(t)

    def auto_title(self, kind: str, device_name: str) -> None:
        """Title of a card that belongs to one device: "<device> - <kind>". It follows the device the card shows; a title the
        user typed in (anything not of that form and not the default) is left alone."""
        auto = getattr(self, "_auto_title", None)
        if self._title in (self.default_title, auto) or self._title.endswith(f" - {kind}"):
            self._auto_title = f"{device_name} - {kind}" if device_name else self.default_title
            self.set_title(self._auto_title)

    # -- sync -------------------------------------------------------------------
    def _fill_sync_combo(self) -> None:
        try:
            self.sync_combo.blockSignals(True)
        except RuntimeError:               # widget already destroyed (panel closing)
            return
        self.sync_combo.clear()
        self.sync_combo.addItem("Independent", "")
        for n in self.ctx.bus.names():
            self.sync_combo.addItem(f"Sync · {n}", n)
        i = self.sync_combo.findData(self.sync_group)
        self.sync_combo.setCurrentIndex(i if i >= 0 else 0)
        self.sync_combo.blockSignals(False)

    def _sync_combo_changed(self) -> None:
        self.sync_group = self.sync_combo.currentData() or ""
        self.on_sync_group_changed()
        self.sync_state_changed.emit()

    def set_sync_group(self, name: str) -> None:
        self.sync_group = name
        self._fill_sync_combo()
        self.on_sync_group_changed()
        self.sync_state_changed.emit()

    def on_sync_group_changed(self) -> None:
        pass

    def in_group(self, group: str) -> bool:
        return bool(group) and group == self.sync_group

    # -- image export ------------------------------------------------------------------
    def image_widget(self) -> QtWidgets.QWidget:
        """What "copy image" renders: the whole card by default; charts render just the plot."""
        return self

    def image_caption(self) -> str:
        return self.title

    def image_body(self):
        """Optional ``body(painter, scale)`` that draws the image (graphics views need their own path)."""
        return None

    def copy_image(self) -> None:
        img = copy_widget_image(self.image_widget(), caption=self.image_caption(), body=self.image_body())
        self.ctx.status_message.emit(f"Copied “{self.title}” to the clipboard ({img.width()}×{img.height()} px)")

    def save_image(self) -> None:
        name = "".join(c if c.isalnum() else "_" for c in self.title).strip("_") or "card"
        path = save_widget_image(self, self.image_widget(), f"{name}.png", caption=self.image_caption(), body=self.image_body())
        if path:
            self.ctx.status_message.emit(f"Saved {path}")

    def scroll_body(self, body: QtWidgets.QWidget) -> QtWidgets.QScrollArea:
        """Wrap a form-like body so that, when the card is made small, it scrolls instead of being cropped."""
        sa = QtWidgets.QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)     # never clip: scroll to reach it
        sa.setStyleSheet("QScrollArea{background:transparent;} QScrollArea > QWidget > QWidget{background:transparent;}")
        sa.setWidget(body)
        return sa

    # -- options: one definition, two places -------------------------------------------
    # A card's settings are declared once, with add_toggle / add_action / add_menu_button. The (optional) toolbar under the title shows
    # them as buttons and the card's ⋮ menu lists the very same entries (fill_options_menu), so a setting is never only in one of them.
    # ``menu_text`` is the entry's wording in the menu when the button's short text does not read well there; ``flat`` lists a menu
    # button's entries directly in the card menu instead of in a submenu.
    def add_menu_button(self, text: str, builder: Callable[[QtWidgets.QMenu], None], tip: str = "", menu_text: Optional[str] = None,
                        flat: bool = False, toolbar: bool = True) -> Optional[QtWidgets.QToolButton]:
        """A menu button (``toolbar=False``: only in the card menu, no button)."""
        btn = None
        if toolbar:
            btn = QtWidgets.QToolButton()
            btn.setText(text)
            btn.setToolTip(tip)
            btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QtWidgets.QMenu(btn)
            menu.aboutToShow.connect(lambda m=menu: (m.clear(), builder(m)))
            btn.setMenu(menu)
            self.header.addWidget(btn)
        self._options.append(("menu", menu_text if menu_text is not None else text, builder, flat))
        return btn

    def _make_action(self, text: str, tip: str, toolbar: bool) -> QtGui.QAction:
        act = self.header.addAction(text) if toolbar else QtGui.QAction(text, self)
        act.setToolTip(tip)
        return act

    def add_toggle(self, text: str, tip: str, checked: bool, slot: Callable[[bool], None], menu_text: Optional[str] = None,
                   toolbar: bool = True) -> QtGui.QAction:
        act = self._make_action(text, tip, toolbar)
        act.setCheckable(True)
        act.setChecked(checked)
        act.toggled.connect(slot)
        self._options.append(("toggle", menu_text or text, act, False))
        return act

    def add_state_toggle(self, text: str, tip: str, getter: Callable[[], bool], setter: Callable[[bool], None],
                         toolbar: bool = False) -> QtGui.QAction:
        """A toggle whose state lives elsewhere (``getter`` reads it, ``setter`` changes it): the menu entry always shows the current
        state, however it was changed (a chart stops following when it is panned)."""
        act = self._make_action(text, tip, toolbar)
        act.setCheckable(True)
        act.setChecked(bool(getter()))
        act.triggered.connect(lambda on: setter(bool(on)))
        self._options.append(("state", text, (getter, setter, act), False))
        return act

    def add_action(self, text: str, tip: str, slot: Callable[[], None], menu_text: Optional[str] = None,
                   toolbar: bool = True) -> QtGui.QAction:
        act = self._make_action(text, tip, toolbar)
        act.triggered.connect(lambda _=False: slot())
        self._options.append(("action", menu_text or text, act, False))
        return act

    def fill_all_menu(self, menu: QtWidgets.QMenu) -> int:
        """Everything the card's ⋮ menu offers beyond the common entries: its own (``fill_card_menu``) and its options. Returns the count."""
        n = len(menu.actions())
        if hasattr(self, "fill_card_menu"):
            self.fill_card_menu(menu)
        self.fill_options_menu(menu)
        return len(menu.actions()) - n

    @staticmethod
    def _option_key(text: str) -> str:
        return text.replace("▾", "").replace("…", "").replace("&", "").strip().lower()

    def fill_options_menu(self, menu: QtWidgets.QMenu) -> int:
        """Add the card's declared options (the toolbar's buttons) to ``menu``, except those an entry of the same name already covers.
        Returns how many entries were added."""
        have = {self._option_key(a.text()) for a in menu.actions() if a.text()}
        added = 0
        for kind, text, obj, flat in self._options:
            key = self._option_key(text)
            if kind == "menu" and flat:
                n = len(menu.actions())
                obj(menu)
                added += len(menu.actions()) - n
            elif not key or key in have:
                continue
            elif kind == "menu":
                obj(menu.addMenu(text.replace("▾", "").strip()))
                added += 1
            elif kind == "state":
                getter, setter, act = obj
                a = menu.addAction(text)
                a.setCheckable(True)
                a.setChecked(bool(getter()))
                a.setToolTip(act.toolTip())
                a.triggered.connect(lambda on, f=setter: f(bool(on)))
                added += 1
            elif kind == "toggle":
                a = menu.addAction(text)
                a.setCheckable(True)
                a.setChecked(obj.isChecked())
                a.setEnabled(obj.isEnabled())
                a.setToolTip(obj.toolTip())
                a.triggered.connect(lambda on, o=obj: o.trigger() if o.isChecked() != bool(on) else None)     # (a click on the button: its 'triggered' hooks run)
                added += 1
            else:
                a = menu.addAction(text)
                a.setEnabled(obj.isEnabled())
                a.setToolTip(obj.toolTip())
                a.triggered.connect(lambda _=False, o=obj: o.trigger())
                added += 1
            have.add(key)
        return added

    # -- lifecycle / serialisation ---------------------------------------------------
    def to_config(self) -> Dict:
        cfg = {"sync_group": self.sync_group, "title": self._title}
        if self.script_tag:
            cfg["script_tag"] = self.script_tag
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        self.set_sync_group(cfg.get("sync_group", ""))
        if cfg.get("title"):
            self.set_title(cfg["title"])
        if cfg.get("script_tag"):
            self.script_tag = str(cfg["script_tag"])

    def refresh(self) -> None:
        """Called by the UI timer at the refresh rate while visible."""

    def on_sessions_changed(self) -> None:
        """Datasets were added/removed or sources changed."""

    def cleanup(self) -> None:
        try:
            self.ctx.bus.groups_changed.disconnect(self._fill_sync_combo)
        except (TypeError, RuntimeError):
            pass
