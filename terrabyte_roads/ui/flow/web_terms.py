"""The first-use confirmation for an online imagery host."""
from __future__ import annotations

from qgis.PyQt.QtWidgets import QDialog

from .. import theme
from ..widgets import button, card_dialog, hbox, label, vbox


class TermsDialog(QDialog):
    def __init__(self, host: str, parent=None):
        super().__init__(parent)
        self.setObjectName("webTermsDialog")
        title = f"Use imagery from {host}?"
        self.setWindowTitle(title)
        self.setAccessibleName(title)
        card_dialog(self)
        self.setStyleSheet(theme.base_qss() + f"QDialog#webTermsDialog{{background:{theme.BG_DIALOG};"
                           f"border:1px solid {theme.BORDER_STRONG};border-radius:{theme.R_DIALOG}px;}}")
        self.setFixedWidth(460)
        lay = vbox(self, margins=(20, 18, 20, 18), spacing=12)
        lay.addWidget(label(title, h2=True, name="webTermsTitle"))
        lay.addWidget(label("Road Extractor will download the imagery inside your area from this online service "
                            "and send it to TerraByte to find lines. Some services don't allow this. Check the "
                            "service's terms of use before you go on.", name="webTermsBody"))
        row = hbox(spacing=8)
        row.addStretch(1)
        self.cancel_btn = button("Cancel", ghost=True, name="webTermsCancel")
        self.continue_btn = button("I've checked, continue", primary=True, name="webTermsContinue")
        self.cancel_btn.setDefault(True)
        self.continue_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self.reject)
        self.continue_btn.clicked.connect(self.accept)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.continue_btn)
        lay.addLayout(row)
