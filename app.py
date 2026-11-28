from dotenv import load_dotenv
load_dotenv()
import os

from flask import Flask, request, jsonify, render_template, url_for as flask_url_for
from flask_wtf.csrf import CSRFProtect, CSRFError
from sqlalchemy import inspect

try:
    from flask_compress import Compress
    compress = Compress()
except ImportError:
    compress = None

csrf = CSRFProtect()

from config import Config
from models import db
from routes import api_bp, auth_bp, pages_bp
from routes.admin import admin_bp
from routes.auth import init_oauth, limiter, is_social_crawler


def create_app(config_class=Config) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.from_object(config_class)

    if not app.debug:
        app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000

    db.init_app(app)
    init_oauth(app)
    csrf.init_app(app)
    if compress is not None:
        compress.init_app(app)

    app.config["RATELIMIT_STORAGE_URI"] = app.config["RATELIMIT_STORAGE_URL"]
    limiter.init_app(app)

    app.register_blueprint(pages_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(admin_bp)

    csrf.exempt(api_bp)
    csrf.exempt("auth.google_callback")
    csrf.exempt("auth.login")
    csrf.exempt("auth.register")
    csrf.exempt("auth.sso_verify")
    csrf.exempt("auth.markkundo_sso")

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        if request.accept_mimetypes.accept_json:
            return jsonify({"error": "CSRF token missing or invalid."}), 400
        return "CSRF token missing or invalid.", 400

    @app.errorhandler(401)
    def unauthorized(e):
        if request.path.startswith("/api/") or request.is_json or (
            request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html
        ):
            return jsonify({"error": "Authentication required."}), 401
        status = 200 if (is_social_crawler() and request.method == "GET") else 401
        return render_template("auth_required.html"), status

    @app.errorhandler(403)
    def forbidden(e):
        if request.accept_mimetypes.accept_json:
            return jsonify({"error": "Access denied."}), 403
        return "Access denied.", 403

    @app.errorhandler(404)
    def not_found(e):
        if request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html:
            return jsonify({"error": "Not found."}), 404
        return render_template("404.html"), 404

    @app.errorhandler(500)
    def internal_server_error(e):
        if request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html:
            return jsonify({"error": "Internal server error."}), 500
        return render_template("500.html"), 500

    @app.after_request
    def add_security_headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:;"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        if request.path.startswith("/static/"):
            if not app.debug:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            if not app.debug:
                response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        return response

    @app.template_filter("format_desktop_name")
    def format_desktop_name_filter(name):
        if not name:
            return ""
        parts = name.split()
        if len(parts) > 1:
            i = len(parts) - 1
            while i >= 0 and len(parts[i]) <= 1:
                i -= 1
            initials_start = i + 1
            if initials_start < len(parts):
                initials = "".join(parts[initials_start:])
                parts = parts[:initials_start] + [initials]
        cleaned_name = " ".join(parts)

        if len(cleaned_name) >= 20:
            if len(parts) > 1:
                first_part = " ".join(parts[:-1])
                last_part = parts[-1]
                from markupsafe import Markup, escape
                return Markup(f'{escape(first_part)}<br class="desktop-only-br"> {escape(last_part)}')
        return cleaned_name

    @app.template_filter("to_ist")
    def to_ist_filter(dt, fmt="%d %b %Y, %I:%M %p"):
        if not dt:
            return ""
        from datetime import datetime, timedelta, timezone
        if isinstance(dt, str):
            try:
                dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
            except Exception:
                return dt
        if hasattr(dt, "tzinfo") and dt.tzinfo is not None:
            ist_tz = timezone(timedelta(hours=5, minutes=30))
            ist_dt = dt.astimezone(ist_tz)
        else:
            ist_dt = dt + timedelta(hours=5, minutes=30)
        return ist_dt.strftime(fmt)

    @app.context_processor
    def inject_platforms():
        return {
            "platforms": {
                "pyqportal": app.config.get("PYQPORTAL_URL", ""),
                "mcq_quiz": app.config.get("MCQ_QUIZ_URL", ""),
                "lab_practice": app.config.get("LAB_PRACTICE_URL", ""),
                "passavam": app.config.get("PASSAVAM_URL", ""),
                "mark_analyser": app.config.get("MARK_ANALYSER_URL", ""),
                "doubtundo": app.config.get("DOUBTUNDO_URL", ""),
            }
        }

    _static_mtime_cache: dict[str, int] = {}

    @app.context_processor
    def override_url_for():
        def versioned_url_for(endpoint, **values):
            if endpoint == "static":
                filename = values.get("filename", None)
                if filename:
                    if not app.debug and filename in _static_mtime_cache:
                        values["v"] = _static_mtime_cache[filename]
                    else:
                        file_path = os.path.join(app.static_folder, filename)
                        if os.path.exists(file_path):
                            mtime = int(os.stat(file_path).st_mtime)
                            _static_mtime_cache[filename] = mtime
                            values["v"] = mtime
            return flask_url_for(endpoint, **values)
        return dict(url_for=versioned_url_for)

    def ensure_schema() -> None:
        inspector = inspect(db.engine)
        tables = inspector.get_table_names()
        if "users" not in tables:
            db.create_all()
        else:
            if "announcement_reads" not in tables:
                try:
                    db.create_all()
                except Exception:
                    pass

            if "feedbacks" not in tables:
                try:
                    db.create_all()
                except Exception:
                    pass

            # Check for newly added columns on existing users table
            user_columns = {c["name"] for c in inspector.get_columns("users")}
            if "is_blocked" not in user_columns:
                try:
                    if db.engine.dialect.name == "sqlite":
                        db.session.execute(db.text("ALTER TABLE users ADD COLUMN is_blocked BOOLEAN NOT NULL DEFAULT 0;"))
                    else:
                        db.session.execute(db.text("ALTER TABLE users ADD COLUMN is_blocked BOOLEAN NOT NULL DEFAULT FALSE;"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            if "blocked_at" not in user_columns:
                try:
                    db.session.execute(db.text("ALTER TABLE users ADD COLUMN blocked_at TIMESTAMP;"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        index_statements = [
            "CREATE INDEX IF NOT EXISTS ix_enrollments_user_semester ON enrollments (user_id, semester);",
            "CREATE INDEX IF NOT EXISTS ix_subjects_sem_elective ON subjects (semester, is_elective, is_active);",
            "CREATE INDEX IF NOT EXISTS ix_subjects_semester ON subjects (semester);",
            "CREATE INDEX IF NOT EXISTS ix_announcements_created_at ON announcements (created_at);",
            "CREATE INDEX IF NOT EXISTS ix_announcement_reads_user_announcement ON announcement_reads (user_id, announcement_id);",
            "CREATE INDEX IF NOT EXISTS ix_users_semester ON users (semester);",
            "CREATE INDEX IF NOT EXISTS ix_users_created_at ON users (created_at);",
            "CREATE INDEX IF NOT EXISTS ix_users_reset_token_hash ON users (reset_token_hash);",
            "CREATE INDEX IF NOT EXISTS ix_users_is_blocked ON users (is_blocked);",
            "CREATE INDEX IF NOT EXISTS ix_feedbacks_user_id ON feedbacks (user_id);",
            "CREATE INDEX IF NOT EXISTS ix_feedbacks_created_at ON feedbacks (created_at);",
        ]
        for stmt in index_statements:
            try:
                db.session.execute(db.text(stmt))
                db.session.commit()
            except Exception:
                db.session.rollback()

        if db.engine.dialect.name == "postgresql":
            for table, pk in [
                ("subjects", "subject_id"),
                ("users", "id"),
                ("enrollments", "id"),
                ("marks", "id"),
                ("announcements", "id"),
                ("announcement_reads", "id"),
                ("feedbacks", "id"),
            ]:
                try:
                    db.session.execute(db.text(
                        f"SELECT setval(pg_get_serial_sequence('{table}', '{pk}'), COALESCE((SELECT MAX({pk}) FROM {table}), 1));"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

    with app.app_context():
        ensure_schema()

    @app.cli.command("init-db")
    def init_db_command():
        db.create_all()
        print("Database tables created.")

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(debug=True, host="0.0.0.0", port=5000)
