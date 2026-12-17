from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Boolean, DateTime, Text, ForeignKey,
    Date, UniqueConstraint, LargeBinary
)
from sqlalchemy.orm import relationship, DeclarativeBase


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    __tablename__ = "app_settings"
    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)


class Position(Base):
    __tablename__ = "positions"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    sort_order = Column(Integer, nullable=False, default=0)

    members = relationship("Member", back_populates="position")


class Committee(Base):
    __tablename__ = "committees"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    sort_order = Column(Integer, nullable=False, default=0)

    members = relationship("Member", back_populates="committee")


class Division(Base):
    __tablename__ = "divisions"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    sort_order = Column(Integer, nullable=False, default=0)
    chair_member_id = Column(
        Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    chair = relationship("Member")


class Member(Base):
    __tablename__ = "members"
    id = Column(Integer, primary_key=True)
    member_number = Column(String, unique=True, nullable=False)
    position_id = Column(Integer, ForeignKey("positions.id"), nullable=True)
    committee_id = Column(Integer, ForeignKey("committees.id"), nullable=True)
    committee_role = Column(String, nullable=True)  # 担当副会頭/委員長/副委員長; NULL=委員
    organization_name = Column(String, nullable=False)
    organization_kana = Column(String, default="")
    title = Column(String, default="")
    name = Column(String, nullable=False)
    name_kana = Column(String, default="")
    notes = Column(Text, default="")
    is_active = Column(Boolean, default=True)
    display_order = Column(Integer, nullable=True)
    photo_thumb = Column(LargeBinary, nullable=True)  # 64×80px JPEG
    photo_full = Column(LargeBinary, nullable=True)   # max 400×500px JPEG
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False,
                        default=datetime.now, onupdate=datetime.now)

    position = relationship("Position", back_populates="members")
    committee = relationship("Committee", back_populates="members")
    email_addresses = relationship(
        "EmailAddress", back_populates="member",
        order_by="EmailAddress.sort_order",
        cascade="all, delete-orphan"
    )
    history = relationship(
        "MemberHistory", back_populates="member",
        order_by="(MemberHistory.changed_at.desc(), MemberHistory.id.desc())",
        cascade="all, delete-orphan"
    )


class EmailAddress(Base):
    __tablename__ = "email_addresses"
    id = Column(Integer, primary_key=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False)
    address = Column(String, nullable=False)
    label = Column(String, default="")
    sort_order = Column(Integer, nullable=False, default=1)

    member = relationship("Member", back_populates="email_addresses")


class MemberHistory(Base):
    __tablename__ = "member_history"
    id = Column(Integer, primary_key=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False)
    changed_at = Column(DateTime, nullable=False, default=datetime.now)
    changed_by = Column(String, nullable=False)
    change_reason = Column(String, nullable=False)
    snapshot = Column(Text, nullable=False)  # JSON: members全フィールド＋email_addresses配列
    import_batch_id = Column(String, nullable=True)  # インポート一括操作の識別子
    # 一括変更モード中の変更。履歴には残すが「最近の更新」一覧には表示しない
    exclude_from_recent = Column(Boolean, nullable=False, default=False)

    member = relationship("Member", back_populates="history")


class Signature(Base):
    __tablename__ = "signatures"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    body = Column(Text, nullable=False)
    is_default = Column(Boolean, default=False)
    staff_id = Column(Integer, ForeignKey("staff.id"), nullable=True)

    templates = relationship("EmailTemplate", back_populates="signature")


class EmailTemplate(Base):
    __tablename__ = "email_templates"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    subject = Column(String, nullable=False)
    body = Column(Text, nullable=False)
    signature_id = Column(Integer, ForeignKey("signatures.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False,
                        default=datetime.now, onupdate=datetime.now)

    signature = relationship("Signature", back_populates="templates")


class Staff(Base):
    __tablename__ = "staff"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    is_active = Column(Boolean, default=True)
    is_admin = Column(Boolean, default=False)

    send_jobs = relationship("SendJob", back_populates="staff")


class SendJob(Base):
    __tablename__ = "send_jobs"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    template_id = Column(Integer, ForeignKey("email_templates.id"), nullable=True)
    staff_id = Column(Integer, ForeignKey("staff.id"), nullable=True)
    status = Column(String, nullable=False, default="draft")
    total_count = Column(Integer, default=0)
    success_count = Column(Integer, default=0)
    error_count = Column(Integer, default=0)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    sent_at = Column(DateTime, nullable=True)

    template = relationship("EmailTemplate")
    staff = relationship("Staff", back_populates="send_jobs")
    logs = relationship("SendLog", back_populates="job", cascade="all, delete-orphan")


class SendLog(Base):
    __tablename__ = "send_logs"
    id = Column(Integer, primary_key=True)
    job_id = Column(Integer, ForeignKey("send_jobs.id"), nullable=False)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=True)
    to_address = Column(String, nullable=False)
    cc_addresses = Column(Text, nullable=False, default="[]")
    bcc_addresses = Column(Text, nullable=False, default="[]")
    subject = Column(String, nullable=False)
    status = Column(String, nullable=False)  # success / error / skip
    error_message = Column(Text, default="")
    sent_at = Column(DateTime, nullable=True)
    # Exchange Onlineのメッセージ追跡結果（送信受付結果とは別の非同期状態）
    delivery_status = Column(String, nullable=True, default="")
    delivery_message = Column(Text, default="")
    delivery_checked_at = Column(DateTime, nullable=True)

    job = relationship("SendJob", back_populates="logs")
    member = relationship("Member")


class Meeting(Base):
    __tablename__ = "meetings"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    date = Column(Date, nullable=False)
    target_position_ids = Column(Text, nullable=True)  # JSON list of position IDs; NULL=全員
    target_committee_ids = Column(Text, nullable=True)  # JSON list of committee IDs; NULL=全員
    target_division_ids = Column(Text, nullable=True)  # JSON list of divisions whose chairs are targeted
    # 種別: "会議"=出席/代理/委任/欠席を選ぶ、"イベント"=出席チェックのみ
    kind = Column(String, nullable=False, default="会議", server_default="会議")
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    records = relationship("AttendanceRecord", back_populates="meeting",
                           cascade="all, delete-orphan")
    logs = relationship("ReceptionLog", back_populates="meeting",
                        cascade="all, delete-orphan")
    processed_mails = relationship("ProcessedAttendanceMail",
                                   cascade="all, delete-orphan")


class ReceptionLog(Base):
    __tablename__ = "reception_logs"
    id = Column(Integer, primary_key=True)
    meeting_id  = Column(Integer, ForeignKey("meetings.id"), nullable=False)
    member_id   = Column(Integer, ForeignKey("members.id"),  nullable=False)
    staff_name  = Column(String,  nullable=False)
    old_status  = Column(String,  nullable=False, default="")
    new_status  = Column(String,  nullable=False)
    changed_at  = Column(DateTime, nullable=False, default=datetime.now)
    meeting = relationship("Meeting", back_populates="logs")
    member  = relationship("Member")


class AttendanceRecord(Base):
    __tablename__ = "attendance_records"
    id = Column(Integer, primary_key=True)
    meeting_id = Column(Integer, ForeignKey("meetings.id"), nullable=False)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False)
    status = Column(String, nullable=False, default="未回答")
    actual_status = Column(String, nullable=True, default="")   # 当日受付入力
    proxy_title = Column(String, default="")
    proxy_name = Column(String, default="")
    notes = Column(Text, default="")
    meeting = relationship("Meeting", back_populates="records")
    member = relationship("Member")
    __table_args__ = (UniqueConstraint("meeting_id", "member_id",
                                       name="uq_meeting_member"),)


class ProcessedAttendanceMail(Base):
    __tablename__ = "processed_attendance_mails"
    id = Column(Integer, primary_key=True)
    message_id = Column(String, unique=True, nullable=False)
    meeting_id = Column(Integer, ForeignKey("meetings.id"), nullable=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=True)
    received_at = Column(DateTime, nullable=False)
    processed_at = Column(DateTime, nullable=False, default=datetime.now)

    member = relationship("Member")


class AttendanceMailAlias(Base):
    """出欠連絡メールの事業所名表記 → 会員 の紐付けを記憶するテーブル。

    一度手動または自動でマッチングが確定した組み合わせを覚えておき、
    同じ表記のメールが次回以降も同じ会員に自動マッチングされるようにする。
    """
    __tablename__ = "attendance_mail_aliases"
    id = Column(Integer, primary_key=True)
    org_name_key = Column(String, unique=True, nullable=False)
    org_name_raw = Column(String, nullable=False)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False)
    updated_at = Column(DateTime, nullable=False, default=datetime.now,
                        onupdate=datetime.now)
    member = relationship("Member")
