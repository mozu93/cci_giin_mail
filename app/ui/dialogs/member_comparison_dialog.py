from pathlib import Path

from PyQt6.QtCore import Qt, QStandardPaths, QItemSelectionModel, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QLineEdit,
    QFileDialog, QMessageBox, QCheckBox, QTableWidget, QTableWidgetItem, QHeaderView,
)
from sqlalchemy.exc import SQLAlchemyError

from app.database.connection import get_session
from app.services.member_service import get_members
from app.services.member_comparison_service import (
    FIELDS, STATUSES, MATCHED, DIFFERENT, load_comparison_csv, compare_members,
    export_comparison_csv, apply_comparison_updates,
)
from app.ui.theme import qcolor


class MemberComparisonDialog(QDialog):
    data_changed = pyqtSignal()

    def __init__(self, parent=None, staff_name=""):
        super().__init__(parent)
        self.setWindowTitle("TOASデータと照合")
        self.resize(1060, 730)
        self._result = None
        self._source = None
        self._staff_name = staff_name
        layout = QVBoxLayout(self)
        description = QLabel(
            "TOASから出力したCSVと、アプリの在任中の名簿全体を比較します。\n"
            "事業所コード＝会員番号で照合し、事業所名・役職名・氏名・会議所役職を確認します。\n"
            "全角半角・空白と番号の先頭ゼロの差は無視します。\n"
            "「相違あり」の行を選択して、TOASの値をアプリへ反映できます。TOASの元CSVは変更しません。")
        description.setWordWrap(True)
        layout.addWidget(description)
        file_row = QHBoxLayout()
        self._path = QLineEdit()
        self._path.setReadOnly(True)
        self._path.setPlaceholderText("TOASから出力した議員一覧のCSV")
        browse = QPushButton("TOASのCSVを選んで照合")
        browse.clicked.connect(self._browse)
        file_row.addWidget(self._path, 1)
        file_row.addWidget(browse)
        layout.addLayout(file_row)
        self._summary = QLabel("TOASのCSVを選択してください。")
        self._summary.setWordWrap(True)
        self._summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._summary)
        self._show_matches = QCheckBox("一致したデータも表示する")
        self._show_matches.toggled.connect(self._populate)
        layout.addWidget(self._show_matches)
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["状態", "会員番号", "事業所名", "氏名", "相違項目・確認事項", "CSV行"])
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(2, 230)
        self._table.setColumnWidth(3, 120)
        self._table.itemSelectionChanged.connect(self._select_row)
        layout.addWidget(self._table, 1)
        layout.addWidget(QLabel("行を選択すると、アプリとTOASの値を比較できます。Ctrl・Shiftキーで複数選択できます。"))
        self._details = QTableWidget(0, 4)
        self._details.setHorizontalHeaderLabels(["項目", "アプリ", "TOAS", "判定"])
        self._details.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for column in (1, 2):
            self._details.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self._details.setMaximumHeight(210)
        layout.addWidget(self._details)
        self._note = QLabel("")
        self._note.setWordWrap(True)
        self._note.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._note)
        reason_row = QHBoxLayout()
        reason_row.addWidget(QLabel("変更理由"))
        self._reason = QLineEdit("TOASデータとの照合結果を反映")
        self._reason.textChanged.connect(self._update_action_state)
        reason_row.addWidget(self._reason)
        layout.addLayout(reason_row)
        buttons = QHBoxLayout()
        self._select_all = QPushButton("相違をすべて選択")
        self._select_all.setEnabled(False)
        self._select_all.clicked.connect(self._select_differences)
        self._apply = QPushButton("選択した相違をアプリへ反映")
        self._apply.setEnabled(False)
        self._apply.clicked.connect(self._apply_selected)
        self._export = QPushButton("全照合結果をCSV保存")
        self._export.setEnabled(False)
        self._export.clicked.connect(self._export_result)
        close = QPushButton("閉じる")
        close.clicked.connect(self.accept)
        buttons.addWidget(self._select_all)
        buttons.addWidget(self._apply)
        buttons.addWidget(self._export)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def _browse(self):
        directory = str(Path(self._path.text()).parent) if self._path.text() else (
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation))
        path, _ = QFileDialog.getOpenFileName(
            self, "TOASから出力した議員一覧のCSVを選択", directory, "CSVファイル (*.csv *.CSV *.Csv)")
        if path:
            self._compare_file(path)

    def _compare_file(self, path):
        self._path.setText(path)
        self._result = None
        self._source = None
        self._export.setEnabled(False)
        self._populate()
        try:
            source = load_comparison_csv(path)
            session = get_session()
            try:
                members = get_members(session, active_only=True)
                self._result = compare_members(source, members)
                self._source = source
            finally:
                session.close()
        except (OSError, ValueError, SQLAlchemyError) as error:
            self._summary.setText("照合できませんでした。TOASのCSVと接続状態を確認してください。")
            QMessageBox.warning(self, "照合エラー", str(error))
            return
        self._display_result()

    def _display_result(self):
        result = self._result
        counts = result.counts
        outcome = "すべて一致しています。" if result.is_match else "確認が必要なデータがあります。"
        self._summary.setText(
            f"{outcome}\n在任中のアプリ名簿：{result.app_count}件 ／ TOAS：{result.source_count}件\n" +
            " ／ ".join(f"{status}：{counts[status]}件" for status in STATUSES) +
            ("\nTOASのCSVに会議所役職の列がないため、3項目を比較しました。"
             if "position_name" not in result.fields else ""))
        self._export.setEnabled(True)
        self._populate()

    def _populate(self):
        self._table.setRowCount(0)
        self._details.setRowCount(0)
        self._note.clear()
        self._update_action_state()
        if self._result is None:
            return
        for index, row in enumerate(self._result.rows):
            if row.status == MATCHED and not self._show_matches.isChecked():
                continue
            table_row = self._table.rowCount()
            self._table.insertRow(table_row)
            values = [row.status, row.number,
                      row.source.get("organization_name") or row.app.get("organization_name", ""),
                      row.source.get("name") or row.app.get("name", ""),
                      "・".join(FIELDS[field] for field in row.differences) or row.note,
                      ", ".join(map(str, row.lines))]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self._table.setItem(table_row, column, item)
            self._table.item(table_row, 0).setData(Qt.ItemDataRole.UserRole, index)
        if self._table.rowCount():
            self._table.selectRow(0)

    def _select_row(self):
        self._update_action_state()
        self._details.setRowCount(0)
        self._note.clear()
        selected = self._table.currentRow()
        if selected < 0 or self._result is None or self._table.item(selected, 0) is None:
            return
        row = self._result.rows[self._table.item(selected, 0).data(Qt.ItemDataRole.UserRole)]
        for field in self._result.fields:
            index = self._details.rowCount()
            self._details.insertRow(index)
            verdict = ("要確認" if row.status == "要確認" else
                       "比較対象なし" if not row.app or not row.source else
                       "相違あり" if field in row.differences else "一致")
            for column, value in enumerate((FIELDS[field], row.app.get(field, ""),
                                             row.source.get(field, ""), verdict)):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if field in row.differences:
                    item.setBackground(qcolor("danger_fill"))
                self._details.setItem(index, column, item)
        self._details.resizeRowsToContents()
        self._note.setText(row.note)

    def _selected_update_indexes(self):
        if self._result is None:
            return []
        indexes = [self._table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
                   for index in self._table.selectionModel().selectedRows()
                   if self._table.item(index.row(), 0) is not None]
        return sorted(index for index in indexes
                      if self._result.rows[index].status == DIFFERENT)

    def _update_action_state(self):
        if not hasattr(self, "_apply"):
            return
        count = len(self._selected_update_indexes())
        self._apply.setText(f"選択した相違{count}件をアプリへ反映")
        self._apply.setEnabled(count > 0 and bool(self._reason.text().strip()))
        self._select_all.setEnabled(
            self._result is not None and self._result.counts[DIFFERENT] > 0)

    def _select_differences(self):
        self._table.clearSelection()
        if self._result is None:
            return
        for row in range(self._table.rowCount()):
            index = self._table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            if self._result.rows[index].status == DIFFERENT:
                self._table.selectionModel().select(
                    self._table.model().index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)

    def _confirm_updates(self, indexes):
        details = []
        for index in indexes:
            row = self._result.rows[index]
            details.append(f"会員番号 {row.number} ／ {row.app.get('organization_name', '')}")
            for field in row.differences:
                details.append(f"  {FIELDS[field]}：{row.app[field] or '（空欄）'} → {row.source[field] or '（空欄）'}")
        confirmation = QMessageBox(self)
        confirmation.setWindowTitle("TOASデータをアプリへ反映")
        confirmation.setIcon(QMessageBox.Icon.Question)
        confirmation.setTextFormat(Qt.TextFormat.PlainText)
        confirmation.setText(f"選択した「相違あり」{len(indexes)}件を、TOASの値で修正しますか？")
        confirmation.setInformativeText(
            "相違がある事業所名・役職名・氏名・会議所役職を修正し、変更履歴を記録します。\n"
            f"変更理由：{self._reason.text().strip()}\n"
            "「詳細を表示」で変更前後の全内容を確認できます。TOASの元CSVは変更しません。")
        confirmation.setDetailedText("\n".join(details))
        confirmation.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        confirmation.setDefaultButton(QMessageBox.StandardButton.No)
        return confirmation.exec() == QMessageBox.StandardButton.Yes

    def _apply_selected(self):
        indexes = self._selected_update_indexes()
        if not indexes or not self._reason.text().strip() or not self._confirm_updates(indexes):
            return
        session = get_session()
        try:
            count = apply_comparison_updates(
                session, self._result, indexes, self._staff_name, self._reason.text())
        except (ValueError, SQLAlchemyError) as error:
            QMessageBox.warning(self, "反映エラー", str(error))
            return
        finally:
            session.close()
        self.data_changed.emit()
        session = get_session()
        try:
            self._result = compare_members(self._source, get_members(session, active_only=True))
        except SQLAlchemyError as error:
            self._result = None
            self._export.setEnabled(False)
            self._populate()
            self._summary.setText(f"{count}件を修正しました。もう一度CSVを選んで照合してください。")
            QMessageBox.warning(self, "再照合エラー", str(error))
            return
        finally:
            session.close()
        self._display_result()
        QMessageBox.information(self, "反映完了", f"アプリの名簿{count}件を修正し、変更履歴を記録しました。")

    def _export_result(self):
        if self._result is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "全照合結果をCSV保存", "TOAS_照合結果.csv", "CSVファイル (*.csv)")
        if not path:
            return
        try:
            export_comparison_csv(self._result, path)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "保存エラー", str(error))
            return
        QMessageBox.information(self, "保存完了", "全照合結果をCSVに保存しました。")
