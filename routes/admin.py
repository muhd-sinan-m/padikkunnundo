from __future__ import annotations

from collections import defaultdict
from functools import wraps
from typing import Any

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for, current_app
from sqlalchemy import func, case, tuple_
from sqlalchemy.orm import joinedload

from models import Announcement, AnnouncementRead, Enrollment, Feedback, Mark, Subject, User, db
from routes.auth import get_current_user, login_required
from grading import compute_grade_requirements, get_mark_structure


admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if user is None or not getattr(user, "is_admin", False):
            abort(403)
        return f(*args, **kwargs)

    return decorated


def _ensure_post_user() -> User:
    user = get_current_user()
    if user is None:
        abort(403)
    return user


def _mark_components_max(structure: dict[str, float]) -> float:
    # Components allowed in our UI / stored fields
    return float(structure["isa"] + structure["cp"] + structure["lb"] + structure["ld"] + structure["sea1"])


def _compute_subject_averages_bulk(subjects: list[Subject]) -> dict[int, float | None]:
    """
    Compute the class average mark % for ALL subjects in a single SQL query.
    Returns a dict mapping subject_id -> avg_percent (or None if no marks exist).

    Optimization: replaces the old N+1 pattern where _compute_class_average_percent
    fired one Mark query per subject (55+ queries → 1 query).
    """
    if not subjects:
        return {}

    # Single aggregation query: sum each component and count rows, grouped by subject
    rows = (
        db.session.query(
            Mark.subject_id,
            func.count(Mark.id).label("row_count"),
            func.sum(
                func.coalesce(Mark.isa, 0.0)
                + func.coalesce(Mark.cp, 0.0)
                + func.coalesce(Mark.lb, 0.0)
                + func.coalesce(Mark.ld, 0.0)
                + func.coalesce(Mark.sea1, 0.0)
            ).label("total_marks"),
        )
        .group_by(Mark.subject_id)
        .all()
    )

    # Build a lookup: subject_id -> (row_count, total_marks)
    stats: dict[int, tuple[int, float]] = {
        r.subject_id: (int(r.row_count), float(r.total_marks or 0.0))
        for r in rows
    }

    # Build credit → max_total cache so we don't recompute per subject
    _credit_max_cache: dict[float, float] = {}

    result: dict[int, float | None] = {}
    for s in subjects:
        credit = float(s.credit)
        if credit not in _credit_max_cache:
            structure = get_mark_structure(int(credit))
            _credit_max_cache[credit] = _mark_components_max(structure)
        max_total = _credit_max_cache[credit]

        if s.subject_id not in stats:
            result[s.subject_id] = None  # No marks entered yet
            continue

        row_count, total_marks = stats[s.subject_id]
        if row_count == 0 or max_total <= 0:
            result[s.subject_id] = 0.0
        else:
            avg_entered = total_marks / row_count
            result[s.subject_id] = (avg_entered / max_total) * 100.0

    return result


@admin_bp.route("")
@login_required
@admin_required
def admin_dashboard():
    current_user = get_current_user()

    # ── Query 1: total user count ─────────────────────────────────────────────
    total_users = User.query.count()

    # ── Query 2: users per semester (aggregated in SQL) ───────────────────────
    users_per_semester = (
        db.session.query(User.semester, db.func.count(User.id))
        .filter(User.semester.isnot(None))
        .group_by(User.semester)
        .order_by(User.semester.asc())
        .all()
    )
    users_per_semester_dict = {int(sem): int(cnt) for sem, cnt in users_per_semester}

    # ── Query 3: marks entered stats — fully aggregated in SQL ────────────────
    # Replaces: Mark.query.all() full scan + Python-side loop (was O(N) rows in memory)
    marks_stats = db.session.query(
        func.count(Mark.id).label("total"),
        func.sum(
            case(
                (
                    (
                        Mark.isa.isnot(None)
                        | Mark.cp.isnot(None)
                        | Mark.lb.isnot(None)
                        | Mark.ld.isnot(None)
                        | Mark.sea1.isnot(None)
                    ),
                    1,
                ),
                else_=0,
            )
        ).label("entered"),
    ).one()

    total_mark_rows = int(marks_stats.total or 0)
    marks_entered_rows = int(marks_stats.entered or 0)
    marks_entered_pct = (marks_entered_rows / total_mark_rows * 100.0) if total_mark_rows else 0.0

    # ── Query 4: subject averages — single GROUP BY (was N+1: 1 query per subject)
    subjects = Subject.query.order_by(Subject.semester.asc(), Subject.subject_name.asc()).all()
    subject_avg_map = _compute_subject_averages_bulk(subjects)

    subject_avg = []
    for s in subjects:
        avg_pct = subject_avg_map.get(s.subject_id)
        avg_pct_val = avg_pct if avg_pct is not None else 0.0
        low = avg_pct is not None and avg_pct < 50.0
        subject_avg.append(
            {
                "subject_id": s.subject_id,
                "subject_name": s.subject_name,
                "semester": s.semester,
                "avg_percent": avg_pct_val,
                "is_low_performing": low,
            }
        )

    low_performing_subjects = [x for x in subject_avg if x["is_low_performing"]]

    return render_template(
        "admin.html",
        section="dashboard",
        stats={
            "total_users": total_users,
            "users_per_semester": users_per_semester_dict,
            "marks_entered_pct": marks_entered_pct,
        },
        marks_overview={
            "total_marks_rows": total_mark_rows,
            "marks_entered_rows": marks_entered_rows,
        },
        current_user=current_user,
    )


def _get_elective_names_bulk(users: list[User]) -> dict[int, str]:
    """
    Batch-load elective names for a list of users in a single query.
    Returns a dict mapping user_id -> comma-separated elective name string.

    Optimization: replaces the old per-user _get_user_elective_names() N+1 pattern
    (was 1 Enrollment JOIN query per user → now 1 query total for all users).
    """
    if not users:
        return {}

    user_ids = [u.id for u in users]

    # Single query: fetch all elective enrollments for all users at once
    enrs = (
        Enrollment.query
        .filter(Enrollment.user_id.in_(user_ids))
        .join(Subject)
        .filter(Subject.is_elective == True)
        .options(joinedload(Enrollment.subject))
        .all()
    )

    # Group subject names by user_id in Python (O(E) where E = elective enrollments)
    elective_map: dict[int, list[str]] = defaultdict(list)
    for enr in enrs:
        elective_map[enr.user_id].append(enr.subject.subject_name)

    # Build result — users with no electives get "—"
    return {
        u.id: (", ".join(elective_map[u.id]) if elective_map[u.id] else "—")
        for u in users
    }


@admin_bp.route("/users")
@login_required
@admin_required
def admin_users_list():
    q = (request.args.get("q") or "").strip().lower()
    status_filter = (request.args.get("status") or "all").strip().lower()
    query = User.query

    if q:
        query = query.filter(
            (User.name.ilike(f"%{q}%")) | (User.email.ilike(f"%{q}%"))
        )

    if status_filter == "blocked":
        query = query.filter(User.is_blocked == True)
    elif status_filter == "active":
        query = query.filter(User.is_blocked == False)

    users = query.order_by(User.created_at.desc()).all()

    # Batch-load all elective names in a single query instead of N+1
    elective_names = _get_elective_names_bulk(users)

    def login_method(u: User) -> str:
        # Heuristic: local accounts have password_hash; OAuth users generally have no password_hash.
        return "local" if u.password_hash else "google"

    current_user = get_current_user()

    return render_template(
        "admin.html",
        section="users",
        status_filter=status_filter,
        current_user=current_user,
        users=[
            {
                "id": u.id,
                "name": u.name,
                "email": u.email,
                "semester": u.semester,
                "elective": elective_names.get(u.id, "—"),
                "login_method": login_method(u),
                "created_at": u.created_at,
                "is_blocked": bool(u.is_blocked),
                "is_admin": bool(u.is_admin),
            }
            for u in users
        ],
    )


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def admin_user_edit(user_id: int):
    user = db.session.get(User, user_id)
    if not user:
        abort(404)

    if request.method == "POST":
        data = request.form
        user.name = (data.get("name") or "").strip()
        user.email = (data.get("email") or "").strip().lower()
        sem = data.get("semester")
        user.semester = int(sem) if sem else None
        user.is_onboarded = True

        # “elective” is not represented in current schema. We interpret “elective” as elective_group
        # stored in Enrollment/Subject; for now, keep field as no-op.
        # (Admin UI will still allow editing; it won’t persist without schema support.)
        db.session.commit()
        flash("User updated.", "success")
        return redirect(url_for("admin.admin_users_list"))

    return render_template(
        "admin.html",
        section="user_edit",
        user=user,
    )


@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_user_delete(user_id: int):
    user = db.session.get(User, user_id)
    if not user:
        abort(404)

    # Hard delete user + enrollments + marks + announcement reads.
    # (No cascade configured in models, so do manual deletes.)
    Mark.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    Enrollment.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    AnnouncementRead.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    Feedback.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    db.session.delete(user)
    db.session.commit()

    flash("User deleted.", "success")
    return redirect(url_for("admin.admin_users_list"))


@admin_bp.route("/users/<int:user_id>/block", methods=["POST"])
@login_required
@admin_required
def admin_user_block(user_id: int):
    current_user = get_current_user()
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    if current_user and user.id == current_user.id:
        flash("You cannot block your own account.", "error")
        return redirect(url_for("admin.admin_users_list"))
    if user.is_admin:
        flash("Cannot block an administrator account.", "error")
        return redirect(url_for("admin.admin_users_list"))

    from datetime import datetime
    user.is_blocked = True
    user.blocked_at = datetime.utcnow()
    db.session.commit()

    flash(f"User {user.name} has been blocked.", "success")
    return redirect(url_for("admin.admin_users_list"))


@admin_bp.route("/users/<int:user_id>/unblock", methods=["POST"])
@login_required
@admin_required
def admin_user_unblock(user_id: int):
    user = db.session.get(User, user_id)
    if not user:
        abort(404)

    user.is_blocked = False
    user.blocked_at = None
    db.session.commit()

    flash(f"User {user.name} has been unblocked.", "success")
    return redirect(url_for("admin.admin_users_list"))


@admin_bp.route("/subjects")
@login_required
@admin_required
def admin_subjects_list():
    sem_filter = (request.args.get("sem") or "all").strip().lower()
    q = (request.args.get("q") or "").strip().lower()
    type_filter = (request.args.get("type") or "all").strip().lower()

    query = Subject.query

    if q:
        query = query.filter(Subject.subject_name.ilike(f"%{q}%"))

    if sem_filter != "all" and sem_filter.isdigit():
        query = query.filter(Subject.semester == int(sem_filter))

    if type_filter == "elective":
        query = query.filter(Subject.is_elective == True)
    elif type_filter == "core":
        query = query.filter(Subject.is_elective == False)

    subjects = query.order_by(Subject.semester.asc(), Subject.subject_name.asc()).all()
    grouped: dict[int, list[Subject]] = {}
    for s in subjects:
        grouped.setdefault(s.semester, []).append(s)

    # Compute overall subject counts for tabs
    all_subjects = Subject.query.all()
    sem_counts: dict[int, int] = defaultdict(int)
    total_count = len(all_subjects)
    elective_count = 0
    core_count = 0
    for s in all_subjects:
        sem_counts[s.semester] += 1
        if s.is_elective:
            elective_count += 1
        else:
            core_count += 1

    return render_template(
        "admin.html",
        section="subjects",
        sem_filter=sem_filter,
        type_filter=type_filter,
        sem_counts=sem_counts,
        stats_subjects={
            "total": total_count,
            "core": core_count,
            "elective": elective_count,
        },
        subjects_grouped={
            sem: [s for s in subs]
            for sem, subs in sorted(grouped.items(), key=lambda x: x[0])
        },
    )


@admin_bp.route("/subjects/add", methods=["GET", "POST"])
@login_required
@admin_required
def admin_subject_add():
    if request.method == "POST":
        data = request.form
        subject_name = (data.get("name") or "").strip()

        if not subject_name:
            flash("Subject name is required.", "error")
            return redirect(url_for("admin.admin_subject_add"))

        semester = int(data.get("semester"))
        credits = float(data.get("credits"))

        is_elective = data.get("is_elective") == "on"
        elective_group = (data.get("elective_group") or "").strip() or None
        if not is_elective:
            elective_group = None

        if db.engine.dialect.name == "postgresql":
            try:
                db.session.execute(db.text(
                    "SELECT setval(pg_get_serial_sequence('subjects', 'subject_id'), COALESCE((SELECT MAX(subject_id) FROM subjects), 1));"
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()

        subject = Subject(
            subject_name=subject_name,
            semester=semester,
            credit=credits,
            is_elective=is_elective,
            is_active=True,
            elective_group=elective_group,
        )

        try:
            db.session.add(subject)
            db.session.commit()
            flash("Subject added.", "success")
        except Exception as e:
            db.session.rollback()
            current_app.logger.error("Failed to add subject: %s", e)
            flash("Failed to add subject due to a database error. Sequence resynced — please try submitting again.", "error")

        return redirect(url_for("admin.admin_subjects_list"))


    return render_template(
        "admin.html",
        section="subject_add",
    )


@admin_bp.route("/subjects/<int:subject_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def admin_subject_edit(subject_id: int):
    subject = db.session.get(Subject, subject_id)
    if not subject:
        abort(404)

    if request.method == "POST":
        data = request.form
        subject.subject_name = (data.get("name") or "").strip()
        subject.semester = int(data.get("semester"))
        subject.credit = float(data.get("credits"))
        subject.is_active = data.get("is_active") == "on"
        subject.is_elective = data.get("is_elective") == "on"
        elective_group = (data.get("elective_group") or "").strip() or None
        subject.elective_group = elective_group if subject.is_elective else None

        db.session.commit()

        flash("Subject updated.", "success")
        return redirect(url_for("admin.admin_subjects_list"))

    return render_template(
        "admin.html",
        section="subject_edit",
        subject=subject,
    )


@admin_bp.route("/subjects/<int:subject_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_subject_delete(subject_id: int):
    subject = db.session.get(Subject, subject_id)
    if not subject:
        abort(404)

    subj_name = subject.subject_name
    Mark.query.filter_by(subject_id=subject_id).delete(synchronize_session=False)
    Enrollment.query.filter_by(subject_id=subject_id).delete(synchronize_session=False)
    db.session.delete(subject)
    db.session.commit()

    flash(f"Subject '{subj_name}' deleted.", "success")
    return redirect(url_for("admin.admin_subjects_list"))


@admin_bp.route("/announcements")
@login_required
@admin_required
def admin_announcements_list():
    announcements = (
        Announcement.query.order_by(Announcement.created_at.desc()).all()
    )
    return render_template(
        "admin.html",
        section="announcements",
        announcements=announcements,
    )


@admin_bp.route("/announcements/add", methods=["POST"])
@login_required
@admin_required
def admin_announcement_add():
    data = request.form
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()

    if not title or not body:
        flash("Title and body are required.", "error")
        return redirect(url_for("admin.admin_announcements_list"))

    user = _ensure_post_user()

    ann = Announcement(
        title=title,
        body=body,
        created_by=user.id,
    )
    db.session.add(ann)
    db.session.commit()

    flash("Announcement added.", "success")
    return redirect(url_for("admin.admin_announcements_list"))


@admin_bp.route("/announcements/<int:id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_announcement_delete(id: int):
    ann = db.session.get(Announcement, id)
    if not ann:
        abort(404)

    AnnouncementRead.query.filter_by(announcement_id=id).delete(synchronize_session=False)
    db.session.delete(ann)
    db.session.commit()

    flash("Announcement deleted.", "success")
    return redirect(url_for("admin.admin_announcements_list"))


@admin_bp.route("/feedback")
@login_required
@admin_required
def admin_feedback_list():
    user = get_current_user()
    feedbacks = (
        Feedback.query.options(joinedload(Feedback.user))
        .order_by(Feedback.created_at.desc())
        .all()
    )
    total_count = len(feedbacks)
    avg_rating = round(sum(f.rating for f in feedbacks) / total_count, 1) if total_count > 0 else 0.0

    rating_counts = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}
    for f in feedbacks:
        if f.rating in rating_counts:
            rating_counts[f.rating] += 1

    return render_template(
        "admin.html",
        section="feedback",
        user=user,
        feedbacks=feedbacks,
        total_count=total_count,
        avg_rating=avg_rating,
        rating_counts=rating_counts,
    )


@admin_bp.route("/feedback/<int:feedback_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_feedback_delete(feedback_id: int):
    fb = db.session.get(Feedback, feedback_id)
    if fb:
        db.session.delete(fb)
        db.session.commit()
        flash("Feedback entry removed successfully.", "success")
    else:
        flash("Feedback not found.", "error")
    return redirect(url_for("admin.admin_feedback_list"))


@admin_bp.route("/users/<int:user_id>/electives", methods=["GET", "POST"])
@login_required
@admin_required
def admin_user_electives(user_id: int):
    """
    GET  — View current elective(s) for the student and, for Sem 3+, show a change form.
    POST — Swap the student's elective enrollment(s). Old marks are deleted; new blank marks created.
    """
    user = db.session.get(User, user_id)
    if not user:
        abort(404)

    sem = int(user.semester) if user.semester else None

    # Determine elective group and type label
    if sem in (1, 2):
        elective_group = "lang_1_2"
        group_label = "Language Elective (Sem 1–2)"
        can_change = True
    elif sem in (3, 4):
        elective_group = "spec_3_4"
        group_label = "Specialisation Elective (Sem 3–4)"
        can_change = True
    elif sem in (5, 6):
        elective_group = "pe_5"
        group_label = f"Professional Elective (Sem {sem})"
        can_change = True
    else:
        elective_group = None
        group_label = "No elective"
        can_change = False

    # All available subjects in this elective group (across the relevant semester)
    available_subjects: list[Subject] = []
    if elective_group:
        if sem in (5, 6):
            available_subjects = (
                Subject.query
                .filter(Subject.is_elective == True, Subject.elective_group.like("pe_%"), Subject.is_active == True)
                .filter(Subject.semester == sem)
                .order_by(Subject.subject_name.asc())
                .all()
            )
        else:
            available_subjects = (
                Subject.query
                .filter_by(is_elective=True, elective_group=elective_group, is_active=True)
                .order_by(Subject.subject_name.asc())
                .all()
            )

    # Current elective enrollments for this student — joinedload avoids lazy N+1
    current_elective_enrollments: list[Enrollment] = []
    if elective_group and sem:
        current_elective_enrollments = (
            Enrollment.query
            .filter_by(user_id=user.id, semester=sem)
            .join(Subject)
            .filter(Subject.is_elective == True, Subject.elective_group.like("pe_%") if sem in (5, 6) else Subject.elective_group == elective_group)
            .options(joinedload(Enrollment.subject))
            .all()
        )

    if request.method == "POST":
        if not can_change:
            flash("Elective changes are only allowed for Semester 3 and above.", "error")
            return redirect(url_for("admin.admin_user_electives", user_id=user_id))

        if sem in (5, 6):
            # Sem 5 expects 3 electives; Sem 6 expects 2 electives
            required_count = 2 if sem == 6 else 3
            new_ids_raw = request.form.getlist("elective_subject_ids")
            try:
                new_ids = [int(x) for x in new_ids_raw]
            except (ValueError, TypeError):
                flash("Invalid elective selection.", "error")
                return redirect(url_for("admin.admin_user_electives", user_id=user_id))

            if len(new_ids) != required_count:
                flash(f"Please select exactly {required_count} professional electives.", "error")
                return redirect(url_for("admin.admin_user_electives", user_id=user_id))

            # Verify all IDs are valid professional elective subjects
            valid_subjects = Subject.query.filter(
                Subject.subject_id.in_(new_ids),
                Subject.elective_group.like("pe_%"),
                Subject.is_elective == True,
            ).all()
            if len(valid_subjects) != required_count:
                flash("One or more selected subjects are invalid.", "error")
                return redirect(url_for("admin.admin_user_electives", user_id=user_id))

            # Remove old professional elective enrollments + marks
            old_enrs = (
                Enrollment.query
                .filter_by(user_id=user.id, semester=sem)
                .join(Subject)
                .filter(Subject.is_elective == True, Subject.elective_group.like("pe_%"))
                .all()
            )
            for enr in old_enrs:
                Mark.query.filter_by(user_id=user.id, subject_id=enr.subject_id).delete(synchronize_session=False)
                db.session.delete(enr)

            # Add new enrollments + blank marks
            for subj in valid_subjects:
                db.session.add(Enrollment(user_id=user.id, subject_id=subj.subject_id, semester=sem))
                db.session.add(Mark(user_id=user.id, subject_id=subj.subject_id))

        else:
            # Sem 3/4: single specialisation elective
            new_id_raw = request.form.get("elective_subject_id")
            try:
                new_id = int(new_id_raw)
            except (ValueError, TypeError):
                flash("Invalid elective selection.", "error")
                return redirect(url_for("admin.admin_user_electives", user_id=user_id))

            new_subject = Subject.query.filter_by(
                subject_id=new_id,
                elective_group=elective_group,
                is_elective=True,
            ).first()
            if not new_subject:
                flash("Selected subject is not a valid elective for this group.", "error")
                return redirect(url_for("admin.admin_user_electives", user_id=user_id))

            # Remove old elective enrollments + marks for this group (across Sem 3 & 4)
            old_enrs = (
                Enrollment.query
                .filter_by(user_id=user.id)
                .join(Subject)
                .filter(Subject.is_elective == True, Subject.elective_group == elective_group)
                .all()
            )
            for enr in old_enrs:
                Mark.query.filter_by(user_id=user.id, subject_id=enr.subject_id).delete(synchronize_session=False)
                db.session.delete(enr)

            # Add new enrollment + blank mark.
            # Re-enroll across both semesters that share this elective group.
            enroll_sems = (1, 2) if elective_group == "lang_1_2" else (3, 4)
            for enroll_sem in enroll_sems:
                db.session.add(Enrollment(user_id=user.id, subject_id=new_subject.subject_id, semester=enroll_sem))
            db.session.add(Mark(user_id=user.id, subject_id=new_subject.subject_id))

        db.session.commit()
        flash(f"Elective updated successfully for {user.name}.", "success")
        return redirect(url_for("admin.admin_user_electives", user_id=user_id))

    return render_template(
        "admin.html",
        section="electives",
        user=user,
        sem=sem,
        elective_group=elective_group,
        group_label=group_label,
        can_change=can_change,
        available_subjects=available_subjects,
        current_elective_enrollments=current_elective_enrollments,
    )


def _do_rollover_bulk(users: list[User]) -> int:
    """
    Bulk smart rollover for a list of students in O(1) SQL round-trips.

    Replaces the per-student ORM loop (which triggered N+1 queries and
    SQLAlchemy _autoflush() on every .delete(), causing 30s+ Gunicorn
    worker timeouts on Render) with ~8 batched SQL statements.
    """
    eligible = [u for u in users if u.semester is not None and int(u.semester) < 6]
    if not eligible:
        return 0

    eligible_ids = [u.id for u in eligible]

    carry_group: dict[int, str] = {
        1: "lang_1_2",
    }
    drop_group: dict[int, str] = {
        2: "lang_1_2",
        3: "spec_3_4",
        4: "spec_3_4",
        5: "pe_5",
    }

    # 1. Load all subjects once (~60 rows)
    all_subjects = Subject.query.all()
    subject_by_id: dict[int, Subject] = {s.subject_id: s for s in all_subjects}
    core_by_sem: dict[int, list[Subject]] = defaultdict(list)
    electives_by_sem_group: dict[tuple[int, str], list[Subject]] = defaultdict(list)
    for s in all_subjects:
        if not s.is_active:
            continue
        if not s.is_elective:
            core_by_sem[s.semester].append(s)
        elif s.elective_group:
            electives_by_sem_group[(s.semester, s.elective_group)].append(s)

    # 2. Batch-load all existing enrollments & marks for eligible students
    existing_enr_rows = (
        db.session.query(Enrollment.id, Enrollment.user_id, Enrollment.subject_id)
        .filter(Enrollment.user_id.in_(eligible_ids))
        .all()
    )
    existing_by_user: dict[int, set[int]] = defaultdict(set)
    enr_rows_by_user: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for enr_id, uid, sid in existing_enr_rows:
        existing_by_user[uid].add(sid)
        enr_rows_by_user[uid].append((enr_id, sid))

    existing_marks: set[tuple[int, int]] = {
        (row[0], row[1])
        for row in db.session.query(Mark.user_id, Mark.subject_id)
        .filter(Mark.user_id.in_(eligible_ids))
        .all()
    }

    # 3. Compute all inserts, deletes, and user updates in memory (zero SQL inside loop)
    enr_ids_to_delete: list[int] = []
    mark_pairs_to_delete: list[tuple[int, int]] = []
    new_enrollments: list[dict[str, Any]] = []
    new_marks: list[dict[str, Any]] = []

    for u in eligible:
        old_sem = int(u.semester)
        new_sem = old_sem + 1

        user_set = existing_by_user[u.id]
        u_enrs = enr_rows_by_user[u.id]

        for subj in core_by_sem.get(new_sem, []):
            if subj.subject_id not in user_set:
                new_enrollments.append({
                    "user_id": u.id,
                    "subject_id": subj.subject_id,
                    "semester": new_sem,
                })
                user_set.add(subj.subject_id)
                if (u.id, subj.subject_id) not in existing_marks:
                    new_marks.append({"user_id": u.id, "subject_id": subj.subject_id})
                    existing_marks.add((u.id, subj.subject_id))

        if old_sem in drop_group:
            group = drop_group[old_sem]
            for enr_id, sid in u_enrs:
                subj = subject_by_id.get(sid)
                if subj and subj.is_elective and subj.elective_group == group:
                    enr_ids_to_delete.append(enr_id)
                    mark_pairs_to_delete.append((u.id, sid))

        elif old_sem in carry_group:
            group = carry_group[old_sem]
            sem_new_subjs = electives_by_sem_group.get((new_sem, group), [])
            for enr_id, sid in u_enrs:
                old_subj = subject_by_id.get(sid)
                if not old_subj or not old_subj.is_elective or old_subj.elective_group != group:
                    continue

                target_subj_id = sid
                base_name = old_subj.subject_name.replace("1", "").strip().lower()
                for s in sem_new_subjs:
                    s_base = s.subject_name.replace("2", "").strip().lower()
                    if s_base == base_name or s.subject_name.lower().startswith(base_name):
                        target_subj_id = s.subject_id
                        break

                if target_subj_id not in user_set:
                    new_enrollments.append({
                        "user_id": u.id,
                        "subject_id": target_subj_id,
                        "semester": new_sem,
                    })
                    user_set.add(target_subj_id)
                    if (u.id, target_subj_id) not in existing_marks:
                        new_marks.append({"user_id": u.id, "subject_id": target_subj_id})
                        existing_marks.add((u.id, target_subj_id))

    # 4. Execute chunked bulk deletes, inserts & user updates (no_autoflush prevents premature ORM flushes)
    chunk_size = 400
    with db.session.no_autoflush:
        for i in range(0, len(mark_pairs_to_delete), chunk_size):
            chunk = mark_pairs_to_delete[i:i + chunk_size]
            Mark.query.filter(
                tuple_(Mark.user_id, Mark.subject_id).in_(chunk)
            ).delete(synchronize_session=False)

        for i in range(0, len(enr_ids_to_delete), chunk_size):
            chunk = enr_ids_to_delete[i:i + chunk_size]
            Enrollment.query.filter(
                Enrollment.id.in_(chunk)
            ).delete(synchronize_session=False)

        for i in range(0, len(eligible_ids), chunk_size):
            id_chunk = eligible_ids[i:i + chunk_size]
            User.query.filter(User.id.in_(id_chunk)).update(
                {
                    User.semester: User.semester + 1,
                    User.is_onboarded: False,
                },
                synchronize_session=False,
            )

    if new_enrollments:
        db.session.bulk_insert_mappings(Enrollment, new_enrollments)
    if new_marks:
        db.session.bulk_insert_mappings(Mark, new_marks)

    # Expire in-memory User instances so any post-call reads reflect the bulk UPDATE
    for u in eligible:
        db.session.expire(u)

    return len(eligible)


def _do_rollover_user(user: User, core_subjects_cache: dict[int, list[Subject]] | None = None) -> None:
    """Smart rollover for one student (delegates to bulk implementation)."""
    _do_rollover_bulk([user])



# ── Rollover routes ───────────────────────────────────────────────────────────

@admin_bp.route("/rollover")
@login_required
@admin_required
def admin_rollover():
    users_per_semester = (
        db.session.query(User.semester, db.func.count(User.id))
        .group_by(User.semester)
        .order_by(User.semester.asc())
        .all()
    )
    users_per_semester_dict = {
        int(sem): int(cnt)
        for sem, cnt in users_per_semester
        if sem is not None
    }
    eligible_students = (
        User.query
        .filter(User.semester.isnot(None), User.semester < 6)
        .order_by(User.name.asc())
        .all()
    )
    return render_template(
        "admin.html",
        section="rollover",
        users_per_semester=users_per_semester_dict,
        eligible_students=eligible_students,
    )



@admin_bp.route("/rollover/students")
@login_required
@admin_required
def admin_rollover_students():
    """JSON — list of all students with semester info for the rollover modal."""
    users = (
        User.query
        .filter(User.semester.isnot(None))
        .order_by(User.semester.asc(), User.name.asc())
        .all()
    )
    return jsonify([
        {
            "id": u.id,
            "name": u.name,
            "email": u.email or "",
            "semester": u.semester,
            "rolled_to": u.semester + 1 if u.semester < 6 else 6,
            "at_max": u.semester >= 6,
        }
        for u in users
    ])


@admin_bp.route("/rollover/confirm", methods=["POST"])
@login_required
@admin_required
def admin_rollover_confirm():
    """
    Roll over selected students.
    Accepts user_ids[] (list of int) from the modal form.
    If user_ids is empty, rolls over ALL eligible students.
    """
    raw_ids = request.form.getlist("user_ids")
    if raw_ids:
        try:
            user_ids = [int(x) for x in raw_ids if x]
        except ValueError:
            flash("Invalid user IDs.", "error")
            return redirect(url_for("admin.admin_rollover"))
        users = User.query.filter(
            User.id.in_(user_ids),
            User.semester.isnot(None),
            User.semester < 6,
        ).all()
    else:
        users = User.query.filter(
            User.semester.isnot(None),
            User.semester < 6,
        ).all()

    count = _do_rollover_bulk(users)

    db.session.commit()
    flash(f"Rollover completed for {count} student(s).", "success")
    return redirect(url_for("admin.admin_dashboard"))


@admin_bp.route("/users/<int:user_id>/rollover", methods=["POST"])
@login_required
@admin_required
def admin_user_rollover(user_id: int):
    """Roll over a single student immediately."""
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    if user.semester is None or int(user.semester) >= 6:
        flash(
            f"{user.name} is already at Semester 6 or has no semester set.",
            "error",
        )
        return redirect(url_for("admin.admin_users_list"))

    old_sem = int(user.semester)
    _do_rollover_user(user)
    db.session.commit()
    flash(
        f"Rolled over {user.name} from Semester {old_sem} to Semester {user.semester}.",
        "success",
    )
    return redirect(url_for("admin.admin_users_list"))
