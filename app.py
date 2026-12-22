from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, Response
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from collections import defaultdict
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired, FileAllowed
from wtforms import StringField, PasswordField, DateField, SelectField, IntegerField, SubmitField
from wtforms.validators import DataRequired, Length, NumberRange, ValidationError, Email
from sqlalchemy.orm import joinedload
from sqlalchemy import text as sql_text
from apscheduler.schedulers.background import BackgroundScheduler
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Mail
from dotenv import load_dotenv
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy.exc import IntegrityError
import csv
import io
import os
import re
import posixpath
import tempfile
import zipfile
import xml.etree.ElementTree as ET

load_dotenv()

app = Flask(__name__)
# Set SECRET_KEY in the environment (Railway variable). The fallback keeps
# existing sessions valid on deployments where the variable is not set yet,
# but it is public in source control and must not be relied on.
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'super-secret-key-change-me-98765')

# Database config with Railway/Postgres support + local SQLite fallback
DATABASE_URL = os.getenv('DATABASE_URL')
if DATABASE_URL:
    if DATABASE_URL.startswith('postgres://'):
        DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql+psycopg://', 1)
    elif DATABASE_URL.startswith('postgresql://'):
        DATABASE_URL = DATABASE_URL.replace('postgresql://', 'postgresql+psycopg://', 1)
    print(f"[DB] Using external database: {DATABASE_URL[:60]}...")
    app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL
    # NullPool opened a fresh TCP + TLS + auth handshake to Postgres on every
    # request. A small pool with pre-ping keeps connections warm while still
    # detecting ones the server has dropped, which is what NullPool was
    # working around. pool_recycle stays under typical idle timeouts.
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_size': 5,
        'max_overflow': 5,
        'pool_recycle': 280,
        'pool_pre_ping': True,
        # Keep remote connections alive; Railway's proxy drops idle ones.
        'connect_args': {
            'keepalives': 1,
            'keepalives_idle': 30,
            'keepalives_interval': 10,
            'keepalives_count': 5,
        },
    }
else:
    local_db = os.path.join(os.path.dirname(__file__), 'club.db')
    print('[DB] No DATABASE_URL found, using local SQLite database.')
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{local_db}'

app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

FROM_EMAIL = os.getenv("FROM_EMAIL")
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY")

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

TIME_SLOTS = [
    ("15:00", "3:00 - 3:20 pm"),
    ("15:20", "3:20 - 3:40 pm"),
    ("15:40", "3:40 - 4:00 pm"),
]
# Quick-pick slots offered beside the free-text box on the practice session
# form. TIME_SLOTS is left alone: it still backs the legacy `slot` field and
# the time_map display lookup.
# Password given to members created through the admin Add Member form.
NEW_MEMBER_PASSWORD = 'DECA2026!'

PRACTICE_SLOT_PRESETS = ['3:00-3:20', '3:20-3:40', '3:40-4:00']

ACTIVITY_TYPES = [
    'In-Person Roleplay',
    'Written Presentation',
    'Paper Exam',
]
# Map practice types to commitment buckets
ROLEPLAY_TYPES = {'In-Person Roleplay'}
EXAM_TYPES     = {'Paper Exam'}
WRITTEN_TYPES  = {'Written Presentation'}

# Per-conference requirements split by experience level (non-cumulative)
# Novice:     VCMC(RP:2,W:1,E:2), SVCDC(RP:1,W:1,E:2), SCDC(RP:2,W:1,E:2)
# Experienced:VCMC(RP:0,W:1,E:0), SVCDC(RP:2,W:1,E:2), SCDC(RP:1,W:1,E:1)
EVENT_REQUIREMENTS = {
    "N": {  # Novice
        "VCMC":  {"roleplay": 2, "written": 1, "exam": 2, "deadline": "2026-10-26"},
        "SVCDC": {"roleplay": 1, "written": 1, "exam": 2, "deadline": "2026-11-30"},
        "SCDC":  {"roleplay": 2, "written": 1, "exam": 2, "deadline": "2027-02-23"},
    },
    "E": {  # Experienced
        "VCMC":  {"roleplay": 0, "written": 1, "exam": 0, "deadline": "2026-10-26"},
        "SVCDC": {"roleplay": 2, "written": 1, "exam": 2, "deadline": "2026-11-30"},
        "SCDC":  {"roleplay": 1, "written": 1, "exam": 1, "deadline": "2027-02-23"},
    },
}

# Experienced members are exempt from the VCMC written presentation, except
# for these, who still have to complete it. Novices are unaffected, and so is
# every other conference. Listing the exceptions in code rather than editing
# rows directly matters: the startup sync rebuilds commitments from the matrix
# on every boot, so database-only edits would be undone on the next deploy.
# Only the analytics subteam may correct attendance from inside the app.
# Everyone else still sees the figures; they just cannot change them.
ATTENDANCE_EDITORS = {
    'philina.chen',
    'olivia.kang',
    'zihan.liu',
    'aryahi.sharma',
}


def can_edit_attendance(user=None):
    """True when this account is on the analytics subteam."""
    user = user or current_user
    return (
        getattr(user, 'is_authenticated', False)
        and (user.username or '').lower() in ATTENDANCE_EDITORS
    )


VCMC_WRITTEN_REQUIRED_EXPERIENCED = {
    'jayoon.koo',
    'chloe.xiao',
    'karen.xiao',
    'kevin.ou',
    'matthew.zhu',
    'connor.lam',
    'michael.qi',
    'zixuan.wang',
    'woobin.jang',
    'avaneesh.nangare',
    'nishanth.duvedi',
    'suvir.maniktala',
}


def requirement_rule(username, level, conference):
    """The requirement for one member at one conference.

    Same as EVENT_REQUIREMENTS, except an Experienced member not named in
    VCMC_WRITTEN_REQUIRED_EXPERIENCED has no VCMC written requirement, which
    leaves them with nothing to do for VCMC at all.
    """
    rule = EVENT_REQUIREMENTS.get(level, EVENT_REQUIREMENTS['N'])[conference]
    if (level == 'E'
            and conference == 'VCMC'
            and (username or '').lower() not in VCMC_WRITTEN_REQUIRED_EXPERIENCED):
        rule = dict(rule, written=0)
    return rule


CONFERENCE_ORDER = ["VCMC", "SVCDC", "SCDC"]
CONFERENCE_DEADLINES = {
    "VCMC":  "2026-10-26",
    "SVCDC": "2026-11-30",
    "SCDC":  "2027-02-23",
}

EVENT_TABS = [
    ('BOR', 'Business Operations Research'),
    ('BMOR', 'Business Management & Operations Research'),
    ('FOR', 'Financial Operations Research'),
    ('HTOR', 'Hospitality & Tourism Operations Research'),
    ('SEOR', 'Sports & Entertainment Operations Research'),
    ('IMC', 'Integrated Marketing Campaign'),
    ('IMCE', 'Integrated Marketing Campaign — Event'),
    ('IMCP', 'Integrated Marketing Campaign — Product'),
    ('IMCS', 'Integrated Marketing Campaign — Service'),
    ('ENT', 'Entrepreneurship'),
    ('EBG', 'Entrepreneurship — Business Growth'),
    ('EFB', 'Entrepreneurship — Franchise Business'),
    ('EIB', 'Entrepreneurship — International Business'),
    ('EIP', 'Entrepreneurship — Independent Business'),
    ('ESB', 'Entrepreneurship — Start-up Business'),
    ('IBP', 'International Business Plan'),
    ('PM', 'Project Management'),
    ('PMBS', 'Project Management — Business Solutions'),
    ('PMCD', 'Project Management — Community Development'),
    ('PMCA', 'Project Management — Campaign'),
    ('PMCG', 'Project Management — Consulting'),
    ('PMFL', 'Project Management — Financial Literacy'),
    ('PMSP', 'Project Management — Sports & Entertainment'),
    ('PS', 'Professional Selling'),
    ('FCE', 'Financial Consulting Event'),
    ('HTPS', 'Hospitality & Tourism Professional Selling'),
    ('PSE', 'Professional Selling — Event'),
]

CHECKLIST_ITEMS = {
    'VCMC': ['Roleplay 1', 'Written 1', 'Exam 1', 'Exam 2'],
    'SVCDC': ['Roleplay 1', 'Written 1', 'Exam 1', 'Exam 2'],
    'SCDC': ['Roleplay 1', 'Roleplay 2', 'Written 1', 'Exam 1', 'Exam 2'],
}

# Email that receives practice log completion notifications
PRACTICE_LOG_EMAIL = os.getenv("PRACTICE_LOG_EMAIL", "mentorship@vchsdeca.org")

# Attendance thresholds by experience level
# AH attendance has two numbers on purpose:
#   AH_THRESHOLD         — what actually flags a mentee as at risk (80%),
#                          giving roughly one absence of grace.
#   AH_DISPLAY_THRESHOLD — the requirement shown to mentees and officers
#                          (100%), so the stated expectation stays full
#                          attendance.
# Every user-facing string uses AH_DISPLAY_THRESHOLD; only the comparison
# uses AH_THRESHOLD.
AH_THRESHOLD = 0.80
AH_DISPLAY_THRESHOLD = 1.00
WS_THRESHOLD = {
    'N': 0.75,  # Novice: 75% workshop attendance
    'E': 0.25,  # Experienced: 25% workshop attendance
}

LOCAL_TZ = ZoneInfo("America/Los_Angeles")

# Validated from "2026-27 Officer List.xlsx". Position is intentionally omitted
# because application permissions are driven only by Account Access.
OFFICER_ROSTER_2026_27 = [
    ("Mr. Shimada", "Admin"),
    ("Dr. Stuart", "Admin"),
    ("Mrs. Parayno", "Admin"),
    ("Ms. Chicas", "Admin"),
    ("Ms. Wang", "Admin"),
    ("Hanna Li", "Admin, Officer"),
    ("Chloe Ding", "Admin, Officer"),
    ("Arissa Cao", "Admin, Officer"),
    ("Saron Amdeberhan", "Admin, Officer"),
    ("Revathi Mekkoth", "Officer"),
    ("Crystal Chen", "Officer"),
    ("Philina Chen", "Officer, Admin"),
    ("Natalie Zhang", "Officer"),
    ("Melody Leong", "Officer"),
    ("Aryahi Sharma", "Officer, Admin"),
    ("Olivia Kang", "Officer"),
    ("Zihan Liu", "Officer"),
    ("Aaron Vu", "Admin, Officer"),
    ("Thatcher Kim", "Admin, Officer"),
    ("Mia Tran", "Admin, Officer"),
    ("Yen-Nhi Tran", "Admin, Officer"),
    ("Eva Gu", "Officer"),
    ("Evelyn Bai", "Officer"),
    ("Allen Tu", "Officer"),
    ("Jessica Ma", "Officer"),
    ("Neela Koneru", "Officer"),
    ("Sophie Yu", "Officer"),
    ("Anay Kalchuri", "Officer"),
    ("Elizabeth Huang", "Officer"),
    ("Ayden Wang", "Officer"),
    ("Sophie Ji", "Officer"),
    ("Sarah Xu", "Officer"),
    ("Jason Huang", "Officer"),
    ("Purab Shah", "Officer"),
    ("Armaan Arya", "Officer"),
    ("Audrey Sansone", "Officer"),
    ("Riya Khattri", "Officer"),
    ("Zubin Lakhia", "Officer"),
]

# Officers who appear in the current 2026-27 roster but were not mentors in
# either of the 2025-26 MDP mentor/pod sheets.
#
# Hannah/Hanna Li and Elizabeth/Lizzie Huang are returning officers and are
# intentionally excluded.
NEW_OFFICERS_2026_27 = (
    "Crystal Chen",
    "Thatcher Kim",
    "Yen-Nhi Tran",
    "Eva Gu",
    "Evelyn Bai",
    "Allen Tu",
    "Jessica Ma",
    "Neela Koneru",
    "Sophie Yu",
    "Anay Kalchuri",
    "Sophie Ji",
    "Sarah Xu",
    "Jason Huang",
    "Purab Shah",
    "Armaan Arya",
    "Audrey Sansone",
    "Riya Khattri",
    "Zubin Lakhia",

    # Current officer additions already approved in this app.
    "Aryahi Sharma",
    "Olivia Kang",
    "Zihan Liu",
)

NEW_OFFICER_DEMO_PODS_KEY = "2026-27-new-officer-demo-pods-v2"



# Shared temporary passwords requested for the roster import. Railway variables
# can override these values without changing source code. Every imported user is
# required to choose an individual password on first login.
OFFICER_IMPORT_ADMIN_PASSWORD = os.getenv(
    "OFFICER_IMPORT_ADMIN_PASSWORD", "Admin2627!"
)
OFFICER_IMPORT_OFFICER_PASSWORD = os.getenv(
    "OFFICER_IMPORT_OFFICER_PASSWORD", "Officer2627!"
)
OFFICER_IMPORT_KEY = "2026-27-officer-roster-v3-advisors-and-additions"

# This migration updates already-imported databases without rerunning the full
# roster import (which would reset every officer's temporary password).
REMOVED_ADMIN_ACCESS = ("Olivia Kang", "Zihan Liu")
REMOVED_ADMIN_ACCESS_KEY = "2026-27-remove-admin-access-aryahi-olivia-zihan-v1"

GRANT_ARYAHI_ADMIN_KEY = "2026-27-grant-aryahi-admin-v1"

GRANT_ZIHAN_ADMIN_KEY = "2026-27-grant-zihan-admin-v1"

def grant_zihan_admin():
    if db.session.get(DataMigration, GRANT_ZIHAN_ADMIN_KEY):
        return
    user = User.query.filter(
        db.func.lower(User.username) == 'zihan.liu'
    ).first()
    if user:
        user.is_admin = True
        user.has_officer_access = True
        user.role = 'officer'
    db.session.add(DataMigration(
        key=GRANT_ZIHAN_ADMIN_KEY,
        details='Granted admin access to zihan.liu',
    ))
    db.session.commit()
    print('[Admin Grant] zihan.liu granted admin access.')

def grant_aryahi_admin():
    if db.session.get(DataMigration, GRANT_ARYAHI_ADMIN_KEY):
        return
    user = User.query.filter(
        db.func.lower(User.username) == 'aryahi.sharma'
    ).first()
    if user:
        user.is_admin = True
        user.has_officer_access = True
        user.role = 'officer'
    db.session.add(DataMigration(
        key=GRANT_ARYAHI_ADMIN_KEY,
        details='Granted admin access to aryahi.sharma',
    ))
    db.session.commit()
    print('[Admin Grant] aryahi.sharma granted admin access.')



class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(120))
    phone = db.Column(db.String(20))
    notify_enabled = db.Column(db.Boolean, default=False)
    remind_minutes_before = db.Column(db.Integer, default=60)
    must_change_password = db.Column(db.Boolean, default=False)
    is_admin = db.Column(db.Boolean, default=False)
    has_officer_access = db.Column(db.Boolean, default=False)
    is_competing = db.Column(db.Boolean, default=True)
    # Link to the mentee's written document (Google Doc, PDF, etc.). One per
    # mentee, since the written checklist is keyed on their event.
    written_url = db.Column(db.String(500), nullable=True)
    reset_token = db.Column(db.String(100), nullable=True)
    reset_token_expiry = db.Column(db.DateTime, nullable=True)

class Commitment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    member_name = db.Column(db.String(100))
    event = db.Column(db.String(20))
    required_roleplay = db.Column(db.Integer, default=0)
    required_written = db.Column(db.Integer, default=0)
    required_exam = db.Column(db.Float, default=0)
    remaining_roleplay = db.Column(db.Integer, default=0)
    remaining_written = db.Column(db.Integer, default=0)
    remaining_exam = db.Column(db.Float, default=0)
    deadline = db.Column(db.Date)
    grade = db.Column(db.String(10), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    user = db.relationship('User', backref='added_commitments')

class Workshop(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    time = db.Column(db.DateTime, nullable=False)
    officer_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    activity_type = db.Column(db.String(50), nullable=False)
    creator_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)

    __table_args__ = (
        db.UniqueConstraint('time', 'officer_id', name='unique_officer_timeslot'),
    )

    officer = db.relationship('User', foreign_keys=[officer_id], backref='hosted_workshops')
    creator = db.relationship('User', foreign_keys=[creator_id], backref='created_workshops')
    signups = db.relationship('User', secondary='workshop_signups', backref=db.backref('workshops', lazy='dynamic'))

workshop_signups = db.Table(
    'workshop_signups',
    db.Column('workshop_id', db.Integer, db.ForeignKey('workshop.id'), primary_key=True),
    db.Column('user_id', db.Integer, db.ForeignKey('user.id'), primary_key=True),
    db.Column('attended', db.Boolean, default=False, nullable=False)
)

class GeneralAttendance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    officer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    member_name = db.Column(db.String(100), nullable=False)
    manual_count = db.Column(db.Integer, default=0)
    officer = db.relationship('User', backref='general_attendances')

class AttendanceSubmission(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    workshop_id = db.Column(db.Integer, db.ForeignKey('workshop.id'), unique=True, nullable=False)
    officer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class ReminderLog(db.Model):
    """One row per reminder email sent, so a reminder is never sent twice.

    Reminders now cover practice sessions. workshop_id is retained and
    nullable so existing rows survive; nothing writes it any more.
    """
    id = db.Column(db.Integer, primary_key=True)
    workshop_id = db.Column(db.Integer, db.ForeignKey('workshop.id'), nullable=True)
    practice_session_id = db.Column(
        db.Integer, db.ForeignKey('practice_session.id'), nullable=True
    )
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            'practice_session_id', 'user_id', name='unique_practice_reminder'
        ),
    )

class AHAttendance(db.Model):
    """All-Hands attendance — one record per member per Wednesday lunch session."""
    __tablename__ = 'ah_attendance'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'session_date', name='uq_ah_user_date'),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    session_date = db.Column(db.Date, nullable=False)
    value = db.Column(db.Float, nullable=False)  # 1.0=present, 0.5=excused, 0.0=absent
    user = db.relationship('User', backref='ah_records')

class WSAttendance(db.Model):
    """Workshop attendance — one record per member per Wednesday after-school session."""
    __tablename__ = 'ws_attendance'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'session_date', name='uq_ws_user_date'),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    session_date = db.Column(db.Date, nullable=False)
    value = db.Column(db.Float, nullable=False)  # 1.0=present, 0.5=excused, 0.0=absent
    user = db.relationship('User', backref='ws_records')

class MentorPod(db.Model):
    """Links each member to their mentor pod and officer."""
    __tablename__ = 'mentor_pod'
    id = db.Column(db.Integer, primary_key=True)
    pod_number = db.Column(db.Integer, nullable=False)
    mentor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    member_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    experience_level = db.Column(db.String(1))   # 'N' = Novice, 'E' = Experienced
    year_in_deca = db.Column(db.String(20))
    event = db.Column(db.String(50), nullable=True)
    mentor = db.relationship('User', foreign_keys=[mentor_id], backref='pod_members')
    member = db.relationship('User', foreign_keys=[member_id], backref='pod')
    roleplay_event = db.Column(db.String(100), nullable=True)


class PracticeSession(db.Model):
    """A practice slot posted by an officer for their pod members to sign up for."""
    __tablename__ = 'practice_session'
    id = db.Column(db.Integer, primary_key=True)
    officer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    session_date = db.Column(db.Date, nullable=False)
    session_time = db.Column(db.String(40), nullable=False)
    practice_type = db.Column(db.String(30), nullable=False)
    conference = db.Column(db.String(10), nullable=False)
    member_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    # When set, only this pod member may see and claim the slot. When NULL the
    # slot is open to every member in the officer's pod.
    reserved_for_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    log_submitted = db.Column(db.Boolean, default=False)  # True after officer logs completion
    officer = db.relationship('User', foreign_keys=[officer_id], backref='posted_sessions')
    member = db.relationship('User', foreign_keys=[member_id], backref='signed_up_sessions')
    reserved_for = db.relationship('User', foreign_keys=[reserved_for_id])


class ExamUpload(db.Model):
    """Paper exam upload submitted by a member for officer review."""
    __tablename__ = 'exam_upload'
    id = db.Column(db.Integer, primary_key=True)
    member_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    conference = db.Column(db.String(10), nullable=False)
    cloudinary_url = db.Column(db.String(500), nullable=False)
    cloudinary_public_id = db.Column(db.String(200), nullable=False)
    notes = db.Column(db.Text, nullable=True)       # member notes (e.g. which exam)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    reviewed = db.Column(db.Boolean, default=False)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    commitment_id = db.Column(db.Integer, db.ForeignKey('commitment.id'), nullable=True)
    credited = db.Column(db.Boolean, default=False)  # officer marks credit after review
    member = db.relationship('User', foreign_keys=[member_id], backref='exam_uploads')
    reviewer = db.relationship('User', foreign_keys=[reviewer_id])


class Notification(db.Model):
    """In-app notification for officers and members."""
    __tablename__ = 'notification'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    message = db.Column(db.String(300), nullable=False)
    read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user = db.relationship('User', backref='notifications')

class WeeklyQuizResult(db.Model):
    """Per-member result for a weekly workshop quiz session."""
    __tablename__ = 'weekly_quiz_result'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'session_date', name='uq_quiz_user_date'),
    )
    id           = db.Column(db.Integer, primary_key=True)
    user_id      = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    session_date = db.Column(db.Date, nullable=False)
    attended     = db.Column(db.Boolean, default=False, nullable=False)
    excused      = db.Column(db.Boolean, default=False, nullable=False)
    score        = db.Column(db.Float, nullable=True)
    uploaded_by  = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    total_questions = db.Column(db.Integer, nullable=True, default=10)
    member       = db.relationship('User', foreign_keys=[user_id], backref='quiz_results')

class PracticeLog(db.Model):
    """Completion record submitted by officer after a practice session."""
    __tablename__ = 'practice_log'
    id = db.Column(db.Integer, primary_key=True)
    practice_session_id = db.Column(db.Integer, db.ForeignKey('practice_session.id'), nullable=True)
    officer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    member_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    commitment_id = db.Column(db.Integer, db.ForeignKey('commitment.id'), nullable=True)
    practice_type = db.Column(db.String(30), nullable=False)
    conference = db.Column(db.String(10), nullable=False)
    session_date = db.Column(db.Date, nullable=False)
    score = db.Column(db.Float, nullable=True)
    officer_notes = db.Column(db.Text, nullable=True)
    feedback = db.Column(db.Text, nullable=True)
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow)
    officer = db.relationship('User', foreign_keys=[officer_id], backref='submitted_logs')
    member = db.relationship('User', foreign_keys=[member_id], backref='practice_logs')
    session = db.relationship('PracticeSession', backref='log')


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

# ── Context processor: inject notification count into all templates ───────────

@app.context_processor
def inject_notification_defaults():
    """Inject shared navigation state into every template."""
    if current_user.is_authenticated:
        unread = Notification.query.filter_by(
            user_id=current_user.id, read=False).order_by(
            Notification.created_at.desc()).limit(10).all()
        return {'notifications': unread, 'unread_count': len(unread),
                'active_view': active_view(),
                'can_switch_view': can_switch_view(),
                'is_advisor': is_advisor, 'role_label': role_label}
    return {'notifications': [], 'unread_count': 0,
            'is_advisor': is_advisor, 'role_label': role_label,
            'active_view': None, 'can_switch_view': False}


# ── View mode ────────────────────────────────────────────────────────────────
#
# Users who are both admin and officer (analytics and mentorship team) can
# switch between seeing everyone and seeing only their own pod. The choice
# lives in the session, so it survives navigation but not logout.

VIEW_MODE_KEY = 'view_mode'


def is_advisor(user=None):
    """True for a faculty advisor rather than a student officer.

    The officer roster lists advisors by title -- ("Mr. Shimada", "Admin"),
    ("Dr. Stuart", "Admin") and so on -- and _canonical_officer_username
    turns a titled name into a bare surname with no dot, while every student
    becomes first.last. The import then gives every roster row role
    'officer', which is why advisors have been counted as officers.

    Checking the role as well keeps a plain 'admin' account, whose username
    also has no dot, out of this.
    """
    user = user if user is not None else current_user
    username = (getattr(user, 'username', '') or '')
    return getattr(user, 'role', '') == 'officer' and '.' not in username


def role_label(user=None):
    """How an account's role should read in the interface."""
    user = user if user is not None else current_user
    if is_advisor(user):
        return 'Advisor'
    role = (getattr(user, 'role', '') or '').strip()
    return role.title() if role else 'Member'


def can_switch_view():
    """True only for accounts holding both admin and officer access.

    Advisors are imported with access "Admin" alone, which leaves
    has_officer_access False — they are admin-only and get no toggle.
    """
    return (
        current_user.is_authenticated
        and current_user.is_admin
        and bool(current_user.has_officer_access)
    )


def active_view():
    """'admin' or 'officer' — the view currently in effect."""
    if not current_user.is_authenticated:
        return None
    if not current_user.is_admin:
        return 'officer' if current_user.role == 'officer' else None
    if can_switch_view() and session.get(VIEW_MODE_KEY) == 'officer':
        return 'officer'
    return 'admin'


def is_admin_view():
    """True if the user is an admin AND has not switched to officer view."""
    return current_user.is_authenticated and current_user.is_admin and \
        active_view() == 'admin'


def is_officer_view():
    """True if the user is acting as an officer."""
    return current_user.is_authenticated and current_user.role == 'officer'

def is_mdp_upload_enabled():
    """Feature flag for the admin MDP workbook upload.

    Off by default. Set MDP_UPLOAD_ENABLED=1 in the environment to turn it on
    once the workbook import has been verified against a real .xlsx export.
    """
    return os.getenv('MDP_UPLOAD_ENABLED', '').strip().lower() in {'1', 'true', 'yes', 'on'}


class DataMigration(db.Model):
    """Tracks one-time data migrations that have already run."""
    __tablename__ = 'data_migration'
    key = db.Column(db.String(100), primary_key=True)
    applied_at = db.Column(db.DateTime, default=datetime.utcnow)
    details = db.Column(db.Text, nullable=True)


class ChecklistRequirement(db.Model):
    """Written checklist requirement per event.

    ``deadline`` is stored as the raw text from the chapter deadline document
    (for example "11/15"); ``_parse_written_deadline`` resolves it to a date.
    """
    __tablename__ = 'checklist_requirement'
    id = db.Column(db.Integer, primary_key=True)
    member_name = db.Column(db.String(200), nullable=True)
    event = db.Column(db.String(50), nullable=False)
    item_name = db.Column(db.String(200), nullable=True)
    deadline = db.Column(db.String(50), nullable=True)
    completed = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class ChecklistItem(db.Model):
    """Individual checklist item for written progress tracking."""
    __tablename__ = 'checklist_item'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    member_name = db.Column(db.String(200), nullable=True)
    event = db.Column(db.String(50), nullable=False)
    item_name = db.Column(db.String(200), nullable=True)
    completed = db.Column(db.Boolean, default=False)
    completed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MDPAuditLog(db.Model):
    """Audit log for MDP data changes."""
    __tablename__ = 'mdp_audit_log'
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    actor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    action = db.Column(db.String(100), nullable=True)
    category = db.Column(db.String(100), nullable=True)
    details = db.Column(db.Text, nullable=True)
    actor = db.relationship('User', foreign_keys=[actor_id], backref='audit_logs')
    target_user = db.relationship('User', foreign_keys=[target_user_id])


class MentorPodEditLog(db.Model):
    """Record of a single pod membership change."""
    __tablename__ = 'mentor_pod_edit_log'
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    actor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    member_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    action = db.Column(db.String(100), nullable=True)
    details = db.Column(db.Text, nullable=True)
    actor = db.relationship('User', foreign_keys=[actor_id])
    member = db.relationship('User', foreign_keys=[member_id])

def _account_name_key(value):
    """Match names case-, whitespace-, and punctuation-insensitively."""
    return re.sub(r'[^a-z0-9]', '', (value or '').lower())


def _canonical_officer_username(full_name):
    """Convert a roster name to first.last, or an advisor's lowercase surname."""
    parts = re.findall(r'[a-z0-9]+(?:-[a-z0-9]+)*', (full_name or '').lower())
    if len(parts) >= 2 and parts[0] in {'mr', 'ms', 'mrs', 'dr'}:
        return parts[-1]
    if len(parts) < 2:
        raise ValueError(f'Officer name needs a first and last name: {full_name!r}')
    return f'{parts[0]}.{parts[-1]}'


def _delete_duplicate_member_account(member):
    """Delete a roster officer's duplicate member account and member data."""
    if member.role != 'member':
        raise ValueError(f'Refusing to delete non-member account: {member.username}')

    if Workshop.query.filter(
        (Workshop.officer_id == member.id) | (Workshop.creator_id == member.id)
    ).first():
        raise RuntimeError(
            f'Duplicate member {member.username} owns a workshop; '
            'manual review is required before deletion.'
        )

    AHAttendance.query.filter_by(user_id=member.id).delete()
    WSAttendance.query.filter_by(user_id=member.id).delete()
    MentorPod.query.filter(
        (MentorPod.member_id == member.id) | (MentorPod.mentor_id == member.id)
    ).delete(synchronize_session=False)
    Commitment.query.filter_by(user_id=member.id).delete()
    ReminderLog.query.filter_by(user_id=member.id).delete()
    ChecklistItem.query.filter_by(user_id=member.id).delete()
    ExamUpload.query.filter_by(member_id=member.id).delete()
    ExamUpload.query.filter_by(reviewer_id=member.id).update(
        {'reviewer_id': None}, synchronize_session=False
    )
    PracticeLog.query.filter(
        (PracticeLog.member_id == member.id) | (PracticeLog.officer_id == member.id)
    ).delete(synchronize_session=False)
    PracticeSession.query.filter_by(officer_id=member.id).delete()
    PracticeSession.query.filter_by(member_id=member.id).update(
        {'member_id': None}, synchronize_session=False
    )
    MentorPodEditLog.query.filter(
        (MentorPodEditLog.member_id == member.id)
        | (MentorPodEditLog.actor_id == member.id)
    ).delete(synchronize_session=False)
    MDPAuditLog.query.filter(
        (MDPAuditLog.target_user_id == member.id)
        | (MDPAuditLog.actor_id == member.id)
    ).delete(synchronize_session=False)
    AttendanceSubmission.query.filter_by(officer_id=member.id).delete()
    GeneralAttendance.query.filter(
        (GeneralAttendance.officer_id == member.id)
        | (
            db.func.lower(GeneralAttendance.member_name)
            == member.username.strip().lower()
        )
    ).delete(synchronize_session=False)
    db.session.execute(
        workshop_signups.delete().where(workshop_signups.c.user_id == member.id)
    )
    db.session.delete(member)


def import_2026_27_officer_roster():
    """Canonicalize the 2026-27 roster exactly once, in one transaction."""
    if db.session.get(DataMigration, OFFICER_IMPORT_KEY):
        return

    existing_by_key = defaultdict(list)
    for user in User.query.all():
        existing_by_key[_account_name_key(user.username)].append(user)

    created = 0
    updated = 0
    deleted_member_duplicates = 0
    for roster_name, access in OFFICER_ROSTER_2026_27:
        username = _canonical_officer_username(roster_name)
        roster_key = _account_name_key(roster_name)
        username_key = _account_name_key(username)
        candidate_keys = {roster_key, username_key}
        matches = []
        seen_user_ids = set()
        for candidate_key in candidate_keys:
            for candidate in existing_by_key.get(candidate_key, []):
                identity = candidate.id if candidate.id is not None else id(candidate)
                if identity not in seen_user_ids:
                    seen_user_ids.add(identity)
                    matches.append(candidate)
        officer_matches = [user for user in matches if user.role != 'member']
        member_matches = [user for user in matches if user.role == 'member']
        if len(officer_matches) > 1:
            names = ', '.join(user.username for user in officer_matches)
            raise RuntimeError(
                f'Multiple officer accounts match {roster_name}: {names}'
            )

        # Prefer an existing officer account. If only a member account exists,
        # convert one of those rows so the person's database identity is reused.
        user = officer_matches[0] if officer_matches else (
            member_matches.pop(0) if member_matches else None
        )
        is_admin = 'admin' in access.lower()
        temporary_password = (
            OFFICER_IMPORT_ADMIN_PASSWORD
            if is_admin else OFFICER_IMPORT_OFFICER_PASSWORD
        )

        if user is None:
            user = User(username=username)
            db.session.add(user)
            existing_by_key[username_key] = [user]
            created += 1
        else:
            updated += 1

        # If both officer and member accounts existed for this roster name,
        # remove only the duplicate member rows and their member-only records.
        for duplicate_member in member_matches:
            _delete_duplicate_member_account(duplicate_member)
            deleted_member_duplicates += 1
        if member_matches:
            db.session.flush()

        # The app represents admins as officer accounts with an admin flag.
        user.username = username
        user.role = 'officer'
        user.is_admin = is_admin
        user.has_officer_access = 'officer' in access.lower()
        user.password = generate_password_hash(temporary_password)
        user.must_change_password = True
        if user.is_competing is None:
            user.is_competing = True

    db.session.add(DataMigration(
        key=OFFICER_IMPORT_KEY,
        details=(
            f'Created {created}; updated {updated}; '
            f'deleted member duplicates {deleted_member_duplicates}; '
            f'total {len(OFFICER_ROSTER_2026_27)}'
        ),
    ))
    db.session.commit()
    print(
        f'[Officer Import] 2026-27 complete: created={created}, '
        f'updated={updated}, member_duplicates_deleted={deleted_member_duplicates}, '
        f'total={len(OFFICER_ROSTER_2026_27)}'
    )


def reconcile_removed_admin_access():
    """Remove admin access from the three officers in existing databases."""
    if db.session.get(DataMigration, REMOVED_ADMIN_ACCESS_KEY):
        return

    target_keys = set()
    for roster_name in REMOVED_ADMIN_ACCESS:
        target_keys.add(_account_name_key(roster_name))
        target_keys.add(_account_name_key(_canonical_officer_username(roster_name)))

    updated = []
    for user in User.query.all():
        if _account_name_key(user.username) in target_keys and user.is_admin:
            user.is_admin = False
            user.role = 'officer'
            user.has_officer_access = True
            updated.append(user.username)

    db.session.add(DataMigration(
        key=REMOVED_ADMIN_ACCESS_KEY,
        details=f'Removed admin access from: {", ".join(updated) or "no matching admins"}',
    ))
    db.session.commit()
    print(f'[Admin Access] removed from: {", ".join(updated) or "no matching admins"}')


def sync_officer_access_flags():
    """Backfill admin/officer access for old accounts without changing passwords."""
    roster_access = {}
    for roster_name, access in OFFICER_ROSTER_2026_27:
        permissions = (
            'admin' in access.lower(),
            'officer' in access.lower(),
        )
        roster_access[_account_name_key(roster_name)] = permissions
        roster_access[
            _account_name_key(_canonical_officer_username(roster_name))
        ] = permissions
    changed = False
    for user in User.query.all():
        key = _account_name_key(user.username)
        if key in roster_access:
            desired_admin, desired_officer = roster_access[key]
            if bool(user.is_admin) != desired_admin:
                user.is_admin = desired_admin
                changed = True
            if user.role != 'officer':
                user.role = 'officer'
                changed = True
        elif user.role == 'officer' and not user.is_admin:
            # Preserve officer-only accounts created outside the roster import.
            desired_officer = True
        else:
            # Unknown legacy admins remain admin-only until explicitly granted
            # officer access through the normal admin toggle workflow.
            continue
        if bool(user.has_officer_access) != desired_officer:
            user.has_officer_access = desired_officer
            changed = True

    if changed:
        db.session.commit()


def create_new_officer_demo_pods():
    """Ensure every newly added officer has six demo mentees.

    This seeds roughly 126 placeholder "test" member accounts. It never
    completed before because recording the migration raised, so the work was
    rolled back on every boot. Now that it runs, set SKIP_DEMO_PODS=1 in the
    environment to keep placeholder accounts out of a live database.
    """
    if os.getenv('SKIP_DEMO_PODS', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
        print('[Demo Pods] skipped: SKIP_DEMO_PODS is set.')
        return
    if db.session.get(DataMigration, NEW_OFFICER_DEMO_PODS_KEY):
        return

    used_usernames = {
        user.username.lower()
        for user in User.query.all()
    }
    next_test_number = 1

    def next_test_username():
        nonlocal next_test_number

        while f"test{next_test_number}" in used_usernames:
            next_test_number += 1

        username = f"test{next_test_number}"
        used_usernames.add(username)
        next_test_number += 1
        return username

    # Six sample mentees covering different events and experience levels.
    demo_profiles = (
        {"experience_level": "N", "event": "BOR"},
        {"experience_level": "E", "event": "IMC"},
        {"experience_level": "N", "event": "EIP"},
        {"experience_level": "E", "event": "PM"},
        {"experience_level": "N", "event": "PSE"},
        {"experience_level": "E", "event": "EFB"},
    )

    created_members = []
    completed_officers = []
    missing_officers = []

    for officer_name in NEW_OFFICERS_2026_27:
        officer_username = _canonical_officer_username(officer_name)

        officer = User.query.filter(
            db.func.lower(User.username) == officer_username.lower()
        ).first()

        if not officer or not officer.has_officer_access:
            missing_officers.append(officer_username)
            continue

        # Count only test mentees previously created by this feature.
        existing_demo_count = MentorPod.query.filter_by(
            mentor_id=officer.id,
            year_in_deca="Demo",
        ).count()

        if existing_demo_count >= 6:
            completed_officers.append(officer.username)
            continue

        # If two were created previously, this starts at profile three and
        # creates only the four missing demo mentees.
        profiles_to_create = demo_profiles[existing_demo_count:]

        for profile in profiles_to_create:
            username = next_test_username()

            demo_member = User(
                username=username,
                password=generate_password_hash(os.urandom(32).hex()),
                role="member",
                is_admin=False,
                has_officer_access=False,
                is_competing=False,
                must_change_password=False,
                notify_enabled=False,
            )
            db.session.add(demo_member)
            db.session.flush()

            db.session.add(MentorPod(
                pod_number=1,
                mentor_id=officer.id,
                member_id=demo_member.id,
                experience_level=profile["experience_level"],
                event=profile["event"],
                year_in_deca="Demo",
            ))

            requirements = EVENT_REQUIREMENTS[
                profile["experience_level"]
            ]

            for conference, rule in requirements.items():
                db.session.add(Commitment(
                    member_name=demo_member.username,
                    event=conference,
                    required_roleplay=rule["roleplay"],
                    required_written=rule["written"],
                    required_exam=rule["exam"],
                    remaining_roleplay=rule["roleplay"],
                    remaining_written=rule["written"],
                    remaining_exam=rule["exam"],
                    deadline=datetime.strptime(
                        rule["deadline"],
                        "%Y-%m-%d",
                    ).date(),
                    user_id=demo_member.id,
                ))

            created_members.append(demo_member.username)

    db.session.add(DataMigration(
        key=NEW_OFFICER_DEMO_PODS_KEY,
        details=(
            f"Created {len(created_members)} demo members; "
            f"already complete {len(completed_officers)}; "
            f"missing officers {len(missing_officers)}"
        ),
    ))

    db.session.commit()

    print(
        f"[Demo Pods] created={len(created_members)}, "
        f"already_complete={len(completed_officers)}, "
        f"missing={len(missing_officers)}"
    )

    if missing_officers:
        print(
            "[Demo Pods] officer accounts not found: "
            + ", ".join(missing_officers)
        )
ANNEKA_EXPERIENCED_KEY = "2026-27-anneka-prusty-experienced-v1"

def set_anneka_prusty_experienced():
    if db.session.get(DataMigration, ANNEKA_EXPERIENCED_KEY):
        return
    user = (
        User.query.filter(db.func.lower(User.username) == 'anneka.prusty').first()
        or User.query.filter(db.func.lower(User.username).like('%anneka%')).first()
    )
    if user:
        pod = MentorPod.query.filter_by(member_id=user.id).first()
        if pod:
            pod.experience_level = 'E'
        reqs = EVENT_REQUIREMENTS.get('E', EVENT_REQUIREMENTS['N'])
        for conf, rule in reqs.items():
            com = Commitment.query.filter_by(member_name=user.username, event=conf).first()
            if com:
                completed_rp = com.required_roleplay - com.remaining_roleplay
                completed_ex = com.required_exam - com.remaining_exam
                completed_wr = com.required_written - com.remaining_written
                com.required_roleplay = rule["roleplay"]
                com.required_written  = rule["written"]
                com.required_exam     = rule["exam"]
                com.remaining_roleplay = max(0, rule["roleplay"] - completed_rp)
                com.remaining_written  = max(0, rule["written"]  - completed_wr)
                com.remaining_exam     = max(0, rule["exam"]     - completed_ex)
    db.session.add(DataMigration(
        key=ANNEKA_EXPERIENCED_KEY,
        details='Set Anneka Prusty experience_level to E',
    ))
    db.session.commit()
    print('[Experience Update] Anneka Prusty set to Experienced.')

def reconcile_saron_access():
    """Correct the old Saron username typo without changing the password."""
    correct = User.query.filter(
        db.func.lower(User.username) == 'saron.amdeberhan'
    ).first()

    typo = User.query.filter(
        db.func.lower(User.username) == 'saron.amberhan'
    ).first()

    # If only the typo account exists, rename it so its password and data remain.
    if correct is None and typo is not None:
        typo.username = 'saron.amdeberhan'
        correct = typo
        typo = None

    if correct is not None:
        correct.role = 'officer'
        correct.is_admin = True
        correct.has_officer_access = True

    # If both accounts exist, remove access from the unintended typo account.
    if typo is not None and typo.id != correct.id:
        typo.is_admin = False
        typo.has_officer_access = False
        typo.role = 'member'

    db.session.commit()

# ── Dependency-free MDP workbook import ─────────────────────────────────────

_XLSX_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_XLSX_REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
_XLSX_PACKAGE_REL_NS = 'http://schemas.openxmlformats.org/package/2006/relationships'
_WRITTEN_DEADLINE_RE = re.compile(r'(?<!\d)(\d{1,2}/\d{1,2})(?!\d)')


def _spreadsheet_text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r'\s+', ' ', str(value).replace('\n', ' ')).strip()

def _roleplay_code(value):
    text = _spreadsheet_text(value)
    if text.strip('-').strip() == '':
        return ''
    text = re.sub(r'^\s*RP\s*:\s*', '', text, flags=re.IGNORECASE)

    # Match the extraction used on Mentor Pods:
    # "Human Resources Management (HRM)" becomes "HRM".
    if '(' in text:
        return text.rsplit('(', 1)[-1].replace(')', '').strip()

    return text



@app.context_processor
def inject_roleplay_code_helper():
    return {'roleplay_code': _roleplay_code}


def _spreadsheet_key(value):
    return _spreadsheet_text(value).lower()


def _spreadsheet_event_key(value):
    key = _spreadsheet_text(value).upper()
    return 'NA' if key in {'N/A', 'N-A'} else key


def _xlsx_formula_fallback(formula):
    """Recover the cached Google-Sheets value stored in an IFERROR formula."""
    text = (formula or '').strip()
    if not text.upper().startswith('IFERROR('):
        return None
    match = re.search(
        r',\s*("(?:[^"]|"")*"|[-+]?\d+(?:\.\d+)?)\s*\)\s*$',
        text,
    )
    if not match:
        return None
    raw = match.group(1)
    if raw.startswith('"'):
        return raw[1:-1].replace('""', '"')
    try:
        number = float(raw)
        return int(number) if number.is_integer() else number
    except ValueError:
        return None


def _xlsx_column_index(cell_reference):
    letters = re.match(r'[A-Z]+', (cell_reference or '').upper())
    if not letters:
        return 0
    result = 0
    for char in letters.group(0):
        result = result * 26 + ord(char) - ord('A') + 1
    return result - 1


def _xlsx_cell_value(cell, shared_strings):
    cell_type = cell.attrib.get('t')
    formula_node = cell.find(f'{{{_XLSX_NS}}}f')
    formula = formula_node.text if formula_node is not None else ''
    value_node = cell.find(f'{{{_XLSX_NS}}}v')
    raw = value_node.text if value_node is not None else None

    if cell_type == 'inlineStr':
        parts = [node.text or '' for node in cell.findall(f'.//{{{_XLSX_NS}}}t')]
        value = ''.join(parts)
    elif cell_type == 's' and raw is not None:
        try:
            value = shared_strings[int(raw)]
        except (ValueError, IndexError):
            value = ''
    elif cell_type == 'b':
        value = raw == '1'
    elif cell_type in {'str', 'e'}:
        value = raw or ''
    elif raw in (None, ''):
        value = ''
    else:
        try:
            number = float(raw)
            value = int(number) if number.is_integer() else number
        except ValueError:
            value = raw

    # The Pods sheet was exported from Google Sheets. Excel stores #NAME? in
    # its value cache and the real imported value as IFERROR's final argument.
    if value in ('', '#NAME?') and formula:
        fallback = _xlsx_formula_fallback(formula)
        if fallback is not None:
            value = fallback
    return value


def _read_xlsx_sheets(path, wanted_names):
    """Return {sheet_name: rows} using only Python's standard library."""
    with zipfile.ZipFile(path) as archive:
        shared_strings = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            root = ET.fromstring(archive.read('xl/sharedStrings.xml'))
            for item in root.findall(f'{{{_XLSX_NS}}}si'):
                shared_strings.append(''.join(
                    node.text or '' for node in item.findall(f'.//{{{_XLSX_NS}}}t')
                ))

        workbook_root = ET.fromstring(archive.read('xl/workbook.xml'))
        rels_root = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        relationships = {
            rel.attrib['Id']: rel.attrib['Target']
            for rel in rels_root.findall(f'{{{_XLSX_PACKAGE_REL_NS}}}Relationship')
        }
        sheet_paths = {}
        for sheet in workbook_root.findall(f'.//{{{_XLSX_NS}}}sheet'):
            name = sheet.attrib.get('name')
            if name not in wanted_names:
                continue
            rel_id = sheet.attrib.get(f'{{{_XLSX_REL_NS}}}id')
            target = relationships.get(rel_id, '')
            sheet_paths[name] = (
                target.lstrip('/') if target.startswith('/')
                else posixpath.normpath(posixpath.join('xl', target))
            )

        missing = sorted(set(wanted_names) - set(sheet_paths))
        if missing:
            raise RuntimeError(f'MDP workbook is missing sheet(s): {", ".join(missing)}')

        result = {}
        for name, sheet_path in sheet_paths.items():
            root = ET.fromstring(archive.read(sheet_path))
            rows = []
            for row_node in root.findall(f'.//{{{_XLSX_NS}}}sheetData/{{{_XLSX_NS}}}row'):
                values_by_index = {}
                for cell in row_node.findall(f'{{{_XLSX_NS}}}c'):
                    index = _xlsx_column_index(cell.attrib.get('r'))
                    values_by_index[index] = _xlsx_cell_value(cell, shared_strings)
                if values_by_index:
                    width = max(values_by_index) + 1
                    row = [''] * width
                    for index, value in values_by_index.items():
                        row[index] = value
                else:
                    row = []
                rows.append(row)
            result[name] = rows
        return result


def _row_value(row, index):
    return row[index] if index is not None and index < len(row) else ''


def _header_index(headers, *wanted):
    wanted_keys = {_spreadsheet_key(value) for value in wanted}
    for index, header in enumerate(headers):
        if _spreadsheet_key(header) in wanted_keys:
            return index
    return None


def _spreadsheet_number(value):
    try:
        return int(round(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def _spreadsheet_checked(value):
    if isinstance(value, bool):
        return value
    try:
        return float(value) == 1.0
    except (TypeError, ValueError):
        return _spreadsheet_key(value) in {'true', 'yes', 'y', 'checked', 'x'}


# Manual spreadsheet-name -> username fixes, for the cases where a workbook
# name cannot be matched automatically (nicknames, married names, typos).
# Keys must be normalized with _spreadsheet_key(); values are candidate
# usernames tried in order. Empty by default: the fallback matching below
# (email, email local part, then name variants) handles the normal cases.
SPREADSHEET_ACCOUNT_OVERRIDES = {
    # '<normalized spreadsheet name>': ('first.last',),
}


def _spreadsheet_username_candidates(name):
    normalized = _spreadsheet_key(name)
    if not normalized:
        return []
    parts = normalized.split()
    candidates = {
        normalized,
        normalized.replace(' ', ''),
        normalized.replace(' ', '.'),
        normalized.replace(' ', '_'),
    }
    if len(parts) >= 2:
        candidates.add(f'{parts[0]}.{parts[-1]}')
    return list(candidates)


def _find_spreadsheet_user(name, email, users_by_username, users_by_email):
    normalized_name = _spreadsheet_key(name)
    for username in SPREADSHEET_ACCOUNT_OVERRIDES.get(normalized_name, ()):
        user = users_by_username.get(username.lower())
        if user:
            return user
    normalized_email = _spreadsheet_key(email)
    if normalized_email and normalized_email in users_by_email:
        return users_by_email[normalized_email]
    # Most app usernames are the local part of the Warriorlife email. This
    # keeps imports reliable even when the User.email field was never filled.
    if '@' in normalized_email:
        email_username = normalized_email.split('@', 1)[0]
        user = users_by_username.get(email_username)
        if user:
            return user
    for candidate in _spreadsheet_username_candidates(name):
        user = users_by_username.get(candidate)
        if user:
            return user
    return None


def _conference_columns(headers):
    """Map duplicate RP/EX/WR headers inside their conference block."""
    result = defaultdict(dict)
    active_conference = None
    for index, header in enumerate(headers):
        key = _spreadsheet_key(header)
        conference_match = re.search(r'\b(vcmc|svcdc|scdc)\b', key)
        if conference_match and ('conference:' in key or 'commitments' in key):
            active_conference = conference_match.group(1).upper()
            continue
        if not active_conference:
            continue
        if key.startswith('roleplays:'):
            result[active_conference]['roleplay'] = index
        elif key.startswith('exams:'):
            result[active_conference]['exam'] = index
        elif key.startswith('written presentation:'):
            result[active_conference]['written'] = index
    return dict(result)


def _written_columns(headers):
    start_index = _header_index(headers, 'SCDC Total Progress')
    if start_index is None:
        return []
    end_index = None
    for index in range(start_index + 1, len(headers)):
        key = _spreadsheet_key(headers[index])
        if 'conference:' in key and 'vcmc' in key:
            end_index = index
            break
    if end_index is None:
        return []
    columns = []
    for index in range(start_index + 1, end_index):
        header = _spreadsheet_text(headers[index])
        match = _WRITTEN_DEADLINE_RE.search(header)
        if not match:
            continue
        deadline = match.group(1)
        item_name = _WRITTEN_DEADLINE_RE.sub('', header).strip(' -–—().:')
        if item_name:
            columns.append((index, item_name, deadline))
    return columns


def _format_spreadsheet_grade(value):
    if value in (None, ''):
        return None

    try:
        number = float(value)
    except (TypeError, ValueError):
        return _spreadsheet_text(value) or None

    if -2 <= number <= 2:
        number *= 100

    formatted = f'{number:.3f}'.rstrip('0').rstrip('.')
    return f'{formatted}%'

def import_roleplay_events_from_attendance_workbook(path):
    sheets = _read_xlsx_sheets(path, {'AH Attendance'})
    rows = sheets['AH Attendance']

    if not rows:
        raise RuntimeError('AH Attendance sheet is empty.')

    headers = rows[0]
    email_col = _header_index(headers, 'Email')
    roleplay_col = _header_index(headers, 'Roleplay')

    if email_col is None or roleplay_col is None:
        raise RuntimeError(
            'AH Attendance must contain Email and Roleplay columns.'
        )

    users = User.query.all()
    users_by_username = {user.username.lower(): user for user in users}
    users_by_email = {
        _spreadsheet_key(user.email): user
        for user in users
        if user.email
    }
    pods_by_member = {
        pod.member_id: pod
        for pod in MentorPod.query.all()
    }

    stats = {
        'matched': 0,
        'updated': 0,
        'unmatched': [],
        'without_pod': [],
        'blank': [],
    }

    for row in rows[1:]:
        email = _spreadsheet_key(_row_value(row, email_col))
        roleplay_event = _spreadsheet_text(
            _row_value(row, roleplay_col)
        )

        if not email:
            continue

        member = _find_spreadsheet_user(
            '',
            email,
            users_by_username,
            users_by_email,
        )

        if not member:
            stats['unmatched'].append(email)
            continue

        if not roleplay_event:
            stats['blank'].append(member.username)
            continue

        pod = pods_by_member.get(member.id)
        if not pod:
            stats['without_pod'].append(member.username)
            continue

        stats['matched'] += 1
        if pod.roleplay_event != roleplay_event:
            pod.roleplay_event = roleplay_event
            stats['updated'] += 1

    return stats



def normalize_stored_conference_grades():
    """Repair older imported grades such as 1.1 that mean 110%."""
    changed = 0

    for commitment in Commitment.query.filter(
        Commitment.grade.is_not(None)
    ).all():
        raw = str(commitment.grade).strip()
        numeric_text = raw.replace('%', '').strip()

        try:
            number = float(numeric_text)
        except ValueError:
            continue

        # Values without a percent sign between -2 and 2 came from
        # spreadsheet percentage ratios.
        if '%' not in raw and -2 <= number <= 2:
            number *= 100

        normalized = f'{number:.1f}%'

        if commitment.grade != normalized:
            commitment.grade = normalized
            changed += 1

    if changed:
        db.session.commit()
        print(f'[Grade Repair] normalized {changed} conference grade(s).')


def import_mdp_tracking_workbook(path, commitments_only=False):
    """Synchronize matched members from the MDP workbook transactionally."""
    wanted_sheets = {tab for tab, _ in EVENT_TABS} | {
        'Pods (VIEW ONLY)',
        'Mentee Commitment TrackingMDP',
    }
    sheets = _read_xlsx_sheets(path, wanted_sheets)

    main_rows = sheets['Mentee Commitment TrackingMDP']
    if not main_rows:
        raise RuntimeError('MDP summary sheet is empty.')
    main_headers = main_rows[0]
    main_name_col = _header_index(main_headers, 'Mentee Name')
    main_email_col = _header_index(main_headers, 'Email')
    main_event_col = _header_index(main_headers, 'Event')
    main_category_col = _header_index(main_headers, 'Event Category')
    grade_columns = {
        'VCMC': _header_index(main_headers, 'MC Grade'),
        'SVCDC': _header_index(main_headers, 'SV Grade'),
        'SCDC': _header_index(main_headers, 'SC Grade'),
    }
    event_to_category = {}
    grades_by_identity = {}
    for row in main_rows[1:]:
        name = _spreadsheet_text(_row_value(row, main_name_col))
        email = _spreadsheet_key(_row_value(row, main_email_col))
        event = _spreadsheet_event_key(_row_value(row, main_event_col))
        category = _spreadsheet_event_key(_row_value(row, main_category_col))
        if event and category:
            event_to_category[event] = category
        grades = {
            conference: _format_spreadsheet_grade(_row_value(row, column))
            for conference, column in grade_columns.items()
        }
        for identity in (email, _spreadsheet_key(name)):
            if identity:
                grades_by_identity[identity] = grades

    completion_by_identity = {}
    written_requirements = {}
    written_completion = {}
    for tab, _ in EVENT_TABS:
        rows = sheets[tab]
        if not rows:
            continue
        headers = rows[0]
        name_col = _header_index(headers, 'Legal Name', 'Legal name', 'Mentee Name', 'Mentee', 'Name')
        email_col = _header_index(headers, 'Email')
        event_col = _header_index(headers, 'Event')
        conference_columns = _conference_columns(headers)
        written_columns = _written_columns(headers)
        for row in rows[1:]:
            name = _spreadsheet_text(_row_value(row, name_col))
            email = _spreadsheet_key(_row_value(row, email_col))
            event = _spreadsheet_event_key(_row_value(row, event_col))
            if not name or not event:
                continue
            category = event_to_category.get(event, event)
            if category != tab:
                continue
            completion = {
                conference: {
                    bucket: _spreadsheet_number(_row_value(row, column))
                    for bucket, column in bucket_columns.items()
                }
                for conference, bucket_columns in conference_columns.items()
            }
            checks = {
                item_name: _spreadsheet_checked(_row_value(row, column))
                for column, item_name, _ in written_columns
            }
            for _, item_name, deadline in written_columns:
                written_requirements[(event, item_name)] = deadline
            for identity in (email, _spreadsheet_key(name)):
                if identity:
                    completion_by_identity[identity] = completion
                    written_completion[(identity, event)] = checks

    pods_rows = sheets['Pods (VIEW ONLY)']
    if not pods_rows:
        raise RuntimeError('Pods (VIEW ONLY) sheet is empty.')
    pod_headers = pods_rows[0]
    pod_number_col = 0
    mentor_col = _header_index(pod_headers, 'Mentor')
    mentee_col = _header_index(pod_headers, 'Mentee')
    pod_email_col = _header_index(pod_headers, 'Email')
    status_col = _header_index(pod_headers, 'Status')
    years_col = _header_index(pod_headers, 'Years in DECA')
    pod_event_col = _header_index(pod_headers, 'Event')
    pod_roleplay_event_col = _header_index(pod_headers, 'Roleplay')
    legal_name_col = _header_index(pod_headers, 'Legal name', 'Legal Name')

    all_users = User.query.all()
    users_by_username = {user.username.lower(): user for user in all_users}
    users_by_email = {
        user.email.lower(): user for user in all_users if user.email
    }
    officer_users = [user for user in all_users if user.role == 'officer']
    officers_by_username = {user.username.lower(): user for user in officer_users}
    officers_by_email = {
        user.email.lower(): user for user in officer_users if user.email
    }
    pods_by_user = {
        pod.member_id: pod for pod in MentorPod.query.all()
    }
    commitments_by_key = {
        (commitment.user_id, commitment.event): commitment
        for commitment in Commitment.query.filter(Commitment.user_id.is_not(None)).all()
    }
    checklist_items_by_key = {
        (item.user_id, item.event, item.item_name): item
        for item in ChecklistItem.query.all()
    }

    matched_user_ids = set()
    unmatched_members = []
    members_without_completion = []
    unmatched_mentors = []
    pods_updated = commitments_updated = checklist_items_updated = 0

    # Replace the written catalog only for a full import. A corrective
    # commitment-only run must not overwrite checkbox changes made in the app.
    if not commitments_only:
        ChecklistRequirement.query.delete()
        for (event, item_name), deadline in sorted(written_requirements.items()):
            db.session.add(ChecklistRequirement(
                event=event,
                item_name=item_name,
                deadline=deadline,
            ))

    for row in pods_rows[1:]:
        mentee_name = _spreadsheet_text(_row_value(row, mentee_col))
        legal_name = _spreadsheet_text(_row_value(row, legal_name_col))
        display_name = legal_name or mentee_name
        email = _spreadsheet_text(_row_value(row, pod_email_col))
        if not display_name and not email:
            continue
        # Google Sheets leaves formula artifacts below the real pod roster.
        # Every actual roster row has a Warriorlife email; ignoring the
        # artifacts prevents team IDs from being reported as fake members.
        if '@' not in email:
            continue
        member = _find_spreadsheet_user(
            display_name or mentee_name,
            email,
            users_by_username,
            users_by_email,
        ) or _find_spreadsheet_user(
            mentee_name,
            email,
            users_by_username,
            users_by_email,
        )
        if not member:
            unmatched_members.append(display_name or email)
            continue

        mentor_name = _spreadsheet_text(_row_value(row, mentor_col))
        mentor = None
        if not commitments_only:
            mentor = _find_spreadsheet_user(
                mentor_name,
                '',
                officers_by_username,
                officers_by_email,
            )
            if not mentor:
                unmatched_mentors.append(f'{mentor_name} ({member.username})')

        matched_user_ids.add(member.id)
        status = _spreadsheet_text(_row_value(row, status_col))
        level = 'E' if status.lower() == 'experienced' else 'N'
        event = _spreadsheet_event_key(_row_value(row, pod_event_col))
        raw = _spreadsheet_text(
            _row_value(row, pod_roleplay_event_col)
        )
        roleplay_event = raw or None


        year_in_deca = _spreadsheet_text(_row_value(row, years_col)) or None
        if not commitments_only:
            if email and not member.email:
                member.email = email
                users_by_email[email.lower()] = member
            member.is_competing = status.lower() != 'non-compete'
            pod = pods_by_user.get(member.id)
            if not pod and mentor:
                pod = MentorPod(member_id=member.id, mentor_id=mentor.id, pod_number=0)
                db.session.add(pod)
                pods_by_user[member.id] = pod
            if pod:
                if mentor:
                    pod.mentor_id = mentor.id
                pod.experience_level = level
                pod.year_in_deca = year_in_deca
                pod.event = event or None
                pod.roleplay_event = roleplay_event
                pod_number = _spreadsheet_number(_row_value(row, pod_number_col))
                if pod_number:
                    pod.pod_number = pod_number
                pods_updated += 1

        identities = [_spreadsheet_key(email), _spreadsheet_key(display_name), _spreadsheet_key(mentee_name)]
        completion = next(
            (completion_by_identity[key] for key in identities if key in completion_by_identity),
            None,
        )
        # A missing completion row is a mapping error, not proof that the
        # member completed zero requirements. Preserve the existing database
        # rows and surface the name in import diagnostics instead of silently
        # resetting all three conferences to 0 completed.
        if completion is None:
            members_without_completion.append(display_name or email)
            continue
        grades = next(
            (grades_by_identity[key] for key in identities if key in grades_by_identity),
            {},
        )
        requirements = EVENT_REQUIREMENTS.get(level, EVENT_REQUIREMENTS['N'])
        active_conf = get_active_conference()
        active_idx = CONFERENCE_ORDER.index(active_conf) if active_conf in CONFERENCE_ORDER else len(CONFERENCE_ORDER) - 1
        for conference in CONFERENCE_ORDER[:active_idx + 1]:
            rule = requirements[conference]
            done = completion.get(conference)
            required = {
                bucket: (
                    rule[bucket]
                    if done is None or bucket in done
                    else 0
                )
                for bucket in ('roleplay', 'written', 'exam')
            }
            done = done or {}
            commitment_key = (member.id, conference)
            commitment = commitments_by_key.get(commitment_key)
            if not commitment:
                commitment = Commitment(
                    user_id=member.id,
                    member_name=member.username,
                    event=conference,
                )
                db.session.add(commitment)
                commitments_by_key[commitment_key] = commitment
            commitment.member_name = member.username
            commitment.required_roleplay = required['roleplay']
            commitment.required_written = required['written']
            commitment.required_exam = required['exam']
            commitment.remaining_roleplay = max(0, required['roleplay'] - done.get('roleplay', 0))
            commitment.remaining_written = max(0, required['written'] - done.get('written', 0))
            commitment.remaining_exam = max(0, required['exam'] - done.get('exam', 0))
            commitment.deadline = datetime.strptime(rule['deadline'], '%Y-%m-%d').date()
            imported_grade = grades.get(conference)

            if imported_grade is not None:
                # Update the selected commitment and every legacy duplicate.
                # Some older databases contain more than one commitment row
                # for the same member and conference.
                matching_grade_rows = Commitment.query.filter(
                    Commitment.event == conference,
                    db.or_(
                        Commitment.user_id == member.id,
                        db.func.lower(Commitment.member_name)
                        == member.username.lower(),
                    ),
                ).all()

                if commitment not in matching_grade_rows:
                    matching_grade_rows.append(commitment)

                for grade_row in matching_grade_rows:
                    grade_row.grade = imported_grade
                    grade_row.user_id = member.id
                    grade_row.member_name = member.username


            commitments_updated += 1

        if not commitments_only:
            checks = next(
                (
                    written_completion[(key, event)]
                    for key in identities
                    if (key, event) in written_completion
                ),
                {},
            )
            for item_name, completed in checks.items():
                item_key = (member.id, event, item_name)
                item = checklist_items_by_key.get(item_key)
                if not item:
                    item = ChecklistItem(
                        user_id=member.id,
                        member_name=member.username,
                        event=event,
                        item_name=item_name,
                    )
                    db.session.add(item)
                    checklist_items_by_key[item_key] = item
                item.completed = completed
                checklist_items_updated += 1
    return {
        'matched_members': len(matched_user_ids),
        'pods_updated': pods_updated,
        'commitments_updated': commitments_updated,
        'checklist_items_updated': checklist_items_updated,
        'unmatched_members': unmatched_members,
        'members_without_completion': members_without_completion,
        'unmatched_mentors': unmatched_mentors,
    }
# ── Notification helper ──────────────────────────────────────────────────────

def create_notification(user_id, message):
    """Create an in-app notification for a user."""
    notif = Notification(user_id=user_id, message=message)
    db.session.add(notif)


WRITTEN_DEADLINES_BY_FAMILY = {
    'IMC': [
        ('Product/Service Description & Campaign Objectives', '10/4'),
        ('Target Market', '10/11'),
        ('Campaign Activities & Schedule', '10/18'),
        ('Budget', '10/25'),
        ('Executive Summary', '10/29'),
        ('Key Metrics & Final Review (100% Complete)', '10/29'),
        ('VCMC Written Submission Due', '10/31'),
    ],

    'BOR': [
        ('Research Methods', '10/4'),
        ('Findings & Conclusions (Target Market)', '10/11'),
        ('Strategic Plan', '10/18'),
        ('Budget', '10/25'),
        ('Executive Summary', '10/29'),
        ('Performance Metrics & Final Review', '10/29'),
        ('VCMC Written Submission Due', '10/31'),
    ],

    'ENT': [
        ('Customer Segments', '10/4'),
        ('SWOT Analysis', '10/11'),
        ('Unique Value Proposition & Competition', '10/18'),
        ('Revenue & Cost Structure (Financials)', '10/25'),
        ('Executive Summary & Business Concept', '10/29'),
        ('Key Metrics, Marketing Channels & Final Review', '10/29'),
        ('VCMC Written Submission Due', '10/31'),
    ],

    'PM': [
        ('Planning & Organization', '10/4'),
        ('Execution Timeline', '10/11'),
        ('Monitoring & Controlling', '10/18'),
        ('Closing the Project', '10/25'),
        ('Executive Summary & Initiating', '10/29'),
        ('Final Review & Presentation Readiness', '10/29'),
        ('VCMC Written Submission Due', '10/31'),
    ],

    'PS': [
        ('Customer Needs / Problem Statement', '10/4'),
        ('Solution Development', '10/11'),
        ('Timeline & Implementation', '10/18'),
        ('Financials & Budget', '10/25'),
        ('Final Review & Presentation Readiness', '10/29'),
        ('VCMC Written Submission Due', '10/31'),
    ],
}


WRITTEN_EVENT_FAMILY = {
    # Business Operations Research
    "BOR": "BOR",
    "BMOR": "BOR",
    "FOR": "BOR",
    "HTOR": "BOR",
    "SEOR": "BOR",

    # Integrated Marketing Campaign
    "IMC": "IMC",
    "IMCE": "IMC",
    "IMCP": "IMC",
    "IMCS": "IMC",

    # Entrepreneurship
    "ENT": "ENT",
    "EBG": "ENT",
    "EFB": "ENT",
    "EIB": "ENT",
    "EIP": "ENT",
    "ESB": "ENT",
    "IBP": "ENT",

    # Project Management
    "PM": "PM",
    "PMBS": "PM",
    "PMCD": "PM",
    "PMCA": "PM",
    "PMCG": "PM",
    "PMFL": "PM",
    "PMSP": "PM",

    # Professional Selling and Consulting
    "PS": "PS",
    "FCE": "PS",
    "HTPS": "PS",
    "PSE": "PS",
}

CURRENT_WRITTEN_STORAGE_PREFIX = "2026-27:"

LEGACY_WRITTEN_REQUIREMENTS_2025_26 = {
    "ESB": [
        ("Company", "2025-10-01"),
        ("Overview", "2025-10-30"),
        ("Problem", "2025-10-05"),
        ("Customer", "2025-10-12"),
        ("UVP", "2025-10-19"),
        ("Solutions", "2025-10-26"),
        ("Channels", "2025-11-02"),
        ("Revenue", "2025-11-09"),
        ("Cost Str", "2025-11-16"),
        ("Key Met", "2025-11-23"),
        ("Com. Adv", "2025-11-30"),
        ("Conclusion", "2025-12-02"),
        ("Revise", "2025-12-06"),
    ],
    "IMC": [
        ("Exec Sum", "2025-10-30"),
        ("Description & Objectives", "2025-10-07"),
        ("Target Market", "2025-10-19"),
        ("Campaign Activities & Schedule", "2025-10-26"),
        ("Budget", "2025-10-30"),
        ("Key Metrics", "2025-11-02"),
    ],
    "EFB": [
        ("Exec Sum", "2025-10-30"),
        ("Company", "2025-10-01"),
        ("Biz. History", "2025-10-05"),
        ("Environ", "2025-10-12"),
        ("Products", "2025-10-19"),
        ("Market", "2025-10-26"),
        ("Comp", "2025-11-02"),
        ("Plan", "2025-11-09"),
        ("Man&Org", "2025-11-16"),
        ("Resources", "2025-11-23"),
        ("Financial", "2025-11-30"),
        ("Conclusion", "2025-12-02"),
        ("Revise", "2025-12-06"),
    ],
    "EIP": [
        ("Overview", "2025-10-30"),
        ("Problem", "2025-10-12"),
        ("Customer", "2025-10-19"),
        ("UVP", "2025-10-26"),
        ("Solutions", "2025-11-09"),
        ("Conclusion", "2025-11-16"),
        ("Revise", "2025-12-06"),
    ],
    "BOR": [
        ("Exec Sum", "2025-10-30"),
        ("Intro", "2025-10-12"),
        ("Research Methods", "2025-10-19"),
        ("Findings & Conclusions", "2025-10-26"),
        ("Strategic Plan", "2025-11-16"),
        ("Budget", "2025-11-23"),
        ("Bibliography", "2025-11-30"),
        ("Revise", "2025-12-06"),
    ],
    "EIB": [
        ("Exec Sum", "2025-10-30"),
        ("Problem", "2025-10-05"),
        ("Customer", "2025-10-12"),
        ("UVP", "2025-10-19"),
        ("Solutions", "2025-10-26"),
        ("Channels", "2025-11-02"),
        ("Revenue", "2025-11-09"),
        ("Cost Str", "2025-11-16"),
        ("Financials", "2025-11-16"),
        ("Key Met", "2025-11-23"),
        ("Com. Adv", "2025-11-30"),
        ("Conclusion", "2025-12-02"),
        ("Revise", "2025-12-06"),
    ],
    "IBP": [
        ("Exec Sum", "2025-10-30"),
        ("An. of IBS", "2025-10-01"),
        ("Problem", "2025-10-07"),
        ("Customer", "2025-10-12"),
        ("UVP", "2025-10-19"),
        ("Solution", "2025-10-26"),
        ("Channels", "2025-11-02"),
        ("RStreams", "2025-11-09"),
        ("Cost Stru", "2025-11-16"),
        ("Financials", "2025-11-16"),
        ("Key Metric", "2025-11-23"),
        ("Com Adv", "2025-11-30"),
        ("Conclusion", "2025-12-02"),
        ("Revision", "2025-12-06"),
    ],
    "PM": [
        ("Exec Sum", "2025-10-30"),
        ("Initiating", "2025-09-07"),
        ("Planning & Organizing", "2025-09-30"),
        ("Execution", "2025-11-02"),
        ("Monitoring & Controlling", "2025-11-23"),
        ("Closing of Project", "2025-11-28"),
        ("Bibliography", "2025-12-02"),
    ],
    "PSE": [
        ("Intro", "2025-10-01"),
        ("Client Overview", "2025-10-12"),
        ("Needs + Pain Points", "2025-10-19"),
        ("Solutions", "2025-10-26"),
        ("Product/Service Breakdown", "2025-11-02"),
        ("Demonstration", "2025-11-09"),
        ("Value & ROI", "2025-11-16"),
        ("Closing/CTA", "2025-11-23"),
    ],
}



def sync_written_deadline_catalog():
    """Install the written deadlines from the chapter deadline document."""
    desired_rows = []

    for event, family in WRITTEN_EVENT_FAMILY.items():
        for item_name, deadline in WRITTEN_DEADLINES_BY_FAMILY[family]:
            desired_rows.append((event, item_name, deadline))

    tracked_events = list(WRITTEN_EVENT_FAMILY)

    existing_requirements = ChecklistRequirement.query.filter(
        ChecklistRequirement.event.in_(tracked_events)
    ).order_by(ChecklistRequirement.id).all()

    existing_rows = [
        (
            requirement.event,
            requirement.item_name,
            requirement.deadline,
        )
        for requirement in existing_requirements
    ]

    # Avoid rewriting the table on every deployment if it is already correct.
    if existing_rows == desired_rows:
        return

    ChecklistRequirement.query.filter(
        ChecklistRequirement.event.in_(tracked_events)
    ).delete(synchronize_session=False)

    for event, item_name, deadline in desired_rows:
        db.session.add(ChecklistRequirement(
            event=event,
            item_name=item_name,
            deadline=deadline,
        ))

    db.session.commit()

    print(
        f'[Written Deadlines] installed '
        f'{len(desired_rows)} event checklist requirement(s).'
    )



# ── Commitment helpers ───────────────────────────────────────────────────────

def get_active_conference():
    """Return the current active conference based on today's date."""
    today = datetime.now(LOCAL_TZ).date()
    for conf in CONFERENCE_ORDER:
        deadline = datetime.strptime(CONFERENCE_DEADLINES[conf], "%Y-%m-%d").date()
        if today <= deadline:
            return conf
    return "SCDC"  # after all deadlines, default to last


def _apply_completion(member, conference, practice_type):
    """Credit one completed practice, rolling excess into later conferences.

    If the named conference no longer needs this category, the credit moves
    forward to the next conference in CONFERENCE_ORDER that still does.
    Rollover never crosses categories: a roleplay only ever reduces a
    roleplay requirement. Returns the Commitment actually credited, or the
    named conference's row if nothing needed crediting.
    """
    if practice_type in ROLEPLAY_TYPES:
        field = 'remaining_roleplay'
    elif practice_type in WRITTEN_TYPES:
        field = 'remaining_written'
    elif practice_type in EXAM_TYPES:
        field = 'remaining_exam'
    else:
        field = None

    rows = {
        row.event: row
        for row in Commitment.query.filter_by(member_name=member.username).all()
    }
    named = rows.get(conference)
    if field is None:
        return named

    # Start at the named conference, then look forward only.
    try:
        start = CONFERENCE_ORDER.index(conference)
    except ValueError:
        start = 0
    for conf in CONFERENCE_ORDER[start:]:
        row = rows.get(conf)
        if row is not None and (getattr(row, field) or 0) > 0:
            # Clamp at zero. remaining_exam is a float and can hold a half
            # credit, so subtracting a whole 1 from 0.5 would leave -0.5 and
            # display as a negative commitment.
            setattr(row, field, max(0, (getattr(row, field) or 0) - 1))
            db.session.add(row)
            return row

    # Everything in this category is already satisfied; nothing to credit.
    return named


def resync_commitments(member, level):
    """Rebuild a member's requirement counts for the given level.

    Completed work is preserved: only the required totals change, and the
    remaining counts are recalculated against what has already been done.
    Called when an officer changes someone's experience level, so the change
    shows up at once instead of waiting for the next restart.
    """
    changed = False
    active_conf = get_active_conference()
    active_idx = CONFERENCE_ORDER.index(active_conf) if active_conf in CONFERENCE_ORDER else len(CONFERENCE_ORDER) - 1
    for conference in CONFERENCE_ORDER[:active_idx + 1]:
        rule = requirement_rule(member.username, level, conference)
        com = Commitment.query.filter_by(
            member_name=member.username, event=conference).first()
        if not com:
            continue
        done_rp = (com.required_roleplay or 0) - (com.remaining_roleplay or 0)
        done_wr = (com.required_written or 0) - (com.remaining_written or 0)
        done_ex = (com.required_exam or 0) - (com.remaining_exam or 0)
        com.required_roleplay = rule['roleplay']
        com.required_written = rule['written']
        com.required_exam = rule['exam']
        com.remaining_roleplay = max(0, rule['roleplay'] - done_rp)
        com.remaining_written = max(0, rule['written'] - done_wr)
        com.remaining_exam = max(0, rule['exam'] - done_ex)
        try:
            com.deadline = datetime.strptime(rule['deadline'], '%Y-%m-%d').date()
        except (ValueError, TypeError, KeyError):
            pass
        db.session.add(com)
        changed = True
    return changed


def ensure_commitments(member):
    """Auto-create commitment rows for all conferences if missing."""
    pod = MentorPod.query.filter_by(member_id=member.id).first()
    level = pod.experience_level if pod else 'N'
    reqs = EVENT_REQUIREMENTS.get(level, EVENT_REQUIREMENTS['N'])
    created = False
    for conf in reqs:
        rule = requirement_rule(member.username, level, conf)
        existing = Commitment.query.filter_by(member_name=member.username, event=conf).first()
        if not existing:
            com = Commitment(
                member_name=member.username,
                event=conf,
                required_roleplay=rule["roleplay"],
                required_written=rule["written"],
                required_exam=rule["exam"],
                remaining_roleplay=rule["roleplay"],
                remaining_written=rule["written"],
                remaining_exam=rule["exam"],
                deadline=datetime.strptime(rule["deadline"], "%Y-%m-%d").date(),
            )
            db.session.add(com)
            created = True
    if created:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()


# ── Attendance helper ─────────────────────────────────────────────────────────

_UNSET = object()


def get_attendance_stats(user, ah_records=None, ws_records=None, pod=_UNSET):
    """Return AH rate, WS rate, and at-risk flag for a member.

    Rate = present / (total - excused), so excused absences don't hurt the %.
    Excused absences are still shown separately in the returned dict.
    """
    if ah_records is None:
        ah_records = AHAttendance.query.filter_by(user_id=user.id).all()
    if ws_records is None:
        ws_records = WSAttendance.query.filter_by(user_id=user.id).all()

    total_ah = len(ah_records)
    total_ws = len(ws_records)

    ah_present = sum(1 for r in ah_records if float(r.value or 0) >= 1.0)
    ah_excused = sum(1 for r in ah_records if 0.0 < float(r.value or 0) < 1.0)
    ah_absent  = total_ah - ah_present - ah_excused
    ah_rate    = round(((ah_present + 0.5 * ah_excused) / total_ah) * 100, 1) if total_ah > 0 else 0.0

    ws_present = sum(1 for r in ws_records if float(r.value or 0) >= 1.0)
    ws_excused = sum(1 for r in ws_records if 0.0 < float(r.value or 0) < 1.0)
    ws_absent  = total_ws - ws_present - ws_excused
    ws_rate    = round(((ws_present + 0.5 * ws_excused) / total_ws) * 100, 1) if total_ws > 0 else 0.0

    if pod is _UNSET:
        pod = MentorPod.query.filter_by(member_id=user.id).first()
    level = pod.experience_level if pod else 'N'
    ws_threshold_pct = WS_THRESHOLD.get(level, WS_THRESHOLD['N']) * 100

    ah_ok = total_ah == 0 or ah_rate >= (AH_THRESHOLD * 100)
    ws_ok = total_ws == 0 or ws_rate >= ws_threshold_pct

    at_risk = not ah_ok or not ws_ok
    risk_reasons = []
    if not ah_ok:
        risk_reasons.append(
            f"AH attendance {ah_rate}% < {AH_DISPLAY_THRESHOLD*100:.0f}% required")
    if not ws_ok:
        risk_reasons.append(f"WS attendance {ws_rate}% < {ws_threshold_pct:.0f}% required")

    return {
        # Templates read member_stats.is_competing. Without it Jinja
        # renders Undefined, and `not Undefined` is True — which showed
        # the Non-Compete banner to every member regardless of status.
        'is_competing':     user.is_competing is not False,
        'ah_total':         total_ah,
        'ah_present':       ah_present,
        'ah_excused':       ah_excused,
        'ah_absent':        ah_absent,
        'ah_sum':           float(ah_present),   # kept for back-compat
        'ah_rate':          ah_rate,
        'ws_total':         total_ws,
        'ws_present':       ws_present,
        'ws_excused':       ws_excused,
        'ws_absent':        ws_absent,
        'ws_sum':           float(ws_present),   # kept for back-compat
        'ws_rate':          ws_rate,
        'level':            level,
        'ws_threshold_pct': ws_threshold_pct,
        'at_risk':          at_risk,
        'risk_reasons':     risk_reasons,
    }

class RegisterForm(FlaskForm):
    """Retained so /register can still render a form if self-signup is ever
    re-enabled. The role field was removed deliberately: it allowed a crafted
    POST to create an officer account. Roles are set from the canonical roster
    or by an existing admin, never by the person signing up."""
    username = StringField('Username', [DataRequired(), Length(min=3)])
    password = PasswordField('Password', [DataRequired(), Length(min=6)])
    submit = SubmitField('Register')


class MDPWorkbookUploadForm(FlaskForm):
    """Admin upload of the official MDP tracking workbook."""
    workbook = FileField('MDP workbook (.xlsx)', validators=[
        FileRequired('Choose an .xlsx workbook to upload.'),
        FileAllowed(['xlsx'], 'Only .xlsx workbooks are accepted.'),
    ])
    submit = SubmitField('Import workbook')


class LoginForm(FlaskForm):
    username = StringField('Username', [DataRequired()])
    password = PasswordField('Password', [DataRequired()])
    submit = SubmitField('Login')

class ChangePasswordForm(FlaskForm):
    new_password = PasswordField('New Password', [DataRequired(), Length(min=6)])
    confirm_password = PasswordField('Confirm Password', [DataRequired()])
    submit = SubmitField('Set Password')

    def validate_confirm_password(self, field):
        if field.data != self.new_password.data:
            raise ValidationError('Passwords do not match.')

class ForgotPasswordForm(FlaskForm):
    email = StringField('Email', [DataRequired(), Email()])
    submit = SubmitField('Send Reset Link')


class CommitmentForm(FlaskForm):
    member_name = StringField('Member Name', [DataRequired()])
    event = SelectField(
        "Event",
        choices=[
            ("VCMC","VCMC"),
            ("SVCDC","SVCDC"),
            ("SCDC","SCDC")
        ],
        validators=[DataRequired()]
    )
    submit = SubmitField('Save Commitment')

class WorkshopForm(FlaskForm):
    workshop_date = DateField('Date', [DataRequired()])
    slot = SelectField('Time Slot (20 min)', [DataRequired()], choices=[('', 'Select a time slot')] + TIME_SLOTS, default='')
    activity_type = SelectField('Activity Type', [DataRequired()], choices=[('', 'Select an activity type')] + [(t, t) for t in ACTIVITY_TYPES], default='')
    officer_id = SelectField('Officer', [DataRequired()], coerce=int, choices=[(0, 'Select an officer')], default=0)
    submit = SubmitField('Create Workshop')

    def validate_slot(self, field):
        if not field.data:
            raise ValidationError('Please select a time slot.')

    def validate_activity_type(self, field):
        if not field.data:
            raise ValidationError('Please select an activity type.')

    def validate_officer_id(self, field):
        if not field.data:
            raise ValidationError('Please select an officer.')

class MentorPodForm(FlaskForm):
    mentor_id = SelectField('Mentor', coerce=int)
    member_id = SelectField('Member', coerce=int)
    # IntegerField: MentorPod.pod_number is an integer column, and Postgres
    # rejects a string here even though SQLite accepts it.
    pod_number = IntegerField('Pod Number', [DataRequired(), NumberRange(min=1)])
    experience_level = SelectField('Level', choices=[('N', 'Novice'), ('E', 'Experienced')])
    # These two were read by the create route but never declared on the form,
    # so submitting it raised AttributeError.
    event = SelectField('Event', choices=[], validate_choice=False)
    is_competing = SelectField(
        'Competing status',
        choices=[('yes', 'Competing'), ('no', 'Non-Compete')],
        default='yes',
    )
    submit = SubmitField('Save')

# ── Schema migration ──────────────────────────────────────────────────────────

# "ALTER TABLE ... ADD COLUMN IF NOT EXISTS" is Postgres-only; on SQLite it
# raises and the migration is silently skipped, which is why local databases
# drifted out of sync with the models. These helpers inspect the schema first
# so the same migration works on both engines, and are safe to re-run.

SKIP_STARTUP_WORK = os.getenv(
    'SKIP_STARTUP_BACKFILL', ''
).strip().lower() in {'1', 'true', 'yes', 'on'}


def _existing_columns(table):
    try:
        return {col['name'] for col in db.inspect(db.engine).get_columns(table)}
    except Exception:
        return set()


def _ensure_column(table, column, ddl_type):
    """Add a column if the table exists and the column does not."""
    try:
        if table not in db.inspect(db.engine).get_table_names():
            return
    except Exception:
        return
    if column in _existing_columns(table):
        return
    try:
        db.session.execute(
            sql_text(f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl_type}')
        )
        db.session.commit()
    except Exception:
        db.session.rollback()


def _backfill_column(table, source, destination):
    """Copy values from a superseded column into its replacement."""
    columns = _existing_columns(table)
    if source not in columns or destination not in columns:
        return
    try:
        db.session.execute(sql_text(
            f'UPDATE "{table}" SET {destination} = {source} '
            f'WHERE {destination} IS NULL AND {source} IS NOT NULL'
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()

def add_roleplay_event_column():
    """Add mentor_pod.roleplay_event if missing.

    ADD COLUMN IF NOT EXISTS is Postgres-only; SQLite rejects it, which
    stopped the app from starting locally. The portable helper handles both.
    """
    _ensure_column('mentor_pod', 'roleplay_event', 'VARCHAR(100)')

    if db.engine.dialect.name == 'postgresql':
        try:
            db.session.execute(sql_text(
                'ALTER TABLE mentor_pod '
                'ALTER COLUMN roleplay_event TYPE VARCHAR(100)'
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()

    print('[Migration] mentor_pod.roleplay_event column ensured.')



# ---------------------------------------------------------------------------
# One-time backfill: 2026-27 roleplay event assignments from AH Attendance
# ---------------------------------------------------------------------------
ROLEPLAY_EVENTS_2026_27_KEY = "2026-27-roleplay-events-v1"

_ROLEPLAY_EVENTS_2026_27 = {
    "shua.cheon@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "charlotte.fann@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "eric.jia@warriorlife.net": "Hospitality Services (HTDM)",
    "sierra.lukez@warriorlife.net": "Principles of Finance (PFN)",
    "kavya.ravulaparti@warriorlife.net": "Principles of Finance (PFN)",
    "elaine.choi@warriorlife.net": "Marketing Communications (MCS)",
    "jaden.park@warriorlife.net": "Hospitality Services (HTDM)",
    "sk.satagopan@warriorlife.net": "Hospitality Services (HTDM)",
    "sonmachi.amobi@warriorlife.net": "Apparel & Accesories Marketing (AAM)",
    "aisha.chadha@warriorlife.net": "Hospitality Services (HTDM)",
    "myra.chadha@warriorlife.net": "Hospitality Services (HTDM)",
    "timothy.feng@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "andrew.huang@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "julia.li@warriorlife.net": "Hotel & Lodging Management (HLM)",
    "dana.sun@warriorlife.net": "Marketing Management (MTDM)",
    "hailey.taylor@warriorlife.net": "Food Marketing (FMS)",
    "amanda.li@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "panash.chandwani@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "anvi.vohra@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "aadya.yadlapati@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "isabella.yu@warriorlife.net": "Hotel & Lodging Management (HLM)",
    "sophie.croswhite@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "anni.wu@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "marisol.chou@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "priscilla.concepcion@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "allison.cung@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "veer.sandhu@warriorlife.net": "Principles of Finance (PFN)",
    "aidenj.lee@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "elia.zhang@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "preston.dinh@warriorlife.net": "Principles of Finance (PFN)",
    "fateh.gill@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "rehat.gill@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "roy.shin@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "mridini.parui@warriorlife.net": "Quick Serve Restaurant Management (QSRM)",
    "jocelyn.kwok@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "gordon.li@warriorlife.net": "Business Finance (BFS)",
    "rihan.sharma@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "yicheng.hsieh@warriorlife.net": "Hotel & Lodging Management (HLM)",
    "taehwan.lee@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "micah.moon@warriorlife.net": "Principles of Finance (PFN)",
    "v.subramanian@warriorlife.net": "Travel & Tourism (TTDM)",
    "julia.zhou@warriorlife.net": "Travel & Tourism (TTDM)",
    "damon.focaracci@warriorlife.net": "Principles of Finance (PFN)",
    "trevor.smith@warriorlife.net": "Principles of Finance (PFN)",
    "dean.jaffari@warriorlife.net": "Principles of Finance (PFN)",
    "saisha.vibhute@warriorlife.net": "Retail Merchandising (RMS)",
    "kate.borba@warriorlife.net": "Human Resources Management (HRM)",
    "hillary.bui@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "ahaana.kandadai@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "shyla.singh@warriorlife.net": "Principles of Marketing (PMK)",
    "jayden.wong@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "lasya.anumandla@warriorlife.net": "Principles of Marketing (PMK)",
    "lauren.diep@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "alyssa.nguyen@warriorlife.net": "Principles of Finance (PFN)",
    "n.anumolu@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "nathan.pham@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "nathan.cung@warriorlife.net": "Restaurant & Food Service Management (RFSM)",
    "christopher.har@warriorlife.net": "Principles of Marketing (PMK)",
    "eva.allen@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "ambery.chang@warriorlife.net": "Quick Serve Restaurant Management (QSRM)",
    "ruby.han@warriorlife.net": "Restaurant & Food Service Management (RFSM)",
    "brooke.harvey@warriorlife.net": "Travel & Tourism (TTDM)",
    "elaine.li@warriorlife.net": "Principles of Finance (PFN)",
    "audrey.truong@warriorlife.net": "Marketing Communications (MCS)",
    "hailey.wong@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "an.bach@warriorlife.net": "Quick Serve Restaurant Management (QSRM)",
    "abigail.bendemire@warriorlife.net": "Principles of Marketing (PMK)",
    "isabella.chen@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "elize.kaldani@warriorlife.net": "Entrepreneurship (ENT)",
    "bethany.dohn@warriorlife.net": "Hospitality Services (HTDM)",
    "ashley.park@warriorlife.net": "Hospitality Services (HTDM)",
    "zeqi.an@warriorlife.net": "Marketing Communications (MCS)",
    "joshwyn.hong@warriorlife.net": "Hotel & Lodging Management (HLM)",
    "sherry.liang@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "kinshuk.pandey@warriorlife.net": "Buying & Merchandising (BTDM)",
    "lukshman.senthil@warriorlife.net": "Buying & Merchandising (BTDM)",
    "victoria.su@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "nishanth.duvedi@warriorlife.net": "Sports & Entertainment Marketing (SEM)",
    "aman.kochar@warriorlife.net": "Sports & Entertainment Marketing (SEM)",
    "avni.kumar@warriorlife.net": "Retail Merchandising (RMS)",
    "kashvi.lath@warriorlife.net": "Human Resources Management (HRM)",
    "saranya.malladi@warriorlife.net": "Human Resources Management (HRM)",
    "armaan.vidhani@warriorlife.net": "Sports & Entertainment Marketing (SEM)",
    "jayoon.koo@warriorlife.net": "Buying & Merchandising (BTDM)",
    "suvir.maniktala@warriorlife.net": "Travel & Tourism (TTDM)",
    "jeffrey.mu@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "sumedh.seetharaman@warriorlife.net": "Principles of Finance (PFN)",
    "viraaj.vatte@warriorlife.net": "Travel & Tourism (TTDM)",
    "joey.zhu@warriorlife.net": "Human Resources Management (HRM)",
    "ranbir.bhardwaj@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "riyana.baldua@warriorlife.net": "Hospitality Services (HTDM)",
    "aa.adhiwiyogo@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "benjamin.luk@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "aubrey.santos@warriorlife.net": "Hospitality Services (HTDM)",
    "aiden.shankar@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "anoop.gathala@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "yongqi.liu@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "lincolnjacob.tran@warriorlife.net": "Entrepreneurship (ENT)",
    "matthew.zhu@warriorlife.net": "Entrepreneurship (ETDM)",
    "haochien.wang@warriorlife.net": "Hotel & Lodging Management (HLM)",
    "srihari.thiagarajan@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "jordan.kim@warriorlife.net": "Retail Merchandising (RMS)",
    "gordon.lee@warriorlife.net": "Entrepreneurship (ETDM)",
    "jesse.alabi@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "s.balakrishnan@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "alisha.raman@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "neha.sunil@warriorlife.net": "Principles of Marketing (PMK)",
    "shanzhi.weng@warriorlife.net": "Restaurant & Food Service Management (RFSM)",
    "victor.cristobal@warriorlife.net": "Principles of Finance (PFN)",
    "naomi.shaffer@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "owen.smith@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "laura.zhang@warriorlife.net": "Principles of Finance (PFN)",
    "avah.thompson@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "yuettung.lam@warriorlife.net": "Human Resources Management (HRM)",
    "kevin.ou@warriorlife.net": "Financial Services (FTDM)",
    "michael.qi@warriorlife.net": "Retail Merchandising (RMS)",
    "william.qu@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "zixuan.wang@warriorlife.net": "Financial Services (FTDM)",
    "darren.yu@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "kevin.zhao@warriorlife.net": "Entrepreneurship (ENT)",
    "rounak.bhatia@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "andrew.castaneda@warriorlife.net": "Travel & Tourism (TTDM)",
    "jayden.cha@warriorlife.net": "Travel & Tourism (TTDM)",
    "ethan.chen@warriorlife.net": "Sports & Entertainment Marketing (SEM)",
    "darren.zhong@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "zayd.bashadi@warriorlife.net": "Sports & Entertainment Marketing (SEM)",
    "isabella.moon@warriorlife.net": "Principles of Finance (PFN)",
    "fiona.qiao@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "logan.gilbert@warriorlife.net": "Hospitality Services (HTDM)",
    "connor.lam@warriorlife.net": "Hospitality Services (HTDM)",
    "elin.loscalzo@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "samuel.xiao@warriorlife.net": "Food Marketing (FMS)",
    "jaden.jia@warriorlife.net": "Principles of Marketing (PMK)",
    "enduo.jiang@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "tristan.tran@warriorlife.net": "Principles of Marketing (PMK)",
    "yuna.han@warriorlife.net": "Principles of Marketing (PMK)",
    "jennaly.fangonilo@warriorlife.net": "Hotel & Lodging Management (HLM)",
    "isobel.kwong@warriorlife.net": "Financial Services (FTDM)",
    "ashley.lai@warriorlife.net": "Travel & Tourism (TTDM)",
    "mikah.pryor@warriorlife.net": "Principles of Marketing (PMK)",
    "sofia.yiu@warriorlife.net": "Marketing Communications (MCS)",
    "sradha.namala@warriorlife.net": "Apparel & Accesories Marketing (AAM)",
    "tomas.santos@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "forrest.su@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "nathan.tran@warriorlife.net": "Marketing Communications (MCS)",
    "maahir.satwani@warriorlife.net": "Buying & Merchandising (BTDM)",
    "woobin.jang@warriorlife.net": "Business Services Marketing (BSM)",
    "colin.chandra@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "nathan.liu@warriorlife.net": "Principles of Marketing (PMK)",
    "ava.smith@warriorlife.net": "Principles of Marketing (PMK)",
    "yifan.chen@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "avaneesh.nangare@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "barak.yang@warriorlife.net": "Human Resources Management (HRM)",
    "antonio.muthalaly@warriorlife.net": "Principles of Entrepreneurship (PET)",
    "advaith.veligeti@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "sofia.gass@warriorlife.net": "Principles of Business Management and Administration (PBM)",
    "valencia.su@warriorlife.net": "Principles of Hospitality and Tourism (PHT)",
    "caelin.hu@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "ziqing.wang@warriorlife.net": "Human Resources Management (HRM)",
    "nina.ling@warriorlife.net": "Travel & Tourism (TTDM)",
    "jenny.lee@warriorlife.net": "Quick Serve Restaurant Management (QSRM)",
    "nathaniel.kommu@warriorlife.net": "Personal Financial Literacy (PFL)",
    "r.parandekar@warriorlife.net": "Restaurant & Food Service Management (RFSM)",
    "alyssa.ho@warriorlife.net": "Entrepreneurship (ENT)",
    "geralyn.loo@warriorlife.net": "Restaurant & Food Service Management (RFSM)",
    "anneka.prusty@warriorlife.net": "Personal Financial Literacy (PFL)",
    "yamilet.quintana@warriorlife.net": "Personal Financial Literacy (PFL)",
    "arkopriya.aich@warriorlife.net": "Buying & Merchandising (BTDM)",
    "saira.bhatia@warriorlife.net": "Marketing Communications (MCS)",
    "riday.appannagari@warriorlife.net": "Quick Serve Restaurant Management (QSRM)",
    "arnav.mani@warriorlife.net": "Sports & Entertainment Marketing (STDM)",
    "purvi.muriki@warriorlife.net": "Buying & Merchandising (BTDM)",
    "chloe.xiao@warriorlife.net": "Restaurant & Food Service Management (RFSM)",
    "karen.xiao@warriorlife.net": "Quick Serve Restaurant Management (QSRM)",
}


def roleplay_event_options():
    """The roleplay events offered in the Edit Assignments dropdown.

    Two sources, merged so nothing can quietly disappear from the list:
      * the 2026-27 roster above, which is the canonical set of events the
        chapter actually competes in, and
      * whatever is already stored on a pod, so a pod whose event predates
        that roster still shows its own value as the selected option instead
        of silently falling back to blank.

    Strings must match what is stored exactly — a pod's saved value is
    compared against these to decide which option is selected — so they are
    not tidied up here, typos included.
    """
    names = {v.strip() for v in _ROLEPLAY_EVENTS_2026_27.values() if v.strip()}
    try:
        names |= {
            p.roleplay_event.strip() for p in MentorPod.query.all()
            if (p.roleplay_event or '').strip()
        }
    except Exception:
        # A dropdown built from the roster alone is still usable; never let a
        # database hiccup take the whole Mentor Pods page down.
        db.session.rollback()
    return sorted(names, key=str.lower)


def backfill_roleplay_events_2026_27():
    """One-time migration: set mentor_pod.roleplay_event from AH Attendance data."""
    if db.session.get(DataMigration, ROLEPLAY_EVENTS_2026_27_KEY):
        return  # already ran
    updated = 0
    skipped = 0
    for email, event in _ROLEPLAY_EVENTS_2026_27.items():
        user = User.query.filter(
            db.func.lower(User.email) == email.lower()
        ).first()
        if not user:
            skipped += 1
            continue
        pod = MentorPod.query.filter_by(member_id=user.id).first()
        if not pod:
            skipped += 1
            continue
        pod.roleplay_event = event
        updated += 1
    db.session.add(DataMigration(
        key=ROLEPLAY_EVENTS_2026_27_KEY,
        details=f"updated={updated} skipped={skipped}",
    ))
    db.session.commit()
    print(f"[Roleplay Backfill] done: updated={updated}, skipped={skipped}")

with app.app_context():
    if not os.environ.get("SKIP_DB_INIT"): db.create_all()

    add_roleplay_event_column()
    engine_name = db.engine.dialect.name
    cols = {c['name'] for c in db.inspect(db.engine).get_columns('workshop')}
    if 'creator_id' not in cols:
        try:
            db.session.execute(sql_text('ALTER TABLE workshop ADD COLUMN creator_id INTEGER'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    user_cols = {c['name'] for c in db.inspect(db.engine).get_columns('user')}

    if 'email' not in user_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE "user" ADD COLUMN email VARCHAR(120)'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    if 'phone' not in user_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE "user" ADD COLUMN phone VARCHAR(20)'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    if 'notify_enabled' not in user_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE "user" ADD COLUMN notify_enabled BOOLEAN DEFAULT FALSE'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    if 'remind_minutes_before' not in user_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE "user" ADD COLUMN remind_minutes_before INTEGER DEFAULT 60'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    if 'must_change_password' not in user_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE "user" ADD COLUMN must_change_password BOOLEAN DEFAULT FALSE'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    if 'is_admin' not in user_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE "user" ADD COLUMN is_admin BOOLEAN DEFAULT FALSE'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    commitment_cols = {c['name'] for c in db.inspect(db.engine).get_columns('commitment')}

    if 'event' not in commitment_cols:
        try:
            db.session.execute(sql_text('ALTER TABLE commitment ADD COLUMN event VARCHAR(20)'))
            db.session.commit()
        except Exception:
            db.session.rollback()

    # NOTE: every ORM query must come after the column migrations below.
    # Querying User before the new columns exist raises OperationalError,
    # which is what stopped older databases from upgrading.

    # Migrate: add has_officer_access column if missing
    _ensure_column('user', 'has_officer_access', 'BOOLEAN DEFAULT FALSE')

    # Migrate: add missing columns to mdp_audit_log.
    #
    # The audit/checklist tables were created with placeholder column names
    # that did not match the names the application code actually uses, so
    # every write to them failed. The columns below are added with the names
    # the code actually uses, and any values in the old columns are copied
    # across.
    for table, column, ddl_type in [
        ('mdp_audit_log', 'user_id', 'INTEGER'),
        ('mdp_audit_log', 'actor_id', 'INTEGER'),
        ('mdp_audit_log', 'target_user_id', 'INTEGER'),
        ('mdp_audit_log', 'action', 'VARCHAR(100)'),
        ('mdp_audit_log', 'category', 'VARCHAR(100)'),
        ('mdp_audit_log', 'target', 'VARCHAR(200)'),
        ('mdp_audit_log', 'details', 'TEXT'),
        ('mdp_audit_log', 'timestamp', 'TIMESTAMP'),
    ]:
        _ensure_column(table, column, ddl_type)
    _backfill_column('mdp_audit_log', 'user_id', 'actor_id')

    # Migrate: data_migration needs the details column its callers pass.
    _ensure_column('data_migration', 'details', 'TEXT')

    # Migrate: checklist_requirement was created with placeholder columns
    # (requirement/due_date) and a NOT NULL member_name that the deadline
    # catalog never populates. It is a derived table, rebuilt from constants
    # on every boot by sync_written_deadline_catalog(), so recreating it is
    # safe and avoids per-dialect constraint surgery.
    try:
        _inspector = db.inspect(db.engine)
        if 'checklist_requirement' in _inspector.get_table_names():
            _cols = {c['name']: c for c in _inspector.get_columns('checklist_requirement')}
            _expected = {'member_name', 'event', 'item_name', 'deadline',
                         'completed', 'created_at'}
            if (
                not _expected.issubset(_cols)
                or not _cols.get('member_name', {}).get('nullable', True)
            ):
                ChecklistRequirement.__table__.drop(db.engine, checkfirst=True)
                ChecklistRequirement.__table__.create(db.engine, checkfirst=True)
                print('[Migration] rebuilt checklist_requirement with corrected columns.')
    except Exception as exc:
        db.session.rollback()
        print(f'[Migration] checklist_requirement rebuild failed: {exc}')

    # Migrate: add is_competing to user
    _ensure_column('user', 'is_competing', 'BOOLEAN DEFAULT TRUE')

    # Migrate: checklist_item uses item_name, not item.
    for column, ddl_type in [
        ('user_id', 'INTEGER'),
        ('member_name', 'VARCHAR(200)'),
        ('event', 'VARCHAR(50)'),
        ('item', 'VARCHAR(200)'),
        ('item_name', 'VARCHAR(200)'),
        ('completed', 'BOOLEAN DEFAULT FALSE'),
        ('completed_at', 'TIMESTAMP'),
        ('created_at', 'TIMESTAMP'),
    ]:
        _ensure_column('checklist_item', column, ddl_type)
    _backfill_column('checklist_item', 'item', 'item_name')

    # checklist_item rows are keyed on user_id; member_name is informational
    # and was left NOT NULL by the original model. Postgres only — on SQLite
    # the table is created fresh from the corrected model.
    if db.engine.dialect.name != 'sqlite':
        try:
            db.session.execute(sql_text(
                'ALTER TABLE checklist_item ALTER COLUMN member_name DROP NOT NULL'
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()

    # Migrate: add grade column to commitment
    _ensure_column('commitment', 'grade', 'VARCHAR(10)')

    # Migrate: change exam columns to FLOAT for partial-credit support
    if db.engine.dialect.name != 'sqlite':
        try:
            commitment_col_types = {
                column['name']: str(column['type']).upper()
                for column in db.inspect(db.engine).get_columns('commitment')
            }

            for column in ('remaining_exam', 'required_exam'):
                column_type = commitment_col_types.get(column, '')
                if 'FLOAT' not in column_type and 'DOUBLE' not in column_type:
                    db.session.execute(sql_text(
                        f'ALTER TABLE commitment ALTER COLUMN {column} '
                        f'TYPE FLOAT USING {column}::float'
                    ))

            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            print(f'[Migration] exam Float migration skipped: {exc}')



    # Migrate: add event column to mentor_pod
    _ensure_column('mentor_pod', 'event', 'VARCHAR(50)')


    # Migrate: add reset_token columns if missing
    _ensure_column('user', 'reset_token', 'VARCHAR(100)')
    _ensure_column('user', 'reset_token_expiry', 'TIMESTAMP')

    # Migrate: add log_submitted column to practice_session if missing
    _ensure_column('practice_session', 'log_submitted', 'BOOLEAN DEFAULT FALSE')

    # Migrate: link to each mentee's written document.
    _ensure_column('user', 'written_url', 'VARCHAR(500)')

    # Migrate: session_time was VARCHAR(5) for fixed dropdown values and must
    # hold typed slots like "3:00-3:20". Postgres enforces the length; SQLite
    # does not, so it needs no change.
    if db.engine.dialect.name != 'sqlite':
        try:
            _cols = {c['name']: c for c in
                     db.inspect(db.engine).get_columns('practice_session')}
            _len = getattr(_cols.get('session_time', {}).get('type', None),
                           'length', None)
            if _len is not None and _len < 40:
                db.session.execute(sql_text(
                    'ALTER TABLE practice_session '
                    'ALTER COLUMN session_time TYPE VARCHAR(40)'
                ))
                db.session.commit()
                print('[Migration] widened practice_session.session_time to VARCHAR(40).')
        except Exception as exc:
            db.session.rollback()
            print(f'[Migration] session_time widen failed: {exc}')

    # Migrate: practice slots can be reserved for one pod member.
    _ensure_column('practice_session', 'reserved_for_id', 'INTEGER')

    # Migrate: reminders moved from workshops to practice sessions.
    _ensure_column('reminder_log', 'practice_session_id', 'INTEGER')
    _ensure_column('weekly_quiz_result', 'total_questions', 'INTEGER DEFAULT 10')
    if db.engine.dialect.name != 'sqlite':
        try:
            db.session.execute(sql_text(
                'ALTER TABLE reminder_log ALTER COLUMN workshop_id DROP NOT NULL'
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()

    # ── ORM-based backfills (all column migrations have run by now) ──
    #
    # Everything below queries or writes rows rather than schema. Maintenance
    # scripts run from a laptop set SKIP_STARTUP_BACKFILL=1 so that importing
    # app.py does not fire hundreds of round trips over a remote connection
    # before the script has started.

    # Drop the retired ICPrep tables. The integration and its manual tracking
    # were removed, so these tables and their data are no longer referenced.
    for _retired_table in (
        'icprep_event',
        'icprep_webhook_log',
        'annual_icprep_tracker',
    ):
        try:
            if _retired_table in db.inspect(db.engine).get_table_names():
                db.session.execute(sql_text(f'DROP TABLE IF EXISTS "{_retired_table}"'))
                db.session.commit()
                print(f'[Migration] dropped retired table {_retired_table}.')
        except Exception:
            db.session.rollback()

    # Backfill missing creator signups for existing workshops
    for ws in ([] if SKIP_STARTUP_WORK else Workshop.query.all()):
        if ws.creator_id:
            creator = db.session.get(User, ws.creator_id)
            if creator and creator not in ws.signups:
                ws.signups.append(creator)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Migrate: ensure commitment rows exist for all members.
    #
    # This used to call ensure_commitments() for every member on every boot —
    # several queries each, hundreds of round trips. Harmless on a local file,
    # but over a remote Postgres connection it is slow enough that the server
    # can drop the connection mid-loop. Only members with no commitment rows
    # need the call, which is one query to find and normally zero to fix.
    #
    # Maintenance scripts set SKIP_STARTUP_BACKFILL=1 to skip it entirely,
    # since importing app.py should not do heavy work before the script runs.
    if not SKIP_STARTUP_WORK:
        members_with_commitments = {
            row[0] for row in db.session.query(Commitment.user_id)
            .filter(Commitment.user_id.isnot(None)).distinct().all()
        }
        named_with_commitments = {
            row[0] for row in db.session.query(Commitment.member_name)
            .filter(Commitment.member_name.isnot(None)).distinct().all()
        }
        missing = [
            member for member in User.query.filter_by(role='member').all()
            if member.id not in members_with_commitments
            and member.username not in named_with_commitments
        ]
        for member in missing:
            ensure_commitments(member)
        if missing:
            print(f'[Commitments] seeded {len(missing)} member(s) missing commitment rows.')

    # One-time 2026-27 officer import. The operation is transactional and an
    # import problem is logged without preventing the web service from booting.
    try:
        if not SKIP_STARTUP_WORK:
            import_2026_27_officer_roster()
    except Exception as exc:
        db.session.rollback()
        print(f'[Officer Import] skipped: {exc}')

    # Apply targeted access changes to databases where the roster import has
    # already run. This does not change anyone's password.
    try:
        if not SKIP_STARTUP_WORK:
            reconcile_removed_admin_access()
    except Exception as exc:
        db.session.rollback()
        print(f'[Admin Access] reconciliation skipped: {exc}')

    try:
        if not SKIP_STARTUP_WORK:
            sync_officer_access_flags()
    except Exception as exc:
        db.session.rollback()
        print(f'[Officer Access] synchronization skipped: {exc}')


    try:
        if not SKIP_STARTUP_WORK:
            grant_aryahi_admin()
            grant_zihan_admin()
    except Exception as exc:
        db.session.rollback()
        print(f'[Admin Grant] skipped: {exc}')
        
    try:
        reconcile_saron_access()
    except Exception as exc:
        db.session.rollback()
        print(f'[Saron Access] reconciliation skipped: {exc}')

    try:
        if not SKIP_STARTUP_WORK:
            set_anneka_prusty_experienced()
    except Exception as exc:
        db.session.rollback()
        print(f'[Experience Update] skipped: {exc}')



    # Import the exact workbook values after officer reconciliation so members
    # who are also officers (for example Anay Kalchuri) retain their tracking
    # rows. Each workbook byte-version is imported only once.
    # Migrate: fix existing commitment rows whose required counts don't match
    # current matrix. This is ~3 queries per member on every boot, which is
    # what dropped the connection when a maintenance script imported app.py
    # over a remote database.
    for member in ([] if SKIP_STARTUP_WORK
                   else User.query.filter_by(role='member').all()):
        pod = MentorPod.query.filter_by(member_id=member.id).first()
        level = pod.experience_level if pod else 'N'
        reqs = EVENT_REQUIREMENTS.get(level, EVENT_REQUIREMENTS['N'])
        for conf in reqs:
            rule = requirement_rule(member.username, level, conf)
            com = Commitment.query.filter_by(member_name=member.username, event=conf).first()
            if com:
                # Only update required counts; adjust remaining proportionally
                old_req_rp = com.required_roleplay
                old_req_ex = com.required_exam
                old_req_wr = com.required_written
                completed_rp = old_req_rp - com.remaining_roleplay
                completed_ex = old_req_ex - com.remaining_exam
                completed_wr = old_req_wr - com.remaining_written
                com.required_roleplay = rule["roleplay"]
                com.required_written  = rule["written"]
                com.required_exam     = rule["exam"]
                com.remaining_roleplay = max(0, rule["roleplay"] - completed_rp)
                com.remaining_written  = max(0, rule["written"]  - completed_wr)
                com.remaining_exam     = max(0, rule["exam"]     - completed_ex)
                # Keep the stored deadline in step with the matrix above;
                # without this, changing a conference date only affects rows
                # created afterwards.
                try:
                    com.deadline = datetime.strptime(
                        rule["deadline"], "%Y-%m-%d").date()
                except (ValueError, TypeError, KeyError):
                    pass
                db.session.add(com)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Give newly added 2026-27 officers demo mentees only when they do not
    # already have real mentor-pod assignments.
    try:
        if not SKIP_STARTUP_WORK:
            create_new_officer_demo_pods()
    except Exception as exc:
        db.session.rollback()
        print(f'[Demo Pods] skipped: {exc}')


    try:
        if not SKIP_STARTUP_WORK:
            sync_written_deadline_catalog()
    except Exception as exc:
        db.session.rollback()
        print(f'[Written Deadlines] synchronization skipped: {exc}')

    try:
        if not SKIP_STARTUP_WORK:
            backfill_roleplay_events_2026_27()
    except Exception as exc:
        db.session.rollback()
        print(f'[Roleplay Backfill] skipped: {exc}')





# ── Helpers ───────────────────────────────────────────────────────────────────

@app.template_filter('pacific')
def pacific(value, fmt='%Y-%m-%d %I:%M %p'):
    """Render a stored UTC timestamp in Pacific time.

    Timestamps are written with datetime.utcnow(), so they are naive UTC.
    Displaying them raw showed GMT.
    """
    if not value:
        return ''
    try:
        return utc_to_local(value).strftime(fmt) + ' PT'
    except Exception:
        return str(value)


def friendly_slot(dt):
    if not dt:
        return 'N/A'
    local_dt = utc_to_local(dt)
    date_part = local_dt.strftime('%Y-%m-%d')
    time_str = local_dt.strftime('%H:%M')
    for value, label in TIME_SLOTS:
        if value == time_str:
            return f"{date_part} {label}"
    return local_dt.strftime('%Y-%m-%d %I:%M %p')

def utc_to_local(dt):
    if not dt:
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ)

def local_time(dt, fmt="%Y-%m-%d %I:%M %p"):
    local_dt = utc_to_local(dt)
    return local_dt.strftime(fmt) if local_dt else "N/A"

def local_to_utc(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(timezone.utc)

app.jinja_env.filters['friendly_slot'] = friendly_slot
app.jinja_env.filters['local_time'] = local_time

def validate_workshop_slot(workshop_time, officer_id, exclude_workshop_id=None):
    query = Workshop.query.filter_by(time=workshop_time, officer_id=officer_id)
    if exclude_workshop_id is not None:
        query = query.filter(Workshop.id != exclude_workshop_id)
    existing = query.first()
    if existing:
        return "This officer already has a workshop booked for that date and time slot. Please choose a different time or officer."
    return None

def send_email(to_email, subject, html_content):
    if not SENDGRID_API_KEY or not FROM_EMAIL or not to_email:
        return False
    try:
        message = Mail(from_email=FROM_EMAIL, to_emails=to_email, subject=subject, html_content=html_content)
        sg = SendGridAPIClient(SENDGRID_API_KEY)
        response = sg.send(message)
        return True
    except Exception as e:
        print("SEND_EMAIL error:", e)
        return False

def _practice_session_start(ps):
    """Combine a session's date and its typed time into a local datetime.

    Officers type the slot freely, so this reads the start of whatever they
    entered: "4:20-5:00", "16:20", "4:20 pm - 5:00 pm" all resolve to the
    same instant. Returns None if no time can be read, in which case the
    reminder is skipped rather than raising.
    """
    raw = (ps.session_time or '').strip().lower()
    if not raw:
        return None
    # Take only the start of a range.
    start_text = re.split(r'[-\u2013\u2014]', raw)[0].strip()
    match = re.match(r'(\d{1,2})\s*[:.]?\s*(\d{2})?\s*(am|pm)?', start_text)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = match.group(3)
    if meridiem == 'pm' and hour < 12:
        hour += 12
    elif meridiem == 'am' and hour == 12:
        hour = 0
    elif meridiem is None and hour < 8:
        # Practices run in the afternoon; a bare "4:20" means 4:20 pm.
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    try:
        return datetime(
            ps.session_date.year, ps.session_date.month, ps.session_date.day,
            hour, minute, tzinfo=LOCAL_TZ,
        )
    except ValueError:
        return None


def send_practice_reminder(user, ps):
    start = _practice_session_start(ps)
    when = start.strftime('%Y-%m-%d %I:%M %p') if start else 'soon'
    return send_email(
        user.email,
        'Practice Session Reminder',
        f'Reminder: your <b>{ps.practice_type}</b> practice for '
        f'<b>{ps.conference}</b> is scheduled at {when}.'
    )


def process_practice_session_reminders():
    """Email members before a practice slot they have claimed.

    Wrapped so a transient database outage — Railway's internal DNS fails
    occasionally during a deploy or a Postgres restart — logs one line
    instead of a full traceback every minute. The pool has pre-ping enabled,
    so the next run reconnects on its own.
    """
    try:
        _run_practice_session_reminders()
    except Exception as exc:
        # The app context inside tears the session down on its way out, so
        # there is nothing to clean up here.
        print(f'[Reminders] skipped this run: {type(exc).__name__}: '
              f'{str(exc).splitlines()[0][:160]}')


def _run_practice_session_reminders():
    with app.app_context():
        now = datetime.now(LOCAL_TZ)
        window_end = (now + timedelta(days=1)).date()
        upcoming = PracticeSession.query.filter(
            PracticeSession.member_id.isnot(None),
            PracticeSession.session_date >= now.date(),
            PracticeSession.session_date <= window_end,
        ).all()
        for ps in upcoming:
            member = ps.member
            if not member or not member.notify_enabled or not member.email:
                continue
            start = _practice_session_start(ps)
            if not start or start <= now:
                continue
            remind_at = start - timedelta(minutes=member.remind_minutes_before or 60)
            if remind_at > now:
                continue
            already_sent = ReminderLog.query.filter_by(
                practice_session_id=ps.id, user_id=member.id
            ).first()
            if already_sent:
                continue
            db.session.add(ReminderLog(practice_session_id=ps.id, user_id=member.id))
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                continue
            send_practice_reminder(member, ps)


def get_mentor_name(user, pod=_UNSET):
    if pod is _UNSET:
        pod = MentorPod.query.filter_by(member_id=user.id).first()
    return pod.mentor.username if pod and pod.mentor else 'Unassigned'


def log_pod_edit(actor_id, member_id, action, details=""):
    return MentorPodEditLog(
        actor_id=actor_id,
        member_id=member_id,
        action=action,
        details=details,
    )


# Tables that reference user.id. Rows in DELETE_WITH_USER belong to that user;
# rows in NULL_WITH_USER are history kept with the reference cleared. Driven by
# schema metadata so a column added later cannot be silently missed — deleting
# a user without clearing these raises a ForeignKeyViolation on Postgres.
_DELETE_WITH_USER = {
    'ah_attendance', 'ws_attendance', 'commitment', 'checklist_item',
    'exam_upload', 'notification', 'practice_log', 'reminder_log',
    'practice_session', 'mentor_pod', 'general_attendance',
    'attendance_submission', 'workshop', 'workshop_signups',
}
_NULL_WITH_USER = {'mdp_audit_log', 'mentor_pod_edit_log'}


def detach_user_rows(user_ids):
    """Clear every reference to these users so the accounts can be deleted."""
    if not user_ids:
        return
    doomed = [row[0] for row in db.session.query(Commitment.id).filter(
        Commitment.user_id.in_(user_ids)).all()]
    if doomed:
        for table in db.metadata.sorted_tables:
            for column in table.columns:
                for fk in column.foreign_keys:
                    if fk.column.table.name == 'commitment':
                        db.session.execute(
                            table.delete().where(column.in_(doomed))
                            if table.name in _DELETE_WITH_USER
                            else table.update().where(column.in_(doomed))
                            .values(**{column.name: None})
                        )
        db.session.flush()

    for table in db.metadata.sorted_tables:
        if table.name == 'user':
            continue
        for column in table.columns:
            for fk in column.foreign_keys:
                if fk.column.table.name != 'user':
                    continue
                if table.name in _DELETE_WITH_USER:
                    db.session.execute(table.delete().where(column.in_(user_ids)))
                elif table.name in _NULL_WITH_USER:
                    db.session.execute(
                        table.update().where(column.in_(user_ids))
                        .values(**{column.name: None}))
    db.session.flush()


def log_mdp_action(actor_id, action, category, target_user_id=None, details=""):
    db.session.add(MDPAuditLog(
        actor_id=actor_id,
        target_user_id=target_user_id,
        action=action,
        category=category,
        details=details,
    ))


def get_commitment_status(user, commitments=None, today=None):
    if user.is_competing is False:
        return 'non_compete'
    if commitments is None:
        commitments = Commitment.query.filter_by(user_id=user.id).all()
    if not commitments:
        return 'on_track'
    today = today or datetime.now(LOCAL_TZ).date()
    for commitment in commitments:
        remaining = (
            commitment.remaining_roleplay
            + commitment.remaining_written
            + commitment.remaining_exam
        )
        if remaining > 0 and commitment.deadline and commitment.deadline < today:
            return 'at_risk'
    return 'on_track'


def get_commitments_incomplete(user, commitments=None):
    if user.is_competing is False:
        return False
    if commitments is None:
        commitments = Commitment.query.filter_by(user_id=user.id).all()
    return any(
        (row.remaining_roleplay + row.remaining_written + row.remaining_exam) > 0
        for row in commitments
    ) if commitments else False


def _members_visible_to_current_user():
    if is_admin_view():
        tracked_ids = [row[0] for row in db.session.query(MentorPod.member_id).all()]
        query = User.query.filter(User.role == 'member')
        if tracked_ids:
            query = User.query.filter(
                db.or_(User.role == 'member', User.id.in_(tracked_ids))
            )
        return query.order_by(User.username).all()
    pod_member_ids = [
        row.member_id
        for row in MentorPod.query.filter_by(mentor_id=current_user.id).all()
    ]
    if not pod_member_ids:
        return []
    return User.query.filter(User.id.in_(pod_member_ids)).order_by(User.username).all()


def _numeric_grade_below_100(value):
    if value is None:
        return False
    normalized = str(value).replace('%', '').strip()
    if not normalized:
        return False
    try:
        return float(normalized) < 100
    except ValueError:
        return False


def _written_academic_start_year(today=None):
    today = today or datetime.now(LOCAL_TZ).date()
    configured = os.getenv('WRITTEN_ACADEMIC_START_YEAR', '').strip()
    if configured:
        try:
            year = int(configured)
        except ValueError as exc:
            raise RuntimeError(
                'WRITTEN_ACADEMIC_START_YEAR must be a four-digit year, for example 2025.'
            ) from exc
        if year < 2000 or year > 2100:
            raise RuntimeError('WRITTEN_ACADEMIC_START_YEAR must be between 2000 and 2100.')
        return year
    return today.year if today.month >= 7 else today.year - 1


def _parse_written_deadline(value, today=None):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if hasattr(value, 'year') and hasattr(value, 'month') and hasattr(value, 'day'):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y', '%b %d, %Y', '%B %d, %Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    match = re.search(r'(?<!\d)(\d{1,2})/(\d{1,2})(?!/\d)', raw)
    if not match:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    today = today or datetime.now(LOCAL_TZ).date()
    start_year = _written_academic_start_year(today=today)
    year = start_year if month >= 7 else start_year + 1
    try:
        return datetime(year, month, day).date()
    except ValueError:
        return None


def _written_status(item_names, completed_by_item, deadlines_by_item, today=None):
    today = today or datetime.now(LOCAL_TZ).date()
    missing_items = []
    overdue_items = []
    for item_name in item_names:
        if completed_by_item.get(item_name, False):
            continue
        deadline_text = deadlines_by_item.get(item_name)
        deadline_date = _parse_written_deadline(deadline_text, today=today)
        item = {
            'name': item_name,
            'deadline_text': deadline_text,
            'deadline_date': deadline_date,
        }
        missing_items.append(item)
        VCMC_DAY = datetime(2026, 10, 31).date()
        dd = deadline_date.date() if isinstance(deadline_date, datetime) else deadline_date
        effective_deadline = VCMC_DAY if (dd and dd <= VCMC_DAY) else dd
        if effective_deadline and effective_deadline < today:
            overdue_items.append(item)
    if overdue_items:
        status, label = 'overdue', 'Overdue'
    elif missing_items:
        status, label = 'needs_attention', 'Needs Attention'
    else:
        status, label = 'complete', 'Complete'
    return {
        'status': status,
        'status_label': label,
        'missing_items': missing_items,
        'overdue_items': overdue_items,
        'complete': not missing_items,
        'deadline_safe': not overdue_items,
    }


def get_written_checklist_catalog():
    requirements = ChecklistRequirement.query.order_by(ChecklistRequirement.id).all()
    event_items = defaultdict(list)
    event_deadlines = defaultdict(dict)
    for requirement in requirements:
        event = (requirement.event or '').strip()
        item_name = (requirement.item_name or '').strip()
        deadline = (requirement.deadline or '').strip() if requirement.deadline else None
        if not event or not item_name:
            continue
        if item_name not in event_items[event]:
            event_items[event].append(item_name)
        if deadline:
            event_deadlines[event][item_name] = deadline
    return dict(event_items), dict(event_deadlines)

def get_legacy_written_checklist_catalog():
    """Return the exact 2025-26 spreadsheet checklist structure."""
    event_items = {}
    event_deadlines = {}

    for event, requirements in LEGACY_WRITTEN_REQUIREMENTS_2025_26.items():
        event_items[event] = [
            item_name
            for item_name, _ in requirements
        ]
        event_deadlines[event] = {
            item_name: deadline
            for item_name, deadline in requirements
        }

    # Events such as BMOR and IMCE used the checklist belonging to their
    # broader spreadsheet category.
    for event_code, family in WRITTEN_EVENT_FAMILY.items():
        if event_code not in event_items and family in event_items:
            event_items[event_code] = list(event_items[family])
            event_deadlines[event_code] = dict(
                event_deadlines[family]
            )

    return event_items, event_deadlines




def _conference_summary_for_user(user, today=None, commitments=None):
    today = today or datetime.now(LOCAL_TZ).date()
    if commitments is None:
        commitments = Commitment.query.filter_by(user_id=user.id).all()
        if not commitments:
            commitments = Commitment.query.filter_by(member_name=user.username).all()
    commitments_by_event = {row.event: row for row in commitments}
    grades = {}
    incomplete_reasons = []
    overdue_reasons = []
    low_grade_reasons = []
    conferences = {}
    active_conf = get_active_conference()
    active_idx = CONFERENCE_ORDER.index(active_conf) if active_conf in CONFERENCE_ORDER else len(CONFERENCE_ORDER) - 1
    for conference in CONFERENCE_ORDER[:active_idx + 1]:
        commitment = commitments_by_event.get(conference)
        if not commitment:
            grades[conference] = None
            conferences[conference] = None
            continue
        grades[conference] = commitment.grade
        missing_parts = []
        if commitment.remaining_roleplay:
            missing_parts.append(f'{commitment.remaining_roleplay} roleplay')
        if commitment.remaining_written:
            missing_parts.append(f'{commitment.remaining_written} written')
        if commitment.remaining_exam:
            missing_parts.append(f'{commitment.remaining_exam} exam')
        description = f"{conference}: " + ', '.join(missing_parts) if missing_parts else None
        if description:
            incomplete_reasons.append(description)
            if commitment.deadline and commitment.deadline < today:
                overdue_reasons.append(description)
        if _numeric_grade_below_100(commitment.grade):
            low_grade_reasons.append(f'{conference} grade is {commitment.grade} (below 100%)')
        conferences[conference] = {
            'grade': commitment.grade,
            'deadline': commitment.deadline,
            'complete': not missing_parts,
            'remaining_roleplay': commitment.remaining_roleplay,
            'remaining_written': commitment.remaining_written,
            'remaining_exam': commitment.remaining_exam,
        }
    return {
        'grades': grades,
        'conferences': conferences,
        'incomplete_reasons': incomplete_reasons,
        'overdue_reasons': overdue_reasons,
        'low_grade_reasons': low_grade_reasons,
    }


def build_mentee_risk_report(members, event_items, event_deadlines, today=None):
    today = today or datetime.now(LOCAL_TZ).date()

    # Bulk-load everything this report needs, keyed by member id, instead of
    # querying per member. Same data, same per-member logic below — this only
    # changes how many round trips it takes to fetch it.
    member_ids = [m.id for m in members]
    pods_by_member, ah_by_member, ws_by_member = {}, {}, {}
    commitments_by_user, commitments_by_name = {}, {}
    checklist_by_member = {}
    if member_ids:
        for pod_row in MentorPod.query.options(
            joinedload(MentorPod.mentor)
        ).filter(MentorPod.member_id.in_(member_ids)).all():
            # .first() semantics: keep the earliest row per member.
            pods_by_member.setdefault(pod_row.member_id, pod_row)
        for record in AHAttendance.query.filter(
            AHAttendance.user_id.in_(member_ids)
        ).all():
            ah_by_member.setdefault(record.user_id, []).append(record)
        for record in WSAttendance.query.filter(
            WSAttendance.user_id.in_(member_ids)
        ).all():
            ws_by_member.setdefault(record.user_id, []).append(record)
        member_names = [m.username for m in members]
        for row in Commitment.query.filter(
            db.or_(
                Commitment.user_id.in_(member_ids),
                Commitment.member_name.in_(member_names),
            )
        ).all():
            if row.user_id is not None:
                commitments_by_user.setdefault(row.user_id, []).append(row)
            if row.member_name:
                commitments_by_name.setdefault(row.member_name, []).append(row)
        for item in ChecklistItem.query.filter(
            ChecklistItem.user_id.in_(member_ids)
        ).all():
            checklist_by_member.setdefault(
                (item.user_id, item.event), []
            ).append(item)

    rows = []
    for member in members:
        is_competing = member.is_competing is not False
        pod = pods_by_member.get(member.id)
        event = (pod.event or '').strip() if pod else ''
        level = pod.experience_level if pod else 'N'
        attendance = get_attendance_stats(
            member,
            ah_records=ah_by_member.get(member.id, []),
            ws_records=ws_by_member.get(member.id, []),
            pod=pod,
        )
        attendance_reasons = []
        if attendance["ah_total"] > 0 and attendance["ah_rate"] < AH_THRESHOLD * 100:
            attendance_reasons.append(
                f"AH attendance {attendance['ah_rate']}% "
                f"(requires {AH_DISPLAY_THRESHOLD * 100:.0f}%)"
            )
        if attendance["ws_total"] > 0 and attendance["ws_rate"] < attendance["ws_threshold_pct"]:
            attendance_reasons.append(
                f"WS attendance {attendance['ws_rate']}% (requires {attendance['ws_threshold_pct']:.0f}%)"
            )
        # Mirrors the helper's own fallback: user_id first, then member_name.
        member_commitments = (
            commitments_by_user.get(member.id)
            or commitments_by_name.get(member.username)
            or []
        )
        conference = _conference_summary_for_user(
            member, today=today, commitments=member_commitments
        )
        item_names = event_items.get(event, [])
        # Items are stored against the prefixed event ("2026-27:BOR"); the raw
        # key is kept as a fallback for rows written before the prefix existed.
        completed = {
            item.item_name: bool(item.completed)
            for item in (
                checklist_by_member.get(
                    (member.id, f'{CURRENT_WRITTEN_STORAGE_PREFIX}{event}'), [])
                + checklist_by_member.get((member.id, event), [])
            )
            if item.item_name
        }
        written = _written_status(
            item_names,
            completed,
            event_deadlines.get(event, {}),
            today=today,
        ) if item_names else {
            'status': 'not_tracked',
            'status_label': 'Not Tracked',
            'missing_items': [],
            'overdue_items': [],
            'complete': True,
            'deadline_safe': True,
        }
        # Written progress no longer decides this report. An unfinished or
        # overdue written item does not make a mentee At Risk and is not
        # listed as a reason here; the Written / Level column still shows
        # where each mentee stands, and the Written Progress page tracks the
        # items themselves. At Risk now means attendance below threshold or
        # an overdue conference requirement.
                # Only the current conference counts; past ones are ignored.
        active_conf = get_active_conference()
        overdue_reasons = [
            reason for reason in conference['overdue_reasons']
            if reason.split(':', 1)[0] == active_conf
        ]
        hard_risk_reasons = list(attendance_reasons) + overdue_reasons
        attention_reasons = list(overdue_reasons)
        attention_reasons.extend(conference['low_grade_reasons'])
        if not is_competing:
            status, status_label = 'non_compete', 'Non-Compete'
            hard_risk_reasons = []
            attention_reasons = []
        elif hard_risk_reasons:
            status, status_label = 'at_risk', 'At Risk'
        else:
            status, status_label = 'on_track', 'On Track'
        event_label = event or 'Unassigned'
        rows.append({
            'member': member,
            'mentor_name': get_mentor_name(member, pod=pod),
            'event': event_label,
            'event_keys': [event_label],
            'level': level,
            'is_competing': is_competing,
            'status': status,
            'status_label': status_label,
            'hard_risk_reasons': hard_risk_reasons,
            'attention_reasons': attention_reasons,
            'attendance': attendance,
            'grades': conference['grades'],
            'conference': conference,
            'written': written,
            'roleplay_event_code': (
                _roleplay_code(pod.roleplay_event)
                if pod and pod.roleplay_event else ''
            ),


        })
    return rows


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/')
@login_required
def dashboard():
    # The admin panel is the admin's home screen. Redirecting here means every
    # existing url_for('dashboard') in the codebase lands admins in the right
    # place, and the member dashboard is unreachable for them.
    if is_admin_view():
        return redirect(url_for('admin_panel'))
    return _dashboard_page()


@app.route('/overall_member_commitments')
@login_required
def overall_member_commitments():
    """The dashboard view, scoped to every member rather than a single pod.

    Guarded inline rather than with @admin_required, which is defined further
    down the module and is not yet bound at this point.
    """
    if not is_admin_view():
        flash('Admin access required.', 'danger')
        return redirect(url_for('dashboard'))
    return _dashboard_page()


def _dashboard_page():
    commitments = []
    progress_summary = None
    attendance_summary = None
    assigned_workshops = []
    workshop_attendance_data = []
    workshops = []
    created_workshops = []
    attendance_locked_ids = set()
    ah_ws_data = []
    member_stats = None
    all_commitments = []
    dashboard_scope_label = 'Members in Pod'
    visible_members = []

    if is_admin_view():
        # Admin is a distinct dashboard scope. Show every member, not only
        # members assigned to the admin's underlying officer account. Tracked
        # student officers remain included through their MentorPod member row.
        dashboard_scope_label = 'All Members'
        visible_members = _members_visible_to_current_user()
            # Demo users belong only to the 2026-27 view.
    


    elif is_officer_view():
        assigned_workshops = Workshop.query.filter_by(
            officer_id=current_user.id
        ).options(joinedload(Workshop.officer)).order_by(Workshop.time).all()
    ah_ws_data = []      # NEW: AH/WS attendance per member for officer view
    member_stats = None  # NEW: AH/WS stats for member's own view

    if current_user.role == 'officer':
        commitments = Commitment.query.filter_by(user_id=current_user.id).order_by(Commitment.deadline).all()
        assigned_workshops = Workshop.query.filter_by(officer_id=current_user.id).options(joinedload(Workshop.officer)).order_by(Workshop.time).all()
        workshops = assigned_workshops
        attendance_locked_ids = {row.workshop_id for row in AttendanceSubmission.query.filter_by(officer_id=current_user.id).all()}

        # Build member list from pod assignments
        if is_admin_view():
            # Overall Member Commitments covers every member, not one pod.
            pod_member_users = _members_visible_to_current_user()
        else:
            pod_members = MentorPod.query.filter_by(mentor_id=current_user.id).all()
            pod_member_users = [db.session.get(User, pm.member_id) for pm in pod_members]
            pod_member_users = [u for u in pod_member_users if u]

        # Fall back to commitment-based member names if no pod assignments
        if not pod_member_users:
            member_names = {c.member_name for c in commitments}
            pod_member_users = [User.query.filter_by(username=n).first() for n in sorted(member_names)]
            pod_member_users = [u for u in pod_member_users if u]

        # AH/WS attendance stats per pod member. These come from the monthly
        # attendance workbook upload; officers cannot adjust them by hand.
        for member in sorted(pod_member_users, key=lambda u: u.username.lower()):
            stats = get_attendance_stats(member)
            pod = MentorPod.query.filter_by(member_id=member.id).first()

            # Split the raw records into full attendance and excused halves.
            # ah_sum is a float total (an excused meeting counts 0.5), which is
            # right for the percentage but not for a "3 of 4 meetings" count.
            ah_records = AHAttendance.query.filter_by(user_id=member.id).all()
            ws_records = WSAttendance.query.filter_by(user_id=member.id).all()
            ah_present = sum(1 for r in ah_records if float(r.value or 0) >= 1)
            ah_excused = sum(1 for r in ah_records if 0 < float(r.value or 0) < 1)
            ws_present = sum(1 for r in ws_records if float(r.value or 0) >= 1)
            ws_excused = sum(1 for r in ws_records if 0 < float(r.value or 0) < 1)

            ah_ws_data.append({
                'member': member,
                'mentor_name': (pod.mentor.username
                                if pod and pod.mentor else 'Unassigned'),
                'event': (pod.event or '') if pod else '',
                'is_competing': member.is_competing is not False,
                'pod_number': pod.pod_number if pod else '?',
                'level': stats['level'],
                'ah_rate': stats['ah_rate'],
                'ah_sum': stats['ah_sum'],
                'ah_present': ah_present,
                'ah_excused': ah_excused,
                'ah_total': stats['ah_total'],
                'ws_rate': stats['ws_rate'],
                'ws_sum': stats['ws_sum'],
                'ws_present': ws_present,
                'ws_excused': ws_excused,
                'ws_total': stats['ws_total'],
                'ws_threshold_pct': stats['ws_threshold_pct'],
                'at_risk': stats['at_risk'],
                'risk_reasons': stats['risk_reasons'],
                'roleplay_event_code': (
                    _roleplay_code(pod.roleplay_event)
                    if pod and pod.roleplay_event else ''
                ),

            })

    else:
        # Use the active conference commitment only
        active_conf = get_active_conference()
        ensure_commitments(current_user)
        commitments = Commitment.query.filter_by(
            member_name=current_user.username, event=active_conf).all()
        all_commitments = Commitment.query.filter_by(member_name=current_user.username).order_by(Commitment.deadline).all()
        workshops = current_user.workshops.options(joinedload(Workshop.officer), joinedload(Workshop.creator)).order_by(Workshop.time).all()
        created_workshops = []

        if commitments:
            c = commitments[0]
            progress_summary = {
                'roleplay': f"{c.required_roleplay - c.remaining_roleplay}/{c.required_roleplay}",
                'written': f"{c.required_written - c.remaining_written}/{c.required_written}",
                'exam': f"{c.required_exam - c.remaining_exam}/{c.required_exam}",
                'deadline': c.deadline.strftime('%Y-%m-%d') if c.deadline else 'N/A',
                'event': c.event
            }

        # Workshop attendance summary (kept for AH/WS section)
        pod = MentorPod.query.filter_by(member_id=current_user.id).first()
        officer_id = pod.mentor_id if pod else None
        actual_attended = 0
        manual_count = 0
        if officer_id:
            actual_attended = db.session.query(workshop_signups).filter_by(user_id=current_user.id, attended=True).join(Workshop).filter(Workshop.officer_id == officer_id).count()
            ga = GeneralAttendance.query.filter_by(officer_id=officer_id, member_name=current_user.username).first()
            manual_count = ga.manual_count if ga else 0
        total_attended = actual_attended + manual_count
        total_signed = len(current_user.workshops.all())
        attendance_summary = {
            'signed': total_signed,
            'attended': total_attended,
            'rate': round((total_attended / 18 * 100) if 18 > 0 else 0.0, 1)
        }

        # AH/WS stats for member's own dashboard
        member_stats = get_attendance_stats(current_user)

    for ws in workshops:
        ws.end_time = ws.time + timedelta(minutes=20)
    for ws in created_workshops:
        ws.end_time = ws.time + timedelta(minutes=20)

    my_signups = current_user.workshops.all() if current_user.role == 'member' else []
    mentees_workshops = {}
    if current_user.role == 'officer':
        mentee_names = {c.member_name for c in commitments}
        for name in mentee_names:
            member = User.query.filter_by(username=name).first()
            mentees_workshops[name] = member.workshops.order_by(Workshop.time).all() if member else []

    signed_times = [(w.time, w.time + timedelta(minutes=20)) for w in my_signups] if current_user.role == 'member' else []

    current_pod = MentorPod.query.filter_by(
        member_id=current_user.id
    ).first()
    
    current_roleplay_event_code = (
        _roleplay_code(current_pod.roleplay_event)
        if current_pod and current_pod.roleplay_event else ''
    )
    
    
    active_conf = get_active_conference() if current_user.role == 'member' else None
    return render_template('dashboard.html',
        commitments=commitments,
        progress_summary=progress_summary,
        attendance_summary=attendance_summary,
        assigned_workshops=assigned_workshops,
        workshop_attendance_data=workshop_attendance_data,
        workshops=workshops,
        my_signups=my_signups,
        mentees_workshops=mentees_workshops,
        signed_times=signed_times,
        user=current_user,
        created_workshops=created_workshops,
        attendance_locked_ids=attendance_locked_ids,
        ah_ws_data=ah_ws_data,
        member_stats=member_stats,
        active_conf=active_conf,
        all_commitments=all_commitments if current_user.role == 'member' else [],
        conference_order=CONFERENCE_ORDER,
        roleplay_event_code=current_roleplay_event_code,

    )

# Public self-registration is closed. Every account is created either by the
# canonical roster import or by an admin, so there is no path for a mentee to
# create an officer or admin login. The route is kept (rather than deleted) so
# that any bookmarked link lands somewhere sensible instead of a 404.
@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    flash(
        'Accounts are created by the Mentorship team. '
        'If you need a login, contact an officer.',
        'info',
    )
    return redirect(url_for('login'))

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Send a password reset link to the user's email."""
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    form = ForgotPasswordForm()
    if form.validate_on_submit():
        email = form.email.data.strip().lower()
        user = User.query.filter(db.func.lower(User.email) == email).first()
        if user:
            import secrets as _secrets
            token = _secrets.token_urlsafe(32)
            # Store token in a simple way using the DB
            user.reset_token = token
            user.reset_token_expiry = datetime.utcnow() + timedelta(hours=1)
            db.session.commit()
            reset_url = url_for('reset_password', token=token, _external=True)
            send_email(
                user.email,
                '[MDP] Password Reset',
                f'<p>Click the link below to reset your password. It expires in 1 hour.</p>'
                f'<p><a href="{reset_url}">{reset_url}</a></p>'
                f'<p>If you did not request this, ignore this email.</p>'
            )
        # Always show success to avoid email enumeration
        flash('If that email is registered, a reset link has been sent.', 'success')
        return redirect(url_for('login'))
    return render_template('forgot_password.html', form=form)


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Handle password reset via token."""
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    user = User.query.filter_by(reset_token=token).first()
    if not user or not user.reset_token_expiry or user.reset_token_expiry < datetime.utcnow():
        flash('This reset link is invalid or has expired.', 'danger')
        return redirect(url_for('forgot_password'))
    form = ChangePasswordForm()
    if form.validate_on_submit():
        user.password = generate_password_hash(form.new_password.data)
        user.reset_token = None
        user.reset_token_expiry = None
        user.must_change_password = False
        db.session.commit()
        flash('Password reset successfully. Please log in.', 'success')
        return redirect(url_for('login'))
    return render_template('set_password.html', form=form)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data.strip()).first()
        if user and check_password_hash(user.password, form.password.data):
            login_user(user)
            if user.must_change_password:
                return redirect(url_for('change_password'))
            # Auto-create commitment rows for members on login
            if user.role == 'member':
                ensure_commitments(user)
            return redirect(url_for('dashboard'))
        flash('Invalid username or password. Please try again.', 'danger')
    return render_template('login.html', form=form)

@app.route('/change-password', methods=['GET', 'POST'])
@login_required
def change_password():
    form = ChangePasswordForm()
    if form.validate_on_submit():
        current_user.password = generate_password_hash(form.new_password.data)
        current_user.must_change_password = False
        db.session.commit()
        flash('Password updated successfully. Welcome!', 'success')
        return redirect(url_for('dashboard'))
    return render_template('set_password.html', form=form)

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if current_user.role != 'member':
        flash('Only members can access settings.', 'danger')
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        current_user.email = request.form.get('email', '').strip() or None
        # phone is VARCHAR(20); Postgres rejects anything longer.
        current_user.phone = request.form.get('phone', '').strip()[:20] or None
        current_user.notify_enabled = bool(request.form.get('notify_enabled'))
        remind_val = request.form.get('remind_minutes_before', '60').strip()
        try:
            current_user.remind_minutes_before = int(remind_val)
        except ValueError:
            current_user.remind_minutes_before = 60
        db.session.commit()
        flash('Settings updated.', 'success')
        return redirect(url_for('settings'))
    return render_template('settings.html')

# ── Member Commitments route ─────────────────────────────────────────────────

@app.route('/my_commitments')
@login_required
def member_commitments():
    if current_user.role != 'member':
        return redirect(url_for('dashboard'))
    ensure_commitments(current_user)
    active_conf = get_active_conference()
    all_commitments = Commitment.query.filter_by(member_name=current_user.username).all()
    all_commitments_map = {com.event: com for com in all_commitments}

    # Written checklist for this mentee's event. Every lookup below tolerates
    # a missing pod, a pod with no event, or an event with no checklist, so a
    # mentee who is not fully set up still sees the rest of the page.
    today = datetime.now(LOCAL_TZ).date()
    pod = MentorPod.query.filter_by(member_id=current_user.id).first()
    event = (pod.event or '').strip() if pod and pod.event else ''

    event_items, event_deadlines = get_written_checklist_catalog()
    for event_code, family in WRITTEN_EVENT_FAMILY.items():
        if event_code not in event_items and family in event_items:
            event_items[event_code] = list(event_items[family])
            event_deadlines[event_code] = dict(event_deadlines.get(family, {}))

    item_names = event_items.get(event, []) if event else []
    deadlines = event_deadlines.get(event, {}) if event else {}

    completed_by_item = {}
    if event:
        # Items are stored against the prefixed event, e.g. "2026-27:BOR".
        storage_event = f'{CURRENT_WRITTEN_STORAGE_PREFIX}{event}'
        for item in ChecklistItem.query.filter(
            ChecklistItem.user_id == current_user.id,
            ChecklistItem.event.in_([storage_event, event]),
        ).all():
            if item.item_name:
                completed_by_item[item.item_name] = bool(item.completed)

    written_items = [
        {
            'name': name,
            'completed': completed_by_item.get(name, False),
            'deadline_text': deadlines.get(name),
            'overdue': (
                not completed_by_item.get(name, False)
                and (_parse_written_deadline(deadlines.get(name)) or today) < today
            ),
        }
        for name in item_names
    ]
    written_done = sum(1 for item in written_items if item['completed'])

    return render_template('member_commitments.html',
        all_commitments_map=all_commitments_map,
        conference_order=CONFERENCE_ORDER,
        active_conf=active_conf,
        written_event=event,
        written_items=written_items,
        written_done=written_done,
        written_total=len(written_items),
        roleplay_event_code=(
            _roleplay_code(pod.roleplay_event)
            if pod and pod.roleplay_event else ''
        ),
        
    )


# ── Practice Session routes ──────────────────────────────────────────────────

@app.route('/practice_sessions', methods=['GET', 'POST'])
@login_required
def practice_sessions():
    """Officer: post and manage practice slots. Member: view and sign up."""
    if current_user.role == 'officer':
        # POST: create a new practice session slot
        if request.method == 'POST':
            action = request.form.get('action')
            if action == 'create':
                # A slot is either open to the whole pod (reserved_for_id
                # NULL) or reserved for one member of the officer's pod.
                reserved_for_id = request.form.get('reserved_for_id', type=int)
                if reserved_for_id:
                    in_pod = MentorPod.query.filter_by(
                        mentor_id=current_user.id, member_id=reserved_for_id
                    ).first()
                    if not in_pod:
                        flash('That member is not in your pod.', 'danger')
                        return redirect(url_for('practice_sessions'))
                else:
                    reserved_for_id = None

                ps = PracticeSession(
                    officer_id=current_user.id,
                    session_date=datetime.strptime(request.form['session_date'], '%Y-%m-%d').date(),
                    session_time=request.form['session_time'].strip()[:40],
                    practice_type=request.form['practice_type'],
                    conference=request.form['conference'],
                    reserved_for_id=reserved_for_id,
                    notes=request.form.get('notes', '').strip() or None,
                )
                db.session.add(ps)
                db.session.commit()
                flash('Practice slot posted.', 'success')
            elif action == 'delete':
                ps_id = int(request.form['session_id'])
                ps = PracticeSession.query.get_or_404(ps_id)
                if ps.officer_id != current_user.id:
                    flash('Not authorized.', 'danger')
                else:
                    db.session.delete(ps)
                    db.session.commit()
                    flash('Practice slot removed.', 'success')
            return redirect(url_for('practice_sessions'))

        # GET: show officer's posted slots
        my_sessions = PracticeSession.query.filter_by(officer_id=current_user.id).order_by(
            PracticeSession.session_date, PracticeSession.session_time).all()
        # Pod members for the log form
        pod_members = MentorPod.query.filter_by(mentor_id=current_user.id).all()
        pod_member_users = [db.session.get(User, pm.member_id) for pm in pod_members]
        pod_member_users = [u for u in pod_member_users if u]
        return render_template('practice_sessions.html',
            my_sessions=my_sessions,
            pod_member_users=pod_member_users,
            conference_order=CONFERENCE_ORDER,
            activity_types=ACTIVITY_TYPES,
            time_slots=TIME_SLOTS,
            slot_presets=PRACTICE_SLOT_PRESETS,
            active_conf=get_active_conference(),
        )
    else:
        # Member view: show open slots from their officer
        pod = MentorPod.query.filter_by(member_id=current_user.id).first()
        open_sessions = []
        signed_up = []
        officer = None
        active_conf = get_active_conference()
        active_commitment = Commitment.query.filter_by(
            member_name=current_user.username, event=active_conf).first()
        if pod:
            officer = db.session.get(User, pod.mentor_id)
            open_sessions = PracticeSession.query.filter(
                PracticeSession.officer_id == pod.mentor_id,
                PracticeSession.member_id.is_(None),
                db.or_(
                    PracticeSession.reserved_for_id.is_(None),
                    PracticeSession.reserved_for_id == current_user.id,
                ),
            ).order_by(
                PracticeSession.session_date, PracticeSession.session_time).all()
            signed_up = PracticeSession.query.filter_by(
                officer_id=pod.mentor_id, member_id=current_user.id).order_by(
                PracticeSession.session_date).all()
        return render_template('practice_sessions.html',
            open_sessions=open_sessions,
            signed_up=signed_up,
            officer=officer,
            active_conf=active_conf,
            active_commitment=active_commitment,
            conference_order=CONFERENCE_ORDER,
        )


@app.route('/practice_sessions/signup/<int:session_id>', methods=['POST'])
@login_required
def practice_session_signup(session_id):
    if current_user.role != 'member':
        flash('Only members can sign up for practice sessions.', 'danger')
        return redirect(url_for('practice_sessions'))
    ps = PracticeSession.query.get_or_404(session_id)
    if ps.member_id is not None:
        flash('This slot is already taken.', 'warning')
        return redirect(url_for('practice_sessions'))
    if ps.reserved_for_id and ps.reserved_for_id != current_user.id:
        flash('This slot is reserved for another member.', 'warning')
        return redirect(url_for('practice_sessions'))
    ps.member_id = current_user.id
    db.session.commit()
    flash('Signed up for practice session.', 'success')
    return redirect(url_for('practice_sessions'))


@app.route('/practice_sessions/cancel/<int:session_id>', methods=['POST'])
@login_required
def practice_session_cancel(session_id):
    if current_user.role != 'member':
        flash('Only members can cancel.', 'danger')
        return redirect(url_for('practice_sessions'))
    ps = PracticeSession.query.get_or_404(session_id)
    if ps.member_id != current_user.id:
        flash('You are not signed up for this slot.', 'warning')
        return redirect(url_for('practice_sessions'))
    ps.member_id = None
    db.session.commit()
    flash('Cancelled sign-up.', 'success')
    return redirect(url_for('practice_sessions'))



@app.route('/log_commitment/<int:session_id>', methods=['POST'])
@login_required
def log_commitment(session_id):
    """Officer checks off a commitment directly from the session slot — no form."""
    if current_user.role != 'officer':
        flash('Only officers can log commitments.', 'danger')
        return redirect(url_for('practice_sessions'))

    ps = db.session.get(PracticeSession, session_id)
    if not ps or ps.officer_id != current_user.id:
        flash('Session not found or not yours.', 'danger')
        return redirect(url_for('practice_sessions'))
    if ps.log_submitted:
        flash('Completion already logged for this session.', 'warning')
        return redirect(request.referrer or url_for('practice_sessions'))
    if not ps.member:
        flash('No member signed up for this slot yet.', 'warning')
        return redirect(request.referrer or url_for('practice_sessions'))

    member = ps.member
    conference = ps.conference
    practice_type = ps.practice_type

    # Decrement conference commitment, rolling any excess forward
    commitment = _apply_completion(member, conference, practice_type)

    # Visible in the admin MDP audit log, whether or not the mentee is in this
    # officer's own pod. credited_to names the conference the credit landed on,
    # which can differ from the one requested when excess rolls forward.
    credited_to = commitment.event if commitment else conference
    log_mdp_action(
        current_user.id, 'commitment_complete', 'commitment',
        target_user_id=member.id,
        details=(
            f'{practice_type} for {conference} logged from practice session'
            + (f' (credited to {credited_to})' if credited_to != conference else '')
        ),
    )

    # Create a minimal log record for audit trail
    log = PracticeLog(
        practice_session_id=ps.id,
        officer_id=current_user.id,
        member_id=member.id,
        commitment_id=commitment.id if commitment else None,
        practice_type=practice_type,
        conference=conference,
        session_date=ps.session_date,
    )
    db.session.add(log)

    ps.log_submitted = True
    db.session.add(ps)

    # Notifications
    timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')
    create_notification(member.id,
        f'{current_user.username} marked your {practice_type} complete for {conference} on {timestamp}.')
    mentor_pod = MentorPod.query.filter_by(member_id=member.id).first()
    if mentor_pod and mentor_pod.mentor_id != current_user.id:
        create_notification(mentor_pod.mentor_id,
            f"{current_user.username} marked {member.username}'s {practice_type} complete for {conference}.")

    db.session.commit()

    # Emails
    email_body = (f'<p><strong>{practice_type}</strong> marked complete for '
                  f'<strong>{conference}</strong> on {timestamp}.</p>'
                  f'<p>Logged by: {current_user.username}</p>')
    if current_user.email:
        send_email(current_user.email,
            f'[DECA] Commitment logged: {member.username} – {practice_type} ({conference})',
            email_body)
    if member.email:
        send_email(member.email,
            f'[DECA] Your {practice_type} for {conference} has been marked complete',
            email_body)

    flash(f'Marked {practice_type} complete for {member.username} ({conference}).', 'success')
    return redirect(request.referrer or url_for('practice_sessions'))


@app.route('/undo_complete', methods=['POST'])
@login_required
def undo_complete():
    """Reverse one commitment completion recorded by mistake.

    Adds the credit back to the conference it was taken from, removes the
    matching practice log, and records the reversal in the MDP audit log so
    the correction is traceable.
    """
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers can undo commitments.', 'danger')
        return redirect(url_for('dashboard'))

    member_id = request.form.get('member_id', '').strip()
    practice_type = request.form.get('practice_type', '').strip()
    conference = request.form.get('conference', get_active_conference())

    # Exam credit is stored as a float, so half of one can be given back.
    # Roleplays and written presentations are whole credits only.
    try:
        amount = float(request.form.get('amount', '1') or 1)
    except ValueError:
        amount = 1.0
    if amount not in (0.5, 1.0) or practice_type not in EXAM_TYPES:
        amount = 1.0

    member = db.session.get(User, int(member_id)) if member_id.isdigit() else None
    if not member or member.role != 'member':
        flash('Member not found.', 'danger')
        return redirect(url_for('reports', tab='commitment'))

    if practice_type in ROLEPLAY_TYPES:
        field = 'remaining_roleplay'
        required = 'required_roleplay'
    elif practice_type in WRITTEN_TYPES:
        field = 'remaining_written'
        required = 'required_written'
    elif practice_type in EXAM_TYPES:
        field = 'remaining_exam'
        required = 'required_exam'
    else:
        flash('Unknown practice type.', 'danger')
        return redirect(url_for('reports', tab='commitment'))

    rows = {
        row.event: row
        for row in Commitment.query.filter_by(member_name=member.username).all()
    }
    if conference not in rows:
        flash(f'No {conference} commitment found for {member.username}.', 'warning')
        return redirect(url_for('reports', tab='commitment'))

    # _apply_completion rolls a credit forward when the named conference is
    # already satisfied, so the completion being undone may be sitting on a
    # later conference. Walk forward and give the credit back to the furthest
    # one that actually holds a completion; that reverses the most recent
    # credit instead of inventing one on the named conference.
    try:
        start = CONFERENCE_ORDER.index(conference)
    except ValueError:
        start = 0

    # Prefer the conference the officer actually chose, so clicking the undo
    # on a VCMC cell changes VCMC. Only when that conference holds no
    # completion does the credit come back from a later one, which is the
    # case where _apply_completion rolled it forward.
    named_row = rows.get(conference)
    target = None
    if named_row and (getattr(named_row, field) or 0) < (getattr(named_row, required) or 0):
        target = named_row
    else:
        for name in CONFERENCE_ORDER[start:]:
            row = rows.get(name)
            if row and (getattr(row, field) or 0) < (getattr(row, required) or 0):
                target = row
    if target is None:
        flash(
            f'{member.username} has no completed {practice_type} for '
            f'{conference} or later to undo.', 'warning'
        )
        return redirect(url_for('reports', tab='commitment'))

    commitment = target
    conference = commitment.event

    restored = min(
        (getattr(commitment, required) or 0),
        (getattr(commitment, field) or 0) + amount,
    )
    given_back = restored - (getattr(commitment, field) or 0)
    setattr(commitment, field, restored)
    db.session.add(commitment)

    # Drop the most recent matching log entry, if one exists.
    log = PracticeLog.query.filter_by(
        member_id=member.id, conference=conference, practice_type=practice_type
    ).order_by(PracticeLog.id.desc()).first()
    if log and given_back >= 1:
        db.session.delete(log)

    log_mdp_action(
        current_user.id, 'commitment_undo', 'commitment',
        target_user_id=member.id,
        details=f'Undid {given_back:g} {practice_type} for {conference}',
    )
    create_notification(
        member.id,
        f'{current_user.username} undid {given_back:g} {practice_type} for {conference}.'
    )
    db.session.commit()
    flash(
        f'Undid {given_back:g} {practice_type} for {conference} — '
        f'{member.username} now needs {getattr(commitment, field):g}.', 'success'
    )
    return redirect(request.referrer or url_for('reports', tab='commitment'))


@app.route('/mark_complete', methods=['POST'])
@login_required
def mark_complete():
    """Officer marks a commitment complete for any member (open accessibility)."""
    if current_user.role != 'officer':
        flash('Only officers can mark commitments complete.', 'danger')
        return redirect(url_for('dashboard'))

    practice_type = request.form.get('practice_type', '').strip()
    conference = request.form.get('conference', get_active_conference())

    # Collect up to three member IDs; only the first is required
    raw_ids = [
        request.form.get('member_id', '').strip(),
        request.form.get('member_id_2', '').strip(),
        request.form.get('member_id_3', '').strip(),
    ]

    # Resolve to User objects, de-duplicating while preserving order
    members = []
    seen_ids = set()
    for raw in raw_ids:
        if not raw or not raw.isdigit():
            continue
        uid = int(raw)
        if uid in seen_ids:
            continue
        user = db.session.get(User, uid)
        if user and user.role == 'member':
            members.append(user)
            seen_ids.add(uid)

    if not members:
        flash('Member not found.', 'danger')
        return redirect(url_for('reports', tab='commitment'))

    timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')
    marked_names = []

    for member in members:
        commitment = _apply_completion(member, conference, practice_type)

        credited_to = commitment.event if commitment else conference
        in_own_pod = MentorPod.query.filter_by(
            mentor_id=current_user.id, member_id=member.id
        ).first() is not None
        log_mdp_action(
            current_user.id, 'commitment_complete', 'commitment',
            target_user_id=member.id,
            details=(
                f'{practice_type} for {conference} marked complete'
                + ('' if in_own_pod else ' (outside own pod)')
                + (f' (credited to {credited_to})' if credited_to != conference else '')
            ),
        )

        log = PracticeLog(
            officer_id=current_user.id,
            member_id=member.id,
            commitment_id=commitment.id if commitment else None,
            practice_type=practice_type,
            conference=conference,
            session_date=datetime.utcnow().date(),
        )
        db.session.add(log)

        # Notifications
        create_notification(member.id,
            f'{current_user.username} marked your {practice_type} complete for {conference} on {timestamp}.')
        mentor_pod = MentorPod.query.filter_by(member_id=member.id).first()
        if mentor_pod and mentor_pod.mentor_id != current_user.id:
            create_notification(mentor_pod.mentor_id,
                f"{current_user.username} marked {member.username}'s {practice_type} complete for {conference}.")

        marked_names.append(member.username)

    db.session.commit()

    # Emails
    names_str = ', '.join(marked_names)
    email_body = (f'<p><strong>{practice_type}</strong> marked complete for '
                  f'<strong>{conference}</strong> on {timestamp}.</p>'
                  f'<p>Logged by: {current_user.username}</p>')
    if current_user.email:
        send_email(current_user.email,
            f'[DECA] Commitment logged: {names_str} – {practice_type} ({conference})',
            email_body)
    for member in members:
        if member.email:
            send_email(member.email,
                f'[DECA] Your {practice_type} for {conference} has been marked complete',
                email_body)

    flash(f'Marked {practice_type} complete for {names_str} ({conference}).', 'success')
    return redirect(url_for('reports', tab='commitment'))


@app.route('/notifications/mark_read', methods=['POST'])
@login_required
def mark_notifications_read():
    Notification.query.filter_by(user_id=current_user.id, read=False).update({'read': True})
    db.session.commit()
    return ('', 204)


@app.route('/reports')
@login_required
def reports():
    if current_user.role != 'officer':
        flash('Only officers can view reports.', 'danger')
        return redirect(url_for('dashboard'))
    active_tab = request.args.get('tab', 'commitment')

    # ── Commitment Reports tab: pod member progress per conference ──
    pod_members = MentorPod.query.filter_by(mentor_id=current_user.id).all()
    pod_member_users = [db.session.get(User, pm.member_id) for pm in pod_members]
    pod_member_users = [u for u in pod_member_users if u]
    active_conf = get_active_conference()

    commitment_data = []
    for member in sorted(pod_member_users, key=lambda u: u.username.lower()):
        pod = MentorPod.query.filter_by(member_id=member.id).first()
        level = pod.experience_level if pod else 'N'
        member_commitments = {}
        for conf in CONFERENCE_ORDER:
            com = Commitment.query.filter_by(member_name=member.username, event=conf).first()
            member_commitments[conf] = com
        commitment_data.append({
            'member': member,
            'level': level,
            'pod_number': pod.pod_number if pod else '?',
            'commitments': member_commitments,
            'active_conf': active_conf,
        })

    # ── Calendar tab: practice sessions with signups ──
    practice_sessions_list = PracticeSession.query.filter_by(officer_id=current_user.id).order_by(
        PracticeSession.session_date, PracticeSession.session_time).all()
    calendar_groups = {}
    time_map = {'15:00': '3:00 pm', '15:20': '3:20 pm', '15:40': '3:40 pm'}
    for ps in practice_sessions_list:
        day = ps.session_date.strftime('%Y-%m-%d')
        calendar_groups.setdefault(day, []).append({
            'session': ps,
            'time_label': time_map.get(ps.session_time, ps.session_time),
        })

    # Keep AH/WS data for reports page (used in existing split tables)
    ah_ws_data = []
    for member in sorted(pod_member_users, key=lambda u: u.username.lower()):
        stats = get_attendance_stats(member)
        pod = MentorPod.query.filter_by(member_id=member.id).first()
        ah_ws_data.append({
            'member': member,
            'pod_number': pod.pod_number if pod else '?',
            'level': stats['level'],
            'ah_rate': stats['ah_rate'],
            'ah_sum': stats['ah_sum'],
            'ah_total': stats['ah_total'],
            'ws_rate': stats['ws_rate'],
            'ws_sum': stats['ws_sum'],
            'ws_total': stats['ws_total'],
            'ws_threshold_pct': stats['ws_threshold_pct'],
            'at_risk': stats['at_risk'],
            'risk_reasons': stats['risk_reasons'],
        })

    # All members for the open-access mark complete subtab
    all_members = User.query.filter_by(role='member').order_by(User.username).all()

    return render_template('reports.html',
        active_tab=active_tab,
        commitment_data=commitment_data,
        conference_order=CONFERENCE_ORDER,
        active_conf=active_conf,
        calendar_groups=calendar_groups,
        ah_ws_data=ah_ws_data,
        all_members=all_members,
        activity_types=ACTIVITY_TYPES,
    )


# ── Exam Upload routes ────────────────────────────────────────────────────────

def get_cloudinary():
    """Lazy-import and configure cloudinary."""
    import cloudinary
    import cloudinary.uploader
    cloudinary.config(
        cloud_name=os.getenv('CLOUDINARY_CLOUD_NAME'),
        api_key=os.getenv('CLOUDINARY_API_KEY'),
        api_secret=os.getenv('CLOUDINARY_API_SECRET'),
        secure=True,
    )
    return cloudinary


@app.route('/exam_uploads', methods=['GET', 'POST'])
@login_required
def exam_uploads():
    """Member: upload paper exam. Officer: view and review pod uploads."""
    if current_user.role == 'member':
        if request.method == 'POST':
            file = request.files.get('exam_file')
            conference = request.form.get('conference', '').strip()
            notes = request.form.get('notes', '').strip()

            if not file or file.filename == '':
                flash('Please select a file to upload.', 'danger')
                return redirect(url_for('exam_uploads'))
            if not conference:
                flash('Please select a conference.', 'danger')
                return redirect(url_for('exam_uploads'))

            allowed = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'heic', 'webp'}
            ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
            if ext not in allowed:
                flash('File type not allowed. Please upload an image or PDF.', 'danger')
                return redirect(url_for('exam_uploads'))

            try:
                cld = get_cloudinary()
                result = cld.uploader.upload(
                    file,
                    folder=f'deca_tracker/exams/{current_user.username}',
                    resource_type='auto',
                )
                upload = ExamUpload(
                    member_id=current_user.id,
                    conference=conference,
                    cloudinary_url=result['secure_url'],
                    cloudinary_public_id=result['public_id'],
                    notes=notes or None,
                )
                db.session.add(upload)

                # In-app notification: find officer and notify via flash on their next load
                # (stored as a simple DB notification row via send_email to officer)
                pod = MentorPod.query.filter_by(member_id=current_user.id).first()
                if pod:
                    officer = db.session.get(User, pod.mentor_id)
                    if officer and officer.email:
                        send_email(
                            officer.email,
                            f'[DECA] Exam Upload: {current_user.username} ({conference})',
                            f'<p>{current_user.username} uploaded a paper exam for <strong>{conference}</strong>.</p>'
                            f'<p>Notes: {notes or "None"}</p>'
                            f'<p><a href="{result["secure_url"]}">View exam</a></p>'
                            f'<p>Please review and mark as credited on the MDP tracker.</p>'
                        )

                db.session.commit()
                flash('Exam uploaded successfully. Your officer has been notified.', 'success')
            except Exception as e:
                db.session.rollback()
                flash(f'Upload failed: {str(e)}', 'danger')

            return redirect(url_for('exam_uploads'))

        # GET: show member's own uploads
        active_conf = get_active_conference()
        my_uploads = ExamUpload.query.filter_by(member_id=current_user.id).order_by(
            ExamUpload.uploaded_at.desc()).all()
        return render_template('exam_uploads.html',
            my_uploads=my_uploads,
            conference_order=CONFERENCE_ORDER,
            active_conf=active_conf,
        )

    else:  # officer
        # Show all pod member exam uploads
        pod_members = MentorPod.query.filter_by(mentor_id=current_user.id).all()
        pod_member_ids = [pm.member_id for pm in pod_members]
        uploads = ExamUpload.query.filter(
            ExamUpload.member_id.in_(pod_member_ids)
        ).order_by(ExamUpload.uploaded_at.desc()).all()
        return render_template('exam_uploads.html',
            uploads=uploads,
            conference_order=CONFERENCE_ORDER,
        )


@app.route('/exam_uploads/review/<int:upload_id>', methods=['POST'])
@login_required
def review_exam_upload(upload_id):
    """Officer marks an exam upload as reviewed and optionally credits it."""
    if current_user.role != 'officer':
        flash('Only officers can review exam uploads.', 'danger')
        return redirect(url_for('exam_uploads'))
    upload = ExamUpload.query.get_or_404(upload_id)
    action = request.form.get('action', 'review')  # 'review' or 'credit'

    upload.reviewed = True
    upload.reviewed_at = datetime.utcnow()
    upload.reviewer_id = current_user.id

    if action == 'credit':
        upload.credited = True
        credit_raw = request.form.get('credit_amount', '1')
        try:
            credit_amount = float(credit_raw)
        except ValueError:
            credit_amount = 1.0
        credit_amount = max(0.0, min(1.0, credit_amount))
        # Decrement the member's exam commitment for the conference
        commitment = Commitment.query.filter_by(
            member_name=upload.member.username, event=upload.conference).first()
        if commitment and commitment.remaining_exam > 0 and credit_amount > 0:
            commitment.remaining_exam = max(0, commitment.remaining_exam - credit_amount)
            db.session.add(commitment)
        upload.commitment_id = commitment.id if commitment else None
        label = '½' if credit_amount == 0.5 else ('full' if credit_amount == 1.0 else f'{credit_amount}')
        flash(f'Exam credited ({label}) for {upload.member.username} ({upload.conference}).', 'success')
    else:
        flash(f'Exam marked as reviewed for {upload.member.username}.', 'success')

    db.session.add(upload)
    db.session.commit()
    return redirect(url_for('exam_uploads'))


# ── Admin routes ─────────────────────────────────────────────────────────────

def admin_required(f):
    """Decorator that restricts a route to admin users only."""
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        # is_admin_view() rather than the raw flag, so a user who has switched
        # to officer view is treated as an officer everywhere, not just in the
        # data they can see.
        if not is_admin_view():
            flash('Admin access required.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

@app.route('/admin/assign_commitment', methods=['GET', 'POST'])
@login_required
@admin_required
def assign_commitment():
    form = CommitmentForm()
    if form.validate_on_submit():
        member = User.query.filter(
            db.func.lower(User.username) == form.member_name.data.strip().lower()
        ).first()
        if not member:
            flash(f'Member "{form.member_name.data}" not found.', 'danger')
        else:
            event = form.event.data
            existing = Commitment.query.filter_by(
                member_name=member.username, event=event
            ).first()
            if existing:
                flash(f'{member.username} already has a {event} commitment.', 'warning')
            else:
                pod = MentorPod.query.filter_by(member_id=member.id).first()
                level = pod.experience_level if pod else 'N'
                rule = EVENT_REQUIREMENTS.get(level, EVENT_REQUIREMENTS['N']).get(event, {})
                com = Commitment(
                    member_name=member.username,
                    user_id=member.id,
                    event=event,
                    required_roleplay=rule.get('roleplay', 0),
                    required_written=rule.get('written', 0),
                    required_exam=rule.get('exam', 0),
                    remaining_roleplay=rule.get('roleplay', 0),
                    remaining_written=rule.get('written', 0),
                    remaining_exam=rule.get('exam', 0),
                    deadline=(
                        datetime.strptime(rule['deadline'], '%Y-%m-%d').date()
                        if rule.get('deadline') else None
                    ),
                )
                db.session.add(com)
                db.session.commit()
                flash(f'Commitment assigned for {member.username} ({event}).', 'success')
                return redirect(url_for('assign_commitment'))
    commitments = Commitment.query.order_by(
        Commitment.member_name, Commitment.event
    ).all()
    return render_template('assign_commitment.html', form=form, commitments=commitments)


@app.route('/admin/delete_commitment/<int:commitment_id>', methods=['POST'])
@login_required
@admin_required
def delete_commitment(commitment_id):
    commitment = Commitment.query.get_or_404(commitment_id)
    member_name = commitment.member_name
    event = commitment.event
    db.session.delete(commitment)
    db.session.commit()
    flash(f'Deleted {event} commitment for {member_name}.', 'success')
    return redirect(url_for('assign_commitment'))


@app.route('/admin')
@login_required
@admin_required
def admin_panel():
    # Password-status filter. Accounts that have not been set up yet sort to
    # the top so admins can chase them; the rest follow.
    pw_filter = request.args.get('pw', 'all').strip().lower()
    query = User.query
    if pw_filter == 'not_set':
        query = query.filter(User.must_change_password.is_(True))
    elif pw_filter == 'set':
        query = query.filter(
            db.or_(User.must_change_password.is_(False),
                   User.must_change_password.is_(None))
        )
    users = sorted(
        query.all(),
        key=lambda u: (
            not bool(u.must_change_password),   # not-yet-set first
            u.role or '',
            u.username.lower(),
        ),
    )
    # Advisors carry role 'officer' from the roster import, so they have to
    # be separated here rather than by a role filter.
    officer_rows = User.query.filter_by(role='officer').all()
    advisor_count = sum(1 for u in officer_rows if is_advisor(u))
    stats = {
        'total_users': User.query.count(),
        'advisors': advisor_count,
        'officers': len(officer_rows) - advisor_count,
        'members': User.query.filter_by(role='member').count(),
        'admins': User.query.filter_by(is_admin=True).count(),
        'pods': MentorPod.query.count(),
        'ah_records': AHAttendance.query.count(),
        'ws_records': WSAttendance.query.count(),
        'workshops': Workshop.query.count(),
        'commitments': Commitment.query.count(),
    }
    pending_password_count = User.query.filter(
        User.must_change_password.is_(True)).count()
    mentor_choices = [
        (u.id, u.username) for u in User.query.filter(
            User.has_officer_access.is_(True)
        ).order_by(User.username).all()
    ]
    return render_template(
        'admin.html', users=users, stats=stats,
        pw_filter=pw_filter, pending_password_count=pending_password_count,
        mentor_choices=mentor_choices, event_choices=EVENT_TABS,
    )


@app.route('/admin/delete_user/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_delete_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('admin_panel'))
    username = user.username
    AHAttendance.query.filter_by(user_id=user.id).delete()
    WSAttendance.query.filter_by(user_id=user.id).delete()
    MentorPod.query.filter(
        (MentorPod.member_id == user.id) | (MentorPod.mentor_id == user.id)
    ).delete()
    detach_user_rows([user.id])
    db.session.delete(user)
    db.session.commit()
    flash(f'User "{username}" deleted successfully.', 'success')
    return redirect(url_for('admin_panel'))


@app.route('/admin/delete_test_users', methods=['POST'])
@login_required
@admin_required
def admin_delete_test_users():
    """Delete accounts that look like test accounts (Officer1, Member1, etc.)"""
    test_prefixes = ['officer', 'member', 'test']
    deleted = []
    for user in User.query.all():
        if user.id == current_user.id:
            continue
        lower = user.username.lower()
        if any(lower.startswith(p) and lower[len(p):].isdigit() for p in test_prefixes):
            AHAttendance.query.filter_by(user_id=user.id).delete()
            WSAttendance.query.filter_by(user_id=user.id).delete()
            MentorPod.query.filter(
                (MentorPod.member_id == user.id) | (MentorPod.mentor_id == user.id)
            ).delete()
            detach_user_rows([user.id])
            deleted.append(user.username)
            db.session.delete(user)
    db.session.commit()
    if deleted:
        flash(f'Deleted {len(deleted)} test account(s): {", ".join(deleted)}', 'success')
    else:
        flash('No test accounts found.', 'info')
    return redirect(url_for('admin_panel'))


@app.route('/admin/toggle_admin/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_toggle_admin(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash('You cannot change your own admin status.', 'danger')
        return redirect(url_for('admin_panel'))
    user.is_admin = not user.is_admin
    db.session.commit()
    status = 'granted' if user.is_admin else 'removed'
    flash(f'Admin access {status} for "{user.username}".', 'success')
    return redirect(url_for('admin_panel'))


@app.route('/admin/reset_password/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_reset_password(user_id):
    user = User.query.get_or_404(user_id)
    user.password = generate_password_hash('DECA2026!')
    user.must_change_password = True
    db.session.commit()
    flash(f'Password reset to DECA2026! for "{user.username}".', 'success')
    return redirect(url_for('admin_panel'))


@app.route('/admin/make_first_admin', methods=['GET', 'POST'])
def make_first_admin():
    """One-time bootstrap page to grant admin to first account.
    Only works if zero admins exist in the database."""
    if User.query.filter_by(is_admin=True).first():
        flash('An admin already exists. Use /admin to manage users.', 'info')
        return redirect(url_for('login'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        user = User.query.filter_by(username=username).first()
        if not user or not check_password_hash(user.password, password):
            flash('Incorrect username or password.', 'danger')
            return render_template('make_first_admin.html')
        user.is_admin = True
        db.session.commit()
        flash(f'"{username}" is now an admin. Please log in and go to /admin.', 'success')
        return redirect(url_for('login'))
    return render_template('make_first_admin.html')


@app.route('/admin/logs')
@login_required
@admin_required
def view_logs():
    logs = MDPAuditLog.query.order_by(MDPAuditLog.timestamp.desc()).all()
    return render_template('logs.html', logs=logs)


@app.route('/admin/toggle_competing/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_toggle_competing(user_id):
    user = User.query.get_or_404(user_id)
    user.is_competing = not user.is_competing
    log_mdp_action(
        current_user.id,
        'toggle_competing',
        'user',
        target_user_id=user.id,
        details=f'Marked {user.username} as ' + ('competing' if user.is_competing else 'non-competing'),
    )
    db.session.commit()
    flash(f'"{user.username}" marked as ' + ('competing.' if user.is_competing else 'non-competing.'), 'success')
    return redirect(url_for('admin_panel'))


@app.route('/admin/add_member', methods=['POST'])
@login_required
@admin_required
def admin_add_member():
    """Create one mentee and place them in a pod.

    The roster import handles the start of year; this covers people who join
    afterwards, without re-importing and wiping everyone's attendance.
    """
    email = (request.form.get('email') or '').strip()
    username = (request.form.get('username') or '').strip().lower()
    if not username and email:
        username = email.split('@')[0].lower()
    if not username:
        flash('A username or email is required.', 'danger')
        return redirect(url_for('admin_panel'))

    if User.query.filter(db.func.lower(User.username) == username).first():
        flash(f'An account named "{username}" already exists.', 'danger')
        return redirect(url_for('admin_panel'))

    mentor_id = request.form.get('mentor_id', type=int)
    mentor = db.session.get(User, mentor_id) if mentor_id else None
    if mentor_id and not mentor:
        flash('That mentor was not found.', 'danger')
        return redirect(url_for('admin_panel'))

    event = (request.form.get('event') or '').strip().upper()
    if event and event not in {code for code, _ in EVENT_TABS}:
        flash(f'Unknown event code "{event}".', 'danger')
        return redirect(url_for('admin_panel'))

    level = request.form.get('experience_level', 'N')
    if level not in {'N', 'E'}:
        level = 'N'
    competing = request.form.get('is_competing', 'yes') == 'yes'

    member = User(
        username=username,
        password=generate_password_hash(NEW_MEMBER_PASSWORD),
        role='member',
        email=email or None,
        is_admin=False,
        has_officer_access=False,
        is_competing=competing,
        must_change_password=True,
    )
    db.session.add(member)
    db.session.flush()

    if mentor:
        pod_number = request.form.get('pod_number', type=int)
        if not pod_number:
            existing = MentorPod.query.filter_by(mentor_id=mentor.id).first()
            pod_number = existing.pod_number if existing else 0
        db.session.add(MentorPod(
            mentor_id=mentor.id,
            member_id=member.id,
            pod_number=pod_number,
            experience_level=level,
            event=event or None,
        ))

    ensure_commitments(member)
    log_mdp_action(
        current_user.id, 'member_add', 'user',
        target_user_id=member.id,
        details=(f'Created {username}'
                 + (f', mentor {mentor.username}' if mentor else ', no mentor')
                 + (f', event {event}' if event else '')
                 + f', {"Novice" if level == "N" else "Experienced"}'
                 + (', non-compete' if not competing else '')),
    )
    db.session.commit()
    flash(
        f'Created {username} with password {NEW_MEMBER_PASSWORD}. '
        'They must change it at first login.', 'success'
    )
    return redirect(url_for('admin_panel'))


@app.route('/admin/mentor_pods', methods=['GET', 'POST'])
@login_required
@admin_required
def mentor_pods():
    form = MentorPodForm()

    form.member_id.choices = [
        (user.id, user.username)
        for user in User.query.filter_by(role='member')
        .order_by(User.username)
        .all()
    ]

    form.mentor_id.choices = [
        (user.id, user.username)
        for user in User.query.filter(
            User.has_officer_access.is_(True)
        )
        .order_by(User.username)
        .all()
    ]

    form.event.choices = [('', 'No event')] + [
        (code, f'{code} — {label}') for code, label in EVENT_TABS
    ]

    # Keep the existing add-assignment backend available,
    # even though the Add Mentor Pod form is hidden from the page.
    if form.validate_on_submit():
        existing = MentorPod.query.filter_by(
            member_id=form.member_id.data
        ).first()

        if existing:
            flash(
                'That member already has a mentor-pod assignment.',
                'warning',
            )
            return redirect(url_for('mentor_pods', view='edit'))

        pod = MentorPod(
            pod_number=form.pod_number.data,
            member_id=form.member_id.data,
            mentor_id=form.mentor_id.data,
            experience_level=form.experience_level.data,
            event=(form.event.data or '').strip(),
            year_in_deca='',
        )
        db.session.add(pod)

        member = db.session.get(User, form.member_id.data)
        if member:
            member.is_competing = form.is_competing.data == 'yes'
            ensure_commitments(member)

        log_mdp_action(
            current_user.id,
            'pod_add',
            'pod',
            target_user_id=pod.member_id,
            details=f'Added to Pod {pod.pod_number}',
        )

        db.session.commit()
        flash('Mentor assignment saved.', 'success')
        return redirect(url_for('mentor_pods', view='edit'))

    # This section must be outside the form.validate_on_submit() block.
    pods = MentorPod.query.options(
        joinedload(MentorPod.mentor),
        joinedload(MentorPod.member),
    ).order_by(
        MentorPod.mentor_id,
        MentorPod.member_id,
    ).all()

    grouped_pods = defaultdict(list)
    for pod in pods:
        grouped_pods[pod.mentor].append(pod)

    assigned_member_ids = {pod.member_id for pod in pods}

    unassigned_query = User.query.filter(
        User.role == 'member'
    )

    if assigned_member_ids:
        unassigned_query = unassigned_query.filter(
            ~User.id.in_(assigned_member_ids)
        )

    unassigned_members = unassigned_query.order_by(
        User.username
    ).all()



    active_pod_view = request.args.get('view', 'finalized')
    if active_pod_view not in {'finalized', 'edit'}:
        active_pod_view = 'finalized'

    return render_template(
        'mentor_pods.html',
        form=form,
        pods=pods,
        grouped_pods=dict(grouped_pods),
        event_choices=EVENT_TABS,
        roleplay_event_choices=roleplay_event_options(),
        active_pod_view=active_pod_view,
        unassigned_members=unassigned_members,
    )





@app.route('/admin/mentor_pods/move/<int:pod_id>', methods=['POST'])
@login_required
@admin_required
def move_pod_member(pod_id):
    pod = MentorPod.query.get_or_404(pod_id)
    data = request.get_json(silent=True) or {}

    try:
        destination_mentor_id = int(data.get('mentor_id'))
        destination_pod_number = int(data.get('pod_number'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid destination pod.'}), 400

    destination = MentorPod.query.filter_by(
        mentor_id=destination_mentor_id,
        pod_number=destination_pod_number,
    ).first()

    if not destination:
        return jsonify({'error': 'Destination pod was not found.'}), 404

    old_mentor = pod.mentor.username if pod.mentor else 'Unknown'
    old_pod_number = pod.pod_number

    pod.mentor_id = destination_mentor_id
    pod.pod_number = destination_pod_number

    log_mdp_action(
        current_user.id,
        'pod_move',
        'pod',
        target_user_id=pod.member_id,
        details=(
            f'Moved from {old_mentor} Pod {old_pod_number} '
            f'to {destination.mentor.username} Pod {destination_pod_number}'
        ),
    )

    db.session.commit()

    return jsonify({
        'success': True,
        'message': f'{pod.member.username} was moved successfully.',
    })

@app.route('/admin/mentor_pods/assign/<int:member_id>', methods=['POST'])
@login_required
@admin_required
def assign_pod_member(member_id):
    member = User.query.get_or_404(member_id)

    if MentorPod.query.filter_by(member_id=member.id).first():
        flash('That member already has a mentor assignment.', 'warning')
        return redirect(url_for('mentor_pods', view='edit'))

    mentor_id = request.form.get('mentor_id', type=int)

    mentor = User.query.filter(
        User.id == mentor_id,
        User.has_officer_access.is_(True),
    ).first()

    if not mentor:
        flash('Please select a valid mentor.', 'danger')
        return redirect(url_for('mentor_pods', view='edit'))

    experience_level = request.form.get('experience_level', 'N')
    if experience_level not in {'N', 'E'}:
        experience_level = 'N'

    # EVENT_TABS holds (code, label) tuples, so comparing against it directly
    # was always false and every assignment was forced to 'NA'.
    event = request.form.get('event', 'NA').strip().upper()
    if event not in {code for code, _ in EVENT_TABS}:
        event = 'NA'

    existing_mentor_assignment = MentorPod.query.filter_by(
        mentor_id=mentor.id
    ).first()

    internal_pod_number = (
        existing_mentor_assignment.pod_number
        if existing_mentor_assignment
        else 1
    )

    member.is_competing = (
        request.form.get('is_competing', 'yes') == 'yes'
    )

    pod = MentorPod(
        pod_number=internal_pod_number,
        mentor_id=mentor.id,
        member_id=member.id,
        experience_level=experience_level,
        event=event,
        year_in_deca='',
    )

    db.session.add(pod)

    log_mdp_action(
        current_user.id,
        'pod_add',
        'pod',
        target_user_id=member.id,
        details=f'Assigned to mentor {mentor.username}',
    )

    db.session.commit()

    flash(
        f'{member.username} was assigned to {mentor.username}.',
        'success',
    )
    return redirect(url_for('mentor_pods', view='edit'))


@app.route('/admin/mentor_pods/edit/<int:pod_id>', methods=['POST'])
@login_required
@admin_required
def edit_pod(pod_id):
    pod = MentorPod.query.get_or_404(pod_id)

    new_mentor_id = request.form.get(
        'mentor_id',
        pod.mentor_id,
        type=int,
    )

    new_mentor = User.query.filter_by(
        id=new_mentor_id,
        has_officer_access=True,
    ).first()

    if not new_mentor:
        flash('The selected mentor does not have officer access.', 'danger')
        return redirect(url_for('mentor_pods', view='edit'))

    old_mentor_name = pod.mentor.username if pod.mentor else 'Unassigned'

    pod.mentor_id = new_mentor.id

    # Pod numbers are handled internally and are no longer shown or edited.
    destination_assignment = MentorPod.query.filter(
        MentorPod.mentor_id == new_mentor.id,
        MentorPod.id != pod.id,
    ).first()

    pod.pod_number = (
        destination_assignment.pod_number
        if destination_assignment
        else 1
    )

    experience_level = request.form.get(
        'experience_level',
        pod.experience_level,
    )
    if experience_level in {'N', 'E'}:
        level_changed = experience_level != pod.experience_level
        pod.experience_level = experience_level
        if level_changed and pod.member:
            # Requirements differ by level, so rebuild them now.
            ensure_commitments(pod.member)
            resync_commitments(pod.member, experience_level)

    # EVENT_TABS is a list of (code, label) tuples, so testing membership
    # against it directly was always False and the event never changed.
    event = request.form.get('event', pod.event or '').strip().upper()
    if event in {code for code, _ in EVENT_TABS}:
        pod.event = event
    elif event == '':
        pod.event = None

    # Roleplay event, picked from the dropdown. Blank clears it. Only touched
    # when the form actually submits the field, so other forms cannot wipe it.
    # The value is checked against the dropdown's own options: a hand-crafted
    # POST cannot put an event on a pod that the list does not offer.
    if 'roleplay_event' in request.form:
        roleplay_event = (request.form.get('roleplay_event') or '').strip()
        if not roleplay_event:
            pod.roleplay_event = None
        elif roleplay_event in roleplay_event_options():
            pod.roleplay_event = roleplay_event
        else:
            flash(
                f'"{roleplay_event}" is not one of the roleplay events; '
                'the roleplay event was left unchanged.',
                'warning',
            )

    if pod.member and 'is_competing' in request.form:
        pod.member.is_competing = (
            request.form.get('is_competing') == 'yes'
        )

    log_mdp_action(
        current_user.id,
        'pod_edit',
        'pod',
        target_user_id=pod.member_id,
        details=(
            f'Updated mentor from {old_mentor_name} to '
            f'{new_mentor.username}; event={pod.event}; '
            f'roleplay={pod.roleplay_event or "none"}; '
            f'experience={pod.experience_level}; '
            f'competing={pod.member.is_competing if pod.member else "unknown"}'
        ),
    )

    db.session.commit()
    flash(f'Changes saved for {pod.member.username}.', 'success')
    return redirect(url_for('mentor_pods', view='edit'))




@app.route('/admin/mentor_pods/delete/<int:pod_id>', methods=['POST'])
@login_required
@admin_required
def delete_pod(pod_id):
    pod = MentorPod.query.get_or_404(pod_id)
    member_id, pod_number = pod.member_id, pod.pod_number
    log_mdp_action(
        current_user.id, 'pod_delete', 'pod', target_user_id=member_id,
        details=f'Removed from Pod {pod_number}',
    )
    db.session.delete(pod)
    db.session.commit()
    flash('Pod deleted.', 'success')
    return redirect(url_for('mentor_pods'))


@app.route('/admin/mentor_pods/delete_group/<int:mentor_id>/<int:pod_number>', methods=['POST'])
@login_required
@admin_required
def delete_pod_group(mentor_id, pod_number):
    pods = MentorPod.query.filter_by(mentor_id=mentor_id, pod_number=pod_number).all()
    if not pods:
        flash('Pod not found.', 'warning')
        return redirect(url_for('mentor_pods'))
    for pod in pods:
        log_mdp_action(
            current_user.id, 'pod_delete', 'pod', target_user_id=pod.member_id,
            details=f'Removed Pod {pod.pod_number} (bulk pod delete)',
        )
        db.session.delete(pod)
    db.session.commit()
    flash(f'Pod #{pod_number} deleted.', 'success')
    return redirect(url_for('mentor_pods'))


@app.route('/mentee-progress')
@login_required
def mentee_progress_page():
    return redirect(url_for('admin_member_commitments'))


def _bool_from_form(value):
    if value is None:
        return None
    return str(value).strip().lower() in {'1', 'true', 'yes', 'y', 'on', 'checked'}


@app.route('/toggle_checklist_item', methods=['POST'])
@login_required
def toggle_checklist_item():
    if not (is_officer_view() or is_admin_view()):
        return jsonify({
            'success': False,
            'message': 'Only officers/admins can update checklist items.',
        }), 403

    user_id = request.form.get('user_id', type=int)
    storage_event = request.form.get('event', '').strip()
    item_name = request.form.get('item_name', '').strip()
    requested_completed = _bool_from_form(
        request.form.get('completed')
    )

    if not user_id or not storage_event or not item_name:
        return jsonify({
            'success': False,
            'message': 'Missing checklist item details.',
        }), 400

    # Officers can update only members assigned to their own pod.
    if is_officer_view():
        assigned_to_officer = MentorPod.query.filter_by(
            mentor_id=current_user.id,
            member_id=user_id,
        ).first()

        if not assigned_to_officer:
            return jsonify({
                'success': False,
                'message': 'You can only update members in your own pod.',
            }), 403

    if storage_event.startswith(CURRENT_WRITTEN_STORAGE_PREFIX):
        display_event = storage_event[
            len(CURRENT_WRITTEN_STORAGE_PREFIX):
        ]

        event_items, _ = get_written_checklist_catalog()

        for event_code, family in WRITTEN_EVENT_FAMILY.items():
            if event_code not in event_items and family in event_items:
                event_items[event_code] = list(
                    event_items[family]
                )
    else:
        display_event = storage_event
        event_items, _ = get_legacy_written_checklist_catalog()

    if item_name not in event_items.get(display_event, []):
        return jsonify({
            'success': False,
            'message': 'That item is not part of this event checklist.',
        }), 400

    item = ChecklistItem.query.filter_by(
        user_id=user_id,
        event=storage_event,
        item_name=item_name,
    ).first()

    if item is None:
        checklist_member = db.session.get(User, user_id)
        item = ChecklistItem(
            user_id=user_id,
            member_name=checklist_member.username if checklist_member else None,
            event=storage_event,
            item_name=item_name,
            completed=(
                requested_completed
                if requested_completed is not None
                else True
            ),
        )
        db.session.add(item)
    else:
        item.completed = (
            not item.completed
            if requested_completed is None
            else requested_completed
        )

    checklist_year = (
        '2026-27'
        if storage_event.startswith(CURRENT_WRITTEN_STORAGE_PREFIX)
        else '2025-26'
    )

    log_mdp_action(
        current_user.id,
        'checklist_update',
        'written_progress',
        target_user_id=user_id,
        details=(
            f'{checklist_year} {display_event} - {item_name}: '
            + ('complete' if item.completed else 'incomplete')
        ),
    )

    db.session.commit()

    return jsonify({
        'success': True,
        'completed': bool(item.completed),
    })



@app.route('/admin/import_commitments', methods=['POST'])
@login_required
@admin_required
def admin_import_commitments():
    """Temporarily accept an MDP workbook and repair commitment progress."""

    # Keep accidental uploads bounded without changing limits for other routes.
    if request.content_length and request.content_length > 25 * 1024 * 1024:
        flash('The workbook is too large. The maximum upload size is 25 MB.', 'danger')
        return redirect(url_for('checklist_completion'))


    form = MDPWorkbookUploadForm()
    if not form.validate_on_submit():
        for messages in form.errors.values():
            for message in messages:
                flash(message, 'danger')
        return redirect(url_for('checklist_completion'))

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix='.xlsx',
            delete=False,
        ) as temporary_file:
            temporary_path = temporary_file.name

        form.workbook.data.save(temporary_path)

        try:
            _read_xlsx_sheets(temporary_path, {'AH Attendance'})
            is_attendance_workbook = True
        except RuntimeError as exc:
            if 'missing sheet(s): AH Attendance' not in str(exc):
                raise
            is_attendance_workbook = False

        if is_attendance_workbook:
            stats = import_roleplay_events_from_attendance_workbook(
                temporary_path
            )
            db.session.commit()

            log_mdp_action(
                current_user.id,
                'workbook_import',
                'roleplay_events',
                details=(
                    f"Matched {stats['matched']}; "
                    f"updated {stats['updated']}; "
                    f"unmatched {len(stats['unmatched'])}; "
                    f"without pod {len(stats['without_pod'])}"
                ),
            )
            db.session.commit()

            flash(
                f"Roleplay import complete: matched {stats['matched']} "
                f"members and updated {stats['updated']} roleplay events.",
                'success',
            )

            if stats['unmatched']:
                flash(
                    'Members not found by email: '
                    + ', '.join(stats['unmatched']),
                    'warning',
                )

            if stats['without_pod']:
                flash(
                    'Members without a mentor pod: '
                    + ', '.join(stats['without_pod']),
                    'warning',
                )

            if stats['blank']:
                flash(
                    'Members with a blank Roleplay cell: '
                    + ', '.join(stats['blank']),
                    'warning',
                )

            return redirect(url_for('checklist_completion'))

        stats = import_mdp_tracking_workbook(
            temporary_path,
            commitments_only=False,
        )
        log_mdp_action(
            current_user.id,
            'workbook_import',
            'member_commitments',
            details=(
                f"Matched {stats['matched_members']}; "
                f"commitments {stats['commitments_updated']}; "
                f"unmatched {len(stats['unmatched_members'])}; "
                f"missing completion "
                f"{len(stats['members_without_completion'])}"
            ),
        )
        db.session.commit()

    except Exception as exc:
        import traceback
        db.session.rollback()
        print(
            f'[MDP Admin Import] failed: '
            f'{type(exc).__name__}: {exc}'
        )
        traceback.print_exc()
        flash(f'Import failed: {exc}', 'danger')
        return redirect(url_for('checklist_completion'))

    finally:
        if temporary_path:
            try:
                os.remove(temporary_path)
            except FileNotFoundError:
                pass

    flash(
        f"Import complete: matched {stats['matched_members']} members "
        f"and updated {stats['commitments_updated']} commitment rows.",
        'success',
    )

    if stats['unmatched_members']:
        flash(
            'Unmatched workbook members: '
            + ', '.join(stats['unmatched_members']),
            'warning',
        )

    if stats['members_without_completion']:
        flash(
            'Members without completion rows: '
            + ', '.join(stats['members_without_completion']),
            'warning',
        )

    return redirect(url_for('checklist_completion'))



@app.route('/member_commitments')
@login_required
def admin_member_commitments():
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers/admins can view this.', 'danger')
        return redirect(url_for('dashboard'))
    members = _members_visible_to_current_user()
    member_ids = [member.id for member in members]
    members_by_username = {member.username: member for member in members}
    pods_by_member = {}
    commitments_by_user = defaultdict(list)
    checklist_by_user_event = defaultdict(dict)
    today = datetime.now(LOCAL_TZ).date()

    if member_ids:
        for pod in MentorPod.query.options(joinedload(MentorPod.mentor)).filter(
            MentorPod.member_id.in_(member_ids)
        ).all():
            pods_by_member.setdefault(pod.member_id, pod)
        for commitment in Commitment.query.filter(
            Commitment.user_id.in_(member_ids)
        ).all():
            commitments_by_user[commitment.user_id].append(commitment)
        for commitment in Commitment.query.filter(
            Commitment.user_id.is_(None),
            Commitment.member_name.in_(list(members_by_username)),
        ).all():
            member = members_by_username.get(commitment.member_name)
            if member:
                commitments_by_user[member.id].append(commitment)
        for item in ChecklistItem.query.filter(
            ChecklistItem.user_id.in_(member_ids)
        ).all():
            checklist_by_user_event[(item.user_id, item.event)][item.item_name] = bool(
                item.completed
            )

    rows = []
    for member in members:
        is_competing = member.is_competing is not False
        pod = pods_by_member.get(member.id)
        level = pod.experience_level if pod else 'N'
        event = pod.event if pod else None
        commitments = commitments_by_user.get(member.id, [])
        commitments_by_conf = {row.event: row for row in commitments}
        conferences = {}
        total_done = total_required = 0
        active_conf = get_active_conference()
        active_idx = CONFERENCE_ORDER.index(active_conf) if active_conf in CONFERENCE_ORDER else len(CONFERENCE_ORDER) - 1
        for conference in CONFERENCE_ORDER[:active_idx + 1]:
            commitment = commitments_by_conf.get(conference)
            if not commitment:
                conferences[conference] = None
                continue
            done = (
                commitment.required_roleplay - commitment.remaining_roleplay
                + commitment.required_exam - commitment.remaining_exam
                + commitment.required_written - commitment.remaining_written
            )
            required = (
                commitment.required_roleplay
                + commitment.required_exam
                + commitment.required_written
            )
            total_done += done
            total_required += required
            conferences[conference] = {
                'roleplay_done': commitment.required_roleplay - commitment.remaining_roleplay,
                'roleplay_req': commitment.required_roleplay,
                'roleplay_display': (
                    'N/A' if commitment.required_roleplay == 0 else
                    f'{commitment.required_roleplay - commitment.remaining_roleplay}/{commitment.required_roleplay}'
                ),
                'exam_done': commitment.required_exam - commitment.remaining_exam,
                'exam_req': commitment.required_exam,
                'exam_display': (
                    'N/A' if commitment.required_exam == 0 else
                    f'{commitment.required_exam - commitment.remaining_exam}/{commitment.required_exam}'
                ),
                'written_done': commitment.required_written - commitment.remaining_written,
                'written_req': commitment.required_written,
                'written_display': (
                    'N/A' if commitment.required_written == 0 else
                    f'{commitment.required_written - commitment.remaining_written}/{commitment.required_written}'
                ),
                'deadline': commitment.deadline,
                'grade': commitment.grade,
                'complete': (
                    commitment.remaining_roleplay
                    + commitment.remaining_exam
                    + commitment.remaining_written
                ) == 0,
                'checklist': {
                    name: checklist_by_user_event.get(
                        (member.id, conference), {}
                    ).get(name, False)
                    for name in CHECKLIST_ITEMS.get(conference, [])
                },
            }
        overall_pct = round(total_done / total_required * 100, 1) if total_required else 0
        incomplete = (
            is_competing
            and any(
                value is not None and not value['complete']
                for value in conferences.values()
            )
        )
        status = get_commitment_status(
            member,
            commitments=commitments,
            today=today,
        )
        rows.append({
            'member': member,
            'mentor_name': (
                pod.mentor.username if pod and pod.mentor else 'Unassigned'
            ),
            'level': level,
            'event': event,
            'is_competing': is_competing,
            'status': status,
            'status_label': (
                'Non-Compete' if status == 'non_compete'
                else 'At Risk' if status == 'at_risk'
                else 'On Track'
            ),
            'conferences': conferences,
            'overall_pct': overall_pct,
            'commitments_incomplete': incomplete,
            'roleplay_event_code': (
                _roleplay_code(pod.roleplay_event)
                if pod and pod.roleplay_event else ''
            ),


        })
    total_members = len(rows)
    stats = {
        'total_members': total_members,
        'at_risk_count': sum(row['status'] == 'at_risk' for row in rows),
        'non_compete_count': sum(row['status'] == 'non_compete' for row in rows),
        'incomplete_count': sum(row['commitments_incomplete'] for row in rows),
        'avg_progress': round(sum(row['overall_pct'] for row in rows) / total_members, 1) if total_members else 0,
    }
    return render_template(
        'admin_member_commitments.html',
        rows=rows,
        stats=stats,
        checklist_items_by_conf=CHECKLIST_ITEMS,
    )


def _csv_response(filename, header, rows):
    """Build a downloadable CSV response."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        buffer.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@app.route('/at_risk_report.csv')
@login_required
def at_risk_report_csv():
    """Mentee status report as CSV."""
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers/admins can view this.', 'danger')
        return redirect(url_for('dashboard'))

    today = datetime.now(LOCAL_TZ).date()
    event_items, event_deadlines = get_written_checklist_catalog()
    for event_code, family in WRITTEN_EVENT_FAMILY.items():
        if event_code not in event_items and family in event_items:
            event_items[event_code] = list(event_items[family])
            event_deadlines[event_code] = dict(event_deadlines.get(family, {}))

    rows = build_mentee_risk_report(
        _members_visible_to_current_user(), event_items, event_deadlines,
        today=today,
    )
    status_labels = {
        'at_risk': 'At Risk', 'needs_attention': 'At Risk',
        'on_track': 'On Track', 'non_compete': 'Non-Compete',
    }
    out = []
    for row in rows:
        attendance = row['attendance']
        out.append([
            row['member'].username,
            status_labels.get(row['status'], row['status']),
            row['mentor_name'],
            row['event'],
            'Novice' if row['level'] == 'N' else 'Experienced',
            'Yes' if row['member'].is_competing is not False else 'No',
            attendance['ah_rate'], attendance['ah_sum'], attendance['ah_total'],
            attendance['ws_rate'], attendance['ws_sum'], attendance['ws_total'],
            '; '.join(row['hard_risk_reasons']),
            '; '.join(row['attention_reasons']),
        ])
    return _csv_response(
        f'mentee-status-{today}.csv',
        ['Mentee', 'Status', 'Mentor', 'Event', 'Level', 'Competing',
         'AH %', 'AH Attended', 'AH Total', 'WS %', 'WS Attended', 'WS Total',
         'Risk Reasons', 'Needs Attention'],
        out,
    )


@app.route('/admin/mentor_pods.csv')
@login_required
@admin_required
def mentor_pods_csv():
    """Every pod assignment as CSV."""
    today = datetime.now(LOCAL_TZ).date()
    pods = MentorPod.query.options(
        joinedload(MentorPod.mentor), joinedload(MentorPod.member)
    ).all()
    rows = []
    for pod in pods:
        member = pod.member
        rows.append([
            pod.mentor.username if pod.mentor else 'Unassigned',
            pod.pod_number,
            member.username if member else '',
            member.email if member else '',
            pod.event or '',
            'Novice' if pod.experience_level == 'N' else 'Experienced',
            'Yes' if (member and member.is_competing is not False) else 'No',
        ])
    rows.sort(key=lambda r: (str(r[0]).lower(), r[1], str(r[2]).lower()))
    return _csv_response(
        f'mentor-pods-{today}.csv',
        ['Mentor', 'Pod', 'Mentee', 'Email', 'Event', 'Level', 'Competing'],
        rows,
    )


@app.route('/at_risk_report')
@login_required
def at_risk_report():
    """Mentee status report: Green on track, Yellow at risk, Red non-compete.

    build_mentee_risk_report() distinguishes 'at_risk' (attendance below
    threshold, or something already overdue) from 'needs_attention'
    (incomplete but not yet late). Both mean the same thing to Mentorship —
    this mentee may need moving to non-compete — so both show as Yellow, with
    the underlying reasons still listed per row.

    Written progress is not one of those reasons. It is reported in the
    Written / Level column and on the Written Progress page, but it does not
    set the status here.
    """
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers/admins can view this.', 'danger')
        return redirect(url_for('dashboard'))

    today = datetime.now(LOCAL_TZ).date()
    event_items, event_deadlines = get_written_checklist_catalog()

    # Events such as BMOR and IMCE inherit their family's checklist.
    for event_code, family in WRITTEN_EVENT_FAMILY.items():
        if event_code not in event_items and family in event_items:
            event_items[event_code] = list(event_items[family])
            event_deadlines[event_code] = dict(event_deadlines.get(family, {}))

    rows = build_mentee_risk_report(
        _members_visible_to_current_user(),
        event_items,
        event_deadlines,
        today=today,
    )

    status_filter = request.args.get('status', 'at_risk').strip().lower()
    if status_filter in {'at_risk', 'on_track', 'non_compete'}:
        if status_filter == 'at_risk':
            rows = [r for r in rows if r['status'] in {'at_risk', 'needs_attention'}]
        else:
            rows = [r for r in rows if r['status'] == status_filter]

    yellow = sum(r['status'] in {'at_risk', 'needs_attention'} for r in rows)
    summary = {
        'total_members': len(rows),
        'at_risk_count': sum(r['status'] == 'at_risk' for r in rows),
        'needs_attention_count': sum(r['status'] == 'needs_attention' for r in rows),
        'actionable_count': yellow,
        'on_track_count': sum(r['status'] == 'on_track' for r in rows),
        'non_compete_count': sum(r['status'] == 'non_compete' for r in rows),
    }

    return render_template(
        'at_risk_report.html',
        rows=rows,
        summary=summary,
        report_date=today,
        status_filter=status_filter,
    )


def _clean_written_url(raw):
    """Validate a pasted document link. Returns (url_or_None, error_or_None)."""
    url = (raw or '').strip()
    if not url:
        return None, None
    if not url.lower().startswith(('http://', 'https://')):
        return None, 'The link must start with http:// or https://'
    if len(url) > 500:
        return None, 'That link is too long (500 characters maximum).'
    return url, None


@app.route('/my_written_link', methods=['POST'])
@login_required
def set_my_written_link():
    """A mentee sets or clears the link to their own written document."""
    url, error = _clean_written_url(request.form.get('written_url'))
    if error:
        flash(error, 'danger')
    else:
        current_user.written_url = url
        db.session.commit()
        flash('Written document link saved.' if url else 'Written document link removed.',
              'success')
    return redirect(url_for('member_commitments'))


@app.route('/mentee/<int:member_id>/written_link', methods=['POST'])
@login_required
def set_mentee_written_link(member_id):
    """An officer or admin sets the written link for a mentee they oversee."""
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers/admins can do this.', 'danger')
        return redirect(url_for('dashboard'))

    member = User.query.get_or_404(member_id)
    pod = MentorPod.query.filter_by(member_id=member.id).first()
    if not is_admin_view() and (not pod or pod.mentor_id != current_user.id):
        flash('You can only update members in your own pod.', 'danger')
        return redirect(url_for('reports', tab='commitment'))

    url, error = _clean_written_url(request.form.get('written_url'))
    if error:
        flash(error, 'danger')
    else:
        member.written_url = url
        db.session.commit()
        flash(f'Written link updated for {member.username}.' if url
              else f'Written link removed for {member.username}.', 'success')
    return redirect(url_for('mentee_detail', member_id=member.id))


@app.route('/switch_view/<mode>', methods=['POST'])
@login_required
def switch_view(mode):
    """Toggle between admin (everyone) and officer (own pod) view."""
    if not can_switch_view():
        flash('You do not have both admin and officer access.', 'danger')
        return redirect(url_for('dashboard'))
    if mode not in {'admin', 'officer'}:
        flash('Unknown view.', 'danger')
        return redirect(url_for('dashboard'))
    session[VIEW_MODE_KEY] = mode
    flash(
        'Now viewing all mentees.' if mode == 'admin'
        else 'Now viewing your pod only.', 'success'
    )
    return redirect(url_for('dashboard'))


@app.route('/mentee/<int:member_id>')
@login_required
def mentee_detail(member_id):
    """Full picture for a single mentee: attendance, commitments, written."""
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers/admins can view mentee details.', 'danger')
        return redirect(url_for('dashboard'))

    member = User.query.get_or_404(member_id)
    pod = MentorPod.query.options(joinedload(MentorPod.mentor)).filter_by(
        member_id=member.id
    ).first()

    # Officers see only their own pod; admins see everyone. The analytics
    # subteam is the exception: they correct attendance for the whole club, so
    # they need to open any mentee's page. This widens read access to this one
    # page and the attendance form on it — no other admin power comes with it.
    if not (is_admin_view() or can_edit_attendance()) and (
            not pod or pod.mentor_id != current_user.id):
        flash('You can only view members in your own pod.', 'danger')
        return redirect(url_for('reports', tab='commitment'))

    today = datetime.now(LOCAL_TZ).date()
    commitments = Commitment.query.filter_by(user_id=member.id).all()
    if not commitments:
        commitments = Commitment.query.filter_by(member_name=member.username).all()
    commitments_by_conf = {row.event: row for row in commitments}

    conferences = []
    active_conf = get_active_conference()
    active_idx = CONFERENCE_ORDER.index(active_conf) if active_conf in CONFERENCE_ORDER else len(CONFERENCE_ORDER) - 1
    for conference in CONFERENCE_ORDER[:active_idx + 1]:
        commitment = commitments_by_conf.get(conference)
        if not commitment:
            conferences.append({'name': conference, 'commitment': None})
            continue
        conferences.append({
            'name': conference,
            'commitment': commitment,
            'roleplay_done': commitment.required_roleplay - commitment.remaining_roleplay,
            'written_done': commitment.required_written - commitment.remaining_written,
            'exam_done': commitment.required_exam - commitment.remaining_exam,
            'complete': (
                commitment.remaining_roleplay
                + commitment.remaining_written
                + commitment.remaining_exam
            ) == 0,
            'overdue': bool(
                commitment.deadline and commitment.deadline < today
                and (
                    commitment.remaining_roleplay
                    + commitment.remaining_written
                    + commitment.remaining_exam
                ) > 0
            ),
        })

    # Written checklist for the mentee's event, with per-item deadlines.
    event = (pod.event or '').strip() if pod else ''
    event_items, event_deadlines = get_written_checklist_catalog()
    for event_code, family in WRITTEN_EVENT_FAMILY.items():
        if event_code not in event_items and family in event_items:
            event_items[event_code] = list(event_items[family])
            event_deadlines[event_code] = dict(event_deadlines.get(family, {}))

    item_names = event_items.get(event, [])
    storage_event = f'{CURRENT_WRITTEN_STORAGE_PREFIX}{event}'
    completed_by_item = {
        item.item_name: bool(item.completed)
        for item in ChecklistItem.query.filter_by(
            user_id=member.id, event=storage_event
        ).all()
    }
    written = _written_status(
        item_names, completed_by_item, event_deadlines.get(event, {}), today=today
    ) if item_names else None
    written_items = [
        {
            'name': name,
            'completed': completed_by_item.get(name, False),
            'deadline_text': event_deadlines.get(event, {}).get(name),
        }
        for name in item_names
    ]

    practice_logs = PracticeLog.query.filter_by(member_id=member.id).order_by(
        PracticeLog.submitted_at.desc()
    ).limit(25).all()
    upcoming_sessions = PracticeSession.query.filter(
        PracticeSession.member_id == member.id,
        PracticeSession.session_date >= today,
    ).order_by(PracticeSession.session_date, PracticeSession.session_time).all()
    exam_uploads = ExamUpload.query.filter_by(member_id=member.id).order_by(
        ExamUpload.uploaded_at.desc()
    ).all()

    return render_template(
        'mentee_detail.html',
        member=member,
        pod=pod,
        level=pod.experience_level if pod else 'N',
        event=event,
        mentor_name=pod.mentor.username if pod and pod.mentor else 'Unassigned',
        attendance=get_attendance_stats(member),
        ah_records=AHAttendance.query.filter_by(user_id=member.id)
                   .order_by(AHAttendance.session_date).all(),
        ws_records=WSAttendance.query.filter_by(user_id=member.id)
                   .order_by(WSAttendance.session_date).all(),
        can_edit_attendance=can_edit_attendance(),
        conferences=conferences,
        written=written,
        written_items=written_items,
        storage_event=storage_event,
        practice_logs=practice_logs,
        upcoming_sessions=upcoming_sessions,
        exam_uploads=exam_uploads,
        report_date=today,
    )

@app.route('/attendance/update', methods=['POST'])
@login_required
def update_attendance():
    """Correct one existing attendance record.

    Restricted to the analytics subteam. Only existing meeting dates can be
    changed, so the set of meetings still comes from the import.
    """
    if not can_edit_attendance():
        flash('Only the analytics subteam can change attendance.', 'danger')
        return redirect(url_for('dashboard'))

    kind = (request.form.get('kind') or '').strip().lower()
    record_id = (request.form.get('record_id') or '').strip()
    raw_value = (request.form.get('value') or '').strip()

    model = AHAttendance if kind == 'ah' else WSAttendance if kind == 'ws' else None
    if model is None or not record_id.isdigit():
        flash('That attendance record could not be identified.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    try:
        value = float(raw_value)
    except ValueError:
        value = None
    if value not in (0.0, 0.5, 1.0):
        flash('Attendance must be Present, Excused or Absent.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    record = db.session.get(model, int(record_id))
    if not record:
        flash('That attendance record no longer exists.', 'warning')
        return redirect(request.referrer or url_for('dashboard'))

    old_value = float(record.value or 0)
    if old_value == value:
        return redirect(request.referrer or url_for('dashboard'))

    labels = {1.0: 'Present', 0.5: 'Excused', 0.0: 'Absent'}
    record.value = value
    member = db.session.get(User, record.user_id)
    log_mdp_action(
        current_user.id, 'attendance_edit', 'attendance',
        target_user_id=record.user_id,
        details=(f'{kind.upper()} {record.session_date}: '
                 f'{labels.get(old_value, old_value)} -> {labels[value]}'),
    )
    db.session.commit()
    flash(
        f'{kind.upper()} {record.session_date} for '
        f'{member.username if member else "member"} set to {labels[value]}.',
        'success'
    )
    return redirect(request.referrer or url_for('mentee_detail', member_id=record.user_id))


# ── Weekly Quiz routes ────────────────────────────────────────────────────────

QUIZ_PASS_THRESHOLD = 80.0

@app.route('/workshop_quiz')
@login_required
def workshop_quiz():
    if not is_admin_view():
        flash('Only admins can view quiz results.', 'danger')
        return redirect(url_for('dashboard'))

    quiz_dates = {
        row[0] for row in
        db.session.query(WeeklyQuizResult.session_date).distinct().all()
    }
    ws_dates = {
        row[0] for row in
        db.session.query(WSAttendance.session_date).distinct().all()
    }
    dates = sorted(quiz_dates | ws_dates, reverse=True)

    selected_date_str = request.args.get('date', '')
    filter_attended   = request.args.get('filter_attended', '')
    filter_status     = request.args.get('filter_status', '')
    selected_date = None
    results = []
    ws_excused_ids = set()

    if selected_date_str:
        try:
            selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if selected_date:
        ws_excused_ids = {
            row[0] for row in
            db.session.query(WSAttendance.user_id)
            .filter_by(session_date=selected_date, value=0.5)
            .all()
        }
        results = (
            WeeklyQuizResult.query
            .filter_by(session_date=selected_date)
            .join(WeeklyQuizResult.member)
            .order_by(User.username)
            .all()
        )
        if filter_attended == 'yes':
            results = [r for r in results if r.attended]
        elif filter_attended == 'no':
            results = [r for r in results if not r.attended]
        if filter_status == 'complete':
            results = [r for r in results
                       if r.attended and r.score is not None
                       and (r.score / (r.total_questions or 10) * 100) >= QUIZ_PASS_THRESHOLD]
        elif filter_status == 'incomplete':
            results = [r for r in results
                       if not (r.attended and r.score is not None
                       and (r.score / (r.total_questions or 10) * 100) >= QUIZ_PASS_THRESHOLD)
                       and r.user_id not in ws_excused_ids]
        elif filter_status == 'excused':
            results = [r for r in results if r.user_id in ws_excused_ids]
        elif filter_status == 'excused':
            results = [r for r in results if r.user_id in ws_excused_ids]

    return render_template(
        'workshop_quiz.html',
        dates=dates,
        selected_date=selected_date,
        results=results,
        pass_threshold=QUIZ_PASS_THRESHOLD,
        ws_excused_ids=ws_excused_ids,
        filter_attended=filter_attended,
        filter_status=filter_status,
    )


@app.route('/workshop_quiz/upload', methods=['POST'])
@login_required
def workshop_quiz_upload():
    if not is_admin_view():
        flash('Only admins can upload quiz results.', 'danger')
        return redirect(url_for('workshop_quiz'))

    session_date_str = request.form.get('session_date', '').strip()
    file1 = request.files.get('quiz_csv')
    file2 = request.files.get('quiz_csv2')

    if not session_date_str:
        flash('Please provide a session date.', 'danger')
        return redirect(url_for('workshop_quiz'))
    if not file1 or file1.filename == '':
        flash('Please choose a CSV file to upload.', 'danger')
        return redirect(url_for('workshop_quiz'))

    try:
        session_date = datetime.strptime(session_date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date format. Use YYYY-MM-DD.', 'danger')
        return redirect(url_for('workshop_quiz'))

    total_q = max(1, int(request.form.get('total_questions', 10) or 10))

    def parse_csv_to_attended_map(f):
        """Return {username_lower: score_or_None} from an Email Address + Score CSV."""
        stream = io.StringIO(f.stream.read().decode('utf-8-sig'))
        reader = csv.DictReader(stream)
        fieldnames_lower = {c.strip().lower(): c for c in (reader.fieldnames or [])}
        email_col = next((fieldnames_lower[k] for k in fieldnames_lower if 'email' in k), None)
        score_col = next((fieldnames_lower[k] for k in fieldnames_lower if 'score' in k), None)
        if not email_col:
            return None, 'CSV must have an "Email Address" column.'
        result = {}
        for row in reader:
            raw_email = (row.get(email_col) or '').strip().lower()
            if not raw_email:
                continue
            username = raw_email.split('@')[0]
            score_raw = (row.get(score_col, '') if score_col else '').strip()
            try:
                if score_raw:
                    if '/' in score_raw:
                        score = float(score_raw.split('/')[0].strip())
                    else:
                        score = float(score_raw)
                else:
                    score = None
            except ValueError:
                score = None
            result[username] = score
        return result, None

    attended_map, err = parse_csv_to_attended_map(file1)
    if err:
        flash(err, 'danger')
        return redirect(url_for('workshop_quiz'))

    if file2 and file2.filename:
        map2, err2 = parse_csv_to_attended_map(file2)
        if err2:
            flash(f'Second CSV: {err2}', 'danger')
            return redirect(url_for('workshop_quiz'))
        attended_map.update(map2)

    ws_excused_ids = {
        row[0] for row in
        db.session.query(WSAttendance.user_id)
        .filter_by(session_date=session_date, value=0.5)
        .all()
    }

    all_members = User.query.filter_by(role='member').all()
    saved = not_found = 0

    for member in all_members:
        username = (member.username or '').strip().lower()
        in_csv   = username in attended_map
        attended = in_csv
        excused  = (not in_csv) and (member.id in ws_excused_ids)
        score    = attended_map[username] if in_csv else None

        existing = WeeklyQuizResult.query.filter_by(
            user_id=member.id, session_date=session_date
        ).first()
        if existing:
            existing.attended    = attended
            existing.excused     = excused
            existing.score       = score
            existing.total_questions = total_q
            existing.uploaded_by = current_user.id
        else:
            db.session.add(WeeklyQuizResult(
                user_id=member.id,
                session_date=session_date,
                attended=attended,
                excused=excused,
                score=score,
                total_questions=total_q,
                uploaded_by=current_user.id,
            ))
        saved += 1
    for username in attended_map:
        if not User.query.filter(db.func.lower(User.username) == username).first():
            not_found += 1

    # ws_upsert_from_quiz: mirror quiz attendance into WSAttendance so WS % updates
    for member in all_members:
        attended = (member.username or '').strip().lower() in attended_map
        excused_ws = not attended and (member.id in ws_excused_ids)
        ws_value = 1.0 if attended else (0.5 if excused_ws else 0.0)
        ws_rec = WSAttendance.query.filter_by(
            user_id=member.id, session_date=session_date
        ).first()
        if ws_rec:
            # Only update if we're not overwriting a manually-set excused flag
            if not (ws_rec.value == 0.5 and not attended):
                ws_rec.value = ws_value
        else:
            db.session.add(WSAttendance(
                user_id=member.id,
                session_date=session_date,
                value=ws_value,
            ))

    db.session.commit()
    flash(
        f'Uploaded results for {saved} member(s) on {session_date_str} '
        f'({len(attended_map)} attended, {saved - len(attended_map)} marked absent).'
        + (f' {not_found} email(s) in CSV not matched to a member.' if not_found else ''),
        'success' if not not_found else 'warning',
    )
    return redirect(url_for('workshop_quiz', date=session_date_str))



@app.route('/workshop_quiz/sync_from_attendance', methods=['POST'])
@login_required
def workshop_quiz_sync_attendance():
    """Sync WeeklyQuizResult.attended from WSAttendance for a given date."""
    if not is_admin_view():
        flash('Only admins can sync attendance.', 'danger')
        return redirect(url_for('workshop_quiz'))
    date_str = request.form.get('session_date', '').strip()
    try:
        session_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(url_for('workshop_quiz'))
    ws_records = WSAttendance.query.filter_by(session_date=session_date).all()
    updated = created = 0
    for ws in ws_records:
        attended = (float(ws.value) == 1.0)
        excused  = (float(ws.value) == 0.5)
        existing = WeeklyQuizResult.query.filter_by(
            user_id=ws.user_id, session_date=session_date
        ).first()
        if existing:
            changed = False
            if attended and not existing.attended:
                existing.attended = True
                changed = True
            if excused and not existing.excused:
                existing.excused = True
                changed = True
            if changed:
                updated += 1
        else:
            db.session.add(WeeklyQuizResult(
                user_id=ws.user_id,
                session_date=session_date,
                attended=attended,
                excused=excused,
                score=None,
                uploaded_by=current_user.id,
            ))
            created += 1
    db.session.commit()
    flash(f'Synced from WS attendance: {updated} updated, {created} new.', 'success')
    return redirect(url_for('workshop_quiz', date=date_str))


@app.route('/workshop_quiz/toggle_excused', methods=['POST'])
@login_required
def workshop_quiz_toggle_excused():
    """Toggle excused status for one member on a given date."""
    if not is_admin_view():
        flash('Only admins can change excused status.', 'danger')
        return redirect(url_for('workshop_quiz'))
    user_id  = request.form.get('user_id', type=int)
    date_str = request.form.get('session_date', '').strip()
    try:
        session_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(url_for('workshop_quiz'))
    # Determine current state
    ws = WSAttendance.query.filter_by(user_id=user_id, session_date=session_date).first()
    currently_excused = ws is not None and float(ws.value) == 0.5
    new_excused = not currently_excused
    # Update WSAttendance
    if ws:
        ws.value = 0.5 if new_excused else 0.0
    elif new_excused:
        db.session.add(WSAttendance(
            user_id=user_id, session_date=session_date, value=0.5
        ))
    # Update WeeklyQuizResult
    qr = WeeklyQuizResult.query.filter_by(
        user_id=user_id, session_date=session_date
    ).first()
    if qr:
        qr.excused = new_excused
        if new_excused:
            qr.attended = False  # excused means not present for quiz purposes
    else:
        db.session.add(WeeklyQuizResult(
            user_id=user_id,
            session_date=session_date,
            attended=False,
            excused=new_excused,
            score=None,
            uploaded_by=current_user.id,
        ))
    db.session.commit()
    flash(f'Member marked {"excused" if new_excused else "not excused"}.', 'success')
    return redirect(url_for('workshop_quiz', date=date_str))


@app.route('/workshop_quiz/delete_session', methods=['POST'])
@login_required
@admin_required
def workshop_quiz_delete_session():
    date_str = request.form.get('session_date', '').strip()
    try:
        session_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(url_for('workshop_quiz'))
    deleted = WeeklyQuizResult.query.filter_by(session_date=session_date).delete()
    db.session.commit()
    flash(f'Deleted {deleted} result(s) for {date_str}.', 'success')
    return redirect(url_for('workshop_quiz'))

@app.route('/checklist_completion')
@login_required
def checklist_completion():
    if not (is_officer_view() or is_admin_view()):
        flash('Only officers/admins can view this.', 'danger')
        return redirect(url_for('dashboard'))

    # The 2025-26 spreadsheet view has been retired. The parameter is still
    # accepted so old links and bookmarks do not 404, but it is ignored.
    written_view = 'current'

    members = _members_visible_to_current_user()
        # Demo users belong only to the 2026-27 view.
    if written_view == 'legacy':
        demo_member_ids = {
            pod.member_id
            for pod in MentorPod.query.filter_by(
                year_in_deca='Demo'
            ).all()
        }

        members = [
            member
            for member in members
            if (
                member.id not in demo_member_ids
                and not re.fullmatch(
                    r'test\d+',
                    member.username.lower(),
                )
            )
        ]



    if written_view == 'legacy':
        event_items, event_deadlines = (
            get_legacy_written_checklist_catalog()
        )
        academic_year_label = "2025-26"
    else:
        event_items, event_deadlines = (
            get_written_checklist_catalog()
        )

        # Allow specific events to use their broader deadline family.
        for event_code, family in WRITTEN_EVENT_FAMILY.items():
            if event_code not in event_items and family in event_items:
                event_items[event_code] = list(
                    event_items[family]
                )
                event_deadlines[event_code] = dict(
                    event_deadlines.get(family, {})
                )

        academic_year_label = "2026-27"

    today = datetime.now(LOCAL_TZ).date()
    rows = []
    grouped_rows = defaultdict(list)
    member_ids = [member.id for member in members]

    pods_by_member = {}
    checklist_by_user_event = defaultdict(dict)
    commitments_by_user = defaultdict(list)

    if member_ids:
        for pod in MentorPod.query.options(
            joinedload(MentorPod.mentor)
        ).filter(
            MentorPod.member_id.in_(member_ids)
        ).all():
            pods_by_member.setdefault(pod.member_id, pod)

        for item in ChecklistItem.query.filter(
            ChecklistItem.user_id.in_(member_ids)
        ).all():
            checklist_by_user_event[
                (item.user_id, item.event)
            ][item.item_name] = bool(item.completed)

        for commitment in Commitment.query.filter(
            Commitment.user_id.in_(member_ids)
        ).all():
            commitments_by_user[
                commitment.user_id
            ].append(commitment)

    for member in members:
        is_competing = member.is_competing is not False
        pod = pods_by_member.get(member.id)
        level = pod.experience_level if pod else 'N'
        event = (pod.event or '').strip() if pod else ''

        if not event or event not in event_items:
            continue

        item_names = event_items.get(event, [])

        if written_view == 'legacy':
            checklist_storage_event = event
        else:
            checklist_storage_event = (
                f"{CURRENT_WRITTEN_STORAGE_PREFIX}{event}"
            )

        imported_completion = checklist_by_user_event.get(
            (member.id, checklist_storage_event),
            {},
        )

        completed = {
            item_name: imported_completion.get(
                item_name,
                False,
            )
            for item_name in item_names
        }

        written = _written_status(
            item_names,
            completed,
            event_deadlines.get(event, {}),
            today=today,
        )

        if not is_competing:
            display_status = 'non_compete'
            display_status_label = 'Non-Compete'
            overdue_items = []
            deadline_safe = True
        else:
            display_status = written['status']
            display_status_label = written['status_label']
            overdue_items = written['overdue_items']
            deadline_safe = written['deadline_safe']

        conference = _conference_summary_for_user(
            member,
            today=today,
            commitments=commitments_by_user.get(
                member.id,
                [],
            ),
        )

        row = {
            'member': member,
            'mentor_name': (
                pod.mentor.username
                if pod and pod.mentor
                else 'Unassigned'
            ),
            'level': level,
            'event': event,
            'checklist_storage_event': checklist_storage_event,
            'is_competing': is_competing,
            'status': display_status,
            'status_label': display_status_label,
            'checklists': {
                event: completed,
            },
            'missing_items': written['missing_items'],
            'overdue_items': overdue_items,
            'deadline_safe': deadline_safe,
            'grades': conference['grades'],
        }

        rows.append(row)
        grouped_rows[event].append(row)

    written_stats = {
        'total_members': len(rows),
        'complete_count': sum(
            row['status'] == 'complete'
            for row in rows
        ),
        'needs_attention_count': sum(
            row['status'] == 'needs_attention'
            for row in rows
        ),
        'overdue_count': sum(
            row['status'] == 'overdue'
            for row in rows
        ),
        'non_compete_count': sum(
            row['status'] == 'non_compete'
            for row in rows
        ),
        'deadline_safe_count': sum(
            row['deadline_safe']
            for row in rows
        ),
    }

    return render_template(
        'checklist.html',
        rows=rows,
        grouped_rows=dict(grouped_rows),
        event_items=event_items,
        event_deadlines=event_deadlines,
        written_stats=written_stats,
        report_date=today,
        written_view=written_view,
        written_academic_year_label=academic_year_label,
        mdp_upload_enabled=is_mdp_upload_enabled(),
        mdp_upload_form=(
            MDPWorkbookUploadForm()
            if is_admin_view() and is_mdp_upload_enabled()
            else None
        ),


    )


scheduler = BackgroundScheduler()

# Set RUN_SCHEDULER=0 to stop a worker running the reminder job. With more
# than one gunicorn worker the job otherwise runs once per worker each
# minute; duplicate emails are already prevented by the unique constraint on
# ReminderLog, but the extra queries and log noise serve no purpose.
_SCHEDULER_ENABLED = os.getenv('RUN_SCHEDULER', '1').strip().lower() not in {
    '0', 'false', 'no', 'off'
}

if _SCHEDULER_ENABLED and not scheduler.running:
    # coalesce: if runs pile up during an outage, do one catch-up, not a burst.
    # misfire_grace_time: drop runs that are already stale rather than firing
    # a backlog of reminders for slots that have since passed.
    scheduler.add_job(
        process_practice_session_reminders, 'interval', minutes=1,
        coalesce=True, max_instances=1, misfire_grace_time=300,
    )
    scheduler.start()
    print("REMINDER SCHEDULER STARTED")

if __name__ == '__main__':
    app.run(debug=True)
