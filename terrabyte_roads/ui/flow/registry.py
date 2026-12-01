"""Register dock screens and dialogs under navigation keys."""
from __future__ import annotations

from typing import Callable, Dict

SCREENS: Dict[str, Callable] = {}
DIALOGS: Dict[str, Callable] = {}
ALIASES: Dict[str, Callable] = {}


def screen(board: str):
    def deco(cls):
        SCREENS[board] = cls
        cls.board = board
        return cls
    return deco


def dialog(board: str):
    def deco(fn):
        DIALOGS[board] = fn
        return fn
    return deco


def alias(board: str):
    def deco(fn):
        ALIASES[board] = fn
        return fn
    return deco


BARE_HEADER = {"EN-SignedOut", "EN-SignInWait", "EN-Update"}

DOCK_BOARDS = ["EN-SignedOut", "EN-SignInWait", "EN-Update", "EX-NoImagery", "EX-Start",
               "EX-DrawArea", "EX-Setup", "EX-OverBudget", "EX-Running", "EX-Failed",
               "RV-Results", "RV-Keep", "RV-Export", "RV-Recap"]
DIALOG_BOARDS = ["EN-BeforeStart", "RV-ExportDialog", "RV-Exit", "ST-Account", "ST-Billing"]
ALL_BOARDS = ["EN-Toolbar"] + DOCK_BOARDS + DIALOG_BOARDS


def load_lanes() -> None:
    """Import the modules that register the plugin's screens and dialogs."""
    import importlib

    for name in ("entry", "settings", "extract", "review", "workspace_results"):
        try:
            importlib.import_module(f"{__package__}.{name}")
        except ModuleNotFoundError as e:
            if e.name != f"{__package__}.{name}":
                raise
