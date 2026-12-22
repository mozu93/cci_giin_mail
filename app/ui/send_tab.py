import os
import glob
import time
from PyQt6.QtWidgets import (
    QWidget, QDialog, QVBoxLayout, QHBoxLayout, QScrollArea,
    QGroupBox, QFormLayout, QComboBox, QLabel,
    QPushButton, QCheckBox, QLineEdit, QTextEdit,
    QProgressBar, QFileDialog, QMessageBox, QInputDialog,
    QRadioButton, QButtonGroup,
    QSplitter, QGridLayout,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from app.database.connection import get_session
from app.services.member_service import get_members, sort_members_by_committee_role
from app.services.template_service import (
    get_templates, get_template, create_template, update_template
)
from app.services.signature_service import get_signatures, get_default_signature
from app.services.position_service import get_positions
from app.services.committee_service import get_committees
from app.services.division_service import get_divisions
from app.services.staff_service import get_staff_by_name
from app.services.email_service import (
    compile_send_targets, send_mail, send_test_mail, get_access_token,
    total_attachment_size, ATTACHMENT_SIZE_LIMIT_BYTES,
    apply_test_mode, parse_recipient_addresses,
)
from app.services.send_job_service import create_job, start_job, finish_job, add_log
from app.utils.app_config import get_config, save_config, get_graph_config
from app.ui.recipient_panel import RecipientPanel
from app.utils.validators import is_valid_email
from app.ui.theme import style


_BASE_PLACEHOLDERS = ["{事業所名}", "{役職名}", "{氏名}", "{会議所役職名}"]
_MERGE_PLACEHOLDERS = ["{col1}", "{col2}", "{col3}", "{col4}", "{col5}"]


class _NoWheelComboBox(QComboBox):
    def wheelEvent(self, event):
        event.ignore()


def _dev_tools_enabled() -> bool:
    return os.environ.get("CCI_MAIL_DEV_TOOLS") == "1"


_SEND_INTERVAL_SECONDS = 2.0


def _split_oversized_targets(targets: list[dict]) -> tuple[list[dict], list[dict]]:
    """添付合計サイズが上限を超えるターゲットを分離する。
    戻り値: (上限内のターゲット, 上限超過のターゲット)
    """
    ok, oversized = [], []
    for t in targets:
        if total_attachment_size(t.get("attachments", [])) > ATTACHMENT_SIZE_LIMIT_BYTES:
            oversized.append(t)
        else:
            ok.append(t)
    return ok, oversized


def _duplicate_recipient_groups(targets: list[dict]) -> list[list[dict]]:
    """同じメールアドレスへ複数回送信されるターゲットを返す。"""
    grouped: dict[str, list[dict]] = {}
    for target in targets:
        address = target.get("to_address", "").strip()
        if address:
            grouped.setdefault(address.casefold(), []).append(target)
    return [items for items in grouped.values() if len(items) > 1]


def _recipient_conflicts(targets: list[dict]) -> list[str]:
    """1通のTo/CC/BCC内にある重複宛先を、人が確認できる文言で返す。"""
    conflicts = []
    for target in targets:
        seen: dict[str, str] = {}
        recipients = [
            ("To", [target.get("to_address", "")]),
            ("CC", target.get("cc_addresses", [])),
            ("BCC", target.get("bcc_addresses", [])),
        ]
        for role, addresses in recipients:
            for address in addresses:
                normalized = address.strip().casefold()
                if not normalized:
                    continue
                if normalized in seen:
                    conflicts.append(
                        f"{target.get('org_name', '')}: {address.strip()} "
                        f"（{seen[normalized]}と{role}で重複）")
                else:
                    seen[normalized] = role
    return conflicts


def _cross_company_recipient_conflicts(members: list) -> list[str]:
    """名簿アドレスが複数企業に登録されている場合、その組み合わせを返す。"""
    owners: dict[str, tuple[int, str, str]] = {}
    conflicts = []
    reported: set[tuple[str, int, int]] = set()
    for member in members:
        for email in member.email_addresses:
            address = email.address.strip()
            normalized = address.casefold()
            if not normalized:
                continue
            previous = owners.get(normalized)
            if previous and previous[0] != member.id:
                key = (normalized, previous[0], member.id)
                if key not in reported:
                    conflicts.append(
                        f"{address}: {previous[1]} と {member.organization_name}")
                    reported.add(key)
            else:
                owners[normalized] = (
                    member.id, member.organization_name, address)
    return conflicts


def _validate_company_attachment_rule(rule: str) -> None:
    """会社別ファイルが必ず会員番号から始まる安全なルールか検証する。"""
    if not rule.startswith("{会員番号}_"):
        raise ValueError(
            "会社別添付のファイル名ルールは「{会員番号}_」で始めてください。")
    if "/" in rule or "\\" in rule or ".." in rule:
        raise ValueError(
            "会社別添付のファイル名ルールにフォルダ指定や「..」は使用できません。")


def _validate_company_attachment_files(
        attach_rows: list[dict], folder: str, selected_numbers: set[str]) -> None:
    """会社別添付が選択フォルダ内かつ該当会員番号のファイルか再検証する。"""
    if not attach_rows:
        return
    if not folder:
        raise ValueError("会社別添付のフォルダ情報がありません。再設定してください。")

    root = os.path.normcase(os.path.realpath(folder))
    problems = []
    for row in attach_rows:
        member_number = str(row.get("member_number", ""))
        if member_number not in selected_numbers:
            continue
        if "/" in member_number or "\\" in member_number or ".." in member_number:
            problems.append(f"会員番号がファイル名に使用できません: {member_number}")
            continue
        expected_prefix = f"{member_number}_".casefold()
        for filepath in row.get("filepaths", []):
            resolved = os.path.normcase(os.path.realpath(filepath))
            try:
                inside_folder = os.path.commonpath([root, resolved]) == root
            except ValueError:
                inside_folder = False
            filename_matches = os.path.basename(filepath).casefold().startswith(
                expected_prefix)
            if not inside_folder or not filename_matches:
                problems.append(
                    f"{member_number}: {os.path.basename(filepath) or filepath}")
    if problems:
        details = "、".join(problems[:10])
        if len(problems) > 10:
            details += f" ほか{len(problems) - 10}件"
        raise ValueError(
            "別企業のファイルが添付される可能性があるため送信できません。"
            f"会社別添付を再設定してください: {details}")


_CONSECUTIVE_ERROR_LIMIT = 5


def _log_skipped_remaining(session, job_id, targets, start_index) -> int:
    """targets[start_index:] を送信ログにskipとして記録する。戻り値: 記録した件数"""
    for t in targets[start_index:]:
        add_log(session, job_id, t.get("member_id"), t.get("to_address", ""),
                t.get("subject", ""), "skip",
                cc_addresses=t.get("cc_addresses", []),
                bcc_addresses=t.get("bcc_addresses", []))
    return len(targets) - start_index


class _SendWorker(QThread):
    progress = pyqtSignal(int, int, str)
    finished = pyqtSignal(int, int, int)

    def __init__(self, targets: list[dict], graph_config: dict, job_id: int,
                access_token: str):
        super().__init__()
        self._targets = targets
        self._graph_config = graph_config
        self._job_id = job_id
        self._access_token = access_token
        self._cancelled = False

    def request_cancel(self):
        self._cancelled = True

    def run(self):
        session = get_session()
        try:
            success = error = skip = 0
            consecutive_errors = 0
            total = len(self._targets)
            for i, t in enumerate(self._targets, 1):
                if self._cancelled:
                    remaining = _log_skipped_remaining(
                        session, self._job_id, self._targets, i - 1)
                    skip += remaining
                    self.progress.emit(
                        total, total, f"中止しました（残り{remaining}件は未送信）")
                    break
                to_addr = t["to_address"]
                if not to_addr:
                    add_log(session, self._job_id, t.get("member_id"),
                            "", t["subject"], "skip",
                            cc_addresses=t.get("cc_addresses", []),
                            bcc_addresses=t.get("bcc_addresses", []))
                    skip += 1
                    self.progress.emit(i, total, f"スキップ: {t['org_name']}")
                    continue
                try:
                    mail_options = {"access_token": self._access_token}
                    if t.get("cc_addresses"):
                        mail_options["cc_addresses"] = t["cc_addresses"]
                    if t.get("bcc_addresses"):
                        mail_options["bcc_addresses"] = t["bcc_addresses"]
                    send_mail(self._graph_config, to_addr, t["subject"],
                              t["body"], t.get("attachments", []),
                              **mail_options)
                    add_log(session, self._job_id, t.get("member_id"),
                            to_addr, t["subject"], "success",
                            cc_addresses=t.get("cc_addresses", []),
                            bcc_addresses=t.get("bcc_addresses", []))
                    success += 1
                    consecutive_errors = 0
                    self.progress.emit(i, total, f"送信済: {t['org_name']}")
                except Exception as e:
                    add_log(session, self._job_id, t.get("member_id"),
                            to_addr, t["subject"], "error", str(e),
                            cc_addresses=t.get("cc_addresses", []),
                            bcc_addresses=t.get("bcc_addresses", []))
                    error += 1
                    consecutive_errors += 1
                    self.progress.emit(i, total, f"エラー: {t['org_name']} — {e}")
                    if consecutive_errors >= _CONSECUTIVE_ERROR_LIMIT:
                        remaining = _log_skipped_remaining(
                            session, self._job_id, self._targets, i)
                        skip += remaining
                        self.progress.emit(
                            total, total,
                            f"エラーが{_CONSECUTIVE_ERROR_LIMIT}件連続したため中断しました"
                            f"（残り{remaining}件は未送信）")
                        break
                if i < total and not self._cancelled:
                    time.sleep(_SEND_INTERVAL_SECONDS)
            self.finished.emit(success, error, skip)
        finally:
            session.close()


class SendTab(QWidget):
    def __init__(self, staff_name: str = ""):
        super().__init__()
        self._staff_name = staff_name
        self._merge_data: dict[str, dict] = {}
        self._col_labels: dict[str, str] = {}
        self._common_attachments: list[str] = []
        self._individual_folder: str = ""
        self._attach_list: list[dict] = []
        self._members: list = []
        self._signatures: list = []
        self._build()

    # ──────────────────────────────────────────────────────
    # UI構築
    # ──────────────────────────────────────────────────────

    def _build(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(4, 4, 4, 4)
        main_layout.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        self._recipient = RecipientPanel()
        splitter.addWidget(self._recipient)
        splitter.addWidget(self._build_left_column())

        splitter.setSizes([380, 380])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)

        main_layout.addWidget(splitter)

        self._load_combos()

    def _build_left_column(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setSpacing(8)
        layout.setContentsMargins(4, 4, 4, 4)

        btn_clear = QPushButton("すべてクリア")
        btn_clear.clicked.connect(self._clear_all)
        layout.addWidget(btn_clear)

        sections = [self._build_step1(), self._build_step2()]
        if _dev_tools_enabled():
            sections.append(self._build_merge_section())
        sections.append(self._build_attach_section())
        sections.append(self._build_final_section())
        for i, grp in enumerate(sections, 1):
            grp.setTitle(f"Step {i}：{grp.title()}")
            layout.addWidget(grp)
        layout.addStretch()

        scroll.setWidget(inner)
        return scroll

    def _build_step1(self) -> QGroupBox:
        grp = QGroupBox("宛先条件")
        layout = QVBoxLayout(grp)

        mode_row = QHBoxLayout()
        self._rb_by_list = QRadioButton("名簿から選択")
        self._rb_by_pos = QRadioButton("役職で選ぶ")
        self._rb_by_committee = QRadioButton("委員会で選ぶ")
        self._rb_by_division = QRadioButton("部会長で選ぶ")
        self._rb_by_attend = QRadioButton("会議の出欠で選ぶ")
        self._rb_by_numbers = QRadioButton("会員番号一覧から選ぶ")
        bg = QButtonGroup(self)
        bg.addButton(self._rb_by_list)
        bg.addButton(self._rb_by_pos)
        bg.addButton(self._rb_by_committee)
        bg.addButton(self._rb_by_division)
        bg.addButton(self._rb_by_attend)
        bg.addButton(self._rb_by_numbers)
        self._rb_by_list.toggled.connect(self._on_mode_change)
        self._rb_by_pos.toggled.connect(self._on_mode_change)
        self._rb_by_committee.toggled.connect(self._on_mode_change)
        self._rb_by_division.toggled.connect(self._on_mode_change)
        self._rb_by_attend.toggled.connect(self._on_mode_change)
        self._rb_by_numbers.toggled.connect(self._on_mode_change)
        mode_row.addWidget(self._rb_by_list)
        mode_row.addWidget(self._rb_by_pos)
        mode_row.addWidget(self._rb_by_committee)
        mode_row.addWidget(self._rb_by_attend)
        mode_row.addWidget(self._rb_by_numbers)
        mode_row.addStretch()
        layout.addLayout(mode_row)
        layout.addWidget(self._rb_by_division)

        self._division_panel = QWidget()
        dp = QVBoxLayout(self._division_panel)
        dp.setContentsMargins(0, 0, 0, 0)
        self._all_division_chairs = QCheckBox("全部会長を選択")
        self._all_division_chairs.toggled.connect(self._on_division_select)
        dp.addWidget(self._all_division_chairs)
        self._division_grid = QGridLayout()
        self._division_checks = {}
        self._divisions = []
        dp.addLayout(self._division_grid)
        dp.addWidget(QLabel("設定の「役職・委員会・部会管理」で部会名と部会長を登録できます。"))
        self._division_panel.setVisible(False)
        layout.addWidget(self._division_panel)

        self._pos_panel = QWidget()
        pp = QVBoxLayout(self._pos_panel)
        pp.setContentsMargins(0, 0, 0, 0)
        pp.addWidget(QLabel("会議所役職（複数選択可）："))
        self._pos_row = QHBoxLayout()
        self._pos_checks: dict[int, QCheckBox] = {}
        pp.addLayout(self._pos_row)
        self._pos_panel.setVisible(False)
        layout.addWidget(self._pos_panel)

        self._committee_panel = QWidget()
        cp = QVBoxLayout(self._committee_panel)
        cp.setContentsMargins(0, 0, 0, 0)
        cp.addWidget(QLabel("委員会（複数選択可）："))
        self._committee_row = QHBoxLayout()
        self._committee_checks: dict[int, QCheckBox] = {}
        cp.addLayout(self._committee_row)

        crow = QHBoxLayout()
        crow.addWidget(QLabel("役割で絞り込み（未選択時は全員）："))
        self._committee_role_checks: dict[str, QCheckBox] = {}
        for role in ("担当副会頭", "委員長", "副委員長"):
            cb = QCheckBox(role)
            cb.stateChanged.connect(self._on_committee_select)
            crow.addWidget(cb)
            self._committee_role_checks[role] = cb
        crow.addStretch()
        cp.addLayout(crow)

        self._committee_panel.setVisible(False)
        layout.addWidget(self._committee_panel)

        self._attend_panel = QWidget()
        ap = QVBoxLayout(self._attend_panel)
        ap.setContentsMargins(0, 0, 0, 0)
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("会議:"))
        self._meeting_combo = _NoWheelComboBox()
        self._meeting_combo.currentIndexChanged.connect(self._on_attend_filter)
        mrow.addWidget(self._meeting_combo, 1)
        ap.addLayout(mrow)
        source_row = QHBoxLayout()
        source_row.addWidget(QLabel("参照元:"))
        self._attend_source_combo = _NoWheelComboBox()
        self._attend_source_combo.addItem("事前入力", "pre_entry")
        self._attend_source_combo.addItem("当日受付", "actual")
        self._attend_source_combo.currentIndexChanged.connect(self._on_attend_filter)
        source_row.addWidget(self._attend_source_combo)
        source_row.addStretch()
        ap.addLayout(source_row)
        self._attend_source_label = QLabel("")
        style(self._attend_source_label, "color: ${text_muted}; font-size: 11px;")
        ap.addWidget(self._attend_source_label)
        srow = QHBoxLayout()
        srow.addWidget(QLabel("対象:"))
        self._status_checks: dict[str, QCheckBox] = {}
        for s in ["未回答", "欠席", "出席", "委任", "代理"]:
            cb = QCheckBox(s)
            cb.stateChanged.connect(self._on_attend_filter)
            srow.addWidget(cb)
            self._status_checks[s] = cb
        srow.addStretch()
        ap.addLayout(srow)
        self._attend_panel.setVisible(False)
        layout.addWidget(self._attend_panel)

        self._numbers_panel = QWidget()
        np_layout = QHBoxLayout(self._numbers_panel)
        np_layout.setContentsMargins(0, 0, 0, 0)
        btn_numbers = QPushButton("会員番号の一覧（CSV/Excel）をインポート")
        btn_numbers.clicked.connect(self._import_member_numbers)
        np_layout.addWidget(btn_numbers)
        self._numbers_status = QLabel("")
        style(self._numbers_status, "color: ${text_muted}; font-size: 11px;")
        np_layout.addWidget(self._numbers_status, 1)
        self._numbers_panel.setVisible(False)
        layout.addWidget(self._numbers_panel)
        self._number_import_ids: set | None = None

        self._rb_by_list.setChecked(True)
        return grp

    def _build_step2(self) -> QGroupBox:
        grp = QGroupBox("テンプレート・署名選択")
        outer = QVBoxLayout(grp)

        f = QFormLayout()
        self._template_combo = _NoWheelComboBox()
        self._template_combo.currentIndexChanged.connect(self._on_template_select)
        self._sig_combo = _NoWheelComboBox()
        self._subject_edit = QLineEdit()
        self._body_edit = QTextEdit()
        # メール本文はプレーンテキストとして送信する。WordやOutlook等から
        # 貼り付けたHTMLの段落・空白書式が編集操作を妨げないようにする。
        self._body_edit.setAcceptRichText(False)
        self._body_edit.setMinimumHeight(200)
        self._body_edit.setMaximumHeight(280)
        self._btn_expand_body = QPushButton("本文を拡大して編集")
        self._btn_expand_body.clicked.connect(self._expand_body_edit)
        f.addRow("テンプレート", self._template_combo)
        f.addRow("署名", self._sig_combo)
        f.addRow("件名", self._subject_edit)
        f.addRow("本文", self._body_edit)
        f.addRow("", self._btn_expand_body)
        outer.addLayout(f)

        ph_row = QHBoxLayout()
        placeholders = list(_BASE_PLACEHOLDERS)
        if _dev_tools_enabled():
            placeholders += _MERGE_PLACEHOLDERS
        for ph in placeholders:
            btn = QPushButton(ph)
            btn.setFlat(True)
            style(
                btn,
                "font-size: 12px; color: ${accent}; padding: 2px 6px;"
                "border: 1px solid ${accent_border}; border-radius: 3px;")
            btn.clicked.connect(lambda checked, p=ph: self._insert_placeholder(p))
            ph_row.addWidget(btn)
        ph_row.addStretch()
        outer.addLayout(ph_row)

        btn_row2 = QHBoxLayout()
        self._btn_save_template = QPushButton("テンプレートとして保存")
        self._btn_save_template.clicked.connect(self._save_as_template)
        btn_row2.addWidget(self._btn_save_template)
        btn_row2.addStretch()
        outer.addLayout(btn_row2)
        self._step2_status_label = QLabel("")
        outer.addWidget(self._step2_status_label)

        return grp

    def _build_merge_section(self) -> QGroupBox:
        grp = QGroupBox("差し込みデータ（任意）")
        layout = QVBoxLayout(grp)
        btn = QPushButton("CSV/Excelをインポート")
        btn.clicked.connect(self._import_merge)
        self._merge_status = QLabel("（未読み込み — col1〜col5は空で送信）")
        layout.addWidget(btn)
        layout.addWidget(self._merge_status)
        return grp

    def _build_attach_section(self) -> QGroupBox:
        grp = QGroupBox("添付ファイル（任意）")
        layout = QVBoxLayout(grp)

        self._chk_use_attach = QCheckBox("添付ファイルを使用する")
        self._chk_use_attach.toggled.connect(self._on_use_attach_toggled)
        layout.addWidget(self._chk_use_attach)

        self._attach_body = QWidget()
        body_layout = QVBoxLayout(self._attach_body)
        body_layout.setContentsMargins(0, 0, 0, 0)

        common_row = QHBoxLayout()
        btn_common = QPushButton("全社共通ファイルを追加（複数可）")
        btn_common.clicked.connect(self._select_common_attach)
        btn_common_clear = QPushButton("クリア")
        btn_common_clear.setFixedWidth(52)
        btn_common_clear.clicked.connect(self._clear_common_attach)
        self._common_label = QLabel("（未選択）")
        self._common_label.setWordWrap(True)
        common_row.addWidget(btn_common)
        common_row.addWidget(btn_common_clear)
        common_row.addWidget(self._common_label, 1)
        body_layout.addLayout(common_row)

        body_layout.addWidget(QLabel(
            "会社別：会員番号に対応するファイルをフォルダから自動で添付します"))
        folder_row = QHBoxLayout()
        btn_folder = QPushButton("フォルダを選択")
        btn_folder.clicked.connect(self._select_indiv_folder)
        btn_folder_clear = QPushButton("クリア")
        btn_folder_clear.setFixedWidth(52)
        btn_folder_clear.clicked.connect(self._clear_indiv_folder)
        self._folder_label = QLabel("（未選択）")
        self._folder_label.setWordWrap(True)
        folder_row.addWidget(btn_folder)
        folder_row.addWidget(btn_folder_clear)
        folder_row.addWidget(self._folder_label, 1)
        body_layout.addLayout(folder_row)

        rule_row = QHBoxLayout()
        rule_row.addWidget(QLabel("ファイル名:"))
        self._rule_edit = QLineEdit("{会員番号}_*.pdf")
        self._rule_edit.setToolTip(
            "誤添付防止のため、{会員番号}_ で始まるルールが必須です。\n"
            "例: A001_請求書.pdf、A001_確認書_○○商事.pdf\n"
            "* は任意の文字列にマッチします（ワイルドカード）。\n"
            "フォルダ指定や .. は使用できません。")
        rule_row.addWidget(self._rule_edit)
        btn_match = QPushButton("添付ファイルを確認・設定")
        btn_match.clicked.connect(self._check_matching)
        rule_row.addWidget(btn_match)
        body_layout.addLayout(rule_row)

        match_row = QHBoxLayout()
        self._match_label = QLabel("")
        match_row.addWidget(self._match_label)
        self._btn_show_attach = QPushButton("一覧を確認")
        self._btn_show_attach.setVisible(False)
        self._btn_show_attach.clicked.connect(self._show_attach_list)
        match_row.addWidget(self._btn_show_attach)
        body_layout.addLayout(match_row)

        layout.addWidget(self._attach_body)
        self._attach_body.setVisible(False)

        return grp

    def _on_use_attach_toggled(self, checked: bool):
        self._attach_body.setVisible(checked)

    def _build_final_section(self) -> QGroupBox:
        grp = QGroupBox("最終確認・送信")
        layout = QVBoxLayout(grp)

        f = QFormLayout()
        self._job_name = QLineEdit()
        self._job_name.setPlaceholderText("例：2026年6月 総会案内")
        f.addRow("ジョブ名", self._job_name)

        sender_row = QHBoxLayout()
        self._rb_send_proxy = QRadioButton("代理送信")
        self._rb_send_self = QRadioButton("自分のアドレス")
        sender_group = QButtonGroup(self)
        sender_group.addButton(self._rb_send_proxy)
        sender_group.addButton(self._rb_send_self)
        sender_row.addWidget(self._rb_send_proxy)
        sender_row.addWidget(self._rb_send_self)
        sender_row.addStretch()
        f.addRow("送信元", sender_row)
        self._rb_send_self.toggled.connect(self._save_sender_choice)

        self._cc_edit = QLineEdit()
        self._cc_edit.setPlaceholderText(
            "事務局アドレス（全企業へのメールに追加）。複数はカンマ等で区切る")
        self._bcc_edit = QLineEdit()
        self._bcc_edit.setPlaceholderText("任意。複数はカンマ、セミコロン、改行で区切る")
        f.addRow("事務局CC（全社共通）", self._cc_edit)
        f.addRow("BCC（全社共通）", self._bcc_edit)
        layout.addLayout(f)
        self._test_mode_label = QLabel("")
        self._test_mode_label.setWordWrap(True)
        layout.addWidget(self._test_mode_label)

        btn_row = QHBoxLayout()
        self._btn_test = QPushButton("テスト送信（1通）")
        self._btn_test.clicked.connect(self._test_send)
        btn_preview = QPushButton("差し込みプレビュー")
        btn_preview.clicked.connect(self._show_send_preview)
        self._btn_send = QPushButton("送信実行")
        style(self._btn_send,
              "font-weight: bold; background-color: ${primary_fill}; color: ${on_fill};")
        self._btn_send.clicked.connect(self._execute_send)
        self._btn_cancel = QPushButton("送信を中止")
        style(self._btn_cancel,
              "background-color: ${danger_fill}; color: ${on_fill};")
        self._btn_cancel.setVisible(False)
        self._btn_cancel.clicked.connect(self._cancel_send)
        btn_row.addWidget(self._btn_test)
        btn_row.addWidget(btn_preview)
        btn_row.addStretch()
        btn_row.addWidget(self._btn_cancel)
        btn_row.addWidget(self._btn_send)
        layout.addLayout(btn_row)

        self._progress = QProgressBar()
        self._progress.setVisible(False)
        self._progress_label = QLabel("")
        layout.addWidget(self._progress)
        layout.addWidget(self._progress_label)
        self._update_test_button_label()
        self._update_sender_options()
        return grp

    # ──────────────────────────────────────────────────────
    # データ読み込み
    # ──────────────────────────────────────────────────────

    def refresh(self):
        self._load_combos()
        self._update_test_button_label()
        self._update_sender_options()

    def _save_sender_choice(self, send_as_self: bool):
        from app.utils.app_config import set_send_as_self
        set_send_as_self(send_as_self)

    def _update_sender_options(self):
        """送信元の選択肢を最新の設定内容に合わせる。
        既定は従来動作と同じく「代理送信」（代理差出人が未設定なら自分のアドレス）。"""
        from app.utils.app_config import is_send_as_self
        graph_config = get_graph_config()
        from_addr = (graph_config.get("from_address") or "").strip()
        account = (graph_config.get("account_username") or "").strip()
        self._rb_send_proxy.setText(
            f"代理送信（{from_addr}）" if from_addr else "代理送信（設定タブで未設定）")
        self._rb_send_proxy.setEnabled(bool(from_addr))
        self._rb_send_self.setText(
            f"自分のアドレス（{account}）" if account else "自分のアドレス（認証アカウント本人）")

        if not self._rb_send_proxy.isChecked() and not self._rb_send_self.isChecked():
            # 初回表示: 保存された選択（既定は代理送信）を反映する
            self._rb_send_self.blockSignals(True)
            self._rb_send_self.setChecked(is_send_as_self())
            self._rb_send_proxy.setChecked(not is_send_as_self())
            self._rb_send_self.blockSignals(False)
        if not from_addr and self._rb_send_proxy.isChecked():
            self._rb_send_self.setChecked(True)

    def _update_test_button_label(self):
        graph_config = get_graph_config()
        addr = graph_config.get("test_address")
        self._btn_test.setText(f"{addr} にテスト送信" if addr else "テスト送信（未設定）")
        if graph_config.get("test_mode"):
            self._test_mode_label.setText(
                f"【テストモード】本番宛先へは送信せず、すべて {addr or '未設定'} へ送ります。")
            style(
                self._test_mode_label,
                "background: ${notice}; color: ${notice_text}; padding: 6px; font-weight: bold;")
        else:
            self._test_mode_label.clear()
            style(self._test_mode_label, "")

    def _rebuild_check_row(self, row: QHBoxLayout, checks: dict, items: list,
                          on_change) -> None:
        while row.count():
            child = row.takeAt(0)
            w = child.widget()
            if w:
                w.deleteLater()
        checks.clear()
        for obj in items:
            cb = QCheckBox(obj.name)
            cb.stateChanged.connect(on_change)
            row.addWidget(cb)
            checks[obj.id] = cb
        row.addStretch()

    def _load_combos(self):
        # タブ移動時の再読込で、作業中の宛先指定や選択を失わないよう保持する。
        selected_recipient_ids = {m.id for m in self._recipient.get_selected_members()}
        selected_position_ids = {
            pid for pid, cb in self._pos_checks.items() if cb.isChecked()
        }
        selected_committee_ids = {
            cid for cid, cb in self._committee_checks.items() if cb.isChecked()
        }
        selected_committee_roles = {
            role for role, cb in self._committee_role_checks.items() if cb.isChecked()
        }
        selected_template_id = self._template_combo.currentData()
        selected_signature_id = self._sig_combo.currentData()
        recipient_keyword = self._recipient._search.text()

        session = get_session()
        try:
            self._rebuild_check_row(self._pos_row, self._pos_checks,
                                    get_positions(session), self._on_pos_select)
            self._rebuild_check_row(self._committee_row, self._committee_checks,
                                    get_committees(session), self._on_committee_select)
            for pid in selected_position_ids:
                if pid in self._pos_checks:
                    self._pos_checks[pid].blockSignals(True)
                    self._pos_checks[pid].setChecked(True)
                    self._pos_checks[pid].blockSignals(False)
            for cid in selected_committee_ids:
                if cid in self._committee_checks:
                    self._committee_checks[cid].blockSignals(True)
                    self._committee_checks[cid].setChecked(True)
                    self._committee_checks[cid].blockSignals(False)
            for role in selected_committee_roles:
                if role in self._committee_role_checks:
                    self._committee_role_checks[role].blockSignals(True)
                    self._committee_role_checks[role].setChecked(True)
                    self._committee_role_checks[role].blockSignals(False)

            self._members = get_members(session)
            self._recipient.set_committee_role_column_visible(
                self._rb_by_committee.isChecked())
            self._recipient.load_members(self._ordered_members())
            if self._rb_by_pos.isChecked():
                self._on_pos_select()
            elif self._rb_by_committee.isChecked():
                self._on_committee_select()
            elif self._rb_by_division.isChecked():
                self._load_divisions()
                self._on_division_select()
                selected_recipient_ids &= {
                    m.id for m in self._recipient.get_selected_members()}
            elif self._rb_by_attend.isChecked():
                self._on_attend_filter()
            elif (self._rb_by_numbers.isChecked()
                    and self._number_import_ids is not None):
                self._recipient.restrict_to_member_ids(self._number_import_ids)
            else:
                self._recipient.restrict_to_member_ids(None)
            self._recipient.set_checks_by_member_ids(selected_recipient_ids)
            self._recipient.filter(recipient_keyword)

            self._template_combo.blockSignals(True)
            self._template_combo.clear()
            self._template_combo.addItem("（選択してください）", None)
            for t in get_templates(session):
                self._template_combo.addItem(t.name, t.id)
            template_index = self._template_combo.findData(selected_template_id)
            if template_index >= 0:
                self._template_combo.setCurrentIndex(template_index)
            self._template_combo.blockSignals(False)

            staff = get_staff_by_name(session, self._staff_name) if self._staff_name else None
            staff_id = staff.id if staff else None
            self._signatures = get_signatures(session, staff_id) if staff_id else []
            self._sig_combo.blockSignals(True)
            self._sig_combo.clear()
            self._sig_combo.addItem("（なし）", None)
            for s in self._signatures:
                self._sig_combo.addItem(s.name, s.id)
            signature_index = self._sig_combo.findData(selected_signature_id)
            if signature_index >= 0:
                self._sig_combo.setCurrentIndex(signature_index)
            else:
                default_sig = get_default_signature(session, staff_id) if staff_id else None
                if default_sig:
                    for i in range(self._sig_combo.count()):
                        if self._sig_combo.itemData(i) == default_sig.id:
                            self._sig_combo.setCurrentIndex(i)
                            break
            self._sig_combo.blockSignals(False)
        finally:
            session.close()

    # ──────────────────────────────────────────────────────
    # 宛先フィルタリング
    # ──────────────────────────────────────────────────────

    def _clear_all(self):
        self._rb_by_list.setChecked(True)
        for cb in self._pos_checks.values():
            cb.setChecked(False)
        for cb in self._committee_checks.values():
            cb.setChecked(False)
        for cb in self._committee_role_checks.values():
            cb.setChecked(False)
        self._all_division_chairs.setChecked(False)
        for cb in self._division_checks.values():
            cb.setChecked(False)
        for cb in self._status_checks.values():
            cb.setChecked(False)
        self._recipient.clear_checks()
        self._template_combo.setCurrentIndex(0)
        self._sig_combo.setCurrentIndex(0)
        self._subject_edit.clear()
        self._body_edit.clear()
        self._merge_data = {}
        self._col_labels = {}
        if hasattr(self, "_merge_status"):
            self._merge_status.setText("（未読み込み — col1〜col5は空で送信）")
        self._chk_use_attach.setChecked(False)
        self._clear_common_attach()
        self._clear_indiv_folder()
        self._recipient._search.clear()
        self._job_name.clear()
        self._cc_edit.clear()
        self._bcc_edit.clear()
        self._progress.setVisible(False)
        self._progress_label.setText("")

    def _ordered_members(self) -> list:
        """委員会で選ぶモードの時だけ委員会内の並び順
        （担当副会頭→委員長→副委員長→委員）を適用する。
        それ以外は名簿管理タブと同じ会議所役職順のまま。"""
        if self._rb_by_committee.isChecked():
            return sort_members_by_committee_role(self._members)
        return self._members

    def _on_mode_change(self):
        is_pos = self._rb_by_pos.isChecked()
        is_committee = self._rb_by_committee.isChecked()
        is_division = self._rb_by_division.isChecked()
        is_attend = self._rb_by_attend.isChecked()
        is_numbers = self._rb_by_numbers.isChecked()
        self._numbers_panel.setVisible(is_numbers)
        if not is_numbers:
            self._number_import_ids = None
            self._numbers_status.setText("")
        self._pos_panel.setVisible(is_pos)
        self._committee_panel.setVisible(is_committee)
        self._division_panel.setVisible(is_division)
        if is_division:
            self._load_divisions()
        self._attend_panel.setVisible(is_attend)
        if is_attend:
            self._load_meeting_combo()
        self._recipient.set_committee_role_column_visible(is_committee)
        self._recipient.load_members(self._ordered_members())
        if is_pos:
            self._on_pos_select()
        elif is_committee:
            self._on_committee_select()
        elif is_division:
            self._on_division_select()
        elif is_attend:
            self._on_attend_filter()
        else:
            self._recipient.restrict_to_member_ids(None)

    def _import_member_numbers(self):
        """会員番号の一覧ファイルを読み込み、該当する会員だけにチェックを入れる。"""
        from app.services.import_service import load_member_file
        from app.ui.dialogs.member_number_import_dialog import (
            MemberNumberImportDialog,
        )
        path, _ = QFileDialog.getOpenFileName(
            self, "会員番号の一覧を選択", "",
            "CSV/Excel (*.csv *.xlsx *.xls);;すべてのファイル (*)")
        if not path:
            return
        try:
            headers, data_rows = load_member_file(path)
        except Exception as e:
            QMessageBox.warning(
                self, "読み込みエラー", f"ファイルを読み込めませんでした。\n{e}")
            return
        rows = ([headers] if headers else []) + data_rows
        if not rows:
            QMessageBox.warning(self, "読み込みエラー", "ファイルにデータがありません。")
            return
        dlg = MemberNumberImportDialog(rows, self._members, parent=self)
        if not dlg.exec():
            return
        member_ids = dlg.get_target_ids()
        ret = QMessageBox.question(
            self, "送信先の確認",
            f"{len(member_ids)}件の会員にチェックを入れます。よろしいですか？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        self._number_import_ids = member_ids
        self._recipient.set_checks_by_member_ids(member_ids)
        self._recipient.restrict_to_member_ids(member_ids)
        self._numbers_status.setText(
            f"{os.path.basename(path)} から {len(member_ids)}件を選択中")

    def _load_meeting_combo(self):
        from app.services.meeting_service import get_meetings, meeting_target_label
        session = get_session()
        try:
            self._meeting_combo.blockSignals(True)
            self._meeting_combo.clear()
            self._meeting_combo.addItem("（会議を選択）", None)
            for m in get_meetings(session):
                scope = meeting_target_label(m)
                self._meeting_combo.addItem(
                    f"{m.date.strftime('%Y/%m/%d')}　{m.name}　（{scope}）", m.id)
            self._meeting_combo.blockSignals(False)
        finally:
            session.close()

    def _on_pos_select(self):
        if not self._rb_by_pos.isChecked():
            return
        selected_pos_ids = {
            pid for pid, cb in self._pos_checks.items() if cb.isChecked()
        }
        if not selected_pos_ids:
            self._recipient.clear_checks()
            self._recipient.restrict_to_member_ids(None)
            return
        member_ids = {m.id for m in self._members if m.position_id in selected_pos_ids}
        self._recipient.set_checks_by_member_ids(member_ids)
        self._recipient.restrict_to_member_ids(member_ids)

    def _load_divisions(self):
        selected_ids = {did for did, cb in self._division_checks.items() if cb.isChecked()}
        session = get_session()
        try:
            self._divisions = get_divisions(session)
        finally:
            session.close()
        while self._division_grid.count():
            item = self._division_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._division_checks.clear()
        for index, division in enumerate(self._divisions):
            chair = division.chair
            label = chair.name if chair and chair.is_active else "部会長未設定・退任"
            cb = QCheckBox(f"{division.name}（{label}）")
            cb.setChecked(division.id in selected_ids)
            cb.toggled.connect(self._on_division_select)
            self._division_checks[division.id] = cb
            self._division_grid.addWidget(cb, index // 2, index % 2)

    def _on_division_select(self):
        if not self._rb_by_division.isChecked():
            return
        all_chairs = self._all_division_chairs.isChecked()
        for cb in self._division_checks.values():
            cb.setEnabled(not all_chairs)
        active_ids = {m.id for m in self._members}
        member_ids = {
            d.chair_member_id for d in self._divisions
            if (all_chairs or self._division_checks[d.id].isChecked())
            and d.chair_member_id in active_ids
        }
        self._recipient.set_checks_by_member_ids(member_ids)
        self._recipient.restrict_to_member_ids(member_ids)

    def _on_committee_select(self):
        if not self._rb_by_committee.isChecked():
            return
        selected_committee_ids = {
            cid for cid, cb in self._committee_checks.items() if cb.isChecked()
        }
        if not selected_committee_ids:
            self._recipient.clear_checks()
            self._recipient.restrict_to_member_ids(None)
            return
        selected_roles = {
            role for role, cb in self._committee_role_checks.items() if cb.isChecked()
        }
        member_ids = {
            m.id for m in self._members
            if m.committee_id in selected_committee_ids
            and (not selected_roles or m.committee_role in selected_roles)
        }
        self._recipient.set_checks_by_member_ids(member_ids)
        self._recipient.restrict_to_member_ids(member_ids)

    def _on_attend_filter(self):
        if not self._rb_by_attend.isChecked():
            return
        from app.services.meeting_service import get_member_ids_by_status

        meeting_id = self._meeting_combo.currentData()
        source = self._attend_source_combo.currentData()
        if not meeting_id:
            self._attend_source_combo.setEnabled(True)
            self._attend_source_label.setText("")
            self._recipient.clear_checks()
            self._recipient.restrict_to_member_ids(None)
            return

        from app.services.meeting_service import is_event
        session = get_session()
        try:
            event_mode = is_event(session, meeting_id)
        finally:
            session.close()
        self._attend_source_combo.setEnabled(not event_mode)
        for s, cb in self._status_checks.items():
            if s in ("欠席", "委任", "代理"):
                cb.setVisible(not event_mode)
                if event_mode:
                    cb.blockSignals(True)
                    cb.setChecked(False)
                    cb.blockSignals(False)
            elif s == "未回答":
                cb.setText("未出席" if event_mode else (
                    "未受付" if source == "actual" else "未回答"))
        if event_mode:
            self._attend_source_label.setText(
                "※ イベントは出席チェックの有無で判定します（チェック無し＝未出席）")
        elif source == "actual":
            self._attend_source_label.setText(
                "※ 当日受付の結果を使用します（未受付＝当日受付が未入力）")
        else:
            self._attend_source_label.setText(
                "※ 事前入力の回答内容を使用します")

        session = get_session()
        try:
            statuses = [s for s, cb in self._status_checks.items() if cb.isChecked()]
            if not statuses:
                self._recipient.clear_checks()
                self._recipient.restrict_to_member_ids(None)
                return
            member_ids = get_member_ids_by_status(
                session, meeting_id, statuses, source=source)
        finally:
            session.close()
        self._recipient.set_checks_by_member_ids(member_ids)
        self._recipient.restrict_to_member_ids(member_ids)

    # ──────────────────────────────────────────────────────
    # テンプレート・署名
    # ──────────────────────────────────────────────────────

    def _on_template_select(self):
        tmpl_id = self._template_combo.currentData()
        if not tmpl_id:
            self._subject_edit.clear()
            self._body_edit.clear()
            return
        session = get_session()
        try:
            t = get_template(session, tmpl_id)
            if t:
                self._subject_edit.setText(t.subject)
                self._body_edit.setPlainText(t.body)
                if t.signature_id:
                    for i in range(self._sig_combo.count()):
                        if self._sig_combo.itemData(i) == t.signature_id:
                            self._sig_combo.setCurrentIndex(i)
                            break
        finally:
            session.close()

    def _expand_body_edit(self):
        from PyQt6.QtWidgets import QDialog, QVBoxLayout as _QVBoxLayout
        dlg = QDialog(self)
        dlg.setWindowTitle("本文編集")
        dlg.resize(700, 600)
        layout = _QVBoxLayout(dlg)
        editor = QTextEdit()
        editor.setAcceptRichText(False)
        editor.setPlainText(self._body_edit.toPlainText())
        layout.addWidget(editor)
        btn_row = QHBoxLayout()
        btn_ok = QPushButton("反映して閉じる")
        btn_ok.clicked.connect(dlg.accept)
        btn_row.addStretch()
        btn_row.addWidget(btn_ok)
        layout.addLayout(btn_row)
        if dlg.exec():
            self._body_edit.setPlainText(editor.toPlainText())

    def _insert_placeholder(self, placeholder: str):
        self._body_edit.setFocus()
        self._body_edit.insertPlainText(placeholder)

    def _save_as_template(self):
        subject = self._subject_edit.text().strip()
        body = self._body_edit.toPlainText().strip()
        if not subject or not body:
            QMessageBox.warning(self, "入力エラー", "件名と本文を入力してください。")
            return
        sig_id = self._sig_combo.currentData()
        tmpl_id = self._template_combo.currentData()
        session = get_session()
        try:
            if tmpl_id:
                tmpl_name = self._template_combo.currentText()
                ret = QMessageBox.question(
                    self, "上書き確認",
                    f"テンプレート「{tmpl_name}」を上書き保存しますか？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if ret != QMessageBox.StandardButton.Yes:
                    return
                try:
                    update_template(session, tmpl_id, subject=subject, body=body,
                                    signature_id=sig_id)
                except Exception as e:
                    QMessageBox.critical(self, "エラー", str(e))
                    return
                saved_id = tmpl_id
            else:
                name, ok = QInputDialog.getText(
                    self, "テンプレート名", "新しいテンプレート名を入力してください：")
                name = name.strip()
                if not ok or not name:
                    return
                try:
                    new_tmpl = create_template(session, name, subject, body,
                                               signature_id=sig_id)
                except Exception as e:
                    QMessageBox.critical(self, "エラー", str(e))
                    return
                saved_id = new_tmpl.id
        finally:
            session.close()

        self._load_combos()
        for i in range(self._template_combo.count()):
            if self._template_combo.itemData(i) == saved_id:
                self._template_combo.setCurrentIndex(i)
                break
        from app.ui.widgets.inline_status import show_inline_message
        show_inline_message(self._step2_status_label, "テンプレートを保存しました")

    # ──────────────────────────────────────────────────────
    # 差し込み・添付
    # ──────────────────────────────────────────────────────

    def _import_merge(self):
        from app.ui.dialogs.merge_preview_dialog import MergePreviewDialog
        dlg = MergePreviewDialog(
            parent=self,
            subject=self._subject_edit.text(),
            body=self._body_edit.toPlainText(),
        )
        if dlg.exec():
            self._merge_data = dlg.get_merge_data()
            self._col_labels = dlg.get_col_labels()
            label_hint = "、".join(f"{k}={v}" for k, v in self._col_labels.items())
            status = f"{len(self._merge_data)} 件読み込み済み"
            if label_hint:
                status += f"（{label_hint}）"
            self._merge_status.setText(status)
        else:
            self._merge_data = {}
            self._col_labels = {}
            self._merge_status.setText("（差し込みなし — col1〜col5は空で送信）")

    def _select_common_attach(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添付ファイルを追加（Ctrl/Shiftで複数選択可）", "")
        if paths:
            self._add_common_attach_paths(paths)

    def _add_common_attach_paths(self, paths: list[str]):
        """選択済みの共通添付に追加する（重複パスは除く）。"""
        existing = {os.path.normcase(os.path.normpath(p))
                    for p in self._common_attachments}
        for p in paths:
            key = os.path.normcase(os.path.normpath(p))
            if key not in existing:
                self._common_attachments.append(p)
                existing.add(key)
        self._refresh_common_label()

    def _refresh_common_label(self):
        paths = self._common_attachments
        if not paths:
            self._common_label.setText("（未選択）")
            self._common_label.setToolTip("")
            return
        names = ", ".join(os.path.basename(p) for p in paths)
        self._common_label.setText(f"{len(paths)}件: {names}")
        self._common_label.setToolTip("\n".join(paths))

    def _clear_common_attach(self):
        self._common_attachments = []
        self._refresh_common_label()

    def _select_indiv_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "フォルダを選択")
        if folder:
            self._individual_folder = folder
            self._folder_label.setText(folder)
            self._attach_list = []
            self._match_label.setText("フォルダを選択しました。「添付ファイルを確認・設定」を押してください。")
            self._btn_show_attach.setVisible(False)

    def _clear_indiv_folder(self):
        self._individual_folder = ""
        self._folder_label.setText("（未選択）")
        self._attach_list = []
        self._match_label.setText("")
        self._btn_show_attach.setVisible(False)

    def _check_matching(self):
        if not self._individual_folder:
            QMessageBox.warning(self, "エラー", "フォルダを先に選択してください。")
            return
        members = self._recipient.get_selected_members()
        if not members:
            QMessageBox.warning(self, "エラー", "宛先を先に選択してください。")
            return
        rule = self._rule_edit.text().strip()
        try:
            _validate_company_attachment_rule(rule)
            unsafe_numbers = [
                m.member_number for m in members
                if "/" in m.member_number or "\\" in m.member_number
                or ".." in m.member_number
            ]
            if unsafe_numbers:
                raise ValueError(
                    "会社別添付に使用できない会員番号があります: "
                    + "、".join(unsafe_numbers))
        except ValueError as e:
            QMessageBox.warning(self, "入力エラー", str(e))
            return
        attach_list = []
        for m in members:
            to_addr = m.email_addresses[0].address if m.email_addresses else ""
            pattern = os.path.join(
                self._individual_folder,
                rule.replace("{会員番号}", glob.escape(m.member_number)))
            matched = sorted(glob.glob(pattern))
            attach_list.append({
                "member_number": m.member_number,
                "org_name":      m.organization_name,
                "to_address":    to_addr,
                "filepaths":     matched,
                "found":         len(matched) > 0,
            })
        from app.ui.dialogs.attach_confirm_dialog import AttachConfirmDialog
        dlg = AttachConfirmDialog(attach_list, parent=self)
        if dlg.exec():
            self._attach_list = attach_list
            found = sum(1 for r in self._attach_list if r["found"])
            missing = len(self._attach_list) - found
            status = f"設定済み: {found}/{len(self._attach_list)} 件"
            if missing:
                status += f"（{missing}件はファイルなし→添付スキップ）"
            self._match_label.setText(status)
            self._btn_show_attach.setVisible(True)
        else:
            self._attach_list = []
            self._match_label.setText("（添付設定をクリアしました）")
            self._btn_show_attach.setVisible(False)

    def _show_attach_list(self):
        if not self._attach_list:
            return
        from app.ui.dialogs.attach_confirm_dialog import AttachConfirmDialog
        AttachConfirmDialog(self._attach_list, parent=self).exec()

    # ──────────────────────────────────────────────────────
    # 送信
    # ──────────────────────────────────────────────────────

    def _build_targets(self) -> list[dict]:
        subject_tpl = self._subject_edit.text()
        body_tpl = self._body_edit.toPlainText()
        sig_id = self._sig_combo.currentData()
        sig_body = ""
        if sig_id:
            sig = next((s for s in self._signatures if s.id == sig_id), None)
            if sig:
                sig_body = "\n\n" + sig.body

        selected_members = self._recipient.get_selected_members()
        use_attach = self._chk_use_attach.isChecked()
        if use_attach and self._attach_list:
            _validate_company_attachment_rule(self._rule_edit.text().strip())
            _validate_company_attachment_files(
                self._attach_list,
                self._individual_folder,
                {m.member_number for m in selected_members},
            )
        attach_map: dict[str, list[str]] = {
            r["member_number"]: r["filepaths"]
            for r in self._attach_list if r["found"]
        } if use_attach else {}
        common_attachments = self._common_attachments if use_attach else []
        # 同一企業に複数のアドレスが登録されている場合は、登録順1番目を
        # To、2番目以降をCCにして1通にまとめる。
        company_conflicts = _cross_company_recipient_conflicts(selected_members)
        if company_conflicts:
            details = "、".join(company_conflicts[:10])
            if len(company_conflicts) > 10:
                details += f" ほか{len(company_conflicts) - 10}件"
            raise ValueError(
                "同じメールアドレスが複数企業に登録されているため送信できません。"
                f"名簿を確認してください: {details}")

        checked_rows = []
        for m in selected_members:
            addresses = [email.address for email in m.email_addresses]
            checked_rows.append({
                "member": m,
                "to_address": addresses[0] if addresses else "",
                "cc_addresses": addresses[1:],
            })

        cc_addresses = parse_recipient_addresses(self._cc_edit.text())
        bcc_addresses = parse_recipient_addresses(self._bcc_edit.text())
        invalid = [
            address for address in cc_addresses + bcc_addresses
            if not is_valid_email(address)
        ]
        if invalid:
            raise ValueError(
                "CC/BCCのメールアドレス形式が正しくありません: "
                + "、".join(invalid))
        targets = compile_send_targets(
            checked_rows=checked_rows,
            subject_tpl=subject_tpl,
            body_tpl=body_tpl,
            sig_body=sig_body,
            merge_data=self._merge_data,
            col_labels=self._col_labels,
            common_attachments=common_attachments,
            attach_map=attach_map,
        )
        if isinstance(targets, list):
            for target in targets:
                # 企業ごとのCC（メール2以降）に、画面で指定した共通CCを追加する。
                target["cc_addresses"] = (
                    target.get("cc_addresses", []) + list(cc_addresses))
                target["bcc_addresses"] = list(bcc_addresses)
        return targets

    def _show_send_preview(self):
        try:
            targets = self._build_targets()
        except ValueError as e:
            QMessageBox.warning(self, "入力エラー", str(e))
            return
        if not targets:
            QMessageBox.warning(self, "宛先未選択", "宛先を1件以上選択してください。")
            return
        graph_config = get_graph_config()
        if graph_config.get("test_mode"):
            try:
                targets = apply_test_mode(targets, graph_config.get("test_address", ""))
            except ValueError as e:
                QMessageBox.warning(self, "設定エラー", str(e))
                return
        from app.ui.dialogs.send_preview_dialog import SendPreviewDialog
        SendPreviewDialog(targets, parent=self).exec()

    def _test_send(self):
        try:
            targets = self._build_targets()
        except ValueError as e:
            QMessageBox.warning(self, "入力エラー", str(e))
            return
        if not targets:
            QMessageBox.warning(self, "宛先未選択",
                                "テスト送信には差し込み内容を確認するための宛先を1件以上選択してください。\n"
                                "※ 実際には選択した宛先には送信されません。")
            return
        graph_config = get_graph_config()
        if not graph_config.get("test_address"):
            QMessageBox.warning(self, "エラー",
                                "設定タブでテスト送信先アドレスを設定してください。")
            return
        if self._rb_send_self.isChecked():
            graph_config = dict(graph_config)
            graph_config["from_address"] = ""
        t = targets[0]
        job_id = None
        session = get_session()
        try:
            staff = get_staff_by_name(session, self._staff_name)
            staff_id = staff.id if staff else None
            job = create_job(
                session,
                f"【テスト送信】{t['subject']}",
                self._template_combo.currentData(),
                staff_id,
            )
            start_job(session, job.id)
            job_id = job.id
        finally:
            session.close()
        try:
            send_test_mail(graph_config, t["subject"], t["body"],
                           t.get("attachments", []))
            session = get_session()
            try:
                add_log(
                    session, job_id, t.get("member_id"),
                    graph_config["test_address"], f"【テスト】{t['subject']}",
                    "success")
                finish_job(session, job_id)
            finally:
                session.close()
            QMessageBox.information(
                self, "テスト送信完了",
                f"テストメールを送信しました。\n"
                f"送信先: {graph_config['test_address']}（設定タブのテスト送信先）\n\n"
                f"※ 選択した宛先（{t['org_name']}）の差し込み内容で送信しています。")
        except Exception as e:
            if job_id is not None:
                session = get_session()
                try:
                    add_log(
                        session, job_id, t.get("member_id"),
                        graph_config.get("test_address", ""),
                        f"【テスト】{t['subject']}", "error", str(e))
                    finish_job(session, job_id)
                finally:
                    session.close()
            QMessageBox.critical(self, "エラー", str(e))

    def _execute_send(self):
        try:
            targets = self._build_targets()
        except ValueError as e:
            QMessageBox.warning(self, "入力エラー", str(e))
            return
        if not targets:
            QMessageBox.warning(self, "エラー", "宛先を選択してください。")
            return

        targets, oversized = _split_oversized_targets(targets)
        if oversized:
            names = "\n".join(f"・{t['org_name']}" for t in oversized)
            ret = QMessageBox.question(
                self, "添付サイズ超過",
                f"以下の宛先は添付ファイル合計サイズが上限（3MB）を超えています。\n"
                f"送信対象から除外して続行しますか？\n\n{names}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                return
            if not targets:
                QMessageBox.warning(self, "エラー", "送信可能な宛先がありません。")
                return

        job_name = self._job_name.text().strip()
        if not job_name:
            QMessageBox.warning(self, "エラー", "ジョブ名を入力してください。")
            return
        graph_config = get_graph_config()
        if not graph_config.get("tenant_id"):
            QMessageBox.warning(self, "エラー",
                                "設定タブでMicrosoft 365設定を行ってください。")
            return

        duplicates = _duplicate_recipient_groups(targets)
        if duplicates:
            details = []
            for group in duplicates[:10]:
                address = group[0]["to_address"].strip()
                organizations = "、".join(t["org_name"] for t in group)
                details.append(f"・{address}: {organizations}")
            if len(duplicates) > 10:
                details.append(f"ほか {len(duplicates) - 10}件")
            QMessageBox.warning(
                self, "重複宛先",
                "同じメールアドレスが複数の送信対象に含まれています。\n"
                "誤って同じメールを複数回送らないよう、宛先を見直してください。\n\n"
                + "\n".join(details))
            return

        conflicts = _recipient_conflicts(targets)
        if conflicts:
            details = "\n".join(f"・{item}" for item in conflicts[:20])
            if len(conflicts) > 20:
                details += f"\nほか {len(conflicts) - 20}件"
            QMessageBox.warning(
                self, "宛先の重複",
                "同じメール内のTo／CC／BCCに重複があります。\n"
                "宛先の登録または事務局CC／BCCを見直してください。\n\n"
                + details)
            return

        test_mode = bool(graph_config.get("test_mode"))
        if test_mode:
            try:
                targets = apply_test_mode(
                    targets, graph_config.get("test_address", ""))
            except ValueError as e:
                QMessageBox.warning(self, "設定エラー", str(e))
                return

        try:
            access_token, account_username = get_access_token(
                graph_config, return_account=True)
        except Exception as e:
            QMessageBox.critical(self, "認証エラー", str(e))
            return

        if account_username and graph_config.get("account_username") != account_username:
            config = get_config()
            graph = config.get("graph", {}).copy()
            graph["account_username"] = account_username
            config["graph"] = graph
            save_config(config)
            graph_config = graph

        if self._rb_send_self.isChecked():
            # 「自分のアドレス」選択時は代理差出人を使わず認証アカウント本人から送信する
            graph_config = dict(graph_config)
            graph_config["from_address"] = ""

        tmpl_name = self._template_combo.currentText()
        has_attach = any(t["attachments"] for t in targets)
        no_email_count = sum(1 for t in targets if not t["to_address"])
        summary = (
            f"　ジョブ名　　: {job_name}\n"
            f"　操作者　　　: {self._staff_name}\n"
            f"　認証アカウント: {account_username or '取得不可'}\n"
            f"　送信元　　　: {graph_config.get('from_address') or '認証アカウント本人'}\n"
            f"　事務局CC　　: {self._cc_edit.text().strip() or 'なし'}\n"
            f"　共通BCC　　 : {self._bcc_edit.text().strip() or 'なし'}\n"
            f"　送信モード　: {'テストモード（全件をテスト送信先へ振替）' if test_mode else '通常送信'}\n"
            f"　テンプレート: {tmpl_name}\n"
            f"　送信件数　　: {len(targets)} 件"
            + (f"（メール無し {no_email_count} 件はスキップ）" if no_email_count else "") + "\n"
            f"　添付ファイル: {'あり' if has_attach else 'なし'}"
        )
        from app.ui.dialogs.send_confirm_dialog import SendConfirmDialog
        if SendConfirmDialog(summary, targets, parent=self).exec() != QDialog.DialogCode.Accepted:
            return

        session = get_session()
        try:
            staff = get_staff_by_name(session, self._staff_name)
            staff_id = staff.id if staff else None
            job = create_job(session, job_name, self._template_combo.currentData(), staff_id)
            start_job(session, job.id)
            job_id = job.id
        finally:
            session.close()

        self._progress.setVisible(True)
        self._progress.setMaximum(len(targets))
        self._progress.setValue(0)
        self._btn_send.setEnabled(False)
        self._btn_cancel.setVisible(True)

        self._worker = _SendWorker(targets, graph_config, job_id, access_token)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(
            lambda s, e, sk: self._on_finished(job_id, s, e, sk))
        self._worker.start()

    def _cancel_send(self):
        if not hasattr(self, "_worker") or not self._worker.isRunning():
            return
        ret = QMessageBox.question(
            self, "送信中止確認",
            "送信を中止しますか？\n未送信の宛先には送信されません。\n"
            "送信済みの分は取り消せません。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        self._worker.request_cancel()
        self._btn_cancel.setEnabled(False)

    def _on_progress(self, current: int, total: int, message: str):
        self._progress.setValue(current)
        self._progress_label.setText(f"[{current}/{total}] {message}")

    def _on_finished(self, job_id: int, success: int, error: int, skip: int):
        session = get_session()
        try:
            finish_job(session, job_id)
        finally:
            session.close()
        self._btn_send.setEnabled(True)
        self._btn_cancel.setVisible(False)
        self._btn_cancel.setEnabled(True)
        self._progress.setVisible(False)
        summary = (
            f"送信完了\n\n成功: {success} 件\nエラー: {error} 件\n"
            f"スキップ: {skip} 件\n\n"
        )
        if error:
            # エラーがある場合は情報ダイアログではなく警告として表示し、
            # 送信の一部（または全部）が失敗したことを見落とさないようにする。
            if success:
                title = "送信完了（一部エラー）"
                message = summary + (
                    "一部の宛先への送信に失敗しました。\n"
                    "「送信履歴」タブで失敗した宛先と原因を確認してください。"
                )
            else:
                title = "送信失敗"
                message = summary + (
                    "送信できたメールはありません。\n"
                    "「送信履歴」タブで失敗した宛先と原因を確認し、設定や接続を見直してください。"
                )
            QMessageBox.warning(self, title, message)
        else:
            QMessageBox.information(
                self, "送信完了",
                summary + "「送信履歴」タブで詳細を確認できます。"
            )
