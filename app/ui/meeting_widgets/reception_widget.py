from PyQt6.QtWidgets import (
    QCheckBox, QWidget, QVBoxLayout, QHBoxLayout, QGroupBox,
    QTableWidget, QTableWidgetItem, QHeaderView,
    QPushButton, QLabel, QLineEdit, QComboBox, QApplication, QSizePolicy,
    QFileDialog, QMessageBox,
)
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QPixmap, QFont
from app.database.connection import get_session
from app.services.meeting_service import (
    get_attendance_data, get_reception_summary, update_actual_status,
    export_reception_xlsx, format_minutes_attendee_text,
    build_attendance_export_filename, is_committee_meeting,
    is_event, set_event_attendance,
)
from app.services.reception_log_service import create_log
from app.services.reception_import_service import (
    load_reception_csv, plan_reception_import, apply_reception_import,
    load_reception_undo, undo_reception_import,
)
from app.services.settings_service import (
    get_font_size, set_font_size, get_hidden_columns,
)
from app.utils import to_katakana
from app.ui.meeting_widgets import count_label
from app.ui.meeting_widgets.export_errors import guard_export
from app.ui.theme import qcolor, style

_STATUS_COLORS = {
    "出席": "tint_green",
    "代理": "tint_blue",
    "委任": "tint_yellow",
    "欠席": "tint_red",
}
_ACTUAL_OPTIONS = ["", "出席", "代理", "委任", "欠席"]

# 1列目「委員会役職」は委員会指定の会議でのみ表示し、それ以外は非表示にする
_REC_COMMITTEE_ROLE_COL = 1
_REC_POSITION_COL = 2
_REC_ORG_COL = 3
_REC_TITLE_COL = 4
_REC_NAME_COL = 5
_REC_STATUS_COL = 6
_REC_ACTUAL_COL = 7
_REC_PROXY_COL = 8


class _NoWheelComboBox(QComboBox):
    def wheelEvent(self, event):
        event.ignore()


class _ReceptionTable(QTableWidget):
    def mousePressEvent(self, event):
        if QApplication.activePopupWidget() is not None:
            return
        super().mousePressEvent(event)


class ReceptionWidget(QWidget):
    def __init__(self, staff_name: str = "", readonly: bool = False):
        super().__init__()
        self._staff_name = staff_name
        self._readonly = readonly
        self._meeting_id: int | None = None
        self._rec_data: list[dict] = []
        self._is_event = False
        self._build()
        self._timer = QTimer()
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self._refresh_reception)
        self._export_timer = QTimer()
        self._export_timer.setSingleShot(True)
        self._export_timer.setInterval(500)
        self._export_timer.timeout.connect(self._do_export_html)

    def load(self, meeting_id: int | None):
        self._meeting_id = meeting_id
        self._load_reception()

    def start_timer(self):
        self._timer.start()

    def stop_timer(self):
        self._timer.stop()

    # ─── UI構築 ────────────────────────────────────────────

    def _build(self):
        layout = QVBoxLayout(self)

        count_grp = QGroupBox("当日受付集計（3秒ごと自動更新）")
        count_layout = QVBoxLayout(count_grp)
        count_row = QHBoxLayout()
        self._lbl_attend   = count_label("出席: 0",   "success")
        self._lbl_proxy    = count_label("代理: 0",   "info")
        self._lbl_delegate = count_label("委任: 0",   "warning")
        self._lbl_absent   = count_label("欠席: 0",   "danger")
        self._lbl_pending  = count_label("未受付: 0", "text_muted")
        self._lbl_total    = count_label("合計: 0",   "accent", bold=True)
        for lbl in [self._lbl_attend, self._lbl_proxy, self._lbl_delegate,
                    self._lbl_absent, self._lbl_pending, self._lbl_total]:
            count_row.addWidget(lbl)
        self._event_only_hidden = [
            self._lbl_proxy, self._lbl_delegate, self._lbl_absent]
        count_row.addStretch()
        count_layout.addLayout(count_row)
        self._lbl_voting = QLabel(
            "議決権数: 0 ＝ 当日出席者数（出席 0 ＋ 代理 0）＋ 委任 0 － 監事の出席者数 0")
        voting_font = self._lbl_voting.font()
        voting_font.setBold(True)
        self._lbl_voting.setFont(voting_font)
        style(self._lbl_voting, "color: ${purple}; padding: 4px;")
        count_layout.addWidget(self._lbl_voting)
        layout.addWidget(count_grp)

        search_row = QHBoxLayout()
        lbl_search = QLabel("検索:")
        lbl_search.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        search_row.addWidget(lbl_search)
        search_row.addStretch(1)
        self._search = QLineEdit()
        self._search.setPlaceholderText("事業所名・氏名・会員番号")
        self._search.textChanged.connect(self._filter_reception)
        _sf = self._search.font()
        _sf.setPointSize(_sf.pointSize() + 3)
        self._search.setFont(_sf)
        self._search.setMinimumHeight(self._search.sizeHint().height() * 2)
        from app.ui.widgets.search_style import style_search_input
        style_search_input(self._search, max_width=320)
        search_row.addWidget(self._search, 2)
        search_row.addStretch(1)
        btn_font_down = QPushButton("A-")
        btn_font_down.setFixedWidth(36)
        btn_font_down.setToolTip("文字を小さくする")
        btn_font_down.clicked.connect(lambda: self._adjust_rec_font(-1))
        btn_font_up = QPushButton("A+")
        btn_font_up.setFixedWidth(36)
        btn_font_up.setToolTip("文字を大きくする")
        btn_font_up.clicked.connect(lambda: self._adjust_rec_font(1))
        search_row.addWidget(btn_font_down)
        search_row.addWidget(btn_font_up)
        self._btn_import = QPushButton("受付結果をCSVから取り込む")
        self._btn_import.setToolTip(
            "事前入力の「CSV出力」と同じ形式のファイルを、当日受付に反映します")
        self._btn_import.clicked.connect(self._import_reception_csv)
        self._btn_import.setVisible(not self._readonly)
        search_row.addWidget(self._btn_import)
        self._btn_undo_import = QPushButton("直前の取り込みを取り消す")
        self._btn_undo_import.clicked.connect(self._undo_reception_import)
        self._btn_undo_import.setVisible(not self._readonly)
        self._btn_undo_import.setEnabled(False)
        search_row.addWidget(self._btn_undo_import)
        btn_excel = QPushButton("当日受付をExcel出力")
        btn_excel.clicked.connect(self._export_reception_xlsx)
        search_row.addWidget(btn_excel)
        layout.addLayout(search_row)

        minutes_row = QHBoxLayout()
        self._minutes_label = QLabel("議事録用氏名:")
        minutes_row.addWidget(self._minutes_label)
        self._minutes_text = QLineEdit()
        self._minutes_text.setReadOnly(True)
        self._minutes_text.setPlaceholderText(
            "当日受付で出席・代理・委任を入力すると、ここに1行で表示されます")
        minutes_row.addWidget(self._minutes_text, 1)
        self._btn_copy_minutes = QPushButton("テキストをコピー")
        self._btn_copy_minutes.clicked.connect(self._copy_minutes_text)
        minutes_row.addWidget(self._btn_copy_minutes)
        layout.addLayout(minutes_row)

        body_row = QHBoxLayout()
        body_row.setSpacing(6)

        photo_w = QWidget()
        photo_w.setFixedWidth(112)
        photo_vl = QVBoxLayout(photo_w)
        photo_vl.setContentsMargins(0, 0, 4, 0)
        photo_vl.setSpacing(2)
        self._rec_photo_label = QLabel()
        self._rec_photo_label.setFixedSize(96, 120)
        self._rec_photo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        style(
            self._rec_photo_label,
            "border: 1px solid ${photo_border}; background: ${photo_bg}; color: ${text_faint};")
        self._rec_photo_label.setText("写真なし")
        self._rec_name_label = QLabel("")
        self._rec_name_label.setWordWrap(True)
        self._rec_name_label.setFixedWidth(106)
        self._rec_name_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        style(self._rec_name_label, "font-size: 10px; color: ${text};")
        photo_vl.addWidget(self._rec_photo_label)
        photo_vl.addWidget(self._rec_name_label)
        photo_vl.addStretch()
        body_row.addWidget(photo_w)

        _rec_headers = ["会員番号", "委員会役職", "会議所役職", "事業所名", "役職名", "氏名",
                        "事前", "当日受付", "代理情報"]
        self._rec_table = _ReceptionTable(0, len(_rec_headers))
        self._rec_table.setHorizontalHeaderLabels(_rec_headers)
        h = self._rec_table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        from app.ui.widgets.table_header_style import style_table_header
        style_table_header(self._rec_table)
        from app.ui.widgets.column_visibility import setup_column_visibility_menu
        setup_column_visibility_menu(
            self._rec_table, _rec_headers, "reception_table_v2", self)
        self._rec_table.setColumnWidth(0, 80)
        self._rec_table.setColumnWidth(_REC_COMMITTEE_ROLE_COL, 100)
        self._rec_table.setColumnWidth(_REC_POSITION_COL, 120)
        self._rec_table.setColumnWidth(_REC_ORG_COL, 200)
        self._rec_table.setColumnWidth(_REC_TITLE_COL, 100)
        self._rec_table.setColumnWidth(_REC_NAME_COL, 100)
        self._rec_table.setColumnWidth(_REC_STATUS_COL, 70)
        self._rec_table.setColumnWidth(_REC_ACTUAL_COL, 90)
        self._rec_table.setColumnWidth(_REC_PROXY_COL, 160)
        self._rec_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._rec_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._rec_table.currentCellChanged.connect(
            lambda row, _col, _pr, _pc: self._update_reception_photo(row))
        _sys_pt = self._rec_table.font().pointSize()
        _saved_pt = get_font_size("reception_tab", _sys_pt + 3)
        _f = self._rec_table.font()
        _f.setPointSize(_saved_pt)
        self._rec_table.setFont(_f)
        _base_row = self._rec_table.verticalHeader().defaultSectionSize()
        self._rec_table.verticalHeader().setDefaultSectionSize(
            _base_row + (_saved_pt - _sys_pt) * 2)
        body_row.addWidget(self._rec_table, 1)
        layout.addLayout(body_row, 1)

    # ─── データ操作 ────────────────────────────────────────

    def _load_reception(self):
        selected_member_id = None
        current_row = self._rec_table.currentRow()
        if current_row >= 0 and self._rec_table.item(current_row, 0):
            selected_member_id = self._rec_table.item(
                current_row, 0).data(Qt.ItemDataRole.UserRole)
        if not self._meeting_id:
            self._rec_data = []
            self._update_rec_summary(
                {"出席": 0, "代理": 0, "委任": 0, "欠席": 0, "未受付": 0,
                 "合計": 0, "監事出席": 0, "議決権数": 0})
            self._minutes_text.clear()
            self._rec_table.setRowCount(0)
            self._rec_table.setColumnHidden(_REC_COMMITTEE_ROLE_COL, True)
            self._is_event = False
            self._btn_undo_import.setEnabled(False)
            self._apply_kind_layout()
            return
        session = get_session()
        try:
            self._rec_data = get_attendance_data(session, self._meeting_id)
            self._is_event = is_event(session, self._meeting_id)
            for d in self._rec_data:
                if (not self._is_event and d["status"] == "委任"
                        and not d.get("actual_status")):
                    update_actual_status(
                        session, self._meeting_id, d["member_id"], "委任")
                    d["actual_status"] = "委任"
            summary = get_reception_summary(session, self._meeting_id)
            is_committee = is_committee_meeting(session, self._meeting_id)
            self._btn_undo_import.setEnabled(
                load_reception_undo(session, self._meeting_id) is not None)
        finally:
            session.close()
        self._rec_table.setColumnHidden(_REC_COMMITTEE_ROLE_COL, not is_committee)
        self._apply_kind_layout()

        self._update_rec_summary(summary)
        self._minutes_text.setText(format_minutes_attendee_text(self._rec_data))

        scrollbar = self._rec_table.verticalScrollBar()
        scroll_pos = scrollbar.value()
        self._rec_table.setUpdatesEnabled(False)
        self._rec_table.setRowCount(0)
        for d in self._rec_data:
            row = self._rec_table.rowCount()
            self._rec_table.insertRow(row)
            proxy_info = ""
            if d["status"] == "代理" or d.get("actual_status") == "代理":
                proxy_info = " ".join(
                    p for p in [d["proxy_title"], d["proxy_name"]] if p)
            effective = d.get("actual_status") or d["status"]
            bg = _STATUS_COLORS.get(effective)
            values = [d["member_number"], d.get("committee_role", ""),
                     d["position"], d["org_name"], d.get("title", ""),
                     d["name"], d["status"]]
            for col, val in enumerate(values):
                item = QTableWidgetItem(val)
                if bg:
                    item.setBackground(qcolor(bg))
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, d["member_id"])
                self._rec_table.setItem(row, col, item)
            actual = d.get("actual_status") or ""
            if self._readonly:
                item_actual = QTableWidgetItem(actual)
                if bg:
                    item_actual.setBackground(qcolor(bg))
                self._rec_table.setItem(row, _REC_ACTUAL_COL, item_actual)
            elif self._is_event:
                cb = QCheckBox()
                cb.blockSignals(True)
                cb.setChecked(actual == "出席")
                cb.blockSignals(False)
                mid = d["member_id"]
                cb.toggled.connect(
                    lambda checked, m=mid: self._save_actual_status(
                        m, "出席" if checked else ""))
                holder = QWidget()
                hl = QHBoxLayout(holder)
                hl.setContentsMargins(0, 0, 0, 0)
                hl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                hl.addWidget(cb)
                self._rec_table.setCellWidget(row, _REC_ACTUAL_COL, holder)
            else:
                combo = _NoWheelComboBox()
                combo.addItems(_ACTUAL_OPTIONS)
                combo.blockSignals(True)
                combo.setCurrentText(actual)
                combo.blockSignals(False)
                mid = d["member_id"]
                combo.currentTextChanged.connect(
                    lambda text, m=mid: self._save_actual_status(m, text))
                self._rec_table.setCellWidget(row, _REC_ACTUAL_COL, combo)
            item_proxy = QTableWidgetItem(proxy_info)
            if bg:
                item_proxy.setBackground(qcolor(bg))
            self._rec_table.setItem(row, _REC_PROXY_COL, item_proxy)
        self._rec_table.setUpdatesEnabled(True)
        scrollbar.setValue(scroll_pos)
        self._filter_reception()
        if selected_member_id is not None:
            for row in range(self._rec_table.rowCount()):
                item = self._rec_table.item(row, 0)
                if item and item.data(Qt.ItemDataRole.UserRole) == selected_member_id:
                    self._rec_table.selectRow(row)
                    break

    def _refresh_reception(self):
        if not self._meeting_id:
            return
        session = get_session()
        try:
            new_data = get_attendance_data(session, self._meeting_id)
            summary = get_reception_summary(session, self._meeting_id)
        finally:
            session.close()

        self._update_rec_summary(summary)
        self._minutes_text.setText(format_minutes_attendee_text(new_data))

        if len(new_data) != self._rec_table.rowCount():
            self._rec_data = new_data
            self._load_reception()
            return

        self._rec_data = new_data
        for row, d in enumerate(new_data):
            effective = d.get("actual_status") or d["status"]
            bg = _STATUS_COLORS.get(effective)
            qbg = qcolor(bg) if bg else None
            for col in [0, _REC_COMMITTEE_ROLE_COL, _REC_POSITION_COL, _REC_ORG_COL,
                       _REC_TITLE_COL, _REC_NAME_COL, _REC_STATUS_COL, _REC_PROXY_COL]:
                item = self._rec_table.item(row, col)
                if item:
                    if qbg:
                        item.setBackground(qbg)
                    else:
                        item.setData(Qt.ItemDataRole.BackgroundRole, None)
            new_val = d.get("actual_status") or ""
            if self._readonly:
                item_actual = self._rec_table.item(row, _REC_ACTUAL_COL)
                if item_actual and item_actual.text() != new_val:
                    item_actual.setText(new_val)
                    if qbg:
                        item_actual.setBackground(qbg)
            elif self._is_event:
                holder = self._rec_table.cellWidget(row, _REC_ACTUAL_COL)
                cb = holder.findChild(QCheckBox) if holder else None
                want = new_val == "出席"
                if cb and cb.isChecked() != want:
                    cb.blockSignals(True)
                    cb.setChecked(want)
                    cb.blockSignals(False)
            else:
                combo = self._rec_table.cellWidget(row, _REC_ACTUAL_COL)
                if combo and combo.currentText() != new_val:
                    combo.blockSignals(True)
                    combo.setCurrentText(new_val)
                    combo.blockSignals(False)
        self._filter_reception()

    def _apply_kind_layout(self):
        """イベントは出席チェックだけなので、代理・委任・欠席の集計、
        議決権数、議事録用氏名、代理情報の列を隠す。"""
        ev = self._is_event
        for lbl in self._event_only_hidden:
            lbl.setVisible(not ev)
        self._lbl_voting.setVisible(not ev)
        self._btn_import.setVisible(not ev and not self._readonly)
        self._btn_undo_import.setVisible(not ev and not self._readonly)
        self._minutes_label.setVisible(not ev)
        self._minutes_text.setVisible(not ev)
        self._btn_copy_minutes.setVisible(not ev)
        persisted_hidden = set(get_hidden_columns("reception_table_v2"))
        self._rec_table.setColumnHidden(
            _REC_PROXY_COL, ev or _REC_PROXY_COL in persisted_hidden)

    def _update_rec_summary(self, summary: dict):
        self._lbl_attend.setText(f"出席: {summary['出席']}")
        self._lbl_proxy.setText(f"代理: {summary['代理']}")
        self._lbl_delegate.setText(f"委任: {summary['委任']}")
        self._lbl_absent.setText(f"欠席: {summary['欠席']}")
        self._lbl_pending.setText(f"未受付: {summary['未受付']}")
        self._lbl_total.setText(f"合計: {summary['合計']}")
        self._lbl_voting.setText(
            f"議決権数: {summary['議決権数']} ＝ "
            f"当日出席者数（出席 {summary['出席']} ＋ 代理 {summary['代理']}）"
            f"＋ 委任 {summary['委任']} － 監事の出席者数 {summary['監事出席']}")

    def _import_reception_csv(self):
        if self._readonly or self._is_event:
            return
        if not self._meeting_id:
            QMessageBox.warning(self, "エラー", "会議を選択してください。")
            return
        resume_refresh = self._timer.isActive()
        self._timer.stop()
        try:
            self._run_reception_import(self._meeting_id)
        except Exception as error:
            QMessageBox.warning(
                self, "取り込みエラー",
                f"受付結果を取り込めませんでした。\n\n詳細：{error}")
        finally:
            if resume_refresh:
                self._timer.start()

    def _undo_reception_import(self):
        if self._readonly or self._is_event or not self._meeting_id:
            return
        meeting_id = self._meeting_id
        resume_refresh = self._timer.isActive()
        self._timer.stop()
        try:
            session = get_session()
            try:
                undo = load_reception_undo(session, meeting_id)
            finally:
                session.close()
            if undo is None:
                QMessageBox.information(
                    self, "取り込みの取り消し", "取り消せる取り込みがありません。")
                return
            answer = QMessageBox.question(
                self, "取り込みの取り消し",
                f"{undo['imported_at']}の取り込み（{len(undo['changes'])}名）を"
                "取り消して、取り込み前の当日受付と代理情報に戻しますか？\n\n"
                "取り込みの後に変更された会員は、そのまま残します。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            session = get_session()
            try:
                restored, kept = undo_reception_import(
                    session, meeting_id, self._staff_name)
            finally:
                session.close()
            self._load_reception()
            self._export_html_silent()
            message = f"{restored}名を取り込み前に戻しました。"
            if kept:
                message += f"\n{kept}名は取り込みの後に変更されていたため、そのままです。"
            QMessageBox.information(self, "完了", message)
        except Exception as error:
            QMessageBox.warning(
                self, "取り消しエラー",
                f"取り込みを取り消せませんでした。\n\n詳細：{error}")
        finally:
            if resume_refresh:
                self._timer.start()

    def _run_reception_import(self, meeting_id: int):
        path, _ = QFileDialog.getOpenFileName(
            self, "受付結果のCSVを選択", "", "CSV ファイル (*.csv)")
        if not path:
            return
        source = load_reception_csv(path)
        session = get_session()
        try:
            from app.database.models import Meeting
            meeting_name = session.get(Meeting, meeting_id).name
            plan = plan_reception_import(session, meeting_id, source)
        finally:
            session.close()
        if not self._confirm_reception_import(meeting_name, source, plan):
            return
        session = get_session()
        try:
            count = apply_reception_import(
                session, meeting_id, plan.changes, self._staff_name)
        finally:
            session.close()
        self._load_reception()
        self._export_html_silent()
        QMessageBox.information(self, "完了", f"{count}名の当日受付を反映しました。")

    def _confirm_reception_import(self, meeting_name, source, plan) -> bool:
        """取り込み内容を表示し、反映する場合にTrueを返す。"""
        counts = {s: sum(c.new_status == s for c in plan.changes)
                  for s in ("出席", "代理", "委任", "欠席")}
        lines = [f"取り込み先の会議：{meeting_name}"]
        if source.meeting_name and source.meeting_name != meeting_name:
            lines.append(
                f"※CSVの会議名「{source.meeting_name}」と異なります。"
                "会議の選択を確認してください。")
        lines += [
            "",
            f"反映する会員：{len(plan.changes)}名（"
            + "・".join(f"{k} {v}" for k, v in counts.items()) + "）",
            f"入力済みの当日受付を上書き：{len(plan.overwrites)}名",
            f"変更なし：{plan.unchanged}名",
            f"未回答のため反映しない：{plan.skipped}名",
            f"会議の対象に見つからない：{len(plan.not_found)}件",
            f"確認が必要で反映しない：{len(plan.problems)}件",
        ]
        details = []
        if plan.overwrites:
            details.append("【上書きする会員】\n" + "\n".join(
                f"{c.number} {c.name}：{c.old_status} → {c.new_status}"
                for c in plan.overwrites))
        if plan.not_found:
            details.append("【見つからない会員】\n" + "\n".join(plan.not_found))
        if plan.problems:
            details.append("【反映しない行】\n" + "\n".join(plan.problems))

        box = QMessageBox(self)
        box.setWindowTitle("受付結果の取り込み")
        box.setDetailedText("\n\n".join(details))
        if not plan.changes:
            box.setIcon(QMessageBox.Icon.Information)
            box.setText("\n".join(lines + ["", "反映する変更はありません。"]))
            box.setStandardButtons(QMessageBox.StandardButton.Ok)
            box.exec()
            return False
        box.setIcon(QMessageBox.Icon.Question)
        box.setText("\n".join(lines + ["", "当日受付に反映しますか？"]))
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    @guard_export(pause_refresh=True)
    def _export_reception_xlsx(self):
        if not self._meeting_id:
            QMessageBox.warning(self, "エラー", "会議を選択してください。")
            return
        session = get_session()
        try:
            from app.database.models import Meeting
            meeting = session.get(Meeting, self._meeting_id)
            default_name = build_attendance_export_filename(
                meeting.name if meeting else "会議", "当日")
        finally:
            session.close()
        path, _ = QFileDialog.getSaveFileName(
            self, "当日受付Excel保存", default_name, "Excel ファイル (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        session = get_session()
        try:
            export_reception_xlsx(session, self._meeting_id, path)
        finally:
            session.close()
        QMessageBox.information(self, "完了", f"当日受付データを保存しました。\n{path}")

    def _copy_minutes_text(self):
        text = self._minutes_text.text()
        if not text:
            QMessageBox.information(
                self, "議事録用氏名", "出席・代理・委任の受付データがありません。")
            return
        QApplication.clipboard().setText(text)
        QMessageBox.information(
            self, "議事録用氏名", "改行なしのテキストをコピーしました。")

    def _save_actual_status(self, member_id: int, actual_status: str):
        if not self._meeting_id:
            return
        session = get_session()
        try:
            old = next(
                (d.get("actual_status") or "" for d in self._rec_data
                 if d["member_id"] == member_id), "")
            if self._is_event:
                set_event_attendance(
                    session, self._meeting_id, member_id, actual_status == "出席")
            else:
                update_actual_status(
                    session, self._meeting_id, member_id, actual_status)
            if self._staff_name:
                create_log(session, self._meeting_id, member_id,
                           self._staff_name, old, actual_status)
            summary = get_reception_summary(session, self._meeting_id)
        finally:
            session.close()
        for item in self._rec_data:
            if item["member_id"] == member_id:
                item["actual_status"] = actual_status
                if self._is_event:
                    item["status"] = "出席" if actual_status == "出席" else "未回答"
                break
        self._update_rec_summary(summary)
        self._minutes_text.setText(format_minutes_attendee_text(self._rec_data))
        self._export_html_silent()

    def _export_html_silent(self):
        self._export_timer.start()

    def _do_export_html(self):
        from app.utils.app_config import get_html_export_path
        path = get_html_export_path()
        if not path:
            return
        try:
            from app.services.html_export_service import export_attendance_html
            export_attendance_html(path)
        except Exception:
            pass

    def _filter_reception(self):
        keyword = to_katakana(self._search.text().strip())
        for row in range(self._rec_table.rowCount()):
            if not keyword:
                self._rec_table.setRowHidden(row, False)
                continue
            if row >= len(self._rec_data):
                self._rec_table.setRowHidden(row, False)
                continue
            d = self._rec_data[row]
            visible = (
                keyword in to_katakana(d.get("org_name", ""))
                or keyword in to_katakana(d.get("org_kana", ""))
                or keyword in to_katakana(d.get("name", ""))
                or keyword in d.get("member_number", "")
                or keyword in to_katakana(d.get("position", ""))
            )
            self._rec_table.setRowHidden(row, not visible)

    def _adjust_rec_font(self, delta: int):
        f = self._rec_table.font()
        new_size = max(6, f.pointSize() + delta)
        f.setPointSize(new_size)
        self._rec_table.setFont(f)
        vh = self._rec_table.verticalHeader()
        vh.setDefaultSectionSize(max(20, vh.defaultSectionSize() + delta * 2))
        set_font_size("reception_tab", new_size)

    def _update_reception_photo(self, row: int):
        if row < 0:
            self._rec_photo_label.setText("写真なし")
            self._rec_photo_label.setPixmap(QPixmap())
            self._rec_name_label.clear()
            return
        item = self._rec_table.item(row, 0)
        if not item:
            return
        member_id = item.data(Qt.ItemDataRole.UserRole)
        if not member_id:
            return
        session = get_session()
        try:
            from app.database.models import Member
            from app.services.photo_service import bytes_to_pixmap
            m = session.get(Member, member_id)
            if m and m.photo_full:
                pix = bytes_to_pixmap(m.photo_full)
                if pix:
                    pix = pix.scaled(96, 120,
                                     Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
                    self._rec_photo_label.setPixmap(pix)
                    self._rec_photo_label.setText("")
                else:
                    self._rec_photo_label.clear()
                    self._rec_photo_label.setText("写真なし")
            else:
                self._rec_photo_label.clear()
                self._rec_photo_label.setText("写真なし")
            if m:
                self._rec_name_label.setText(f"{m.organization_name}\n{m.name}")
            else:
                self._rec_name_label.clear()
        finally:
            session.close()
