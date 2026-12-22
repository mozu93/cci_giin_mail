"""出欠のCSV（事前入力のCSV出力と同じ形式）を当日受付に取り込む。"""
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.database.models import AttendanceRecord, Meeting, ReceptionLog
from app.services.import_service import _read_csv_auto
from app.services.meeting_service import get_attendance_data
from app.services.member_number_match_service import normalize_member_number

_ATTENDED = ("出席", "代理", "委任", "欠席")
_SKIPPED = ("", "未回答", "未受付")


@dataclass
class ReceptionRow:
    number: str
    status: str
    proxy_title: str
    proxy_name: str
    name: str


@dataclass
class ReceptionSource:
    meeting_name: str
    rows: list[ReceptionRow]


@dataclass
class ReceptionChange:
    member_id: int
    number: str
    name: str
    old_status: str
    new_status: str
    proxy_title: str
    proxy_name: str


@dataclass
class ReceptionPlan:
    changes: list[ReceptionChange] = field(default_factory=list)
    unchanged: int = 0
    skipped: int = 0                                       # 未回答などで反映しない行
    not_found: list[str] = field(default_factory=list)     # 会議の対象に無い会員
    problems: list[str] = field(default_factory=list)      # 重複・不明なステータス

    @property
    def overwrites(self) -> list[ReceptionChange]:
        """入力済みの当日受付が別の内容に変わる行。"""
        return [c for c in self.changes
                if c.old_status and c.old_status != c.new_status]


def load_reception_csv(filepath: str) -> ReceptionSource:
    rows = [[str(cell).strip() for cell in row] for row in _read_csv_auto(filepath)]
    header_index = next(
        (i for i, row in enumerate(rows[:5])
         if "会員番号" in row and "ステータス" in row), None)
    if header_index is None:
        raise ValueError(
            "「会員番号」と「ステータス」の列がありません。"
            "事前入力の「CSV出力」で保存したファイルを選択してください。")
    header = rows[header_index]
    meeting_name = next(
        (row[1] for row in rows[:header_index]
         if len(row) > 1 and row[0] == "会議名"), "")

    def cell(row: list[str], label: str) -> str:
        if label not in header:
            return ""
        column = header.index(label)
        return row[column] if column < len(row) else ""

    records = [
        ReceptionRow(
            number=cell(row, "会員番号"), status=cell(row, "ステータス"),
            proxy_title=cell(row, "代理役職名"), proxy_name=cell(row, "代理氏名"),
            name=cell(row, "氏名"))
        for row in rows[header_index + 1:] if any(row)
    ]
    return ReceptionSource(meeting_name, records)


def _loose_number(value: str) -> str:
    """Excelで先頭ゼロが落ちた番号も照合できるようにする。"""
    key = normalize_member_number(value)
    return (key.lstrip("0") or "0") if key.isdigit() else key


def plan_reception_import(session: Session, meeting_id: int,
                          source: ReceptionSource) -> ReceptionPlan:
    """データベースは変更せず、取り込んだ場合の変更内容を返す。"""
    data = get_attendance_data(session, meeting_id)
    exact, loose = {}, {}
    for item in data:
        exact[normalize_member_number(item["member_number"])] = item
        loose.setdefault(_loose_number(item["member_number"]), []).append(item)

    plan = ReceptionPlan()
    matched: dict[int, list[ReceptionRow]] = {}
    items = {item["member_id"]: item for item in data}
    for row in source.rows:
        item = exact.get(normalize_member_number(row.number))
        if item is None:
            candidates = loose.get(_loose_number(row.number), [])
            item = candidates[0] if len(candidates) == 1 else None
        if item is None:
            plan.not_found.append(f"{row.number} {row.name}".strip())
        else:
            matched.setdefault(item["member_id"], []).append(row)

    for member_id, rows in matched.items():
        item, row = items[member_id], rows[0]
        label = f"{item['member_number']} {item['name']}"
        contents = {(r.status, r.proxy_title, r.proxy_name) for r in rows}
        if len(contents) > 1:
            plan.problems.append(f"{label}：内容の違う行が複数あります")
            continue
        if row.status in _SKIPPED:
            plan.skipped += 1
            continue
        if row.status not in _ATTENDED:
            plan.problems.append(f"{label}：不明なステータス「{row.status}」")
            continue
        old_proxy = (item["proxy_title"] or "", item["proxy_name"] or "")
        # CSVの代理欄が両方空のときは、入力済みの代理情報を消さない
        new_proxy = ((row.proxy_title, row.proxy_name)
                     if row.proxy_title or row.proxy_name else old_proxy)
        if item["actual_status"] == row.status and new_proxy == old_proxy:
            plan.unchanged += 1
            continue
        plan.changes.append(ReceptionChange(
            member_id, item["member_number"], item["name"],
            item["actual_status"], row.status, *new_proxy))
    return plan


def _undo_path(meeting_id: int) -> Path:
    """取り消し用の控えの保存先（このPCに、会議ごとに直前の1回分を残す）。"""
    base = Path(os.environ.get("APPDATA") or tempfile.gettempdir()) / "cci-mail"
    return base / f"reception_import_undo_{meeting_id}.json"


def _meeting_key(session: Session, meeting_id: int) -> list[str]:
    """別のデータベースの同じ番号の会議に、控えを適用しないための目印。"""
    meeting = session.get(Meeting, meeting_id)
    return [meeting.name, meeting.date.isoformat()] if meeting else []


def _state(record: AttendanceRecord) -> list[str]:
    return [record.actual_status or "", record.proxy_title or "",
            record.proxy_name or ""]


def load_reception_undo(session: Session, meeting_id: int) -> dict | None:
    """取り消せる直前の取り込みがあれば、その控えを返す。"""
    try:
        undo = json.loads(_undo_path(meeting_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if undo.get("meeting") != _meeting_key(session, meeting_id):
        return None
    return undo


def undo_reception_import(session: Session, meeting_id: int,
                          staff_name: str = "") -> tuple[int, int]:
    """直前の取り込みを元に戻し、(戻した人数, そのまま残した人数)を返す。

    取り込みの後に当日受付や代理情報が変更された会員は、戻さない。
    """
    undo = load_reception_undo(session, meeting_id)
    if undo is None:
        raise ValueError("取り消せる取り込みがありません。")
    records = {
        r.member_id: r
        for r in session.query(AttendanceRecord).filter_by(meeting_id=meeting_id)
    }
    restored = kept = 0
    try:
        for entry in undo["changes"]:
            record = records.get(entry["member_id"])
            if record is None or _state(record) != entry["after"]:
                kept += 1
                continue
            old_status = record.actual_status or ""
            (record.actual_status, record.proxy_title,
             record.proxy_name) = entry["before"]
            if staff_name and old_status != record.actual_status:
                session.add(ReceptionLog(
                    meeting_id=meeting_id, member_id=entry["member_id"],
                    staff_name=staff_name, old_status=old_status,
                    new_status=record.actual_status))
            restored += 1
        session.commit()
    except Exception:
        session.rollback()
        raise
    _undo_path(meeting_id).unlink(missing_ok=True)
    return restored, kept


def apply_reception_import(session: Session, meeting_id: int,
                           changes: list[ReceptionChange],
                           staff_name: str = "") -> int:
    """当日受付と代理情報を一括で保存する。事前出欠は変更しない。"""
    if not changes:
        return 0
    records = {
        r.member_id: r
        for r in session.query(AttendanceRecord).filter_by(meeting_id=meeting_id)
    }
    entries = []
    path = _undo_path(meeting_id)
    pending = path.with_suffix(".tmp")
    try:
        for change in changes:
            record = records.get(change.member_id)
            if record is None:
                record = AttendanceRecord(
                    meeting_id=meeting_id, member_id=change.member_id)
                session.add(record)
            before = _state(record)
            old_status = before[0]
            record.actual_status = change.new_status
            record.proxy_title = change.proxy_title
            record.proxy_name = change.proxy_name
            entries.append({"member_id": change.member_id,
                            "before": before, "after": _state(record)})
            if staff_name and old_status != change.new_status:
                session.add(ReceptionLog(
                    meeting_id=meeting_id, member_id=change.member_id,
                    staff_name=staff_name, old_status=old_status,
                    new_status=change.new_status))
        # 控えを書けない場合は、取り消せない取り込みをしないよう中止する。
        path.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps({
            "meeting": _meeting_key(session, meeting_id),
            "imported_at": datetime.now().strftime("%Y/%m/%d %H:%M"),
            "changes": entries,
        }, ensure_ascii=False), encoding="utf-8")
        session.commit()
        pending.replace(path)
    except Exception:
        session.rollback()
        raise
    return len(changes)
