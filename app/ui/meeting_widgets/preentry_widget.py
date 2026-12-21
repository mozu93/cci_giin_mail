from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox,
    QTableWidget, QTableWidgetItem, QHeaderView,
    QPushButton, QLabel, QLineEdit, QComboBox, QCheckBox,
    QFileDialog, QMessageBox, QApplication,
)
from PyQt6.QtCore import Qt
from app.database.connection import get_session
from app.services.meeting_service import (
    STATUS_OPTIONS, upsert_attendance, get_attendance_data, export_csv, export_xlsx,
    build_attendance_export_filename, is_committee_meeting,
    is_event, set_event_attendance,
)
from app.services.settings_service import (
    get_font_size, set_font_size, get_hidden_columns,
)
from app.utils import to_katakana
from app.ui.meeting_widgets import count_label
from app.ui.meeting_widgets.export_errors import guard_export
from app.ui.dialogs.attendance_mail_import_dialog import AttendanceMailImportDialog
from app.utils.app_config import get_graph_config

# 0列目「委員会役職」は委員会指定の会議でのみ表示し、それ以外は非表示にする
_PRE_TEXT_KEYS = ["committee_role", "position", "org_name", "org_kana", "title", "name"]
_PRE_COL_KEYS = _PRE_TEXT_KEYS + ["status", "proxy_title", "proxy_name"]
_PRE_HEADERS  = ["委員会役職", "会議所役職名", "事業所名", "事業所名フリガナ", "役職名", "氏名",
                 "ステータス", "代理役職名", "代理者氏名"]
_STATUS_COL = len(_PRE_TEXT_KEYS)
_PROXY_TITLE_COL = _STATUS_COL + 1
_PROXY_NAME_COL = _STATUS_COL + 2


class _NoWheelComboBox(QComboBox):
    """マウスホバー中のスクロールで意図せず選択値が変わらないようにする"""

    def wheelEvent(self, event):
        event.ignore()


class PreentryWidget(QWidget):
    def __init__(self, readonly: bool = False):
        super().__init__()
        self._readonly = readonly
        self._meeting_id: int | None = None
        self._preentry_data: list[dict] = []
        self._sort_keys: list[tuple[int, bool]] = []
        self._original_ids: list[int] = []
        self._is_event = False
        self._build()

    def load(self, meeting_id: int | None):
        self._meeting_id = meeting_id
        self._load_preentry()
        if self._btn_mail_import is not None:
            # 出欠連絡メールの取り込みは会議専用（イベントは出席チェックのみ）
            self._btn_mail_import.setEnabled(
                meeting_id is not None and not self._is_event)

    def _open_mail_import(self):
        if self._meeting_id is None:
            return
        dlg = AttendanceMailImportDialog(
            meeting_id=self._meeting_id, graph_config=get_graph_config(), parent=self)
        if dlg.exec():
            self._load_preentry()

    # ─── UI構築 ────────────────────────────────────────────

    def _build(self):
        layout = QVBoxLayout(self)

        pre_grp = QGroupBox("出欠集計")
        pre_cnt = QHBoxLayout(pre_grp)
        self._lbl_attend     = count_label("出席: 0",  "success")
        self._lbl_proxy      = count_label("代理: 0",  "info")
        self._lbl_delegate   = count_label("委任: 0",  "warning")
        self._lbl_absent     = count_label("欠席: 0",  "danger")
        self._lbl_unanswered = count_label("未回答: 0", "text_muted")
        self._event_only_hidden = [
            self._lbl_proxy, self._lbl_delegate, self._lbl_absent]
        self._lbl_total      = count_label("合計: 0",  "accent", bold=True)
        for lbl in [self._lbl_attend, self._lbl_proxy, self._lbl_delegate,
                    self._lbl_absent, self._lbl_unanswered, self._lbl_total]:
            pre_cnt.addWidget(lbl)
        pre_cnt.addStretch()
        layout.addWidget(pre_grp)

        btn_row = QHBoxLayout()
        self._btn_mail_import = None
        if not self._readonly:
            btn_reset = QPushButton("並び替え解除")
            btn_reset.clicked.connect(self._reset_sort)
            btn_row.addWidget(btn_reset)
            self._btn_mail_import = QPushButton("メールから出欠を取り込む")
            self._btn_mail_import.clicked.connect(self._open_mail_import)
            btn_row.addWidget(self._btn_mail_import)
        self._pre_search = QLineEdit()
        self._pre_search.setPlaceholderText("事業所名・事業所名フリガナで検索")
        self._pre_search.textChanged.connect(self._apply_status_filter)
        from app.ui.widgets.search_style import style_search_input
        style_search_input(self._pre_search)
        btn_csv = QPushButton("CSV出力")
        btn_csv.clicked.connect(self._export_csv)
        btn_xlsx = QPushButton("Excel出力")
        btn_xlsx.clicked.connect(self._export_xlsx)
        btn_fd = QPushButton("A-")
        btn_fd.setFixedWidth(36)
        btn_fd.setToolTip("文字を小さくする")
        btn_fd.clicked.connect(lambda: self._adjust_font(-1))
        btn_fu = QPushButton("A+")
        btn_fu.setFixedWidth(36)
        btn_fu.setToolTip("文字を大きくする")
        btn_fu.clicked.connect(lambda: self._adjust_font(1))
        btn_row.addWidget(self._pre_search, 2)
        btn_row.addStretch()
        btn_row.addWidget(btn_csv)
        btn_row.addWidget(btn_xlsx)
        btn_row.addWidget(btn_fd)
        btn_row.addWidget(btn_fu)
        layout.addLayout(btn_row)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("表示:"))
        self._status_filter_checks: dict[str, QCheckBox] = {}
        for s in STATUS_OPTIONS:
            cb = QCheckBox(s)
            cb.setChecked(True)
            cb.stateChanged.connect(self._apply_status_filter)
            filter_row.addWidget(cb)
            self._status_filter_checks[s] = cb
        btn_all_on = QPushButton("全選択")
        btn_all_on.clicked.connect(self._select_all_status_filter)
        btn_all_off = QPushButton("全解除")
        btn_all_off.clicked.connect(self._clear_status_filter)
        filter_row.addWidget(btn_all_on)
        filter_row.addWidget(btn_all_off)
        filter_row.addStretch()
        layout.addLayout(filter_row)

        self._pre_table = QTableWidget(0, len(_PRE_HEADERS))
        self._pre_table.setHorizontalHeaderLabels(_PRE_HEADERS)
        h = self._pre_table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        from app.ui.widgets.table_header_style import style_table_header
        style_table_header(self._pre_table)
        from app.ui.widgets.column_visibility import setup_column_visibility_menu
        setup_column_visibility_menu(
            self._pre_table, _PRE_HEADERS, "preentry_table_v2", self)
        self._pre_table.setColumnWidth(0, 100)
        self._pre_table.setColumnWidth(1, 120)
        self._pre_table.setColumnWidth(2, 200)
        self._pre_table.setColumnWidth(3, 150)
        self._pre_table.setColumnWidth(4, 100)
        self._pre_table.setColumnWidth(5, 100)
        self._pre_table.setColumnWidth(_STATUS_COL, 80)
        self._pre_table.setColumnWidth(_PROXY_TITLE_COL, 110)
        self._pre_table.setColumnWidth(_PROXY_NAME_COL, 110)
        h.sectionClicked.connect(self._on_pre_header_click)
        self._pre_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._pre_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        _sys_pt = self._pre_table.font().pointSize()
        _saved_pt = get_font_size("preentry_tab", _sys_pt)
        _f = self._pre_table.font()
        _f.setPointSize(_saved_pt)
        self._pre_table.setFont(_f)
        self._pre_table.verticalHeader().setDefaultSectionSize(
            self._pre_table.verticalHeader().defaultSectionSize()
            + (_saved_pt - _sys_pt) * 2)
        layout.addWidget(self._pre_table)

    # ─── データ操作 ────────────────────────────────────────

    def _adjust_font(self, delta: int):
        f = self._pre_table.font()
        new_size = max(6, f.pointSize() + delta)
        f.setPointSize(new_size)
        self._pre_table.setFont(f)
        vh = self._pre_table.verticalHeader()
        vh.setDefaultSectionSize(max(20, vh.defaultSectionSize() + delta * 2))
        set_font_size("preentry_tab", new_size)

    def _load_preentry(self):
        self._pre_table.setRowCount(0)
        if not self._meeting_id:
            self._preentry_data = []
            self._sort_keys.clear()
            self._is_event = False
            self._apply_kind_layout()
            self._pre_table.setColumnHidden(0, True)
            self._update_preentry_summary()
            return
        session = get_session()
        try:
            self._preentry_data = get_attendance_data(session, self._meeting_id)
            is_committee = is_committee_meeting(session, self._meeting_id)
            self._is_event = is_event(session, self._meeting_id)
        finally:
            session.close()
        self._pre_table.setColumnHidden(0, not is_committee)
        self._apply_kind_layout()
        self._sort_keys.clear()
        self._original_ids = [d["member_id"] for d in self._preentry_data]
        self._update_pre_headers()
        self._render_preentry()

    def _apply_kind_layout(self):
        """イベントは出席チェックだけなので、代理関連の列と集計、
        代理・委任・欠席の表示絞り込みを隠す。"""
        ev = self._is_event
        persisted_hidden = set(get_hidden_columns("preentry_table_v2"))
        for col in (_PROXY_TITLE_COL, _PROXY_NAME_COL):
            self._pre_table.setColumnHidden(col, ev or col in persisted_hidden)
        for lbl in self._event_only_hidden:
            lbl.setVisible(not ev)
        for s, cb in self._status_filter_checks.items():
            if s in ("代理", "委任", "欠席"):
                cb.setVisible(not ev)

    def _render_preentry(self):
        self._pre_table.setUpdatesEnabled(False)
        self._pre_table.setRowCount(0)
        for i, d in enumerate(self._preentry_data):
            self._pre_table.insertRow(i)
            for col in range(len(_PRE_TEXT_KEYS)):
                self._pre_table.setItem(
                    i, col, QTableWidgetItem(d.get(_PRE_TEXT_KEYS[col], "")))
            if self._readonly:
                self._pre_table.setItem(i, _STATUS_COL, QTableWidgetItem(d["status"]))
                self._pre_table.setItem(
                    i, _PROXY_TITLE_COL, QTableWidgetItem(d.get("proxy_title", "")))
                self._pre_table.setItem(
                    i, _PROXY_NAME_COL, QTableWidgetItem(d.get("proxy_name", "")))
            elif self._is_event:
                mid = d["member_id"]
                cb = QCheckBox()
                cb.setChecked(d["status"] == "出席")
                cb.toggled.connect(
                    lambda checked, m=mid: self._on_event_check(m, checked))
                holder = QWidget()
                hl = QHBoxLayout(holder)
                hl.setContentsMargins(0, 0, 0, 0)
                hl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                hl.addWidget(cb)
                self._pre_table.setCellWidget(i, _STATUS_COL, holder)
            else:
                mid = d["member_id"]
                combo = _NoWheelComboBox()
                combo.addItems(STATUS_OPTIONS)
                combo.setCurrentText(d["status"])
                combo.currentTextChanged.connect(
                    lambda text, m=mid: self._on_status_change_by_id(m, text))
                self._pre_table.setCellWidget(i, _STATUS_COL, combo)
                is_proxy = d["status"] == "代理"
                title_edit = QLineEdit(d["proxy_title"])
                name_edit  = QLineEdit(d["proxy_name"])
                title_edit.setEnabled(is_proxy)
                name_edit.setEnabled(is_proxy)
                title_edit.editingFinished.connect(
                    lambda m=mid: self._save_proxy_by_id(m))
                name_edit.editingFinished.connect(
                    lambda m=mid: self._save_proxy_by_id(m))
                self._pre_table.setCellWidget(i, _PROXY_TITLE_COL, title_edit)
                self._pre_table.setCellWidget(i, _PROXY_NAME_COL, name_edit)
        self._pre_table.setUpdatesEnabled(True)
        self._apply_status_filter()
        self._update_preentry_summary()

    def _apply_status_filter(self):
        visible = {s for s, cb in self._status_filter_checks.items() if cb.isChecked()}
        keyword = to_katakana(self._pre_search.text().strip())
        for row in range(self._pre_table.rowCount()):
            if row >= len(self._preentry_data):
                continue
            d = self._preentry_data[row]
            status_ok = d["status"] in visible
            search_ok = (not keyword
                         or keyword in to_katakana(d.get("org_name", ""))
                         or keyword in to_katakana(d.get("org_kana", "")))
            self._pre_table.setRowHidden(row, not (status_ok and search_ok))

    def _select_all_status_filter(self):
        for cb in self._status_filter_checks.values():
            cb.blockSignals(True)
            cb.setChecked(True)
            cb.blockSignals(False)
        self._apply_status_filter()

    def _clear_status_filter(self):
        for cb in self._status_filter_checks.values():
            cb.blockSignals(True)
            cb.setChecked(False)
            cb.blockSignals(False)
        self._apply_status_filter()

    def _update_preentry_summary(self):
        counts: dict[str, int] = {"出席": 0, "代理": 0, "委任": 0, "欠席": 0, "未回答": 0}
        for d in self._preentry_data:
            s = d["status"]
            if s in counts:
                counts[s] += 1
        total = counts["出席"] + counts["代理"] + counts["委任"]
        self._lbl_attend.setText(f"出席: {counts['出席']}")
        self._lbl_proxy.setText(f"代理: {counts['代理']}")
        self._lbl_delegate.setText(f"委任: {counts['委任']}")
        self._lbl_absent.setText(f"欠席: {counts['欠席']}")
        self._lbl_unanswered.setText(f"未回答: {counts['未回答']}")
        self._lbl_total.setText(f"合計: {total}")

    def _on_pre_header_click(self, col: int):
        shift = bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)
        existing = next(
            (i for i, (c, _) in enumerate(self._sort_keys) if c == col), None)
        if shift:
            if existing is not None:
                old_asc = self._sort_keys[existing][1]
                self._sort_keys[existing] = (col, not old_asc)
            else:
                self._sort_keys.append((col, True))
        else:
            if existing == 0 and len(self._sort_keys) == 1:
                self._sort_keys = [(col, not self._sort_keys[0][1])]
            else:
                self._sort_keys = [(col, True)]
        self._apply_sort()
        self._update_pre_headers()
        self._render_preentry()

    def _apply_sort(self):
        for col, ascending in reversed(self._sort_keys):
            key = _PRE_COL_KEYS[col]
            self._preentry_data.sort(
                key=lambda d, k=key: d.get(k, ""),
                reverse=not ascending,
            )

    def _update_pre_headers(self):
        rank_sym = "①②③④⑤⑥⑦⑧"
        labels = []
        for col, base in enumerate(_PRE_HEADERS):
            if col == _STATUS_COL and self._is_event:
                base = "出席"
            for rank, (c, asc) in enumerate(self._sort_keys):
                if c == col:
                    arrow = "↑" if asc else "↓"
                    sym = rank_sym[rank] if rank < len(rank_sym) else str(rank + 1)
                    labels.append(f"{base} {arrow}{sym}")
                    break
            else:
                labels.append(base)
        self._pre_table.setHorizontalHeaderLabels(labels)

    def _reset_sort(self):
        self._sort_keys.clear()
        if self._original_ids:
            id_to_d = {d["member_id"]: d for d in self._preentry_data}
            self._preentry_data = [
                id_to_d[mid] for mid in self._original_ids if mid in id_to_d]
        self._update_pre_headers()
        self._render_preentry()

    def _find_row(self, member_id: int) -> int:
        return next(
            (i for i, d in enumerate(self._preentry_data) if d["member_id"] == member_id),
            -1,
        )

    def _on_event_check(self, member_id: int, checked: bool):
        row = self._find_row(member_id)
        if row < 0 or not self._meeting_id:
            return
        d = self._preentry_data[row]
        d["status"] = "出席" if checked else "未回答"
        d["actual_status"] = "出席" if checked else ""
        session = get_session()
        try:
            set_event_attendance(session, self._meeting_id, member_id, checked)
        finally:
            session.close()
        self._apply_status_filter()
        self._update_preentry_summary()

    def _on_status_change_by_id(self, member_id: int, text: str):
        row = self._find_row(member_id)
        if row >= 0:
            self._on_status_change(row, text)

    def _save_proxy_by_id(self, member_id: int):
        row = self._find_row(member_id)
        if row >= 0:
            self._save_proxy(row)

    def _on_status_change(self, row: int, text: str):
        if row >= len(self._preentry_data):
            return
        d = self._preentry_data[row]
        d["status"] = text
        title_edit = self._pre_table.cellWidget(row, _PROXY_TITLE_COL)
        name_edit  = self._pre_table.cellWidget(row, _PROXY_NAME_COL)
        is_proxy = (text == "代理")
        if title_edit:
            title_edit.setEnabled(is_proxy)
        if name_edit:
            name_edit.setEnabled(is_proxy)
        if not is_proxy:
            d["proxy_title"] = ""
            d["proxy_name"] = ""
            if title_edit:
                title_edit.setText("")
            if name_edit:
                name_edit.setText("")
        self._save_row(row)
        self._apply_status_filter()
        self._update_preentry_summary()

    def _save_proxy(self, row: int):
        if row >= len(self._preentry_data):
            return
        d = self._preentry_data[row]
        title_edit = self._pre_table.cellWidget(row, _PROXY_TITLE_COL)
        name_edit  = self._pre_table.cellWidget(row, _PROXY_NAME_COL)
        d["proxy_title"] = title_edit.text().strip() if title_edit else ""
        d["proxy_name"]  = name_edit.text().strip() if name_edit else ""
        self._save_row(row)

    def _save_row(self, row: int):
        if row >= len(self._preentry_data) or not self._meeting_id:
            return
        d = self._preentry_data[row]
        session = get_session()
        try:
            upsert_attendance(
                session, self._meeting_id, d["member_id"],
                d["status"], d["proxy_title"], d["proxy_name"])
        finally:
            session.close()

    @guard_export()
    def _export_csv(self):
        if not self._meeting_id:
            QMessageBox.warning(self, "エラー", "会議を選択してください。")
            return
        path, _ = QFileDialog.getSaveFileName(self, "CSV保存", "", "CSV (*.csv)")
        if not path:
            return
        session = get_session()
        try:
            export_csv(session, self._meeting_id, path)
        finally:
            session.close()
        QMessageBox.information(self, "完了", f"CSVを保存しました。\n{path}")

    @guard_export()
    def _export_xlsx(self):
        if not self._meeting_id:
            QMessageBox.warning(self, "エラー", "会議を選択してください。")
            return
        session = get_session()
        try:
            from app.database.models import Meeting
            meeting = session.get(Meeting, self._meeting_id)
            default_name = build_attendance_export_filename(
                meeting.name if meeting else "会議", "事前")
        finally:
            session.close()
        path, _ = QFileDialog.getSaveFileName(
            self, "Excel保存", default_name, "Excel ファイル (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        session = get_session()
        try:
            export_xlsx(session, self._meeting_id, path)
        finally:
            session.close()
        QMessageBox.information(self, "完了", f"Excelを保存しました。\n{path}")
