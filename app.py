from flask import Flask, request, send_file, send_from_directory, render_template, redirect, url_for, jsonify, make_response, session
from flask_wtf.csrf import CSRFProtect, generate_csrf
from werkzeug.exceptions import HTTPException, BadRequest
import secrets
import os
import sys
import tempfile
import zipfile
from datetime import timedelta
from email.utils import formatdate

from utils.utils import (
    get_files_grouped_by_date, format_date_header, save_uploaded_file,
    start_background_deletion, get_deletion_status, is_deletion_in_progress,
    ALLOWED_EXTENSIONS, is_allowed_file, get_upload_path, format_bytes,
    get_files_version
)
from utils.auth import (
    USERNAME_ENV, PASSWORD_HASH_ENV, API_TOKEN_HASH_ENV, LoginThrottle,
    load_credentials, credentials_fingerprint, verify_credentials, safe_next_url,
    load_api_token_hash, verify_api_token,
    read_api_token_file, create_api_token, delete_api_token_file
)

CREDENTIALS = load_credentials()
if CREDENTIALS is None:
    sys.exit(
        f"Login is not configured: set {USERNAME_ENV} and {PASSWORD_HASH_ENV}.\n"
        "Generate the hash with: python -m utils.auth"
    )

# When FILESERVER_API_TOKEN_HASH is set it is the only valid token and the web UI cannot change it.
API_TOKEN_HASH = load_api_token_hash()
# Otherwise the hash of the token generated in the web UI is kept here (outside uploads/ and static/).
API_TOKEN_FILE = './api_token.sha256'

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
if not app.secret_key:
    app.secret_key = secrets.token_hex(32)
    app.logger.warning("FLASK_SECRET_KEY is not set: everyone is logged out whenever the server restarts.")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Set FILESERVER_SECURE_COOKIES=1 when the site is served over HTTPS.
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FILESERVER_SECURE_COOKIES") == "1"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)

login_throttle = LoginThrottle()

UPLOAD_FOLDER = './uploads'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def wants_json() -> bool:
    """True for requests from script.js or API clients, which expect JSON instead of HTML error pages."""
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.endpoint == 'api_upload'


def _validate_uploads(files):
    invalid = [file.filename for file in files if get_upload_path(UPLOAD_FOLDER, file.filename) is None]
    if invalid:
        raise BadRequest("Invalid file name: " + ", ".join(invalid))

    rejected = [file.filename for file in files if not is_allowed_file(file.filename)]
    if rejected:
        raise BadRequest(
            "Only photos, videos and documents can be uploaded. Not allowed: "
            + ", ".join(rejected)
            + "\n\nAllowed types: " + ", ".join(ALLOWED_EXTENSIONS)
        )


def _save_uploads(files):
    failed = []
    for file in files:
        try:
            save_uploaded_file(UPLOAD_FOLDER, file)
        except OSError as error:
            app.logger.exception("Failed to save %s", file.filename)
            failed.append(f"{file.filename}: {error.strerror or error}")
    return failed


def _upload_json_response(files, failed):
    if not failed:
        return jsonify({"success": True})

    saved_count = len(files) - len(failed)
    message = f"Could not save {len(failed)} of {len(files)} file(s)"
    if saved_count:
        message += f" ({saved_count} saved)"
    message += ".\n" + "\n".join(failed)
    return jsonify({"success": False, "error": message}), 500


def _handle_upload():
    files = [file for file in request.files.getlist('file') if file and file.filename]
    if not files:
        if wants_json():
            return jsonify({"success": False, "error": "No file was selected."}), 400
        return redirect(url_for('upload'))

    _validate_uploads(files)
    failed = _save_uploads(files)
    if wants_json():
        return _upload_json_response(files, failed)
    return redirect(url_for('upload'))


# Endpoints that keep working while a bulk deletion runs: clients need them to follow progress (or to log in).
BUSY_EXEMPT_ENDPOINTS = {"static", "deletion_status", "get_csrf_token", "login", "logout"}
BUSY_RETRY_AFTER_SECONDS = 2

# Endpoints reachable without logging in. static/ only holds the app's own CSS, JS and icons.
PUBLIC_ENDPOINTS = {"static", "login"}


def is_logged_in() -> bool:
    return session.get("auth") == credentials_fingerprint(CREDENTIALS[1])


def current_api_token_hash():
    return API_TOKEN_HASH or read_api_token_file(API_TOKEN_FILE)


# Registered before reject_while_deleting so logged-out visitors can't watch deletion progress either.
@app.before_request
def require_login():
    # The API upload accepts only the token, never the session cookie, because it skips the CSRF check.
    if request.endpoint == "api_upload":
        if verify_api_token(current_api_token_hash(), request.headers.get("Authorization", "")):
            return None
        app.logger.warning("Rejected API upload from %s", request.remote_addr)
        response = jsonify({"success": False, "error": "Missing or invalid API token."})
        response.headers["WWW-Authenticate"] = "Bearer"
        return response, 401
    if request.endpoint in PUBLIC_ENDPOINTS or is_logged_in():
        return None
    if wants_json() or request.path.startswith("/api/") or request.method != "GET":
        return jsonify({"success": False, "login_required": True, "error": "Please log in again."}), 401
    return redirect(url_for("login", next=request.full_path.rstrip("?")))


# Initialised after require_login so a logged-out request gets 401, not a missing-CSRF-token error.
csrf = CSRFProtect(app)


@app.before_request
def reject_while_deleting():
    """Answer 503 Service Unavailable (with Retry-After) while files are being deleted in bulk."""
    if not is_deletion_in_progress() or request.endpoint in BUSY_EXEMPT_ENDPOINTS:
        return None

    message = "The server is busy deleting files. Please try again shortly."
    if wants_json() or request.path.startswith("/api/") or request.method != "GET":
        response = jsonify({"success": False, "busy": True, "error": message})
    else:
        # Browsers opening the site get a loading page that reloads itself once deletion is done.
        response = make_response(render_template("busy.html", message=message))
    response.status_code = 503
    response.headers["Retry-After"] = str(BUSY_RETRY_AFTER_SECONDS)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    """Return JSON errors (e.g. expired CSRF token, upload too large) to fetch() callers."""
    if wants_json():
        return jsonify({"success": False, "error": error.description}), error.code
    return error


@app.errorhandler(Exception)
def handle_unexpected_exception(error):
    app.logger.exception("Unhandled error")
    if wants_json():
        return jsonify({"success": False, "error": f"Internal server error: {error}"}), 500
    return "Internal server error", 500


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = safe_next_url(request.values.get("next"), url_for("upload"))
    if request.method == "GET" and is_logged_in():
        return redirect(next_url)

    error = None
    status = 200
    if request.method == "POST":
        address = request.remote_addr or "unknown"
        retry_after = login_throttle.retry_after(address)
        if retry_after:
            error = f"Too many failed attempts. Try again in {(retry_after + 59) // 60} minute(s)."
            status = 429
        elif verify_credentials(CREDENTIALS, request.form.get("username", ""), request.form.get("password", "")):
            login_throttle.reset(address)
            session.clear()  # Fresh session (and CSRF token) for the logged-in user.
            session.permanent = True
            session["auth"] = credentials_fingerprint(CREDENTIALS[1])
            return redirect(next_url)
        else:
            login_throttle.record_failure(address)
            app.logger.warning("Failed login attempt from %s", address)
            error = "Invalid username or password."
            status = 401

    response = make_response(render_template("login.html", error=error, next_url=next_url), status)
    response.headers["Cache-Control"] = "no-store"
    if status == 429:
        response.headers["Retry-After"] = str(retry_after)
    return response


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET", "POST"])
def upload():
    if request.method == "POST":
        return _handle_upload()

    # Read before listing: a change in between then causes one more refresh instead of being missed.
    files_version = get_files_version(UPLOAD_FOLDER)
    grouped_files = get_files_grouped_by_date(UPLOAD_FOLDER)
    file_count = sum(len(files) for files in grouped_files.values())
    total_size = format_bytes(sum(file['size'] for files in grouped_files.values() for file in files))

    accept = ",".join(ALLOWED_EXTENSIONS)

    if request.args.get('partial'):
        return render_template("index.html", grouped_files=grouped_files, file_count=file_count, total_size=total_size,
                             format_date_header=format_date_header, files_version=files_version, partial=True)

    return render_template("index.html", grouped_files=grouped_files, file_count=file_count, total_size=total_size,
                         format_date_header=format_date_header, files_version=files_version, accept=accept)


@app.route("/api/upload", methods=["POST"])
@csrf.exempt
def api_upload():
    """Upload for scripts: multipart field "file", authenticated by require_login with the API token."""
    return _handle_upload()


def _api_token_response(**data):
    response = jsonify({"success": True, **data})
    response.headers["Cache-Control"] = "no-store"
    return response


def _env_token_conflict():
    message = f"The API token is set by {API_TOKEN_HASH_ENV}. Unset it and restart the server to manage tokens here."
    return jsonify({"success": False, "error": message}), 409


@app.route("/api/token", methods=["GET"])
def api_token_status():
    return _api_token_response(active=bool(current_api_token_hash()), managed_by_env=bool(API_TOKEN_HASH))


@app.route("/api/token", methods=["POST"])
def generate_api_token():
    """Create a new token, replacing the previous one. This response is the only time it is shown."""
    if API_TOKEN_HASH:
        return _env_token_conflict()
    token = create_api_token(API_TOKEN_FILE)
    app.logger.info("API token generated from %s", request.remote_addr)
    return _api_token_response(token=token)


@app.route("/api/token/revoke", methods=["POST"])
def revoke_api_token():
    if API_TOKEN_HASH:
        return _env_token_conflict()
    delete_api_token_file(API_TOKEN_FILE)
    app.logger.info("API token revoked from %s", request.remote_addr)
    return _api_token_response()


@app.route("/api/csrf-token", methods=["GET"])
def get_csrf_token():
    response = jsonify({"csrf_token": generate_csrf()})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/deletion-status", methods=["GET"])
def deletion_status():
    """Current deletion status, plus the files version the page uses to refresh itself."""
    response = jsonify({**get_deletion_status(), "files_version": get_files_version(UPLOAD_FOLDER)})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/download-all", methods=["GET"])
def download_all():
    """Download all uploaded files as a ZIP archive."""
    filenames = [
        filename for filename in os.listdir(UPLOAD_FOLDER)
        if os.path.isfile(os.path.join(UPLOAD_FOLDER, filename))
    ]
    if not filenames:
        return jsonify({"success": False, "error": "No files to download"}), 404
    return _send_zip(filenames, "files.zip")


@app.route("/download-day/<date_key>", methods=["GET"])
def download_day(date_key):
    """Download the files of one day (YYYY-MM-DD, as grouped on the page) as a ZIP archive."""
    filenames = _filenames_for_day(date_key)
    if not filenames:
        return jsonify({"success": False, "error": "No files to download"}), 404
    return _send_zip(filenames, f"files-{date_key}.zip")


def _filenames_for_day(date_key):
    return [file['filename'] for file in get_files_grouped_by_date(UPLOAD_FOLDER).get(date_key, [])]


def _send_zip(filenames, download_name):
    """Send the named uploads as a ZIP archive, oldest first."""
    filenames.sort(
        key=lambda filename: (
            os.path.getmtime(os.path.join(UPLOAD_FOLDER, filename)),
            filename,
        )
    )

    archive = tempfile.SpooledTemporaryFile()
    try:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            for filename in filenames:
                zip_file.write(os.path.join(UPLOAD_FOLDER, filename), arcname=filename)
        archive.seek(0)
        return send_file(
            archive,
            mimetype="application/zip",
            as_attachment=True,
            download_name=download_name,
        )
    except Exception:
        archive.close()
        raise


@app.route("/files/<filename>", methods=["GET"])
def files(filename):
    """Serve files with headers that are friendlier for iOS/WebKit."""
    file_path = get_upload_path(UPLOAD_FOLDER, filename)

    if file_path is None or not os.path.isfile(file_path):
        return {"success": False, "error": "File not found"}, 404

    response = make_response(send_from_directory(UPLOAD_FOLDER, filename))

    stat_result = os.stat(file_path)
    response.headers["Content-Length"] = str(stat_result.st_size)
    response.headers["Last-Modified"] = formatdate(stat_result.st_mtime, usegmt=True)
    response.headers["ETag"] = f'"{stat_result.st_mtime_ns}-{stat_result.st_size}"'
    response.headers["Accept-Ranges"] = "bytes"
    # private: files require a login, so shared caches and proxies must not store them.
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    # Uploads are served inline, so stop browsers from sniffing them into e.g. HTML.
    # Content-Disposition is set (quoted and RFC 5987-encoded) by send_from_directory.
    response.headers["X-Content-Type-Options"] = "nosniff"

    return response


@app.route("/delete/<filename>", methods=["POST"])
def delete_file(filename):
    try:
        file_path = get_upload_path(UPLOAD_FOLDER, filename)

        if file_path is not None and os.path.isfile(file_path):
            os.remove(file_path)
            return {"success": True}, 200
        
        return {"success": False, "error": "File not found"}, 404
    except Exception as e:
        return {"success": False, "error": str(e)}, 500


@app.route("/delete-day/<date_key>", methods=["POST"])
def delete_day(date_key):
    """Delete the files of one day (YYYY-MM-DD, as grouped on the page)."""
    filenames = _filenames_for_day(date_key)
    if not filenames:
        return {"success": False, "error": "No files found for that day"}, 404

    if not start_background_deletion(UPLOAD_FOLDER, filenames):
        return {"success": False, "busy": True, "error": "A deletion is already in progress."}, 409
    return {"success": True}, 202  # 202 Accepted


@app.route("/delete-all", methods=["POST"])
def delete_all_files():
    try:
        if not start_background_deletion(UPLOAD_FOLDER):
            return {"success": False, "busy": True, "error": "A deletion is already in progress."}, 409
        return {"success": True}, 202  # 202 Accepted
    except Exception as e:
        return {"success": False, "error": str(e)}, 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000)
