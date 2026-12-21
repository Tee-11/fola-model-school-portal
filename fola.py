import os
import json
import io
import csv
import tempfile
import uuid
import zipfile
import subprocess
import time
import secrets
import bleach
import markdown
import xml.etree.ElementTree as ET
from functools import wraps
from datetime import datetime
from mimetypes import guess_type

import psycopg2
from psycopg2.extras import RealDictCursor

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    session,
    send_file
)

from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from webauthn import (
    generate_registration_options, verify_registration_response,
    generate_authentication_options, verify_authentication_response,
    options_to_json, base64url_to_bytes
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, UserVerificationRequirement,
    PublicKeyCredentialDescriptor
)

from supabase import create_client

from openpyxl import load_workbook
from odf.opendocument import load as load_ods_document
from odf.table import (
    Table as ODFTable,
    TableRow as ODFTableRow,
    TableCell as ODFTableCell
)
from odf.text import P as ODFParagraph
from pypdf import PdfReader, PdfWriter, Transformation

ADMIN_NAME = "Admin"
ADMIN_PASSWORD = "fola2004"

app = Flask(__name__)

app.secret_key = os.environ.get(
    "SECRET_KEY",
    "change-this-secret-key"
)

app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024


DATABASE_URL = os.environ.get("DATABASE_URL")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

SUPABASE_BUCKET = "school files"


if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set.")

if not SUPABASE_URL:
    raise RuntimeError("SUPABASE_URL is not set.")

if not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_KEY is not set.")


supabase = create_client(
    SUPABASE_URL,
    SUPABASE_KEY
)


ALLOWED_NOTE_EXTENSIONS = {
    "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "xlsm", "ods", "csv", "txt"
}


ALLOWED_RESULT_EXTENSIONS = {
    "pdf",
    "xlsx",
    "xlsm",
    "xls",
    "ods",
    "csv",
    "txt",
    "png",
    "jpg",
    "jpeg",
    "gif",
    "webp"
}


TERMS = [
    "First Term",
    "Second Term",
    "Third Term"
]


CLASSES = [
    "JSS1",
    "JSS2",
    "JSS3",
    "SS1",
    "SS2",
    "SS3",
    "BASIC 1",
    "BASIC 2",
    "BASIC 3",
    "BASIC 4",
    "BASIC 5"
]


DEPARTMENTS = [
    "Science",
    "Art",
    "Commercial",
    "Primary"
]


def get_db():
    return psycopg2.connect(
        DATABASE_URL,
        cursor_factory=RealDictCursor
    )


def init_db():
    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS students (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                class_name TEXT NOT NULL,
                department TEXT NOT NULL,
                password TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS teachers (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS teacher_score_access (
                id SERIAL PRIMARY KEY,
                teacher_id INTEGER NOT NULL REFERENCES teachers(id) ON DELETE CASCADE,
                class_name TEXT NOT NULL,
                department TEXT NOT NULL,
                subject_name TEXT NOT NULL,
                UNIQUE (teacher_id, class_name, department, subject_name)
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS subjects (
                id SERIAL PRIMARY KEY,
                subject_name TEXT NOT NULL,
                subject_link TEXT NOT NULL,
                class_name TEXT NOT NULL,
                department TEXT NOT NULL,
                term TEXT NOT NULL
            )
        """)

        cur.execute("""
            ALTER TABLE subjects ADD COLUMN IF NOT EXISTS note_path TEXT
        """)
        cur.execute("""
            ALTER TABLE subjects ADD COLUMN IF NOT EXISTS note_filename TEXT
        """)
        cur.execute("""
            ALTER TABLE subjects ALTER COLUMN subject_link DROP NOT NULL
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_vault_accounts (
                id SERIAL PRIMARY KEY,
                account_type TEXT NOT NULL CHECK (account_type IN ('student', 'teacher', 'admin')),
                account_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                class_name TEXT,
                department TEXT,
                registered_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                UNIQUE(account_type, account_id)
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_vault_audit (
                id SERIAL PRIMARY KEY,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                account_name TEXT,
                account_type TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_vault_settings (
                id SMALLINT PRIMARY KEY CHECK (id = 1),
                pin_hash TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_vault_passkeys (
                id SERIAL PRIMARY KEY,
                credential_id TEXT NOT NULL UNIQUE,
                public_key BYTEA NOT NULL,
                sign_count BIGINT NOT NULL DEFAULT 0,
                device_name TEXT NOT NULL DEFAULT 'Trusted device',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cur.execute("ALTER TABLE students ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("ALTER TABLE teachers ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS results (
                id SERIAL PRIMARY KEY,
                student_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                filename TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                term TEXT NOT NULL,
                FOREIGN KEY (student_id)
                REFERENCES students(id)
                ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS score_entries (
                id SERIAL PRIMARY KEY,
                student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
                class_name TEXT NOT NULL,
                department TEXT NOT NULL,
                subject_name TEXT NOT NULL,
                term TEXT NOT NULL,
                score NUMERIC(6,2),
                test_score NUMERIC(6,2),
                exam_score NUMERIC(6,2),
                updated_by INTEGER NOT NULL REFERENCES teachers(id),
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(student_id, class_name, department, subject_name, term)
            )
        """)

        cur.execute("ALTER TABLE score_entries ADD COLUMN IF NOT EXISTS test_score NUMERIC(6,2)")
        cur.execute("ALTER TABLE score_entries ADD COLUMN IF NOT EXISTS exam_score NUMERIC(6,2)")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS result_drafts (
                id SERIAL PRIMARY KEY,
                student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
                term TEXT NOT NULL,
                attendance TEXT,
                comments TEXT,
                resumption_date TEXT,
                school_days INTEGER,
                photo_path TEXT,
                published BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(student_id, term)
            )
        """)

        cur.execute("ALTER TABLE result_drafts ADD COLUMN IF NOT EXISTS photo_path TEXT")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_tutor_chats (
                id SERIAL PRIMARY KEY,
                owner_type TEXT NOT NULL CHECK (owner_type IN ('student', 'teacher')),
                owner_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT 'New chat',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_tutor_messages (
                id SERIAL PRIMARY KEY,
                chat_id INTEGER NOT NULL REFERENCES ai_tutor_chats(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_tutor_chats_owner ON ai_tutor_chats(owner_type, owner_id, updated_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_tutor_messages_chat ON ai_tutor_messages(chat_id, created_at)")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS news (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                date TEXT NOT NULL,
                admin TEXT NOT NULL
            )
        """)

        cur.execute("""
            ALTER TABLE results
            ADD COLUMN IF NOT EXISTS term TEXT
        """)

        cur.execute("""
            ALTER TABLE results
            ADD COLUMN IF NOT EXISTS original_filename TEXT
        """)

        cur.execute("""
            ALTER TABLE results
            ADD COLUMN IF NOT EXISTS filename TEXT
        """)

        conn.commit()

        cur.close()

    finally:
        conn.close()


init_db()


def normalize_name(name):
    return " ".join(
        str(name or "").strip().split()
    )


def is_senior_class(class_name):
    return str(class_name or "").upper().startswith("SS")


def is_junior_class(class_name):
    return str(class_name or "").upper().startswith("JSS")


def is_primary_class(class_name):
    return str(class_name or "").upper().startswith("BASIC")

def allowed_result_file(filename):
    if not filename:
        return False

    if "." not in filename:
        return False

    extension = filename.rsplit(".", 1)[1].lower()

    return extension in ALLOWED_RESULT_EXTENSIONS


def storage_path(filename):
    return f"results/{filename}"


def delete_from_storage(path):
    try:
        supabase.storage.from_(
            SUPABASE_BUCKET
        ).remove([path])
    except Exception as e:
        print(
            "Storage delete error:",
            repr(e)
        )


def upload_to_storage(path, data, content_type):
    return supabase.storage.from_(
        SUPABASE_BUCKET
    ).upload(
        path=path,
        file=data,
        file_options={
            "content-type": content_type,
            "cache-control": "3600",
            "upsert": "true"
        }
    )


def download_from_storage(path):
    return supabase.storage.from_(
        SUPABASE_BUCKET
    ).download(path)


def clear_login_sessions():
    session.pop("admin", None)
    session.pop("student_id", None)
    session.pop("student_name", None)
    session.pop("class_name", None)
    session.pop("department", None)
    session.pop("teacher_id", None)
    session.pop("teacher_name", None)


def admin_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("admin"):
            flash("Administrator login required.")
            return redirect(url_for("login"))
        if session.get("password_change_type"):
            return redirect(url_for("change_password"))

        return view(*args, **kwargs)

    return wrapped_view


def student_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("student_id"):
            flash("Student login required.")
            return redirect(url_for("login"))
        if session.get("password_change_type"):
            return redirect(url_for("change_password"))

        return view(*args, **kwargs)

    return wrapped_view


def teacher_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("teacher_id"):
            flash("Teacher login required.")
            return redirect(url_for("login"))
        if session.get("password_change_type"):
            return redirect(url_for("change_password"))

        return view(*args, **kwargs)

    return wrapped_view

def student_or_teacher_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get("student_id") and not session.get("teacher_id"):
            flash("Please log in to open this note.")
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped_view

def find_admin(name, password):
    entered_name = normalize_name(name)

    if (
        entered_name.lower() == ADMIN_NAME.lower()
        and password == ADMIN_PASSWORD
    ):
        return ADMIN_NAME

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT name, password
            FROM admins
            WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))
            LIMIT 1
            """,
            (entered_name,)
        )

        admin = cur.fetchone()

    finally:
        conn.close()

    if admin:
        try:
            if check_password_hash(
                admin["password"],
                password
            ):
                return admin["name"]
        except Exception:
            pass

        if admin["password"] == password:
            return admin["name"]

    return None

def read_xlsx(file_bytes):
    if not file_bytes:
        raise ValueError(
            "Empty Excel file."
        )

    workbook = load_workbook(
        io.BytesIO(file_bytes),
        data_only=True
    )

    sheets = {}

    for sheet in workbook.worksheets:
        rows = []

        for row in sheet.iter_rows(
            values_only=True
        ):
            rows.append(
                list(row)
            )

        sheets[sheet.title] = rows

    if not sheets:
        raise ValueError(
            "No worksheets found."
        )

    return sheets


def _ods_cell_text(cell):
    paragraphs = []

    for paragraph in cell.getElementsByType(
        ODFParagraph
    ):
        text = ""

        for node in paragraph.childNodes:
            if hasattr(node, "data"):
                text += str(node.data)

        if text:
            paragraphs.append(text)

    value = "\n".join(paragraphs)

    repeat = cell.getAttribute(
        "numbercolumnsrepeated"
    )

    span = cell.getAttribute(
        "numbercolumnsspanned"
    )

    try:
        repeat = int(repeat or 1)
    except Exception:
        repeat = 1

    try:
        span = int(span or 1)
    except Exception:
        span = 1

    return value, repeat, span


def read_ods(file_bytes):
    """
    Read an ODS spreadsheet and return its sheets as rows.
    """

    if not file_bytes:
        raise ValueError("Empty ODS file.")

    temp_path = os.path.join(
        os.getenv("TMPDIR") or tempfile.gettempdir(),
        f"fola_result_{uuid.uuid4().hex}.ods"
    )

    try:
        with open(temp_path, "wb") as output:
            output.write(file_bytes)

        document = load_ods_document(temp_path)

        sheets = {}

        for table in document.spreadsheet.getElementsByType(ODFTable):

            sheet_name = str(
                table.getAttribute("name") or "Sheet"
            )

            rows = []

            table_rows = table.getElementsByType(ODFTableRow)

            for row in table_rows:

                values = []

                cells = row.getElementsByType(ODFTableCell)

                for cell in cells:

                    value, repeat, span = _ods_cell_text(cell)

                    total_cells = max(
                        1,
                        repeat * span
                    )

                    values.extend(
                        [value] * total_cells
                    )

                rows.append(values)

            cleaned_rows = []
            max_columns = 0

            for row in rows:

                cleaned = list(row)

                while cleaned and str(
                    cleaned[-1]
                ).strip() == "":
                    cleaned.pop()

                if cleaned:
                    cleaned_rows.append(cleaned)

                    max_columns = max(
                        max_columns,
                        len(cleaned)
                    )

            for row in cleaned_rows:
                row.extend(
                    [""] * (
                        max_columns - len(row)
                    )
                )

            sheets[sheet_name] = cleaned_rows

        if not sheets:
            raise ValueError(
                "No sheets found in ODS file."
            )

        return sheets

    finally:

        try:
            os.remove(temp_path)

        except OSError:
            pass

def read_csv_file(file_bytes):
    text = file_bytes.decode(
        "utf-8-sig",
        errors="replace"
    )

    reader = csv.reader(
        io.StringIO(text)
    )

    rows = []

    for row in reader:
        rows.append(
            list(row)
        )

    return {
        "CSV": rows
    }


def read_text_file(file_bytes):
    text = file_bytes.decode(
        "utf-8-sig",
        errors="replace"
    )

    rows = [
        [line]
        for line in text.splitlines()
    ]

    return {
        "Text": rows
    }


def validate_ods(file_bytes):
    if not file_bytes:
        raise ValueError(
            "Empty ODS file."
        )

    with zipfile.ZipFile(
        io.BytesIO(file_bytes)
    ) as archive:

        if "mimetype" not in archive.namelist():
            raise ValueError(
                "Invalid ODS file."
            )

        mimetype = archive.read(
            "mimetype"
        ).decode(
            "utf-8",
            errors="ignore"
        ).strip()

        if mimetype != (
            "application/vnd.oasis.opendocument.spreadsheet"
        ):
            raise ValueError(
                "The uploaded file is not a valid ODS spreadsheet."
            )

def make_ods_a3(ods_bytes):
    STYLE_NS = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"
    FO_NS = "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"

    ET.register_namespace("style", STYLE_NS)
    ET.register_namespace("fo", FO_NS)

    input_zip = zipfile.ZipFile(
        io.BytesIO(ods_bytes),
        "r"
    )

    output = io.BytesIO()

    xml_files = {
        "styles.xml",
        "content.xml"
    }

    with zipfile.ZipFile(output, "w") as output_zip:

        for item in input_zip.infolist():

            data = input_zip.read(item.filename)

            if item.filename in xml_files:

                try:
                    root = ET.fromstring(data)

                    changed = False

                    # Find every page layout in this XML file
                    page_layouts = root.findall(
                        f".//{{{STYLE_NS}}}page-layout-properties"
                    )

                    for layout in page_layouts:

                        layout.set(
                            f"{{{FO_NS}}}page-width",
                            "42cm"
                        )

                        layout.set(
                            f"{{{FO_NS}}}page-height",
                            "29.7cm"
                        )

                        layout.set(
                            f"{{{STYLE_NS}}}print-orientation",
                            "landscape"
                        )

                        layout.set(
                            f"{{{FO_NS}}}margin-left",
                            "0.5cm"
                        )

                        layout.set(
                            f"{{{FO_NS}}}margin-right",
                            "0.5cm"
                        )

                        layout.set(
                            f"{{{FO_NS}}}margin-top",
                            "0.5cm"
                        )

                        layout.set(
                            f"{{{FO_NS}}}margin-bottom",
                            "0.5cm"
                        )

                        changed = True

                    if changed:
                        data = ET.tostring(
                            root,
                            encoding="utf-8",
                            xml_declaration=True
                        )

                except ET.ParseError:
                    pass

            output_zip.writestr(
                item,
                data
            )

    input_zip.close()

    return output.getvalue()


def convert_spreadsheet_to_pdf(input_path):
    """
    Convert Excel or ODS spreadsheet to PDF using LibreOffice.

    Supported:
        .xlsx
        .xlsm
        .xls
        .ods
    """

    output_directory = os.path.dirname(os.path.abspath(input_path))

    base_name = os.path.splitext(
        os.path.basename(input_path)
    )[0]

    expected_pdf = os.path.join(
        output_directory,
        base_name + ".pdf"
    )

    profile_directory = os.path.join(
        output_directory,
        "lo_profile_" + uuid.uuid4().hex
    )

    try:
        os.makedirs(
            profile_directory,
            exist_ok=True
        )

        command = [
            "soffice",
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            "--nolockcheck",
            f"-env:UserInstallation=file://{profile_directory}",
            "--convert-to",
            "pdf",
            "--outdir",
            output_directory,
            input_path
        ]

        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=180
        )

        print(
            "LIBREOFFICE STDOUT:",
            process.stdout
        )

        print(
            "LIBREOFFICE STDERR:",
            process.stderr
        )

        if process.returncode != 0:
            print(
                "LIBREOFFICE RETURN CODE:",
                process.returncode
            )
            return None

        if not os.path.exists(
            expected_pdf
        ):
            print(
                "PDF WAS NOT CREATED:",
                expected_pdf
            )
            return None

        return expected_pdf

    except subprocess.TimeoutExpired:
        print(
            "LIBREOFFICE CONVERSION TIMED OUT."
        )
        return None

    except Exception as e:
        print(
            "LIBREOFFICE CONVERSION ERROR:",
            repr(e)
        )
        return None

    finally:
        try:
            import shutil

            shutil.rmtree(
                profile_directory,
                ignore_errors=True
            )

        except Exception:
            pass

def force_pdf_a3_landscape(pdf_bytes):
    A3_WIDTH = 1190.55
    A3_HEIGHT = 841.89

    reader = PdfReader(
        io.BytesIO(pdf_bytes)
    )

    writer = PdfWriter()

    for page in reader.pages:

        original_width = float(
            page.mediabox.width
        )

        original_height = float(
            page.mediabox.height
        )

        # Determine whether the original page is portrait
        # or landscape.
        if original_width < original_height:
            page.rotate(90)

            original_width, original_height = (
                original_height,
                original_width
            )

        scale_x = A3_WIDTH / original_width
        scale_y = A3_HEIGHT / original_height

        transformation = Transformation().scale(
            sx=scale_x,
            sy=scale_y
        )

        page.add_transformation(
            transformation
        )

        page.mediabox.lower_left = (
            0,
            0
        )

        page.mediabox.upper_right = (
            A3_WIDTH,
            A3_HEIGHT
        )

        page.cropbox.lower_left = (
            0,
            0
        )

        page.cropbox.upper_right = (
            A3_WIDTH,
            A3_HEIGHT
        )

        writer.add_page(page)

    output = io.BytesIO()

    writer.write(output)

    return output.getvalue()



@app.route(
    "/ods-result-preview/<int:result_id>"
)
@student_required
def ods_result_preview(result_id):

    student_id = session.get("student_id")

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM results
            WHERE id = %s
              AND student_id = %s
            LIMIT 1
            """,
            (result_id, student_id)
        )

        result = cur.fetchone()

    finally:
        conn.close()

    if not result:
        return ("Result not found.", 404)

    filename = result["filename"]

    try:
        ods_bytes = download_from_storage(
            storage_path(filename)
        )

        a3_ods = make_ods_a3(ods_bytes)

        with tempfile.TemporaryDirectory() as temp_dir:

            input_path = os.path.join(
                temp_dir,
                "result.ods"
            )

            with open(
                input_path,
                "wb"
            ) as f:
                f.write(a3_ods)

            pdf_path = convert_spreadsheet_to_pdf(
                input_path
            )

            if not pdf_path:
                return (
                    "Could not convert the result to PDF.",
                    500
                )


            with open(
                pdf_path,
                "rb"
            ) as f:
                pdf_bytes = f.read()

            pdf_bytes = force_pdf_a3_landscape(
                pdf_bytes
            )

        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=False
        )

    except Exception as e:

        print(
            "ODS A3 PREVIEW ERROR:",
            repr(e)
        )

        return (
            "Could not display the result.",
            500
        )


@app.route("/")
def home():
    return render_template("home.html")

@app.route("/sitemap.xml")
def sitemap():
    base_url = request.url_root.rstrip("/")
    sitemap_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>{base_url}/</loc>
    </url>
    <url>
        <loc>{base_url}{url_for("login")}</loc>
    </url>
</urlset>
"""
    return sitemap_xml, 200, {
        "Content-Type": "application/xml; charset=utf-8"
    }


@app.route("/robots.txt")
def robots():
    base_url = request.url_root.rstrip("/")
    robots_text = f"""User-agent: *
Allow: /

Sitemap: {base_url}/sitemap.xml
"""
    return robots_text, 200, {
        "Content-Type": "text/plain; charset=utf-8"
    }


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")

    account_type = request.form.get("account_type", "").strip().lower()
    name = normalize_name(request.form.get("name", ""))
    password = request.form.get("password", "")

    if account_type == "student":
        conn = get_db()

        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT *
                FROM students
                WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))
                LIMIT 1
                """,
                (name,)
            )
            student = cur.fetchone()
        finally:
            conn.close()

        if student:
            try:
                password_valid = check_password_hash(
                    student["password"],
                    password
                )
            except Exception:
                password_valid = False

            if password_valid:
                clear_login_sessions()

                session["student_id"] = student["id"]
                session["student_name"] = student["name"]
                session["class_name"] = student["class_name"]
                session["department"] = student["department"]

                if student.get("must_change_password"):
                    session["password_change_type"] = "student"
                    return redirect(url_for("change_password"))

                return redirect(url_for("dashboard"))

        return render_template(
            "login.html",
            error="Invalid student name or password."
        )

    elif account_type == "teacher":
        conn = get_db()

        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT *
                FROM teachers
                WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))
                LIMIT 1
                """,
                (name,)
            )
            teacher = cur.fetchone()
        finally:
            conn.close()

        if teacher:
            try:
                password_valid = check_password_hash(
                    teacher["password"],
                    password
                )
            except Exception:
                password_valid = False

            if password_valid:
                clear_login_sessions()

                session["teacher_id"] = teacher["id"]
                session["teacher_name"] = teacher["name"]

                if teacher.get("must_change_password"):
                    session["password_change_type"] = "teacher"
                    return redirect(url_for("change_password"))

                return redirect(url_for("teacher"))

        return render_template(
            "login.html",
            error="Invalid teacher name or password."
        )

    elif account_type == "admin":
        admin_name = find_admin(name, password)

        if admin_name:
            clear_login_sessions()

            session["admin"] = admin_name
            if admin_name != ADMIN_NAME:
                conn = get_db()
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT must_change_password FROM admins WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))", (admin_name,))
                    admin_state = cur.fetchone()
                finally:
                    conn.close()
                if admin_state and admin_state["must_change_password"]:
                    session["password_change_type"] = "admin"
                    return redirect(url_for("change_password"))

            return redirect(url_for("admin"))

        return render_template(
            "login.html",
            error="Invalid administrator name or password."
        )

    return render_template(
        "login.html",
        error="Please select an account type."
    )


VAULT_RP_ID = "fola-model-school-portal.onrender.com"
VAULT_ORIGIN = "https://fola-model-school-portal.onrender.com"
VAULT_UNLOCK_SECONDS = 600

def master_vault_is_unlocked():
    opened = session.get("vault_unlocked_at")
    return bool(session.get("admin") == ADMIN_NAME and opened and time.time() - float(opened) <= VAULT_UNLOCK_SECONDS)

def get_master_vault_settings():
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT pin_hash FROM master_vault_settings WHERE id = 1")
        return cur.fetchone()
    finally:
        conn.close()

@app.route("/master-admin/vault")
@admin_required
def master_admin_vault():
    if session.get("admin") != ADMIN_NAME:
        return "Access denied.", 403
    if not get_master_vault_settings():
        return redirect(url_for("master_vault_security"))
    if not master_vault_is_unlocked():
        return redirect(url_for("master_vault_unlock"))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, account_type, account_id, name, class_name, department,
            (registered_at AT TIME ZONE 'UTC' AT TIME ZONE 'Africa/Lagos') AS registered_at, active
            FROM master_vault_accounts ORDER BY registered_at DESC""")
        accounts = cur.fetchall()
        cur.execute("""SELECT actor, action, account_name, account_type,
            (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Africa/Lagos') AS created_at
            FROM master_vault_audit ORDER BY created_at DESC LIMIT 100""")
        audit_logs = cur.fetchall()
    finally:
        conn.close()
    temporary_password = session.pop("vault_temporary_password", None)
    return render_template("master_admin_vault.html", accounts=accounts, audit_logs=audit_logs, temporary_password=temporary_password)

@app.route("/master-admin/vault/unlock", methods=["GET", "POST"])
@admin_required
def master_vault_unlock():
    if session.get("admin") != ADMIN_NAME:
        return "Access denied.", 403
    if not get_master_vault_settings():
        return redirect(url_for("master_vault_security"))
    if request.method == "POST":
        now = time.time()
        if now < float(session.get("vault_pin_locked_until", 0)):
            flash("Too many incorrect PIN attempts. Try again in five minutes.")
            return render_template("master_vault_unlock.html")
        settings = get_master_vault_settings()
        if settings and check_password_hash(settings["pin_hash"], request.form.get("pin", "")):
            session["vault_unlocked_at"] = now
            session["vault_pin_failures"] = 0
            session.pop("vault_pin_locked_until", None)
            return redirect(url_for("master_admin_vault"))
        failures = int(session.get("vault_pin_failures", 0)) + 1
        session["vault_pin_failures"] = failures
        if failures >= 5:
            session["vault_pin_locked_until"] = now + 300
            session["vault_pin_failures"] = 0
        flash("Incorrect Vault PIN.")
    return render_template("master_vault_unlock.html")

@app.route("/master-admin/vault/lock", methods=["POST"])
@admin_required
def master_vault_lock():
    if session.get("admin") != ADMIN_NAME:
        return "Access denied.", 403
    session.pop("vault_unlocked_at", None)
    session.pop("vault_temporary_password", None)
    return redirect(url_for("master_vault_unlock"))

@app.route("/master-admin/vault/security", methods=["GET", "POST"])
@admin_required
def master_vault_security():
    if session.get("admin") != ADMIN_NAME:
        return "Access denied.", 403
    settings = get_master_vault_settings()
    if settings and not master_vault_is_unlocked():
        return redirect(url_for("master_vault_unlock"))
    if request.method == "POST":
        if settings and not check_password_hash(settings["pin_hash"], request.form.get("current_pin", "")):
            flash("Current Vault PIN is incorrect.")
            return redirect(url_for("master_vault_security"))
        pin = request.form.get("new_pin", "").strip()
        if not pin.isdigit() or not 6 <= len(pin) <= 12:
            flash("PIN must contain 6 to 12 digits.")
            return redirect(url_for("master_vault_security"))
        if pin != request.form.get("confirm_pin", "").strip():
            flash("The PIN entries do not match.")
            return redirect(url_for("master_vault_security"))
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("""INSERT INTO master_vault_settings (id, pin_hash) VALUES (1, %s)
                ON CONFLICT (id) DO UPDATE SET pin_hash = EXCLUDED.pin_hash""", (generate_password_hash(pin),))
            cur.execute("""INSERT INTO master_vault_audit (actor, action, account_name, account_type)
                VALUES (%s, 'vault_pin_changed', 'Master Admin Vault', 'security')""", (session.get("admin"),))
            conn.commit()
        finally:
            conn.close()
        session["vault_unlocked_at"] = time.time()
        flash("Vault PIN saved.")
        return redirect(url_for("master_vault_security"))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, device_name,
            (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Africa/Lagos') AS created_at
            FROM master_vault_passkeys ORDER BY created_at DESC""")
        passkeys = cur.fetchall()
    finally:
        conn.close()
    return render_template("master_vault_security.html", has_pin=bool(settings), passkeys=passkeys)

@app.route("/master-admin/vault/passkey/register/options", methods=["POST"])
@admin_required
def master_vault_passkey_register_options():
    if session.get("admin") != ADMIN_NAME or not master_vault_is_unlocked():
        return {"error": "Unlock the Vault first."}, 403
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT credential_id FROM master_vault_passkeys")
        rows = cur.fetchall()
    finally:
        conn.close()
    options = generate_registration_options(
        rp_id=VAULT_RP_ID, rp_name="Fola Model School Portal Vault",
        user_id=b"fola-master-admin-vault", user_name="Master Admin",
        user_display_name="Fola Master Admin",
        authenticator_selection=AuthenticatorSelectionCriteria(
            user_verification=UserVerificationRequirement.REQUIRED
        ),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(row["credential_id"])) for row in rows]
    )
    session["vault_registration_challenge"] = options.challenge.hex()
    return app.response_class(options_to_json(options), mimetype="application/json")

@app.route("/master-admin/vault/passkey/register/verify", methods=["POST"])
@admin_required
def master_vault_passkey_register_verify():
    if session.get("admin") != ADMIN_NAME or not master_vault_is_unlocked():
        return {"error": "Unlock the Vault first."}, 403
    credential = request.get_json(silent=True) or {}
    challenge = session.pop("vault_registration_challenge", None)
    if not challenge:
        return {"error": "Registration expired. Try again."}, 400
    try:
        verified = verify_registration_response(
            credential=credential, expected_challenge=bytes.fromhex(challenge),
            expected_rp_id=VAULT_RP_ID, expected_origin=VAULT_ORIGIN,
            require_user_verification=True
        )
        from webauthn.helpers import bytes_to_base64url
        device_name = (request.args.get("device_name") or "Trusted device")[:80]
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("""INSERT INTO master_vault_passkeys
                (credential_id, public_key, sign_count, device_name)
                VALUES (%s, %s, %s, %s) ON CONFLICT (credential_id) DO NOTHING""",
                (bytes_to_base64url(verified.credential_id), verified.credential_public_key, verified.sign_count, device_name))
            cur.execute("""INSERT INTO master_vault_audit (actor, action, account_name, account_type)
                VALUES (%s, 'passkey_registered', %s, 'security')""", (session.get("admin"), device_name))
            conn.commit()
        finally:
            conn.close()
        return {"verified": True}
    except Exception:
        app.logger.exception("Vault passkey registration failed")
        return {"error": "Could not register this device. Check browser passkey support."}, 400

@app.route("/master-admin/vault/passkey/auth/options", methods=["POST"])
@admin_required
def master_vault_passkey_auth_options():
    if session.get("admin") != ADMIN_NAME:
        return {"error": "Access denied."}, 403
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT credential_id FROM master_vault_passkeys")
        rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        return {"error": "No passkey registered yet. Use the Vault PIN."}, 400
    options = generate_authentication_options(
        rp_id=VAULT_RP_ID,
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(row["credential_id"])) for row in rows],
        user_verification=UserVerificationRequirement.REQUIRED
    )
    session["vault_auth_challenge"] = options.challenge.hex()
    return app.response_class(options_to_json(options), mimetype="application/json")

@app.route("/master-admin/vault/passkey/auth/verify", methods=["POST"])
@admin_required
def master_vault_passkey_auth_verify():
    if session.get("admin") != ADMIN_NAME:
        return {"error": "Access denied."}, 403
    credential = request.get_json(silent=True) or {}
    challenge = session.pop("vault_auth_challenge", None)
    if not challenge:
        return {"error": "Authentication expired. Try again."}, 400
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, public_key, sign_count, device_name FROM master_vault_passkeys WHERE credential_id = %s", (credential.get("id", ""),))
        saved = cur.fetchone()
        if not saved:
            return {"error": "This device is not registered."}, 403
        verified = verify_authentication_response(
            credential=credential, expected_challenge=bytes.fromhex(challenge),
            expected_rp_id=VAULT_RP_ID, expected_origin=VAULT_ORIGIN,
            credential_public_key=bytes(saved["public_key"]),
            credential_current_sign_count=int(saved["sign_count"]),
            require_user_verification=True
        )
        cur.execute("UPDATE master_vault_passkeys SET sign_count = %s WHERE id = %s", (verified.new_sign_count, saved["id"]))
        cur.execute("""INSERT INTO master_vault_audit (actor, action, account_name, account_type)
            VALUES (%s, 'passkey_vault_unlock', %s, 'security')""", (session.get("admin"), saved["device_name"]))
        conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("Vault passkey authentication failed")
        return {"error": "Passkey verification failed."}, 400
    finally:
        conn.close()
    session["vault_unlocked_at"] = time.time()
    return {"verified": True, "redirect": url_for("master_admin_vault")}

@app.route("/master-admin/vault/passkey/<int:passkey_id>/remove", methods=["POST"])
@admin_required
def master_vault_remove_passkey(passkey_id):
    if session.get("admin") != ADMIN_NAME or not master_vault_is_unlocked():
        return "Unlock the Vault first.", 403
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM master_vault_passkeys WHERE id = %s", (passkey_id,))
        cur.execute("""INSERT INTO master_vault_audit (actor, action, account_name, account_type)
            VALUES (%s, 'passkey_removed', %s, 'security')""", (session.get("admin"), "Passkey " + str(passkey_id)))
        conn.commit()
    finally:
        conn.close()
    flash("Trusted device removed.")
    return redirect(url_for("master_vault_security"))

@app.route("/master-admin/vault/reset/<int:vault_id>", methods=["POST"])
@admin_required
def master_admin_reset_password(vault_id):
    if session.get("admin") != ADMIN_NAME or not master_vault_is_unlocked():
        return "Unlock the Master Admin Vault first.", 403
    temporary_password = secrets.token_urlsafe(9)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT account_type, account_id, name FROM master_vault_accounts WHERE id = %s AND active = TRUE", (vault_id,))
        account = cur.fetchone()
        if not account:
            flash("Vault account not found or inactive.")
            return redirect(url_for("master_admin_vault"))
        table = {"student": "students", "teacher": "teachers", "admin": "admins"}.get(account["account_type"])
        if not table:
            return "Invalid account type.", 400
        cur.execute(f"UPDATE {table} SET password = %s, must_change_password = TRUE WHERE id = %s", (generate_password_hash(temporary_password), account["account_id"]))
        if cur.rowcount != 1:
            conn.rollback()
            flash("The account no longer exists.")
            return redirect(url_for("master_admin_vault"))
        cur.execute("""INSERT INTO master_vault_audit (actor, action, account_name, account_type)
            VALUES (%s, 'password_reset', %s, %s)""", (session.get("admin"), account["name"], account["account_type"]))
        conn.commit()
    finally:
        conn.close()
    session["vault_temporary_password"] = temporary_password
    flash("Temporary password created for " + account["name"] + ". It is shown once below.")
    return redirect(url_for("master_admin_vault"))

@app.route("/change-password", methods=["GET", "POST"])
def change_password():
    account_type = session.get("password_change_type")
    if account_type not in ("student", "teacher", "admin"):
        return redirect(url_for("login"))

    if request.method == "POST":
        current_password = request.form.get("temporary_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")
        if len(new_password) < 8:
            flash("Your new password must be at least 8 characters.")
            return render_template("change_password.html")
        if new_password != confirm_password:
            flash("The new passwords do not match.")
            return render_template("change_password.html")

        account_id = session.get({"student": "student_id", "teacher": "teacher_id", "admin": None}.get(account_type))
        conn = get_db()
        try:
            cur = conn.cursor()
            if account_type == "admin":
                cur.execute("SELECT id, password FROM admins WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))", (session.get("admin"),))
            else:
                table = "students" if account_type == "student" else "teachers"
                cur.execute(f"SELECT id, password FROM {table} WHERE id = %s", (account_id,))
            row = cur.fetchone()
            if not row or not check_password_hash(row["password"], current_password):
                flash("Temporary password is incorrect.")
                return render_template("change_password.html")
            table = {"student": "students", "teacher": "teachers", "admin": "admins"}[account_type]
            cur.execute(
                f"UPDATE {table} SET password = %s, must_change_password = FALSE WHERE id = %s",
                (generate_password_hash(new_password), row["id"])
            )
            conn.commit()
        finally:
            conn.close()

        session.pop("password_change_type", None)
        flash("Your password has been changed successfully.")
        return redirect(url_for({"student": "dashboard", "teacher": "teacher", "admin": "admin"}[account_type]))

    return render_template("change_password.html")

@app.route("/logout")
def logout():
    session.clear()

    return redirect(
        url_for("login")
    )


@app.route("/dashboard")
@student_required
def dashboard():

    return render_template(
        "dashboard.html",
        student_name=session.get(
            "student_name"
        ),
        class_name=session.get(
            "class_name"
        ),
        department=session.get(
            "department"
        )
    )


@app.route("/subjects")
@student_required
def subjects():

    class_name = session.get(
        "class_name"
    )

    department = session.get(
        "department"
    )

    term = request.args.get(
        "term",
        "First Term"
    ).strip()

    if not class_name:
        flash(
            "Your class information was not found. Please log in again."
        )

        session.clear()

        return redirect(
            url_for("login")
        )

    if is_primary_class(class_name):

        department = "Primary"

    elif is_junior_class(class_name):

        department = "General"


    if term not in TERMS:
        term = "First Term"

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM subjects
            WHERE class_name = %s
              AND department = %s
              AND term = %s
            ORDER BY subject_name
            """,
            (
                class_name,
                department,
                term
            )
        )

        subject_rows = cur.fetchall()

    finally:
        conn.close()

    return render_template(
        "subjects.html",
        subjects=subject_rows,
        class_name=class_name,
        department=department,
        term=term,
        terms=TERMS
    )


def get_note_for_viewer(subject_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        if session.get("student_id"):
            class_name = session.get("class_name")
            department = session.get("department")
            if is_primary_class(class_name):
                department = "Primary"
            elif is_junior_class(class_name):
                department = "General"
            cur.execute(
                """
                SELECT id, note_path, note_filename, subject_name
                FROM subjects
                WHERE id = %s AND class_name = %s AND department = %s
                LIMIT 1
                """,
                (subject_id, class_name, department)
            )
        else:
            cur.execute(
                """
                SELECT id, note_path, note_filename, subject_name
                FROM subjects
                WHERE id = %s
                LIMIT 1
                """,
                (subject_id,)
            )
        return cur.fetchone()
    finally:
        conn.close()


@app.route("/note/<int:subject_id>")
@student_or_teacher_required
def view_note(subject_id):
    subject = get_note_for_viewer(subject_id)
    if not subject or not subject.get("note_path"):
        return ("Note not found.", 404)
    return render_template(
        "note_view.html",
        subject=subject,
        note_file_url=url_for("note_file", subject_id=subject_id),
        download_url=url_for("download_note", subject_id=subject_id)
    )


@app.route("/note-file/<int:subject_id>")
@student_or_teacher_required
def note_file(subject_id):
    subject = get_note_for_viewer(subject_id)
    if not subject or not subject.get("note_path"):
        return ("Note not found.", 404)

    try:
        filename = subject.get("note_filename") or "school-note.pdf"
        data = download_from_storage(subject["note_path"])
        if not data:
            return ("The stored note is empty.", 415)

        extension = os.path.splitext(filename)[1].lower()

        if extension == ".pdf":
            if not data.startswith(b"%PDF-"):
                return ("The stored note is not a valid PDF document.", 415)
            pdf_bytes = data

        elif extension == ".docx":
            with tempfile.TemporaryDirectory() as temp_dir:
                input_path = os.path.join(temp_dir, "school-note.docx")
                with open(input_path, "wb") as word_file:
                    word_file.write(data)

                pdf_path = convert_spreadsheet_to_pdf(input_path)
                if not pdf_path or not os.path.exists(pdf_path):
                    return ("Could not convert this Word document for preview. Please download the original file.", 500)

                with open(pdf_path, "rb") as pdf_file:
                    pdf_bytes = pdf_file.read()

            if not pdf_bytes.startswith(b"%PDF-"):
                return ("Word document conversion did not produce a valid PDF.", 500)

        else:
            return ("Unsupported note file type. Please upload a PDF or .docx file.", 415)

        response = send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=False,
            download_name=(os.path.splitext(secure_filename(filename))[0] or "school-note") + ".pdf"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, no-store"
        return response

    except Exception as e:
        print("NOTE PREVIEW ERROR:", repr(e))
        return ("Could not display this note. Please try again later.", 500)


@app.route("/download-note/<int:subject_id>")
@student_or_teacher_required
def download_note(subject_id):
    subject = get_note_for_viewer(subject_id)
    if not subject or not subject.get("note_path"):
        return ("Note not found.", 404)
    try:
        data = download_from_storage(subject["note_path"])
        filename = subject.get("note_filename") or "school-note"
        return send_file(
            io.BytesIO(data),
            mimetype=guess_type(filename)[0] or "application/octet-stream",
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        print("NOTE DOWNLOAD ERROR:", repr(e))
        return ("Could not download this note. Please try again later.", 500)


@app.route("/results")
@student_required
def results():

    student_id = session.get(
        "student_id"
    )

    term = request.args.get(
        "term",
        "All"
    ).strip()

    conn = get_db()

    try:
        cur = conn.cursor()

        if term in TERMS:

            cur.execute(
                """
                SELECT
                    id,
                    term,
                    original_filename,
                    filename
                FROM results
                WHERE student_id = %s
                  AND term = %s
                ORDER BY id DESC
                """,
                (
                    student_id,
                    term
                )
            )

        else:

            term = "All"

            cur.execute(
                """
                SELECT
                    id,
                    term,
                    original_filename,
                    filename
                FROM results
                WHERE student_id = %s
                ORDER BY id DESC
                """,
                (student_id,)
            )

        result_rows = cur.fetchall()

    finally:
        conn.close()

    conn = get_db()
    try:
        cur = conn.cursor()
        if term in TERMS:
            cur.execute("""
                SELECT d.id, d.term, s.name AS student_name, s.class_name,
                       s.department, d.published
                FROM result_drafts d JOIN students s ON s.id=d.student_id
                WHERE d.student_id=%s AND d.term=%s AND d.published=TRUE
                ORDER BY d.id DESC
            """,(student_id,term))
        else:
            cur.execute("""
                SELECT d.id, d.term, s.name AS student_name, s.class_name,
                       s.department, d.published
                FROM result_drafts d JOIN students s ON s.id=d.student_id
                WHERE d.student_id=%s AND d.published=TRUE ORDER BY d.id DESC
            """,(student_id,))
        published_results=cur.fetchall()
    finally:
        conn.close()

    return render_template("results.html", results=result_rows,
        published_results=published_results, term=term, terms=TERMS)


@app.route("/result-photo/<int:draft_id>")
def result_photo(draft_id):
    student_id = session.get("student_id")
    if not session.get("admin") and not student_id:
        return ("Login required.", 401)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT photo_path, student_id, published FROM result_drafts
            WHERE id=%s LIMIT 1
        """, (draft_id,))
        draft = cur.fetchone()
    finally:
        conn.close()
    if not draft or not draft["photo_path"]:
        return ("Photo not found.", 404)
    if not session.get("admin") and (draft["student_id"] != student_id or not draft["published"]):
        return ("Photo not found.", 404)
    try:
        data = download_from_storage(draft["photo_path"])
        content_type = guess_type(draft["photo_path"])[0] or "image/jpeg"
        return send_file(io.BytesIO(data), mimetype=content_type)
    except Exception as e:
        print("RESULT PHOTO ERROR:", repr(e))
        return ("Photo unavailable.", 404)


@app.route("/published-result/<int:draft_id>")
@student_required
def view_published_result(draft_id):
    student_id=session.get("student_id")
    conn=get_db()
    try:
        cur=conn.cursor()
        cur.execute("""
            SELECT d.*, s.name AS student_name, s.class_name, s.department
            FROM result_drafts d JOIN students s ON s.id=d.student_id
            WHERE d.id=%s AND d.student_id=%s AND d.published=TRUE LIMIT 1
        """,(draft_id,student_id))
        draft=cur.fetchone()
        if not draft: return ("Published result not found.",404)
        cur.execute("""
            SELECT subject_name,test_score,exam_score,test_score+exam_score AS total
            FROM score_entries WHERE student_id=%s AND term=%s AND class_name=%s AND department=%s
            ORDER BY subject_name
        """,(student_id,draft["term"],draft["class_name"],draft["department"]))
        scores=[]
        for row in cur.fetchall():
            total=float(row["total"]) if row["total"] is not None else None
            grade=("A1" if total>=75 else "B2" if total>=70 else "B3" if total>=65 else "C4" if total>=60 else "C5" if total>=55 else "C6" if total>=50 else "D7" if total>=45 else "E8" if total>=40 else "F9") if total is not None else "—"
            remark=("Excellent" if total>=75 else "Very Good" if total>=70 else "Good" if total>=65 else "Credit" if total>=50 else "Pass" if total>=40 else "Fail") if total is not None else "—"
            scores.append({"subject_name":row["subject_name"],"test_score":float(row["test_score"]) if row["test_score"] is not None else None,"exam_score":float(row["exam_score"]) if row["exam_score"] is not None else None,"total":total,"grade":grade,"remark":remark})
        subject_count=len(scores)
        grade_counts={g:sum(1 for x in scores if x["grade"]==g) for g in ("A1","B2","B3","C4","C5","C6","D7","E8","F9")}
        result_summary={"subject_count":subject_count,"total_test":sum(x["test_score"] or 0 for x in scores),"total_exam":sum(x["exam_score"] or 0 for x in scores),"total_obtained":sum(x["total"] or 0 for x in scores),"average":round(sum(x["total"] or 0 for x in scores)/subject_count,2) if subject_count else 0,"grade_counts":grade_counts}
    finally:
        conn.close()
    return render_template("published_result.html",draft=draft,scores=scores,summary=result_summary)


@app.route(
    "/view-result/<int:result_id>"
)
@student_required
def view_result(result_id):

    student_id = session.get(
        "student_id"
    )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM results
            WHERE id = %s
              AND student_id = %s
            LIMIT 1
            """,
            (
                result_id,
                student_id
            )
        )

        result = cur.fetchone()

    finally:

        conn.close()

    if not result:

        flash(
            "Result not found."
        )

        return redirect(
            url_for("results")
        )

    filename = result["filename"]

    extension = os.path.splitext(
        filename
    )[1].lower()

    if extension == ".pdf":

        file_type = "pdf"

        result_view_url = url_for(
            "result_file",
            filename=filename
        )

    elif extension == ".ods":

        file_type = "pdf"

        result_view_url = url_for(
            "ods_result_preview",
            result_id=result_id
        )

    elif extension in (
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp"
    ):

        file_type = "image"

        result_view_url = url_for(
            "result_file",
            filename=filename
        )

    elif extension in (
        ".csv",
        ".txt"
    ):

        file_type = "text"

        result_view_url = url_for(
            "result_file",
            filename=filename
        )

    else:

        file_type = "file"

        result_view_url = url_for(
            "result_file",
            filename=filename
        )
    return render_template(
        "view_result.html",
        result=result,
        file_type=file_type,
        result_file=result_view_url
    )



@app.route("/upload-result", methods=["POST"])
@admin_required
def upload_result():
    student_name = normalize_name(request.form.get("student_name", ""))
    term = request.form.get("term", "").strip()
    uploaded_file = request.files.get("result_file")

    if not student_name or term not in TERMS:
        flash("Enter the student's registered name and select a valid term.")
        return redirect(url_for("admin"))

    if not uploaded_file or not uploaded_file.filename:
        flash("Choose a result file to upload.")
        return redirect(url_for("admin"))

    original_filename = secure_filename(uploaded_file.filename)
    if not allowed_result_file(original_filename):
        flash("This result file type is not supported.")
        return redirect(url_for("admin"))

    file_bytes = uploaded_file.read()
    if not file_bytes:
        flash("The selected result file is empty.")
        return redirect(url_for("admin"))

    extension = original_filename.rsplit(".", 1)[1].lower()
    stored_filename = f"{uuid.uuid4().hex}.{extension}"
    file_path = storage_path(stored_filename)
    content_type = guess_type(original_filename)[0] or "application/octet-stream"

    conn = get_db()
    uploaded_to_storage = False
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, name FROM students WHERE LOWER(TRIM(name)) = LOWER(%s) LIMIT 1",
            (student_name,)
        )
        student = cur.fetchone()

        if not student:
            flash("No registered student was found with that name.")
            return redirect(url_for("admin"))

        upload_to_storage(file_path, file_bytes, content_type)
        uploaded_to_storage = True

        cur.execute(
            """
            INSERT INTO results (student_id, student_name, filename, original_filename, term)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (student["id"], student["name"], stored_filename, original_filename, term)
        )
        conn.commit()
        flash("Student result uploaded successfully.")
    except Exception as e:
        conn.rollback()
        if uploaded_to_storage:
            delete_from_storage(file_path)
        print("UPLOAD RESULT ERROR:", repr(e))
        flash("Could not upload the result. Please check the details and try again.")
    finally:
        conn.close()

    return redirect(url_for("admin"))


@app.route(
    "/result-file/<path:filename>"
)
@student_required
def result_file(filename):

    student_id = session.get(
        "student_id"
    )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM results
            WHERE filename = %s
              AND student_id = %s
            LIMIT 1
            """,
            (
                filename,
                student_id
            )
        )

        result = cur.fetchone()

    finally:

        conn.close()

    if not result:

        return (
            "Result not found.",
            404
        )

    try:

        data = download_from_storage(
            storage_path(filename)
        )

        extension = os.path.splitext(
            filename
        )[1].lower()

        # -------------------------------------------------
        # PDF
        # -------------------------------------------------

        if extension == ".pdf":

            content_type = (
                "application/pdf"
            )

            download_name = (
                os.path.splitext(
                    result["original_filename"]
                )[0]
                + ".pdf"
            )

        # -------------------------------------------------
        # IMAGES
        # -------------------------------------------------

        elif extension in (
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".webp"
        ):

            content_type = (
                guess_type(filename)[0]
                or "application/octet-stream"
            )

            download_name = (
                result["original_filename"]
            )

        # -------------------------------------------------
        # OTHER FILES
        # -------------------------------------------------

        else:

            content_type = (
                guess_type(filename)[0]
                or "application/octet-stream"
            )

            download_name = (
                result["original_filename"]
            )

        return send_file(
            io.BytesIO(data),
            mimetype=content_type,
            download_name=download_name,
            as_attachment=False
        )

    except Exception as e:

        print(
            "RESULT FILE ERROR:",
            repr(e)
        )

        return (
            "Could not open result file.",
            500
        )

@app.route(
    "/download-result/<int:result_id>"
)
@student_required
def download_result(result_id):

    student_id = session.get(
        "student_id"
    )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM results
            WHERE id = %s
              AND student_id = %s
            LIMIT 1
            """,
            (
                result_id,
                student_id
            )
        )

        result = cur.fetchone()

    finally:

        conn.close()

    if not result:

        flash(
            "Result not found."
        )

        return redirect(
            url_for("results")
        )

    filename = result["filename"]

    try:

        data = download_from_storage(
            storage_path(filename)
        )

        extension = os.path.splitext(
            filename
        )[1].lower()

        if extension == ".pdf":

            content_type = "application/pdf"

            download_name = (
                os.path.splitext(
                    result["original_filename"]
                )[0]
                + ".pdf"
            )

        else:

            content_type = (
                guess_type(filename)[0]
                or "application/octet-stream"
            )

            download_name = (
                result["original_filename"]
            )

        return send_file(
            io.BytesIO(data),
            mimetype=content_type,
            download_name=download_name,
            as_attachment=True
        )

    except Exception as e:

        print(
            "RESULT DOWNLOAD ERROR:",
            repr(e)
        )

        return (
            "Could not download result file.",
            500
        )

@app.route("/news")
@student_required
def news():

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM news
            ORDER BY id DESC
            """
        )

        news_list = cur.fetchall()

    finally:
        conn.close()

    return render_template(
        "news.html",
        news=news_list,
        back_url=url_for("dashboard"),
        back_text="Dashboard"
    )


@app.route("/teacher")
@teacher_required
def teacher():

    class_name = request.args.get(
        "class_name",
        ""
    ).strip()

    department = request.args.get(
        "department",
        ""
    ).strip()

    term = request.args.get(
        "term",
        "First Term"
    ).strip()

    if term not in TERMS:
        term = "First Term"

    if class_name not in CLASSES:
        class_name = CLASSES[0]

    if is_primary_class(class_name):

        department = "Primary"

    elif is_junior_class(class_name):

        department = "General"

    elif department not in DEPARTMENTS:

        department = "Science"


    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute("""
            SELECT class_name, department, subject_name
            FROM teacher_score_access WHERE teacher_id=%s
            ORDER BY class_name,department,subject_name
        """,(session.get("teacher_id"),))
        score_assignments=cur.fetchall()

        cur.execute(
            """
            SELECT *
            FROM subjects
            WHERE class_name = %s
              AND department = %s
              AND term = %s
            ORDER BY subject_name
            """,
            (
                class_name,
                department,
                term
            )
        )

        subject_rows = cur.fetchall()

    finally:
        conn.close()

    return render_template(
        "teacher.html",
        teacher_name=session.get(
            "teacher_name"
        ),
        subjects=subject_rows,
        class_name=class_name,
        department=department,
        term=term,
        classes=CLASSES,
        departments=DEPARTMENTS,
        terms=TERMS,
        score_assignments=score_assignments
    )


@app.route("/teacher/score-entry", methods=["GET", "POST"])
@teacher_required
def teacher_score_entry():
    teacher_id = session.get("teacher_id")
    class_name = request.values.get("class_name", "").strip().upper()
    department = request.values.get("department", "").strip()
    subject_name = request.values.get("subject_name", "").strip()
    term = request.values.get("term", "First Term").strip()
    if term not in TERMS:
        term = "First Term"

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT class_name,department,subject_name FROM teacher_score_access WHERE teacher_id=%s ORDER BY class_name,department,subject_name",(teacher_id,))
        assignments = cur.fetchall()
        allowed = next((a for a in assignments if a["class_name"]==class_name and a["department"]==department and a["subject_name"]==subject_name),None)
        if request.method == "POST":
            if not allowed:
                flash("You are not assigned to enter scores for this class and subject.")
                return redirect(url_for("teacher_score_entry"))
            cur.execute("SELECT id FROM subjects WHERE class_name=%s AND department=%s AND subject_name=%s AND term=%s LIMIT 1",(class_name,department,subject_name,term))
            if not cur.fetchone():
                flash("That subject is not available for the selected term.")
                return redirect(url_for("teacher_score_entry"))
            cur.execute("SELECT id FROM students WHERE class_name=%s AND department=%s ORDER BY name",(class_name,department))
            students=cur.fetchall()
            for student in students:
                test_raw=request.form.get("test_"+str(student["id"]),"").strip()
                exam_raw=request.form.get("exam_"+str(student["id"]),"").strip()
                try:
                    test=float(test_raw) if test_raw else None
                    exam=float(exam_raw) if exam_raw else None
                    if test is not None and not 0<=test<=40: raise ValueError()
                    if exam is not None and not 0<=exam<=60: raise ValueError()
                except ValueError:
                    conn.rollback()
                    flash("Test scores must be 0–40 and exam scores must be 0–60.")
                    return redirect(url_for("teacher_score_entry",class_name=class_name,department=department,subject_name=subject_name,term=term))
                total=test+exam if test is not None and exam is not None else None
                cur.execute("""
                    INSERT INTO score_entries(student_id,class_name,department,subject_name,term,score,test_score,exam_score,updated_by)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(student_id,class_name,department,subject_name,term)
                    DO UPDATE SET score=EXCLUDED.score,test_score=EXCLUDED.test_score,
                    exam_score=EXCLUDED.exam_score,updated_by=EXCLUDED.updated_by,updated_at=CURRENT_TIMESTAMP
                """,(student["id"],class_name,department,subject_name,term,total,test,exam,teacher_id))
            conn.commit()
            flash("Test and exam scores saved.")
            return redirect(url_for("teacher_score_entry",class_name=class_name,department=department,subject_name=subject_name,term=term))
        students=[]
        if allowed:
            cur.execute("""
                SELECT s.id,s.name,e.test_score,e.exam_score FROM students s
                LEFT JOIN score_entries e ON e.student_id=s.id AND e.class_name=%s
                AND e.department=%s AND e.subject_name=%s AND e.term=%s
                WHERE s.class_name=%s AND s.department=%s ORDER BY s.name
            """,(class_name,department,subject_name,term,class_name,department))
            students=cur.fetchall()
    finally:
        conn.close()
    class_options=sorted({a["class_name"] for a in assignments})
    return render_template("teacher_score_entry.html",assignments=assignments,class_options=class_options,
        selected_class=class_name,selected_department=department,selected_subject=subject_name,
        selected_term=term,students=students,terms=TERMS)


@app.route("/teacher/news")
@teacher_required
def teacher_news():

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM news
            ORDER BY id DESC
            """
        )

        news_list = cur.fetchall()

    finally:
        conn.close()

    return render_template(
        "news.html",
        news=news_list,
        back_url=url_for("teacher"),
        back_text="Teacher Panel"
    )


@app.route("/admin")
@admin_required
def admin():

    section = request.args.get(
        "section",
        ""
    ).strip().lower()

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            "SELECT COUNT(*) AS count FROM students"
        )
        student_count = cur.fetchone()["count"]

        cur.execute(
            "SELECT COUNT(*) AS count FROM teachers"
        )
        teacher_count = cur.fetchone()["count"]

        cur.execute(
            "SELECT COUNT(*) AS count FROM subjects"
        )
        subject_count = cur.fetchone()["count"]

        cur.execute(
            "SELECT COUNT(*) AS count FROM admins"
        )
        admin_count = cur.fetchone()["count"]

        cur.execute("""
            SELECT id, class_name, department, subject_name
            FROM subjects
            ORDER BY class_name, department, subject_name
        """)
        access_subjects = cur.fetchall()

        cur.execute("""
            SELECT a.id, a.teacher_id, t.name AS teacher_name,
                   a.class_name, a.department, a.subject_name
            FROM teacher_score_access a
            JOIN teachers t ON t.id = a.teacher_id
            ORDER BY t.name, a.class_name, a.department, a.subject_name
        """)
        teacher_score_access = cur.fetchall()

        cur.execute("""
            SELECT id, name
            FROM teachers
            ORDER BY name
        """)
        teachers = cur.fetchall()

        students = []
        subjects_list = []
        admins = []
        news_list = []

        if section == "students":

            cur.execute(
                """
                SELECT
                    id,
                    name,
                    class_name,
                    department
                FROM students
                ORDER BY name
                """
            )

            students = cur.fetchall()

        elif section == "subjects":

            cur.execute(
                """
                SELECT *
                FROM subjects
                ORDER BY
                    class_name,
                    department,
                    term,
                    subject_name
                """
            )

            subjects_list = cur.fetchall()

        elif section == "admins" and session.get("admin") == ADMIN_NAME:
            cur.execute(
                """
                SELECT id, name
                FROM admins
                ORDER BY name
                """
            )
            admins = cur.fetchall()

        elif section == "news":

            cur.execute(
                """
                SELECT
                    id,
                    title,
                    content,
                    date,
                    admin
                FROM news
                ORDER BY id DESC
                """
            )

            news_list = cur.fetchall()



    finally:
        conn.close()

    return render_template(
        "admin.html",
        section=section,
        students=students,
        teachers=teachers,
        access_subjects=access_subjects,
        teacher_score_access=teacher_score_access,
        subjects=subjects_list,
        student_count=student_count,
        teacher_count=teacher_count,
        subject_count=subject_count,
        admins=admins,
        news_list=news_list,
        admin_count=admin_count,
        admin_name=session.get("admin"),
        classes=CLASSES,
        departments=DEPARTMENTS,
        terms=TERMS
    )


@app.route("/admin/teacher-score-access", methods=["POST"])
@admin_required
def save_teacher_score_access():
    teacher_id = request.form.get("teacher_id", type=int)
    class_name = request.form.get("class_name", "").strip().upper()
    department = request.form.get("department", "").strip()
    selected_subjects = request.form.getlist("subject_names")

    if not teacher_id or class_name not in CLASSES:
        flash("Choose a valid teacher and class.")
        return redirect(url_for("admin"))

    if is_primary_class(class_name):
        department = "Primary"
    elif is_junior_class(class_name):
        department = "General"
    elif department not in ("Science", "Art", "Commercial"):
        flash("Choose a valid senior department.")
        return redirect(url_for("admin"))

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM teachers WHERE id = %s", (teacher_id,))
        if not cur.fetchone():
            flash("Teacher not found.")
            return redirect(url_for("admin"))

        cur.execute("""
            SELECT DISTINCT subject_name FROM subjects
            WHERE class_name = %s AND department = %s
        """, (class_name, department))
        valid_subjects = {row["subject_name"] for row in cur.fetchall()}
        selected_subjects = sorted(set(selected_subjects) & valid_subjects)

        cur.execute("""
            DELETE FROM teacher_score_access
            WHERE teacher_id = %s AND class_name = %s AND department = %s
        """, (teacher_id, class_name, department))

        for subject_name in selected_subjects:
            cur.execute("""
                INSERT INTO teacher_score_access
                    (teacher_id, class_name, department, subject_name)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (teacher_id, class_name, department, subject_name)
                DO NOTHING
            """, (teacher_id, class_name, department, subject_name))

        conn.commit()
        flash("Teacher score-entry access saved. The assignment applies to every term.")
    except Exception as e:
        conn.rollback()
        print("SAVE TEACHER SCORE ACCESS ERROR:", repr(e))
        flash("Could not save teacher access.")
    finally:
        conn.close()

    return redirect(url_for("admin"))


@app.route("/admin/teacher-score-access/delete", methods=["POST"])
@admin_required
def delete_teacher_score_access():
    access_id = request.form.get("access_id", type=int)
    if not access_id:
        flash("Select an access assignment to remove.")
        return redirect(url_for("admin"))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM teacher_score_access WHERE id = %s", (access_id,))
    flash("Teacher access assignment removed.")
    return redirect(url_for("admin"))


@app.route("/admin/result-drafts")
@admin_required
def admin_result_drafts():
    term = request.args.get("term", "First Term").strip()
    if term not in TERMS: term = "First Term"
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT s.id AS student_id, s.name, s.class_name, s.department,
                   d.id AS draft_id, d.attendance, d.comments, d.resumption_date,
                   d.school_days, d.published
            FROM students s LEFT JOIN result_drafts d
              ON d.student_id=s.id AND d.term=%s
            ORDER BY s.class_name,s.department,s.name
        """, (term,))
        rows=cur.fetchall()
    finally:
        conn.close()
    return render_template("admin_result_drafts.html", rows=rows, term=term, terms=TERMS)


@app.route("/admin/result-drafts/<int:student_id>", methods=["GET", "POST"])
@admin_required
def edit_result_draft(student_id):
    term=request.values.get("term","First Term").strip()
    if term not in TERMS: term="First Term"
    conn=get_db()
    try:
        cur=conn.cursor()
        cur.execute("SELECT id,name,class_name,department FROM students WHERE id=%s",(student_id,))
        student=cur.fetchone()
        if not student: return ("Student not found.",404)
        if request.method=="POST":
            attendance=request.form.get("attendance","").strip()
            comments=request.form.get("comments","").strip()
            resumption_date=request.form.get("resumption_date","").strip()
            school_days=request.form.get("school_days","").strip()
            photo = request.files.get("student_photo")
            photo_path = None
            if photo and photo.filename:
                photo_name = secure_filename(photo.filename)
                photo_ext = photo_name.rsplit(".", 1)[-1].lower() if "." in photo_name else ""
                if photo_ext not in ("jpg", "jpeg", "png", "webp"):
                    flash("Student photo must be JPG, PNG or WEBP.")
                    return redirect(url_for("edit_result_draft",student_id=student_id,term=term))
                photo_bytes = photo.read()
                if not photo_bytes:
                    flash("The selected student photo is empty.")
                    return redirect(url_for("edit_result_draft",student_id=student_id,term=term))
                photo_path = f"result-photos/{uuid.uuid4().hex}.{photo_ext}"
                upload_to_storage(photo_path, photo_bytes, guess_type(photo_name)[0] or "image/jpeg")
            try:
                days=int(school_days) if school_days else None
                attended=int(attendance) if attendance else None
                if days is not None and days < 1: raise ValueError()
                if attended is not None and attended < 0: raise ValueError()
                if attended is not None and days is not None and attended > days: raise ValueError()
            except ValueError:
                flash("Enter valid attendance: days attended cannot exceed the number of school days.")
                return redirect(url_for("edit_result_draft",student_id=student_id,term=term))
            attendance=str(attended) if attended is not None else ""
            cur.execute("""
                INSERT INTO result_drafts(student_id,term,attendance,comments,resumption_date,school_days,photo_path,published)
                VALUES(%s,%s,%s,%s,%s,%s,%s,FALSE)
                ON CONFLICT(student_id,term) DO UPDATE SET
                attendance=EXCLUDED.attendance,comments=EXCLUDED.comments,
                resumption_date=EXCLUDED.resumption_date,school_days=EXCLUDED.school_days,
                photo_path=COALESCE(EXCLUDED.photo_path,result_drafts.photo_path),
                published=FALSE,updated_at=CURRENT_TIMESTAMP
            """,(student_id,term,attendance,comments,resumption_date,days,photo_path))
            conn.commit()
            flash("Result details saved as a draft.")
            return redirect(url_for("admin_result_drafts",term=term))
        cur.execute("SELECT * FROM result_drafts WHERE student_id=%s AND term=%s",(student_id,term))
        draft=cur.fetchone()
        cur.execute("""
            SELECT subject_name,test_score,exam_score,CASE WHEN test_score IS NOT NULL AND exam_score IS NOT NULL THEN test_score+exam_score ELSE NULL END AS total FROM score_entries WHERE student_id=%s AND term=%s AND class_name=%s AND department=%s ORDER BY subject_name
        """,(student_id,term,student["class_name"],student["department"]))
        scores=cur.fetchall()
    finally:
        conn.close()
    return render_template("admin_result_draft_edit.html",student=student,draft=draft,
        scores=scores,term=term)


@app.route("/admin/result-drafts/<int:student_id>/publish", methods=["POST"])
@admin_required
def publish_result_draft(student_id):
    term=request.form.get("term","").strip()
    if term not in TERMS: return ("Invalid term.",400)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT d.id, d.attendance, d.comments, d.resumption_date, d.school_days,
                       s.class_name, s.department
                FROM result_drafts d JOIN students s ON s.id=d.student_id
                WHERE d.student_id=%s AND d.term=%s
            """,(student_id,term))
            draft=cur.fetchone()
            if not draft:
                flash("Save the result details before publishing.")
                return redirect(url_for("edit_result_draft",student_id=student_id,term=term))
            if not all([draft["attendance"], draft["comments"], draft["resumption_date"], draft["school_days"] is not None]):
                flash("Complete attendance, comments, resumption date and school days before publishing.")
                return redirect(url_for("edit_result_draft",student_id=student_id,term=term))
            cur.execute("""
                SELECT COUNT(*) AS total FROM subjects
                WHERE class_name=%s AND department=%s AND term=%s
            """,(draft["class_name"],draft["department"],term))
            required=cur.fetchone()["total"]
            cur.execute("""
                SELECT COUNT(*) AS entered FROM score_entries
                WHERE student_id=%s AND term=%s AND class_name=%s AND department=%s
                  AND test_score IS NOT NULL AND exam_score IS NOT NULL
            """,(student_id,term,draft["class_name"],draft["department"]))
            entered=cur.fetchone()["entered"]
            if required == 0 or entered < required:
                flash("Enter scores for every subject offered in this class before publishing.")
                return redirect(url_for("edit_result_draft",student_id=student_id,term=term))
            cur.execute("""
                UPDATE result_drafts SET published=TRUE,updated_at=CURRENT_TIMESTAMP
                WHERE student_id=%s AND term=%s
            """,(student_id,term))
    flash("Result published.")
    return redirect(url_for("admin_result_drafts",term=term))


@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    return redirect(
        url_for("admin")
    )


@app.route("/admin/register-admin", methods=["POST"])
@admin_required
def register_admin():
    if session.get("admin") != ADMIN_NAME:
        flash("Only the main administrator can add other administrators.")
        return redirect(url_for("admin"))

    name = request.form.get("name", "").strip()
    password = request.form.get("password", "")

    if not name or not password:
        flash("Administrator name and password are required.")
        return redirect(url_for("admin"))

    if normalize_name(name).lower() == ADMIN_NAME.lower():
        flash("That administrator name is reserved.")
        return redirect(url_for("admin"))

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO admins (name, password)
                    VALUES (%s, %s)
                    RETURNING id
                    """,
                    (normalize_name(name), generate_password_hash(password))
                )
                new_account = cur.fetchone()
                cur.execute("""
                    INSERT INTO master_vault_accounts (account_type, account_id, name)
                    VALUES ('admin', %s, %s)
                """, (new_account["id"], normalize_name(name)))

        flash("Administrator added successfully.")

    except Exception as e:
        flash(f"Could not add administrator: {e}")

    return redirect(url_for("admin"))

@app.route(
    "/admin/register-student",
    methods=["POST"]
)
@admin_required
def register_student():

    name = normalize_name(
        request.form.get(
            "name",
            ""
        )
    )

    class_name = request.form.get(
        "class_name",
        ""
    ).strip().upper()

    department = request.form.get(
        "department",
        ""
    ).strip()

    password = request.form.get(
        "password",
        ""
    )

    if not name or not class_name or not password:
        flash(
            "Please fill all required student fields."
        )

        return redirect(
            url_for("admin")
        )

    if class_name not in CLASSES:
        flash(
            "Invalid class selected."
        )

        return redirect(
            url_for("admin")
        )

    if is_primary_class(class_name):

        department = "Primary"

    elif is_junior_class(class_name):

        department = "General"

    else:

        if department not in ("Science", "Art", "Commercial"):
            flash(
                "Senior students must have Science, Art or Commercial department."
            )

            return redirect(
                url_for("admin")
            )

    hashed_password = generate_password_hash(
        password
    )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            INSERT INTO students
                (
                    name,
                    class_name,
                    department,
                    password
                )
            VALUES
                (%s, %s, %s, %s)
            RETURNING id
            """,
            (
                name,
                class_name,
                department,
                hashed_password
            )
        )
        new_account = cur.fetchone()
        cur.execute("""
            INSERT INTO master_vault_accounts (account_type, account_id, name, class_name, department)
            VALUES ('student', %s, %s, %s, %s)
        """, (new_account["id"], name, class_name, department))

        conn.commit()

        flash(
            f"Student {name} registered successfully."
        )

    except Exception as e:

        conn.rollback()

        print(
            "REGISTER STUDENT ERROR:",
            repr(e)
        )

        flash(
            "Could not register student. The name may already exist."
        )

    finally:
        conn.close()

    return redirect(
        url_for("admin")
    )


@app.route(
    "/admin/edit-student",
    methods=["POST"]
)
@admin_required
def edit_student():

    current_name = normalize_name(
        request.form.get(
            "current_name",
            ""
        )
    )

    new_name = normalize_name(
        request.form.get(
            "new_name",
            ""
        )
    )

    new_class = request.form.get(
        "class_name",
        ""
    ).strip().upper()

    new_department = request.form.get(
        "department",
        ""
    ).strip()

    new_password = request.form.get(
        "password",
        ""
    )

    if not current_name:
        flash(
            "Enter the student's currently registered name."
        )

        return redirect(
            url_for("admin")
        )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM students
            WHERE LOWER(TRIM(name))
                  = LOWER(TRIM(%s))
            LIMIT 1
            """,
            (current_name,)
        )

        student = cur.fetchone()

        if not student:
            flash(
                "Student not found."
            )

            return redirect(
                url_for("admin")
            )

        final_name = (
            new_name
            if new_name
            else student["name"]
        )

        final_class = (
            new_class
            if new_class
            else student["class_name"]
        )

        final_department = (
            new_department
            if new_department
            else student["department"]
        )

        if final_class not in CLASSES:
            flash(
                "Invalid class selected."
            )

            return redirect(
                url_for("admin")
            )

        if is_primary_class(final_class):

            final_department = "Primary"

        elif is_junior_class(final_class):

            final_department = "General"

        else:

            if final_department not in DEPARTMENTS:

                flash(
                    "Senior students must have Science, Art or Commercial department."
                )

                return redirect(
                    url_for("admin")
                )


        if final_name.lower() != student["name"].lower():

            cur.execute(
                """
                SELECT id
                FROM students
                WHERE LOWER(TRIM(name))
                      = LOWER(TRIM(%s))
                  AND id <> %s
                LIMIT 1
                """,
                (
                    final_name,
                    student["id"]
                )
            )

            existing = cur.fetchone()

            if existing:
                flash(
                    "Another student already has that name."
                )

                return redirect(
                    url_for("admin")
                )

        if new_password:

            hashed_password = generate_password_hash(
                new_password
            )

            cur.execute(
                """
                UPDATE students
                SET
                    name = %s,
                    class_name = %s,
                    department = %s,
                    password = %s
                WHERE id = %s
                """,
                (
                    final_name,
                    final_class,
                    final_department,
                    hashed_password,
                    student["id"]
                )
            )

        else:

            cur.execute(
                """
                UPDATE students
                SET
                    name = %s,
                    class_name = %s,
                    department = %s
                WHERE id = %s
                """,
                (
                    final_name,
                    final_class,
                    final_department,
                    student["id"]
                )
            )

        conn.commit()

        flash(
            f"Student {final_name} updated successfully. Existing results were kept."
        )

    except Exception as e:

        conn.rollback()

        print(
            "EDIT STUDENT ERROR:",
            repr(e)
        )

        flash(
            "Could not update student."
        )

    finally:
        conn.close()

    return redirect(
        url_for("admin")
    )


@app.route(
    "/admin/delete-student",
    methods=["POST"]
)
@admin_required
def delete_student():

    student_name = normalize_name(
        request.form.get(
            "student_name",
            ""
        )
    )

    if not student_name:
        flash(
            "Enter the student's registered name."
        )

        return redirect(
            url_for("admin")
        )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            SELECT id, name
            FROM students
            WHERE LOWER(TRIM(name))
                  = LOWER(TRIM(%s))
            LIMIT 1
            """,
            (student_name,)
        )

        student = cur.fetchone()

        if not student:
            flash(
                "Student not found."
            )

            return redirect(
                url_for("admin")
            )

        cur.execute(
            """
            SELECT filename
            FROM results
            WHERE student_id = %s
            """,
            (student["id"],)
        )

        result_files = cur.fetchall()

        cur.execute(
            """
            DELETE FROM results
            WHERE student_id = %s
            """,
            (student["id"],)
        )

        cur.execute("""
            UPDATE master_vault_accounts
            SET active = FALSE
            WHERE account_type = 'student' AND account_id = %s
        """, (student["id"],))

        cur.execute(
            """
            DELETE FROM students
            WHERE id = %s
            """,
            (student["id"],)
        )

        conn.commit()

        for result in result_files:

            delete_from_storage(
                storage_path(
                    result["filename"]
                )
            )

        flash(
            f"Student {student['name']} and their results were deleted."
        )

    except Exception as e:

        conn.rollback()

        print(
            "DELETE STUDENT ERROR:",
            repr(e)
        )

        flash(
            "Could not delete student."
        )

    finally:
        conn.close()

    return redirect(
        url_for("admin")
    )

@app.route("/admin/delete-admin/<int:admin_id>", methods=["POST"])
@admin_required
def delete_admin(admin_id):

    # ONLY the main administrator can delete administrators
    if session.get("admin") != ADMIN_NAME:
        flash("Only the main administrator can delete administrators.")
        return redirect(url_for("admin"))

    conn = get_db()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT name
            FROM admins
            WHERE id = %s
            """,
            (admin_id,)
        )

        admin = cur.fetchone()

        if not admin:
            flash("Administrator not found.")
            return redirect(
                url_for("admin", section="admins")
            )

        cur.execute("""
            UPDATE master_vault_accounts
            SET active = FALSE
            WHERE account_type = 'admin' AND account_id = %s
        """, (admin_id,))

        cur.execute(
            """
            DELETE FROM admins
            WHERE id = %s
            """,
            (admin_id,)
        )

        conn.commit()

        flash(
            f"Administrator '{admin['name']}' deleted successfully."
        )

    finally:
        conn.close()

    return redirect(
        url_for("admin", section="admins")
    )


@app.route(
    "/admin/register-teacher",
    methods=["POST"]
)
@admin_required
def register_teacher():

    name = normalize_name(
        request.form.get(
            "name",
            ""
        )
    )

    password = request.form.get(
        "password",
        ""
    )

    if not name or not password:

        flash(
            "Enter teacher name and password."
        )

        return redirect(
            url_for("admin")
        )

    hashed_password = generate_password_hash(
        password
    )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute(
            """
            INSERT INTO teachers
                (
                    name,
                    password
                )
            VALUES
                (%s, %s)
            RETURNING id
            """,
            (
                name,
                hashed_password
            )
        )
        new_account = cur.fetchone()
        cur.execute("""
            INSERT INTO master_vault_accounts (account_type, account_id, name)
            VALUES ('teacher', %s, %s)
        """, (new_account["id"], name))

        conn.commit()

        flash(
            f"Teacher {name} registered successfully."
        )

    except Exception as e:

        conn.rollback()

        print(
            "REGISTER TEACHER ERROR:",
            repr(e)
        )

        flash(
            "Could not register teacher. The name may already exist."
        )

    finally:
        conn.close()

    return redirect(
        url_for("admin")
    )


@app.route(
    "/admin/delete-teacher",
    methods=["POST"]
)
@admin_required
def delete_teacher():

    teacher_name = normalize_name(
        request.form.get(
            "teacher_name",
            ""
        )
    )

    if not teacher_name:

        flash(
            "Enter the teacher's registered name."
        )

        return redirect(
            url_for("admin")
        )

    conn = get_db()

    try:

        cur = conn.cursor()

        cur.execute("""
            UPDATE master_vault_accounts
            SET active = FALSE
            WHERE account_type = 'teacher'
              AND account_id IN (
                  SELECT id FROM teachers
                  WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))
              )
        """, (teacher_name,))

        cur.execute(
            """
            DELETE FROM teachers
            WHERE LOWER(TRIM(name))
                  = LOWER(TRIM(%s))
            """,
            (teacher_name,)
        )

        if cur.rowcount == 0:

            flash(
                "Teacher not found."
            )

        else:

            conn.commit()

            flash(
                f"Teacher {teacher_name} deleted."
            )

    except Exception as e:

        conn.rollback()

        print(
            "DELETE TEACHER ERROR:",
            repr(e)
        )

        flash(
            "Could not delete teacher."
        )

    finally:
        conn.close()

    return redirect(
        url_for("admin")
    )


@app.route(
    "/admin/add-subject",
    methods=["POST"]
)
@admin_required
def add_subject():
    subject_name = request.form.get("subject_name", "").strip()
    uploaded_file = request.files.get("note_file")
    class_name = request.form.get("class_name", "").strip().upper()
    department = request.form.get("department", "").strip()
    term = request.form.get("term", "").strip()

    if not subject_name or not class_name or not term:
        flash("Enter the subject details.")
        return redirect(url_for("admin", section="subjects"))

    if not uploaded_file or not uploaded_file.filename:
        flash("Please select a PDF or Word note file.")
        return redirect(url_for("admin", section="subjects"))

    if class_name not in CLASSES:
        flash("Invalid class.")
        return redirect(url_for("admin", section="subjects"))

    if term not in TERMS:
        flash("Invalid term.")
        return redirect(url_for("admin", section="subjects"))

    if is_primary_class(class_name):
        department = "Primary"
    elif is_junior_class(class_name):
        department = "General"
    elif department not in DEPARTMENTS:
        flash("Select a valid department.")
        return redirect(url_for("admin", section="subjects"))

    note_filename = secure_filename(uploaded_file.filename)
    extension = os.path.splitext(note_filename)[1].lower()
    if extension not in (".pdf", ".docx"):
        flash("Please upload a PDF or Word document (.docx).")
        return redirect(url_for("admin", section="subjects"))

    file_bytes = uploaded_file.read()
    if not file_bytes:
        flash("The selected note file is empty.")
        return redirect(url_for("admin", section="subjects"))

    if extension == ".pdf" and not file_bytes.startswith(b"%PDF-"):
        flash("The selected file is not a valid PDF document.")
        return redirect(url_for("admin", section="subjects"))

    if extension == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as docx_file:
                if "word/document.xml" not in docx_file.namelist():
                    raise ValueError("Missing Word document content")
                if docx_file.testzip() is not None:
                    raise ValueError("Damaged Word document")
        except Exception:
            flash("The selected file is not a valid .docx Word document.")
            return redirect(url_for("admin", section="subjects"))

    note_path = f"notes/{uuid.uuid4().hex}{extension}"
    conn = get_db()

    try:
        content_type = (
            "application/pdf" if extension == ".pdf"
            else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        upload_to_storage(note_path, file_bytes, content_type)

        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO subjects
                (subject_name, subject_link, class_name, department, term, note_path, note_filename)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (subject_name, None, class_name, department, term, note_path, note_filename)
        )
        conn.commit()
        flash("Subject and note uploaded successfully.")
    except Exception as e:
        conn.rollback()
        delete_from_storage(note_path)
        print("ADD SUBJECT ERROR:", repr(e))
        flash("Could not upload the note. Please check the details and try again.")
    finally:
        conn.close()

    return redirect(url_for("admin", section="subjects"))


@app.route("/admin/delete-subject/<int:subject_id>", methods=["POST"])
@admin_required
def delete_subject(subject_id):
    conn = get_db()
    note_path = None

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, note_path, class_name, department, subject_name
            FROM subjects
            WHERE id = %s
            LIMIT 1
            """,
            (subject_id,)
        )
        subject = cur.fetchone()

        if not subject:
            flash("Subject not found.")
            return redirect(url_for("admin", section="subjects"))

        note_path = subject["note_path"]

        cur.execute(
            "DELETE FROM subjects WHERE id = %s",
            (subject_id,)
        )

        cur.execute(
            """
            SELECT 1 FROM subjects
            WHERE class_name = %s
              AND department = %s
              AND subject_name = %s
            LIMIT 1
            """,
            (subject["class_name"], subject["department"], subject["subject_name"])
        )
        subject_still_exists = cur.fetchone()

        if not subject_still_exists:
            cur.execute(
                """
                DELETE FROM teacher_score_access
                WHERE class_name = %s
                  AND department = %s
                  AND subject_name = %s
                """,
                (subject["class_name"], subject["department"], subject["subject_name"])
            )

        conn.commit()

        if note_path:
            delete_from_storage(note_path)

        flash("Subject deleted successfully.")

    except Exception as e:
        conn.rollback()
        print("DELETE SUBJECT ERROR:", repr(e))
        flash("Could not delete the subject. Please try again.")
    finally:
        conn.close()

    return redirect(url_for("admin", section="subjects"))


@app.route("/admin/delete-subjects", methods=["POST"])
@admin_required
def delete_subjects():
    raw_ids = request.form.getlist("subject_ids")
    subject_ids = []

    for value in raw_ids:
        try:
            subject_id = int(value)
            if subject_id > 0 and subject_id not in subject_ids:
                subject_ids.append(subject_id)
        except (TypeError, ValueError):
            continue

    if not subject_ids:
        flash("Select at least one subject to delete.")
        return redirect(url_for("admin", section="subjects"))

    conn = get_db()
    note_paths = []
    deleted_count = 0

    try:
        cur = conn.cursor()
        placeholders = ", ".join(["%s"] * len(subject_ids))
        cur.execute(
            f"""
            SELECT id, note_path, class_name, department, subject_name
            FROM subjects
            WHERE id IN ({placeholders})
            """,
            tuple(subject_ids)
        )
        selected_subjects = cur.fetchall()

        if not selected_subjects:
            flash("No matching subjects were found.")
            return redirect(url_for("admin", section="subjects"))

        note_paths = [
            row["note_path"] for row in selected_subjects
            if row.get("note_path")
        ]

        found_ids = [row["id"] for row in selected_subjects]
        delete_placeholders = ", ".join(["%s"] * len(found_ids))
        cur.execute(
            f"DELETE FROM subjects WHERE id IN ({delete_placeholders})",
            tuple(found_ids)
        )
        deleted_count = cur.rowcount

        affected_subjects = {
            (row["class_name"], row["department"], row["subject_name"])
            for row in selected_subjects
        }

        for class_name, department, subject_name in affected_subjects:
            cur.execute(
                """
                SELECT 1 FROM subjects
                WHERE class_name = %s
                  AND department = %s
                  AND subject_name = %s
                LIMIT 1
                """,
                (class_name, department, subject_name)
            )
            if not cur.fetchone():
                cur.execute(
                    """
                    DELETE FROM teacher_score_access
                    WHERE class_name = %s
                      AND department = %s
                      AND subject_name = %s
                    """,
                    (class_name, department, subject_name)
                )

        conn.commit()

        for note_path in set(note_paths):
            try:
                delete_from_storage(note_path)
            except Exception as storage_error:
                print("BULK DELETE NOTE STORAGE ERROR:", repr(storage_error))

        flash(f"Successfully deleted {deleted_count} subject record(s).")

    except Exception as e:
        conn.rollback()
        print("BULK DELETE SUBJECTS ERROR:", repr(e))
        flash("Could not delete the selected subjects. Please try again.")
    finally:
        conn.close()

    return redirect(url_for("admin", section="subjects"))


@app.route("/admin/add-news", methods=["POST"])
@admin_required
def add_news():
    title = request.form.get("title", "").strip()
    content = request.form.get("content", "").strip()

    if not title or not content:
        flash("Enter both a news title and the news content.")
        return redirect(url_for("admin", section="news"))

    news_date = datetime.now().strftime("%Y-%m-%d")
    published_by = session.get("admin") or ADMIN_NAME
    conn = get_db()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO news (title, content, date, admin)
            VALUES (%s, %s, %s, %s)
            """,
            (title, content, news_date, published_by)
        )
        conn.commit()
        flash("School news published successfully.")
    except Exception as e:
        conn.rollback()
        print("ADD NEWS ERROR:", repr(e))
        flash("Could not publish the news. Please try again.")
    finally:
        conn.close()

    return redirect(url_for("admin", section="news"))


@app.route("/admin/delete-news/<int:news_id>", methods=["POST"])
@admin_required
def delete_news(news_id):
    conn = get_db()

    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM news WHERE id = %s", (news_id,))

        if cur.rowcount == 0:
            flash("News item not found.")
        else:
            conn.commit()
            flash("News item deleted successfully.")
    except Exception as e:
        conn.rollback()
        print("DELETE NEWS ERROR:", repr(e))
        flash("Could not delete the news item. Please try again.")
    finally:
        conn.close()

    return redirect(url_for("admin", section="news"))



# ---------------- FOLA AI TUTOR (FREE MULTI-SOURCE RESEARCH) ----------------
import re
from html.parser import HTMLParser
from urllib.parse import quote_plus
from urllib.request import Request, urlopen
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor


_TUTOR_STOP_WORDS = {
    "what", "is", "are", "was", "were", "the", "a", "an", "of", "in", "on",
    "to", "for", "and", "or", "by", "with", "from", "explain", "define",
    "describe", "tell", "me", "about", "please", "can", "you", "give", "show",
    "how", "does", "do", "it", "full", "details", "detail", "briefly",
    "write", "short", "note", "notes", "discuss", "state", "list", "mention",
    "according", "meaning", "importance", "uses", "examples"
}


def _tokens(value):
    return {
        word for word in re.findall(r"[a-z0-9]{2,}", (value or "").lower())
        if word not in _TUTOR_STOP_WORDS
    }


def _question_topic(question):
    """Remove instruction words and retain the actual subject being asked about."""
    words = re.findall(r"[a-z0-9]+", (question or "").lower())
    topic_words = [word for word in words if word not in _TUTOR_STOP_WORDS]
    return " ".join(topic_words).strip() or (question or "").strip()


def extract_note_text(filename, file_bytes):
    """Extract readable text from supported uploaded school-note formats."""
    ext = os.path.splitext(filename or "")[1].lower()
    pieces = []

    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(file_bytes))
        pieces = [page.extract_text() or "" for page in reader.pages]
    elif ext == ".docx":
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        pieces = [" ".join(node.itertext()) for node in root.findall(".//w:p", ns)]
    elif ext == ".pptx":
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            slides = sorted(
                [n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)],
                key=lambda n: int(re.search(r"slide(\d+)", n).group(1))
            )
            for slide in slides:
                root = ET.fromstring(archive.read(slide))
                pieces.append(" ".join(t.text or "" for t in root.iter() if t.tag.endswith("}t")))
    elif ext in {".txt", ".csv"}:
        return file_bytes.decode("utf-8-sig", errors="replace")
    elif ext in {".xlsx", ".xlsm"}:
        workbook = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                pieces.append(" ".join(str(v) for v in row if v is not None))
    elif ext == ".ods":
        for rows in read_ods(file_bytes).values():
            for row in rows:
                pieces.append(" ".join(str(v) for v in row if v is not None))
    elif ext in {".doc", ".ppt", ".xls"}:
        with tempfile.TemporaryDirectory() as temp_dir:
            input_path = os.path.join(temp_dir, "uploaded-note" + ext)
            with open(input_path, "wb") as note_file:
                note_file.write(file_bytes)
            completed = subprocess.run(
                ["soffice", "--headless", "--convert-to", "txt:Text", "--outdir", temp_dir, input_path],
                capture_output=True, text=True, timeout=25
            )
            output_path = os.path.join(temp_dir, "uploaded-note.txt")
            if completed.returncode != 0 or not os.path.exists(output_path):
                return ""
            with open(output_path, "r", encoding="utf-8", errors="replace") as text_file:
                return text_file.read()
    return "\n".join(pieces)


@lru_cache(maxsize=500)
def _cached_note_text(note_path, filename):
    """Cache extracted note text within this app process."""
    data = download_from_storage(note_path)
    if not data:
        return ""
    return extract_note_text(filename or "", data)


def _search_one_note(row, question_terms):
    try:
        content = _cached_note_text(row["note_path"], row.get("note_filename") or "")
        if not content.strip():
            return []
        found = []
        sentences = [
            re.sub(r"\s+", " ", sentence).strip()
            for sentence in re.split(r"(?<=[.!?])\s+|[\r\n]+", content)
            if 30 < len(sentence.strip()) < 900
        ]
        for sentence in sentences:
            sentence_terms = _tokens(sentence)
            overlap = len(question_terms & sentence_terms)
            required = max(1, (len(question_terms) + 1) // 2)
            if overlap < required:
                continue
            if len(question_terms) == 1:
                topic_word = next(iter(question_terms))
                definition_pattern = (
                    r"\b" + re.escape(topic_word) +
                    r"\b.{0,55}\b(is|means|refers|describes|defined|"
                    r"change|process|movement|act|study)\b"
                )
                if not re.search(definition_pattern, sentence, re.I):
                    continue
            score = overlap / max(1, len(question_terms))
            if score < 0.60:
                continue
            found.append({
                "score": score,
                "answer": sentence[:650],
                "subject": row["subject_name"],
                "class_name": row["class_name"],
                "department": row["department"],
                "term": row["term"],
                "filename": row.get("note_filename") or "Uploaded note"
            })
        return found
    except Exception as exc:
        print("AI TUTOR NOTE SEARCH ERROR:", repr(exc))
        return []


def search_uploaded_notes(question, limit=5):
    """Search notes across every class, department and term."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, subject_name, class_name, department, term, note_path, note_filename
            FROM subjects
            WHERE note_path IS NOT NULL AND TRIM(note_path) <> ''
            ORDER BY id DESC
        """)
        rows = cur.fetchall()
    finally:
        conn.close()

    terms = _tokens(question)
    if not terms:
        return []
    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = pool.map(lambda row: _search_one_note(row, terms), rows)
        matches = [match for batch in batches for match in batch]
    matches.sort(key=lambda item: item["score"], reverse=True)

    selected = []
    seen = set()
    for item in matches:
        key = item["answer"].lower()
        if key in seen:
            continue
        seen.add(key)
        selected.append(item)
        if len(selected) >= 4:
            break
    if selected and selected[0]["score"] >= 0.60:
        selected[0]["answer_text"] = " ".join(item["answer"] for item in selected)
        return selected
    return []



@lru_cache(maxsize=2)
def _get_gemini_client(api_key):
    """Reuse the Gemini client so repeated questions avoid reconnect setup."""
    from google import genai
    return genai.Client(api_key=api_key)


def generate_gemini_tutor_answer(question, chat_history=None):
    """Send each new student question directly to Gemini, without searching uploaded notes."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    previous_messages = []
    for item in (chat_history or [])[-4:]:
        role = "Student" if item.get("role") == "user" else "Fola"
        previous_messages.append(f"{role}: {item.get('content', '')}")
    history_text = "\n".join(previous_messages) or "This is the beginning of the conversation."

    prompt = f"""
You are Fola AI Tutor, an educational assistant for secondary-school students.
Answer the student's latest question directly. Use clear, accurate, age-appropriate language.
Format the answer naturally with useful headings, paragraphs, numbered steps, bullet points and examples where appropriate.
For calculations, show the working. Keep simple answers short and explain difficult topics enough to teach them.
Do not add unnecessary greetings, conclusions, signatures, provider names, watermarks, stars, or "Generated by Gemini" labels.
Do not say that you are Gemini. Do not invent facts. If the question is unclear, ask for clarification.
Use the recent conversation only when it helps answer the latest question.

Recent conversation:
{history_text}

Student's latest question:
{question}
""".strip()

    client = _get_gemini_client(api_key)
    response = client.models.generate_content(
        model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
        contents=prompt,
        config={
            "temperature": 0.2,
            "max_output_tokens": 1200,
            "thinking_config": {"thinking_level": "LOW"}
        }
    )
    answer_text = (response.text or "").strip()
    if not answer_text:
        raise RuntimeError("Gemini returned an empty answer.")

    # Remove provider labels and decorative star-only lines without removing
    # Markdown bold/italic markers used to format the actual answer.
    answer_text = re.sub(
        r"(?im)^\s*(?:[*_#-]{1,6}\s*)?(?:generated by|powered by)\s+(?:(?:google|the)\s+)?gemini\s*[*_#.!-]*\s*$",
        "",
        answer_text
    )
    answer_text = re.sub(r"(?m)^\s*(?:\*{3,}|_{3,})\s*$", "", answer_text)
    answer_text = re.sub(r"\n{3,}", "\n\n", answer_text).strip()
    if not answer_text:
        raise RuntimeError("Gemini returned an empty answer after cleanup.")

    return {
        "title": "Fola AI Tutor",
        "snippet": answer_text,
        "sources": [],
        "note_context_used": False
    }

def _http_json(url, timeout=6):
    req = Request(url, headers={
        "User-Agent": "FolaSchoolTutor/1.0 (free educational research; contact: school portal)"
    })
    with urlopen(req, timeout=timeout) as response:
        return json.loads(response.read(1800000).decode("utf-8", errors="replace"))


def _mediawiki_source(project, question):
    """Search a Wikimedia educational project and retrieve its article introduction."""
    api = "https://" + project + ".org/w/api.php"
    query = quote_plus(_question_topic(question))
    search_url = (
        api + "?action=query&list=search&format=json&utf8=1&srlimit=5&srsearch=" + query
    )
    payload = _http_json(search_url)
    topic_terms = _tokens(_question_topic(question))
    ranked = []

    for hit in payload.get("query", {}).get("search", []):
        title = hit.get("title", "")
        title_terms = _tokens(title)
        overlap = len(topic_terms & title_terms)
        score = overlap / max(1, len(topic_terms))
        if score >= 0.45:
            ranked.append((score, hit))

    ranked.sort(key=lambda item: item[0], reverse=True)
    for score, hit in ranked[:2]:
        title = hit.get("title", "").strip()
        if not title:
            continue
        extract_url = (
            api + "?action=query&prop=extracts&explaintext=1&exintro=1"
            "&format=json&redirects=1&exchars=6500&titles=" + quote_plus(title)
        )
        data = _http_json(extract_url)
        pages = data.get("query", {}).get("pages", {})
        page = next(iter(pages.values()), {})
        extract = re.sub(r"\s+", " ", page.get("extract", "")).strip()
        if len(extract) < 100:
            continue
        canonical_title = page.get("title", title)
        return {
            "title": canonical_title,
            "url": "https://" + project + ".org/wiki/" + quote_plus(canonical_title.replace(" ", "_")),
            "snippet": extract[:5200],
            "provider": project,
            "score": score
        }
    return None


class _SearchResultsParser(HTMLParser):
    """Extract titles and snippets from public DuckDuckGo and Bing result pages."""
    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.results = []
        self.current = None
        self.capture = None
        self.capture_depth = 0
        self.buffer = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "")

        if self.capture:
            self.capture_depth += 1
            return

        if self.engine == "duckduckgo":
            if tag == "a" and "result__a" in classes:
                self.current = {
                    "title": "", "url": attrs.get("href", ""),
                    "snippet": "", "provider": "DuckDuckGo"
                }
                self.results.append(self.current)
                self.capture = "title"
                self.capture_depth = 1
                self.buffer = []
            elif self.results and tag in {"a", "div", "span"} and "result__snippet" in classes:
                self.current = self.results[-1]
                self.capture = "snippet"
                self.capture_depth = 1
                self.buffer = []
        else:
            if tag == "li" and "b_algo" in classes:
                self.current = {
                    "title": "", "url": "", "snippet": "", "provider": "Bing"
                }
                self.results.append(self.current)
            elif self.current and tag == "a" and attrs.get("href", "").startswith("http"):
                self.current["url"] = attrs.get("href", "")
                self.capture = "title"
                self.capture_depth = 1
                self.buffer = []
            elif self.current and tag == "p":
                self.capture = "snippet"
                self.capture_depth = 1
                self.buffer = []

    def handle_data(self, data):
        if self.capture:
            self.buffer.append(data)

    def handle_endtag(self, tag):
        if self.capture:
            self.capture_depth -= 1
            if self.capture_depth <= 0:
                value = " ".join(" ".join(self.buffer).split())
                if self.current:
                    self.current[self.capture] = value
                self.capture = None
                self.capture_depth = 0
                self.buffer = []
        if self.engine == "bing" and tag == "li":
            self.current = None



def _search_engine_results(engine, question, limit=4):
    query = quote_plus(_question_topic(question) + " education")
    if engine == "duckduckgo":
        url = "https://html.duckduckgo.com/html/?q=" + query
    else:
        url = "https://www.bing.com/search?q=" + query
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; FolaSchoolTutor/1.0)"})
    with urlopen(req, timeout=5) as response:
        page = response.read(1200000).decode("utf-8", errors="replace")
    parser = _SearchResultsParser(engine)
    parser.feed(page)

    topic_terms = _tokens(_question_topic(question))
    useful = []
    for item in parser.results:
        title_terms = _tokens(item.get("title", ""))
        snippet_terms = _tokens(item.get("snippet", ""))
        title_match = len(topic_terms & title_terms) / max(1, len(topic_terms))
        snippet_match = len(topic_terms & snippet_terms) / max(1, len(topic_terms))
        if item.get("url", "").startswith("http") and max(title_match, snippet_match) >= 0.35:
            item["score"] = max(title_match, snippet_match)
            useful.append(item)
    useful.sort(key=lambda item: item["score"], reverse=True)
    return useful[:limit]


def _paragraphs(text):
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    return [
        part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", cleaned)
        if len(part.strip()) > 35
    ]


def _special_question_answer(question):
    """Handle well-known school question patterns with a direct structured answer."""
    normalized = re.sub(r"\s+", " ", (question or "").lower()).strip()
    if re.search(r"\b(branch|branches)\b", normalized) and re.search(r"\bchemistry\b", normalized):
        return {
            "title": "Branches of Chemistry",
            "url": "https://en.wikipedia.org/wiki/Outline_of_chemistry",
            "snippet": (
                "The branches of chemistry are the main areas into which the study of "
                "matter and its changes is divided. The commonly taught major branches are:\n\n"
                "1. Organic chemistry: the study of most carbon-containing compounds, "
                "including their structures, properties and reactions. Examples include "
                "fuels, alcohols and many substances found in living things.\n\n"
                "2. Inorganic chemistry: the study of substances that are generally not "
                "classified as organic compounds, such as metals, minerals, salts and "
                "many other compounds.\n\n"
                "3. Physical chemistry: the study of how physical principles, such as "
                "energy, temperature, rate and pressure, explain chemical substances "
                "and reactions.\n\n"
                "4. Analytical chemistry: the branch concerned with identifying what "
                "substances are present in a sample and determining how much of each "
                "substance is present.\n\n"
                "5. Biochemistry: the study of chemical substances and reactions in "
                "living organisms, including proteins, carbohydrates, fats and enzymes.\n\n"
                "Other specialised areas include environmental chemistry, nuclear "
                "chemistry and industrial chemistry. The exact grouping can vary "
                "between textbooks, but the five branches above are commonly taught "
                "as the major branches."
            ),
            "sources": [
                {
                    "title": "Outline of chemistry",
                    "url": "https://en.wikipedia.org/wiki/Outline_of_chemistry",
                    "provider": "Wikipedia"
                },
                {
                    "title": "Chemistry free textbooks",
                    "url": "https://openstax.org/subjects/science",
                    "provider": "OpenStax"
                }
            ]
        }
    return None


def _build_research_answer(question, articles, search_results):
    """Create a concise, source-grounded school explanation without an LLM."""
    topic_terms = _tokens(_question_topic(question))
    ranked_articles = []

    # A result must match the actual topic, not merely one broad word such
    # as "chemistry". For multi-word topics require at least 70% coverage.
    minimum_topic_coverage = 0.70 if len(topic_terms) > 1 else 1.0

    for article in articles:
        title_terms = _tokens(article.get("title", ""))
        text_terms = _tokens(article.get("snippet", ""))
        title_score = len(topic_terms & title_terms) / max(1, len(topic_terms))
        text_score = len(topic_terms & text_terms) / max(1, len(topic_terms))
        score = max(title_score, text_score * 0.8, article.get("score", 0))
        if (
            max(title_score, text_score) >= minimum_topic_coverage
            and score >= minimum_topic_coverage * 0.75
            and len(article.get("snippet", "")) >= 100
        ):
            article["score"] = score
            ranked_articles.append(article)

    ranked_articles.sort(key=lambda item: item["score"], reverse=True)
    if not ranked_articles:
        return None

    detailed = bool(re.search(r"\b(full details|in detail|explain|discuss)\b", question, re.I))
    max_chars = 3800 if detailed else 1800
    answer_parts = []
    used_sources = []
    used_text = set()

    for article in ranked_articles[:3]:
        paragraphs = _paragraphs(article["snippet"])
        relevant_paragraphs = []
        for paragraph in paragraphs:
            terms = _tokens(paragraph)
            overlap = len(topic_terms & terms)
            if overlap == 0:
                continue
            key = paragraph[:180].lower()
            if key in used_text:
                continue
            used_text.add(key)
            relevant_paragraphs.append(paragraph)
            if len(relevant_paragraphs) >= (3 if detailed else 2):
                break
        if relevant_paragraphs:
            answer_parts.extend(relevant_paragraphs)
            used_sources.append({
                "title": article["title"],
                "url": article["url"],
                "provider": article.get("provider", "Web")
            })
        if sum(len(part) for part in answer_parts) >= max_chars:
            break

    if not answer_parts:
        return None

    answer_text = "\n\n".join(answer_parts)
    if len(answer_text) > max_chars:
        answer_text = answer_text[:max_chars].rsplit(" ", 1)[0] + "…"

    # Search engine results are shown as additional reading, not presented as
    # verified facts or silently mixed into the answer.
    extra_sources = []
    for item in search_results:
        if len(extra_sources) >= 4:
            break
        if item.get("url") and item["url"] not in {s["url"] for s in used_sources}:
            extra_sources.append({
                "title": item.get("title") or "Search result",
                "url": item["url"],
                "provider": item.get("provider", "Web search")
            })

    return {
        "title": "Explanation: " + _question_topic(question).title(),
        "url": used_sources[0]["url"],
        "snippet": answer_text,
        "sources": used_sources + extra_sources
    }


@lru_cache(maxsize=128)
def _cached_web_research(question):
    """Query several independent free sources concurrently and cache the result."""
    direct_answer = _special_question_answer(question)
    if direct_answer:
        return direct_answer

    projects = ["en.wikipedia", "en.wikibooks", "en.wikiversity"]
    articles = []
    search_results = []

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = []
        for project in projects:
            futures.append(pool.submit(_mediawiki_source, project, question))
        futures.append(pool.submit(_search_engine_results, "duckduckgo", question))
        futures.append(pool.submit(_search_engine_results, "bing", question))

        for index, future in enumerate(futures):
            try:
                result = future.result(timeout=9)
                if index < len(projects):
                    if result:
                        articles.append(result)
                elif result:
                    search_results.extend(result)
            except Exception as exc:
                print("AI TUTOR SOURCE UNAVAILABLE:", repr(exc))

    # OpenStax is a useful free textbook library. Its search page is included
    # as a further-reading option; no private API or paid key is required.
    openstax_url = "https://openstax.org/search?query=" + quote_plus(_question_topic(question))
    search_results.insert(0, {
        "title": "OpenStax free textbooks: " + _question_topic(question),
        "url": openstax_url,
        "provider": "OpenStax"
    })

    answer = _build_research_answer(question, articles, search_results)
    if answer:
        return answer

    # Do not fabricate an answer from search-result titles or incomplete snippets.
    return {
        "title": "More educational search results",
        "url": "https://www.google.com/search?q=" + quote_plus(_question_topic(question) + " education"),
        "snippet": (
            "I could not retrieve enough reliable article text to write an accurate answer. "
            "Use the additional search links below to review educational sources."
        ),
        "sources": [
            {"title": "Google search", "url": "https://www.google.com/search?q=" + quote_plus(_question_topic(question)), "provider": "Google"},
            {"title": "Bing search", "url": "https://www.bing.com/search?q=" + quote_plus(_question_topic(question)), "provider": "Bing"},
            {"title": "DuckDuckGo search", "url": "https://duckduckgo.com/?q=" + quote_plus(_question_topic(question)), "provider": "DuckDuckGo"},
            {"title": "OpenStax textbooks", "url": openstax_url, "provider": "OpenStax"}
        ] + [
            {"title": item.get("title", "Search result"), "url": item["url"], "provider": item.get("provider", "Web")}
            for item in search_results if item.get("url")
        ][:4]
    }


def search_google_web(question, limit=5):
    """Compatibility wrapper retained for the existing tutor route."""
    try:
        result = _cached_web_research(question.strip())
        return [result] if result else []
    except Exception as exc:
        print("AI TUTOR MULTI-SOURCE SEARCH ERROR:", repr(exc))
        return []


def _ai_tutor_owner():
    if session.get("student_id"):
        return "student", int(session["student_id"])
    if session.get("teacher_id"):
        return "teacher", int(session["teacher_id"])
    return None, None


def _get_owned_tutor_chat(chat_id):
    owner_type, owner_id = _ai_tutor_owner()
    if not owner_type:
        return None
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM ai_tutor_chats WHERE id = %s AND owner_type = %s AND owner_id = %s LIMIT 1", (chat_id, owner_type, owner_id))
        return cur.fetchone()
    finally:
        conn.close()


def _list_tutor_chats():
    owner_type, owner_id = _ai_tutor_owner()
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, title, created_at, updated_at FROM ai_tutor_chats WHERE owner_type = %s AND owner_id = %s ORDER BY updated_at DESC, id DESC", (owner_type, owner_id))
        return cur.fetchall()
    finally:
        conn.close()


def _render_tutor_chat(chat_id=None, search_error=""):
    chats = _list_tutor_chats()
    active_chat = _get_owned_tutor_chat(chat_id) if chat_id else None
    messages = []
    if active_chat:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("SELECT id, role, content, created_at FROM ai_tutor_messages WHERE chat_id = %s ORDER BY created_at ASC, id ASC", (chat_id,))
            messages = cur.fetchall()
        finally:
            conn.close()
        for item in messages:
            if item["role"] == "assistant":
                rendered = markdown.markdown(item["content"], extensions=["extra", "sane_lists"])
                item["html"] = bleach.clean(rendered, tags={"p", "br", "strong", "em", "h1", "h2", "h3", "h4", "ul", "ol", "li", "blockquote", "code", "pre", "hr", "a", "table", "thead", "tbody", "tr", "th", "td"}, attributes={"a": ["href", "title"]}, protocols=["http", "https"], strip=True)
    return render_template("ai_tutor.html", chats=chats, active_chat=active_chat, messages=messages, search_error=search_error)


@app.route("/ai-tutor")
@student_or_teacher_required
def ai_tutor():
    chats = _list_tutor_chats()
    if chats:
        return redirect(url_for("ai_tutor_chat", chat_id=chats[0]["id"]))
    return _render_tutor_chat()


@app.route("/ai-tutor/new", methods=["POST"])
@student_or_teacher_required
def ai_tutor_new_chat():
    owner_type, owner_id = _ai_tutor_owner()
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("INSERT INTO ai_tutor_chats (owner_type, owner_id, title) VALUES (%s, %s, 'New chat') RETURNING id", (owner_type, owner_id))
        chat_id = cur.fetchone()["id"]
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("ai_tutor_chat", chat_id=chat_id))


@app.route("/ai-tutor/<int:chat_id>", methods=["GET", "POST"])
@student_or_teacher_required
def ai_tutor_chat(chat_id):
    chat = _get_owned_tutor_chat(chat_id)
    if not chat:
        return ("Conversation not found.", 404)
    search_error = ""
    if request.method == "POST":
        question = request.form.get("question", "").strip()
        if len(question) < 2:
            search_error = "Please enter a question."
        elif len(question) > 500:
            search_error = "Please keep your question under 500 characters."
        else:
            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("SELECT role, content FROM ai_tutor_messages WHERE chat_id = %s ORDER BY created_at DESC, id DESC LIMIT 6", (chat_id,))
                history = list(reversed(cur.fetchall()))
                cur.execute("INSERT INTO ai_tutor_messages (chat_id, role, content) VALUES (%s, 'user', %s)", (chat_id, question))
                if chat["title"] == "New chat":
                    title = question[:55].strip() + ("..." if len(question) > 55 else "")
                    cur.execute("UPDATE ai_tutor_chats SET title = %s WHERE id = %s", (title, chat_id))
                conn.commit()
            finally:
                conn.close()

            try:
                answer = generate_gemini_tutor_answer(question, chat_history=history)
                answer_text = answer.get("snippet", "")
            except Exception as exc:
                print("GEMINI AI TUTOR ERROR:", repr(exc))
                answer_text = "I'm having trouble connecting to the AI tutor right now. Please try again in a moment."
                search_error = "Gemini is temporarily unavailable. Please try again shortly."

            conn = get_db()
            try:
                cur = conn.cursor()
                cur.execute("INSERT INTO ai_tutor_messages (chat_id, role, content) VALUES (%s, 'assistant', %s)", (chat_id, answer_text))
                cur.execute("UPDATE ai_tutor_chats SET updated_at = CURRENT_TIMESTAMP WHERE id = %s", (chat_id,))
                conn.commit()
            finally:
                conn.close()
            return redirect(url_for("ai_tutor_chat", chat_id=chat_id))
    return _render_tutor_chat(chat_id, search_error)


@app.route("/ai-tutor/<int:chat_id>/rename", methods=["POST"])
@student_or_teacher_required
def ai_tutor_rename_chat(chat_id):
    if not _get_owned_tutor_chat(chat_id):
        return ("Conversation not found.", 404)
    title = request.form.get("title", "").strip()[:80]
    if title:
        owner_type, owner_id = _ai_tutor_owner()
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE ai_tutor_chats SET title = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND owner_type = %s AND owner_id = %s", (title, chat_id, owner_type, owner_id))
            conn.commit()
        finally:
            conn.close()
    return redirect(url_for("ai_tutor_chat", chat_id=chat_id))


@app.route("/ai-tutor/<int:chat_id>/delete", methods=["POST"])
@student_or_teacher_required
def ai_tutor_delete_chat(chat_id):
    if not _get_owned_tutor_chat(chat_id):
        return ("Conversation not found.", 404)
    owner_type, owner_id = _ai_tutor_owner()
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM ai_tutor_chats WHERE id = %s AND owner_type = %s AND owner_id = %s", (chat_id, owner_type, owner_id))
        conn.commit()
    finally:
        conn.close()
    chats = _list_tutor_chats()
    if chats:
        return redirect(url_for("ai_tutor_chat", chat_id=chats[0]["id"]))
    return redirect(url_for("ai_tutor"))


# ---------------- END FOLA AI TUTOR ----------------





if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
