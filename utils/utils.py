import hashlib
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from collections import defaultdict

# Global state for deletion process
deletion_status = {"in_progress": False, "deleted": 0, "total": 0, "error": None}
deletion_lock = threading.Lock()

# Allowed upload types: photos, videos and documents. Checked by extension (case-insensitive).
# SVG is intentionally excluded: it can contain scripts and files are served inline.
PHOTO_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.heic', '.heif', '.tif', '.tiff')
VIDEO_EXTENSIONS = ('.mp4', '.m4v', '.mov', '.webm', '.mkv', '.avi', '.wmv', '.3gp')
DOCUMENT_EXTENSIONS = (
    '.pdf', '.txt', '.md', '.rtf', '.csv',
    '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.odt', '.ods', '.odp',
)
ALLOWED_EXTENSIONS = PHOTO_EXTENSIONS + VIDEO_EXTENSIONS + DOCUMENT_EXTENSIONS

# Subfolder of the upload folder where uploads are written until complete. File listings skip folders.
PARTIAL_UPLOAD_DIR = '.partial'


def is_allowed_file(filename: str) -> bool:
    return os.path.splitext(filename)[1].lower() in ALLOWED_EXTENSIONS


def get_upload_path(upload_dir: str, filename: str) -> str | None:
    """Return the path of filename directly inside upload_dir, or None if it is not a plain file name.

    Rejects separators (both / and \\), '.', '..', drive prefixes and NTFS streams ('C:x', 'a.pdf:s'),
    and anything that would resolve outside upload_dir.
    """
    if (not filename or filename in ('.', '..')
            or any(char in filename for char in ('/', '\\', ':', '\0'))):
        return None
    upload_root = os.path.realpath(upload_dir)
    path = os.path.realpath(os.path.join(upload_root, filename))
    if os.path.dirname(path) != upload_root:
        return None
    return path


def format_bytes(bytes):
    """Convert bytes to human readable format"""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes < 1024.0:
            return f"{bytes:.2f} {unit}"
        bytes /= 1024.0
    return f"{bytes:.2f} TB"


def get_files_grouped_by_date(upload_dir: str) -> dict[str, list[dict]]:
    """Get files grouped by their modification date"""
    files = os.listdir(upload_dir)
    files_with_info = []
    
    for filename in files:
        file_path = os.path.join(upload_dir, filename)
        if os.path.isfile(file_path):
            mtime = os.path.getmtime(file_path)
            mtime_datetime = datetime.fromtimestamp(mtime)
            date_key = mtime_datetime.strftime('%Y-%m-%d')
            
            files_with_info.append({
                'filename': filename,
                'mtime': mtime,
                'size': os.path.getsize(file_path),
                'modified_at': mtime_datetime.strftime('%H:%M'),
                'date_key': date_key,
                'is_image': filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'))
            })
    
    # Sort files within each date group by modification time (newest first)
    files_with_info.sort(key=lambda x: x['mtime'], reverse=True)
    
    # Group by date
    grouped_files = defaultdict(list)
    for file_info in files_with_info:
        grouped_files[file_info['date_key']].append(file_info)
    
    # Sort date groups (newest first)
    sorted_dates = sorted(grouped_files.keys(), reverse=True)
    
    # Return ordered dictionary
    return {date: grouped_files[date] for date in sorted_dates}


def get_files_version(upload_dir: str) -> str:
    """Fingerprint of the uploaded files; it changes when a file is added, removed or modified."""
    entries = []
    with os.scandir(upload_dir) as directory:
        for entry in directory:
            try:
                if entry.is_file():
                    stat_result = entry.stat()
                    entries.append(f"{entry.name}\0{stat_result.st_size}\0{stat_result.st_mtime_ns}")
            except FileNotFoundError:
                pass  # Deleted while listing.
    return hashlib.sha256("\0".join(sorted(entries)).encode(errors="surrogateescape")).hexdigest()[:16]


def format_date_header(date_str: str) -> str:
    """Format date string for display"""
    date_obj = datetime.strptime(date_str, '%Y-%m-%d')
    today = datetime.now().date()
    file_date = date_obj.date()
    
    if file_date == today:
        return "Today"
    elif file_date == today - timedelta(days=1):
        return "Yesterday"
    else:
        return date_obj.strftime('%A, %B %d, %Y')


def get_available_filename(upload_dir: str, original_filename: str) -> str:
    """Generate a unique filename by adding a counter if the file already exists"""
    name, extension = os.path.splitext(original_filename)
    target_filename = original_filename
    counter = 1
    while os.path.exists(os.path.join(upload_dir, target_filename)):
        target_filename = f"{name}-{counter}{extension}"
        counter += 1
    return target_filename


def save_uploaded_file(upload_dir: str, file) -> str:
    """Saves the werkzeug FileStorage to disk using collision-safe name. Returns final filename."""
    partial_dir = os.path.join(upload_dir, PARTIAL_UPLOAD_DIR)
    os.makedirs(partial_dir, exist_ok=True)
    partial_path = os.path.join(partial_dir, secrets.token_hex(16))
    try:
        file.save(partial_path)
        # The name is picked only now, so another upload can't take it while this one is being written.
        target_filename = get_available_filename(upload_dir, file.filename)
        target_path = get_upload_path(upload_dir, target_filename)
        if target_path is None:
            raise ValueError(f"Invalid file name: {file.filename}")
        os.replace(partial_path, target_path)
        return target_filename
    finally:
        if os.path.exists(partial_path):
            os.remove(partial_path)


def perform_background_deletion(upload_dir: str, filenames: list[str] | None = None):
    """Background task to delete the named files (all files if None) with retries for busy files.

    Expects deletion_status["in_progress"] to already be claimed by start_background_deletion.
    """
    try:
        files = filenames
        if files is None:
            files = [f for f in os.listdir(upload_dir) if os.path.isfile(os.path.join(upload_dir, f))]
        deletion_status["total"] = len(files)
        
        for filename in files:
            file_path = os.path.join(upload_dir, filename)
            if _delete_file_with_retries(file_path, filename):
                deletion_status["deleted"] += 1
            
    except Exception as e:
        deletion_status["error"] = str(e)
    finally:
        deletion_status["in_progress"] = False


def start_background_deletion(upload_dir: str, filenames: list[str] | None = None) -> bool:
    """Start the background thread for deleting the named files, or all files if None.

    Returns False if a deletion is already running. The busy flag is set before this returns,
    so requests arriving right after the delete-all call already see the server as busy.
    """
    global deletion_status

    with deletion_lock:
        if deletion_status["in_progress"]:
            return False
        deletion_status = {"in_progress": True, "deleted": 0, "total": 0, "error": None}

    thread = threading.Thread(target=perform_background_deletion, args=(upload_dir, filenames), daemon=True)
    thread.start()
    return True


def is_deletion_in_progress() -> bool:
    return deletion_status["in_progress"]


def _delete_file_with_retries(file_path: str, filename: str, max_retries: int = 5) -> bool:
    for attempt in range(max_retries):
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
            return True
        except OSError as error:
            if attempt == max_retries - 1:
                print(f"Error deleting {filename} after {max_retries} attempts: {error}")
            else:
                time.sleep(0.5)
    return False


def get_deletion_status():
    """Get current status of background deletion"""
    return deletion_status