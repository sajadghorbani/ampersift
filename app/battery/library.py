"""The battery library: the models shipped with the application and the user's own.

Built-in models live in ``app/battery/library/*.json`` (made by ``tools/build_battery_library.py`` from their datasheets and
read-only); the user's models are JSON files in ``<config dir>/batteries/``. A built-in model can be duplicated, never edited.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional

from .model import BatteryModel, make_id

BUILTIN_DIR = Path(__file__).resolve().parent / "library"


def user_dir() -> Path:
    from ..config.settings import config_dir
    return config_dir() / "batteries"


class Library:
    def __init__(self, user_path: Optional[Path] = None) -> None:
        self.user_path = Path(user_path) if user_path else user_dir()
        self.models: Dict[str, BatteryModel] = {}
        self.errors: List[str] = []
        self.reload()

    def reload(self) -> None:
        self.models.clear()
        self.errors.clear()
        for base, builtin in ((BUILTIN_DIR, True), (self.user_path, False)):
            if not base.is_dir():
                continue
            for p in sorted(base.glob("*.json")):
                try:
                    m = BatteryModel.from_json(p.read_text(encoding="utf-8"))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    self.errors.append(f"{p.name}: {exc}")
                    continue
                m.builtin = builtin
                if builtin:
                    m.approved = True
                if m.id in self.models:                          # a user file never replaces a built-in id
                    m.id = make_id(m.id, self.models)
                self.models[m.id] = m

    def all(self) -> List[BatteryModel]:
        return sorted(self.models.values(), key=lambda m: (not m.builtin, m.name.lower()))

    def get(self, mid: str) -> Optional[BatteryModel]:
        return self.models.get(mid)

    def save(self, model: BatteryModel) -> BatteryModel:
        """Write a user model (a built-in id is replaced by a new one) and return the saved model."""
        if model.builtin or model.id in self.models and self.models[model.id].builtin:
            model = model.copy(make_id(model.id, self.models), model.name)
        self.user_path.mkdir(parents=True, exist_ok=True)
        path = self.user_path / f"{model.id}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(model.to_json(), encoding="utf-8")
        os.replace(tmp, path)
        model.builtin = False
        self.models[model.id] = model
        return model

    def delete(self, mid: str) -> bool:
        m = self.models.get(mid)
        if m is None or m.builtin:
            return False
        try:
            (self.user_path / f"{mid}.json").unlink()
        except FileNotFoundError:
            pass
        self.models.pop(mid, None)
        return True

    def new_id(self, name: str) -> str:
        return make_id(name, self.models)
