"""Hospital Management System - FastAPI backend.

Production features:
- JWT authentication (HS256, PyJWT) with a seeded default admin user.
- Passwords hashed with hashlib.pbkdf2_hmac (per-user random salt).
- Pydantic validation on every create/update payload.
- SQLite with foreign keys enforced, unique checks and clear HTTP errors.
- Paginated / searchable / sortable list endpoints and CSV export.

Configuration is read from environment variables (see .env.example in the
project root). A local .env file next to this file or in the project root is
loaded automatically if present; real environment variables take precedence.
"""

import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone

import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from typing import Annotated, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    """Minimal .env loader (no extra dependency). Existing env vars win."""
    for path in (os.path.join(BASE_DIR, ".env"),
                 os.path.join(os.path.dirname(BASE_DIR), ".env")):
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()

APP_NAME = "Hospital Management System"
MAIN_ENTITY = "patients"

_db_env = os.environ.get("APP_DB_PATH", "").strip()
DB_PATH = _db_env if os.path.isabs(_db_env) else os.path.join(BASE_DIR, _db_env or "app.db")

JWT_SECRET = os.environ.get("JWT_SECRET", "dev-secret-change-me-in-production")
JWT_ALGORITHM = "HS256"
try:
    JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "480"))
except ValueError:
    JWT_EXPIRE_MINUTES = 480
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]

# entity -> list of (column, sqlite type)
ENTITIES = {'patients': [('name', 'TEXT'), ('age', 'INTEGER'), ('gender', 'TEXT'), ('phone', 'TEXT'), ('blood_group', 'TEXT'), ('condition', 'TEXT'), ('address', 'TEXT'), ('admission_date', 'TEXT'), ('status', 'TEXT')], 'doctors': [('name', 'TEXT'), ('specialization', 'TEXT'), ('phone', 'TEXT'), ('email', 'TEXT'), ('fee', 'REAL'), ('availability', 'TEXT')], 'appointments': [('patient_id', 'INTEGER'), ('doctor_id', 'INTEGER'), ('date', 'TEXT'), ('time', 'TEXT'), ('reason', 'TEXT'), ('status', 'TEXT')], 'bills': [('patient_id', 'INTEGER'), ('description', 'TEXT'), ('amount', 'REAL'), ('paid_amount', 'REAL'), ('status', 'TEXT'), ('date', 'TEXT')]}

# column -> referenced table (foreign keys)
FK_MAP = {'patient_id': 'patients', 'doctor_id': 'doctors'}

# entity -> [(column, human label)] that must be unique when non-empty
UNIQUE_FIELDS = {'patients': [('phone', 'Phone number')], 'doctors': [('email', 'Email')]}
UNIQUE_INDEXES = ["CREATE UNIQUE INDEX IF NOT EXISTS idx_patients_phone ON patients(phone) WHERE phone <> ''", "CREATE UNIQUE INDEX IF NOT EXISTS idx_doctors_email ON doctors(email) WHERE email <> ''"]


def d(offset=0):
    """ISO date offset from today, used by seed data so 'today' views work."""
    return (date.today() + timedelta(days=offset)).isoformat()


SEED = {
    "patients": [
        ("Muhammad Aslam", 58, "Male", "0300-1234567", "B+", "Hypertension", "Gulgasht Colony, Multan", d(-3), "Admitted"),
        ("Shazia Bibi", 34, "Female", "0301-2345678", "O+", "Dengue Fever", "Model Town, Lahore", d(-2), "Admitted"),
        ("Rana Naveed", 45, "Male", "0321-3456789", "A+", "Diabetes Review", "Satellite Town, Rawalpindi", d(-5), "Outpatient"),
        ("Nazia Parveen", 29, "Female", "0333-4567890", "AB+", "Pregnancy Checkup", "Johar Town, Lahore", d(-1), "Outpatient"),
        ("Chaudhry Allah Ditta", 67, "Male", "0345-5678901", "O-", "Chest Pain", "Cantonment, Multan", d(0), "Admitted"),
        ("Kiran Fatima", 22, "Female", "0302-6789012", "B-", "Asthma", "Shah Rukn-e-Alam, Multan", d(-4), "Outpatient"),
        ("Malik Shahid", 51, "Male", "0312-7890123", "A-", "Kidney Stones", "Bosan Road, Multan", d(-6), "Admitted"),
        ("Rukhsana Begum", 61, "Female", "0308-8901234", "B+", "Arthritis", "Wapda Town, Lahore", d(-8), "Discharged"),
        ("Adnan Yousaf", 38, "Male", "0322-9012345", "O+", "Fractured Arm", "New Multan, Multan", d(-2), "Admitted"),
        ("Sana Iqbal", 26, "Female", "0336-0123456", "A+", "Thyroid", "Qasim Bela, Multan", d(0), "Outpatient"),
    ],
    "doctors": [
        ("Dr. Ahmed Nawaz", "Cardiology", "0300-7654321", "ahmed.nawaz@hospital.pk", 3000, "Morning"),
        ("Dr. Fatima Zahra", "Gynaecology", "0321-6543210", "fatima.zahra@hospital.pk", 2500, "Evening"),
        ("Dr. Imran Saleem", "General Physician", "0333-5432109", "imran.saleem@hospital.pk", 1500, "Both"),
        ("Dr. Ayesha Siddiqui", "Paediatrics", "0345-4321098", "ayesha.s@hospital.pk", 2000, "Morning"),
        ("Dr. Kamran Asif", "Orthopaedics", "0302-3210987", "kamran.asif@hospital.pk", 2800, "Evening"),
        ("Dr. Hina Raza", "Dermatology", "0312-2109876", "hina.raza@hospital.pk", 2200, "Both"),
    ],
    "appointments": [
        (1, 1, d(0), "10:00", "BP and ECG follow-up", "Scheduled"),
        (2, 3, d(0), "11:00", "Dengue platelet review", "Scheduled"),
        (4, 2, d(0), "12:30", "Monthly pregnancy checkup", "Scheduled"),
        (5, 1, d(0), "09:30", "Chest pain assessment", "Completed"),
        (10, 3, d(0), "14:00", "Thyroid report review", "Scheduled"),
        (3, 3, d(1), "10:30", "Diabetes HbA1c review", "Scheduled"),
        (6, 3, d(1), "11:30", "Asthma inhaler review", "Scheduled"),
        (9, 5, d(1), "13:00", "Fracture X-ray review", "Scheduled"),
        (7, 3, d(-1), "10:00", "Kidney stone ultrasound", "Completed"),
        (8, 5, d(-1), "12:00", "Knee pain consultation", "Completed"),
    ],
    "bills": [
        (1, "Cardiology consultation + ECG + ward charges", 18500, 18500, "Paid", d(-1)),
        (2, "Dengue treatment + CBC tests + ward charges", 24000, 12000, "Partial", d(-1)),
        (3, "General consultation + HbA1c lab test", 3500, 3500, "Paid", d(-2)),
        (4, "Gynaecology consultation + ultrasound", 5500, 0, "Unpaid", d(0)),
        (5, "Emergency consultation + ECG + troponin test", 9800, 9800, "Paid", d(0)),
        (7, "Ultrasound + medicines + ward charges", 16750, 5000, "Partial", d(-2)),
        (8, "Orthopaedic consultation + X-ray", 4800, 4800, "Paid", d(-3)),
        (9, "Emergency care + plaster + X-ray", 11200, 0, "Unpaid", d(-1)),
    ],
}


# --------------------------------------------------------------------------
# Password hashing (pbkdf2_hmac + random salt) and JWT helpers
# --------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    iterations = 260_000
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), iterations
    ).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _algo, iterations, salt, digest = stored.split("$")
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)
        ).hex()
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(candidate, digest)


def create_access_token(user: dict) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user["id"]),
        "username": user["username"],
        "role": user.get("role", "admin"),
        "iat": now,
        "exp": now + timedelta(minutes=JWT_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(authorization: Optional[str] = Header(default=None)) -> dict:
    """Dependency protecting every /api route except health and login."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            401, "Authentication required. Please log in.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Session expired. Please log in again.",
                            headers={"WWW-Authenticate": "Bearer"})
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid authentication token.",
                            headers={"WWW-Authenticate": "Bearer"})
    conn = db()
    row = conn.execute(
        "SELECT id, username, role FROM users WHERE id = ?", (payload.get("sub"),)
    ).fetchone()
    conn.close()
    if row is None:
        raise HTTPException(401, "User no longer exists. Please log in again.",
                            headers={"WWW-Authenticate": "Bearer"})
    return dict(row)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
def db():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "username TEXT NOT NULL UNIQUE, "
        "password_hash TEXT NOT NULL, "
        "role TEXT NOT NULL DEFAULT 'admin', "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    for entity, cols in ENTITIES.items():
        defs = []
        for name, typ in cols:
            definition = f"{name} {typ}"
            if name in FK_MAP:
                definition += f" REFERENCES {FK_MAP[name]}(id)"
            defs.append(definition)
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {entity} "
            f"(id INTEGER PRIMARY KEY AUTOINCREMENT, {', '.join(defs)})"
        )
    for statement in UNIQUE_INDEXES:
        try:
            conn.execute(statement)
        except sqlite3.IntegrityError:
            # Pre-existing database already contains duplicates; the API-level
            # duplicate checks still protect new writes.
            pass
    for entity, cols in ENTITIES.items():
        count = conn.execute(f"SELECT COUNT(*) FROM {entity}").fetchone()[0]
        if count == 0 and entity in SEED:
            names = [c[0] for c in cols]
            placeholders = ", ".join("?" for _ in names)
            conn.executemany(
                f"INSERT INTO {entity} ({', '.join(names)}) VALUES ({placeholders})",
                SEED[entity],
            )
    admin = conn.execute(
        "SELECT id FROM users WHERE username = ?", (ADMIN_USERNAME,)
    ).fetchone()
    if admin is None:
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
            (ADMIN_USERNAME, hash_password(ADMIN_PASSWORD)),
        )
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------
# Validation models (Pydantic)
# --------------------------------------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[0-9+\-\s()]{7,20}$")


def _check_email(value: str) -> str:
    if value and not EMAIL_RE.match(value):
        raise ValueError("must be a valid email address")
    return value


def _check_phone(value: str) -> str:
    if value and not PHONE_RE.match(value):
        raise ValueError("must be a valid phone number (7-20 digits, +, - or spaces)")
    return value


def _check_optional_date(value: str) -> str:
    if value:
        try:
            date.fromisoformat(value)
        except ValueError:
            raise ValueError("must be a valid date in YYYY-MM-DD format")
    return value


def _check_required_date(value: str) -> str:
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError("must be a valid date in YYYY-MM-DD format")
    return value


def _check_time(value: str) -> str:
    if value and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", value):
        raise ValueError("must be a valid time in HH:MM format")
    return value


OptionalEmail = Annotated[str, AfterValidator(_check_email)]
OptionalPhone = Annotated[str, AfterValidator(_check_phone)]
OptionalDate = Annotated[str, AfterValidator(_check_optional_date)]
RequiredDate = Annotated[str, AfterValidator(_check_required_date)]
OptionalTime = Annotated[str, AfterValidator(_check_time)]


class BaseIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


class LoginIn(BaseIn):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class PatientIn(BaseIn):
    name: str = Field(min_length=2, max_length=100)
    age: int = Field(default=0, ge=0, le=150)
    gender: str = Field(default="", pattern=r"^(Male|Female)?$")
    phone: OptionalPhone = Field(default="", max_length=20)
    blood_group: str = Field(default="", pattern=r"^(A\+|A-|B\+|B-|AB\+|AB-|O\+|O-)?$")
    condition: str = Field(default="", max_length=200)
    address: str = Field(default="", max_length=300)
    admission_date: OptionalDate = ""
    status: str = Field(default="Outpatient", pattern=r"^(Admitted|Outpatient|Discharged)$")


class DoctorIn(BaseIn):
    name: str = Field(min_length=2, max_length=100)
    specialization: str = Field(min_length=1, max_length=100)
    phone: OptionalPhone = Field(default="", max_length=20)
    email: OptionalEmail = Field(default="", max_length=150)
    fee: float = Field(default=0, ge=0, le=10_000_000)
    availability: str = Field(default="Morning", pattern=r"^(Morning|Evening|Both)$")


class AppointmentIn(BaseIn):
    patient_id: int = Field(gt=0)
    doctor_id: int = Field(gt=0)
    date: RequiredDate
    time: OptionalTime = Field(min_length=5, max_length=5)
    reason: str = Field(default="", max_length=300)
    status: str = Field(default="Scheduled", pattern=r"^(Scheduled|Completed|Cancelled)$")


class BillIn(BaseIn):
    patient_id: int = Field(gt=0)
    description: str = Field(min_length=1, max_length=500)
    amount: float = Field(default=0, ge=0, le=100_000_000)
    paid_amount: float = Field(default=0, ge=0, le=100_000_000)
    status: str = Field(default="Unpaid", pattern=r"^(Paid|Partial|Unpaid)$")
    date: OptionalDate = ""

    @model_validator(mode="after")
    def paid_not_above_amount(self):
        if self.paid_amount > self.amount:
            raise ValueError("paid_amount cannot be greater than amount")
        return self


ENTITY_MODELS = {
    "patients": PatientIn,
    "doctors": DoctorIn,
    "appointments": AppointmentIn,
    "bills": BillIn,
}


class AttendanceRecordIn(BaseIn):
    student_id: int = Field(gt=0)
    status: str = Field(default="Present", pattern="^(Present|Absent|Leave)$")


class AttendanceMarkIn(BaseIn):
    date: RequiredDate
    records: list[AttendanceRecordIn] = Field(min_length=1)


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
app = FastAPI(title=APP_NAME)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
init_db()


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    parts = []
    for err in exc.errors():
        field = ".".join(str(p) for p in err.get("loc", []) if p != "body") or "input"
        parts.append(f"{field}: {err.get('msg', 'invalid value')}")
    return JSONResponse(status_code=422, content={"detail": "; ".join(parts)})


@app.get("/api/health")
def health():
    return {"status": "ok", "app": APP_NAME, "database": "sqlite"}


@app.post("/api/auth/login")
def login(payload: LoginIn):
    conn = db()
    row = conn.execute(
        "SELECT id, username, password_hash, role FROM users WHERE username = ?",
        (payload.username,),
    ).fetchone()
    conn.close()
    if row is None or not verify_password(payload.password, row["password_hash"]):
        raise HTTPException(401, "Invalid username or password.")
    user = {"id": row["id"], "username": row["username"], "role": row["role"]}
    return {
        "access_token": create_access_token(user),
        "token_type": "bearer",
        "expires_in_minutes": JWT_EXPIRE_MINUTES,
        "user": user,
    }


@app.get("/api/auth/me")
def me(user: dict = Depends(get_current_user)):
    return user


@app.get("/api/dashboard", dependencies=[Depends(get_current_user)])
def dashboard():
    conn = db()
    counts = {
        e: conn.execute(f"SELECT COUNT(*) FROM {e}").fetchone()[0]
        for e in ENTITIES
    }
    collected = conn.execute(
        "SELECT COALESCE(SUM(paid_amount),0) FROM bills"
    ).fetchone()[0]
    pending = conn.execute(
        "SELECT COALESCE(SUM(amount-paid_amount),0) FROM bills"
    ).fetchone()[0]
    today_appts = conn.execute(
        "SELECT COUNT(*) FROM appointments WHERE date=? AND status='Scheduled'",
        (d(0),),
    ).fetchone()[0]
    admitted = conn.execute(
        "SELECT COUNT(*) FROM patients WHERE status='Admitted'"
    ).fetchone()[0]
    chart_rows = conn.execute(
        "SELECT doc.name AS name, COUNT(*) AS n FROM appointments a "
        "JOIN doctors doc ON doc.id = a.doctor_id "
        "GROUP BY doc.name ORDER BY n DESC"
    ).fetchall()
    recent = conn.execute(
        "SELECT name, condition, status FROM patients ORDER BY id DESC LIMIT 5"
    ).fetchall()
    conn.close()
    return {
        "counts": counts,
        "sums": [
            {"label": "Revenue Collected", "value": collected, "format": "currency"},
            {"label": "Pending Payments", "value": pending, "format": "currency"},
            {"label": "Appointments Today", "value": today_appts, "format": "number"},
            {"label": "Patients Admitted", "value": admitted, "format": "number"},
        ],
        "chart": {
            "title": "Appointments by Doctor",
            "data": [{"label": r["name"], "value": r["n"]} for r in chart_rows],
        },
        "recent": {
            "title": "Recently Registered Patients",
            "items": [
                {
                    "title": r["name"],
                    "subtitle": r["condition"],
                    "meta": r["status"],
                }
                for r in recent
            ],
        },
    }


def apply_domain_rules(entity, data):
    """Derived fields kept from the original app (status / grade)."""
    if entity in ("fees", "bills"):
        if data["paid_amount"] >= data["amount"] and data["amount"] > 0:
            data["status"] = "Paid"
        elif data["paid_amount"] > 0:
            data["status"] = "Partial"
        else:
            data["status"] = "Unpaid"
    if entity == "results" and data.get("total_marks"):
        pct = data["marks_obtained"] / data["total_marks"] * 100
        data["grade"] = (
            "A+" if pct >= 90 else "A" if pct >= 80 else "B" if pct >= 70
            else "C" if pct >= 60 else "D" if pct >= 50 else "F"
        )
    return data


def validate_references(conn, entity, data):
    for name, _typ in ENTITIES[entity]:
        if name in FK_MAP:
            ref_id = data.get(name)
            exists = conn.execute(
                f"SELECT id FROM {FK_MAP[name]} WHERE id = ?", (ref_id,)
            ).fetchone()
            if exists is None:
                raise HTTPException(
                    400, f"{name} {ref_id} does not exist. "
                         f"Please choose a valid {FK_MAP[name][:-1]}."
                )


def validate_unique(conn, entity, data, exclude_id=None):
    for column, label in UNIQUE_FIELDS.get(entity, []):
        value = data.get(column)
        if value in (None, ""):
            continue
        query = f"SELECT id FROM {entity} WHERE {column} = ?"
        params = [value]
        if exclude_id is not None:
            query += " AND id != ?"
            params.append(exclude_id)
        if conn.execute(query, params).fetchone() is not None:
            raise HTTPException(409, f"{label} '{value}' already exists.")


@app.get(f"/api/{MAIN_ENTITY}/export.csv")
def export_main_csv(search: str = "", user: dict = Depends(get_current_user)):
    cols = ["id"] + [c[0] for c in ENTITIES[MAIN_ENTITY]]
    conn = db()
    if search.strip():
        text_cols = [c[0] for c in ENTITIES[MAIN_ENTITY] if c[1] == "TEXT"]
        where = " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in text_cols)
        term = "%" + search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = conn.execute(
            f"SELECT * FROM {MAIN_ENTITY} WHERE {where} ORDER BY id ASC",
            [term] * len(text_cols),
        ).fetchall()
    else:
        rows = conn.execute(f"SELECT * FROM {MAIN_ENTITY} ORDER BY id ASC").fetchall()
    conn.close()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(cols)
    for row in rows:
        writer.writerow([row[c] for c in cols])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{MAIN_ENTITY}.csv"'
        },
    )


def register_crud(entity):
    cols = [c[0] for c in ENTITIES[entity]]
    model_cls = ENTITY_MODELS[entity]

    async def list_rows(
        page: int = Query(1, ge=1),
        page_size: int = Query(10, ge=1, le=100),
        search: str = "",
        q: str = "",
        sort_by: str = "id",
        sort_dir: str = "desc",
        user: dict = Depends(get_current_user),
    ):
        term = (search or q).strip()
        if sort_by not in cols + ["id"]:
            raise HTTPException(
                400, f"Invalid sort_by '{sort_by}'. Allowed: {', '.join(['id'] + cols)}"
            )
        direction = sort_dir.lower()
        if direction not in ("asc", "desc"):
            raise HTTPException(400, "sort_dir must be 'asc' or 'desc'.")
        where, params = "", []
        if term:
            text_cols = [c[0] for c in ENTITIES[entity] if c[1] == "TEXT"]
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where = " WHERE " + " OR ".join(
                f"{c} LIKE ? ESCAPE '\\'" for c in text_cols
            )
            params = [f"%{escaped}%"] * len(text_cols)
        conn = db()
        total = conn.execute(
            f"SELECT COUNT(*) FROM {entity}{where}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM {entity}{where} "
            f"ORDER BY {sort_by} {direction.upper()}, id {direction.upper()} "
            f"LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
        conn.close()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    async def create_row(payload: model_cls, user: dict = Depends(get_current_user)):
        data = apply_domain_rules(entity, payload.model_dump())
        conn = db()
        try:
            validate_references(conn, entity, data)
            validate_unique(conn, entity, data)
            cur = conn.execute(
                f"INSERT INTO {entity} ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' for _ in cols)})",
                [data[c] for c in cols],
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            conn.close()
            raise HTTPException(409, f"Could not create record: {exc}")
        except HTTPException:
            conn.close()
            raise
        row = conn.execute(
            f"SELECT * FROM {entity} WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        conn.close()
        return dict(row)

    async def update_row(row_id: int, payload: model_cls,
                         user: dict = Depends(get_current_user)):
        data = apply_domain_rules(entity, payload.model_dump())
        conn = db()
        exists = conn.execute(
            f"SELECT id FROM {entity} WHERE id = ?", (row_id,)
        ).fetchone()
        if not exists:
            conn.close()
            raise HTTPException(404, "Record not found.")
        try:
            validate_references(conn, entity, data)
            validate_unique(conn, entity, data, exclude_id=row_id)
            assignments = ", ".join(f"{c} = ?" for c in cols)
            conn.execute(
                f"UPDATE {entity} SET {assignments} WHERE id = ?",
                [data[c] for c in cols] + [row_id],
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            conn.close()
            raise HTTPException(409, f"Could not update record: {exc}")
        except HTTPException:
            conn.close()
            raise
        row = conn.execute(
            f"SELECT * FROM {entity} WHERE id = ?", (row_id,)
        ).fetchone()
        conn.close()
        return dict(row)

    async def delete_row(row_id: int, user: dict = Depends(get_current_user)):
        conn = db()
        try:
            cur = conn.execute(f"DELETE FROM {entity} WHERE id = ?", (row_id,))
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            conn.close()
            raise HTTPException(
                409, "Cannot delete this record because other records refer to it."
            )
        conn.close()
        if cur.rowcount == 0:
            raise HTTPException(404, "Record not found.")
        return {"deleted": True, "id": row_id}

    app.get(f"/api/{entity}")(list_rows)
    app.post(f"/api/{entity}", status_code=201)(create_row)
    app.put(f"/api/{entity}/{{row_id}}")(update_row)
    app.delete(f"/api/{entity}/{{row_id}}")(delete_row)

    if entity in ("fees", "bills"):
        async def pay_row(row_id: int, user: dict = Depends(get_current_user)):
            conn = db()
            row = conn.execute(
                f"SELECT * FROM {entity} WHERE id = ?", (row_id,)
            ).fetchone()
            if not row:
                conn.close()
                raise HTTPException(404, "Record not found.")
            extra = ""
            if "paid_date" in cols:
                extra = f", paid_date = '{d(0)}'"
            conn.execute(
                f"UPDATE {entity} SET paid_amount = amount, status = 'Paid'"
                f"{extra} WHERE id = ?",
                (row_id,),
            )
            conn.commit()
            row = conn.execute(
                f"SELECT * FROM {entity} WHERE id = ?", (row_id,)
            ).fetchone()
            conn.close()
            return dict(row)

        app.post(f"/api/{entity}/{{row_id}}/pay")(pay_row)

    if entity == "attendance":
        async def mark_attendance(payload: AttendanceMarkIn,
                                  user: dict = Depends(get_current_user)):
            conn = db()
            # Last record wins if a student appears twice.
            records = {rec.student_id: rec.status for rec in payload.records}
            for sid in records:
                exists = conn.execute(
                    "SELECT id FROM students WHERE id = ?", (sid,)
                ).fetchone()
                if exists is None:
                    conn.close()
                    raise HTTPException(
                        400, f"student_id {sid} does not exist. "
                             "Please choose a valid student."
                    )
            saved = 0
            for sid, status in records.items():
                existing = conn.execute(
                    "SELECT id FROM attendance WHERE student_id = ? AND date = ?",
                    (sid, payload.date),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE attendance SET status = ? WHERE id = ?",
                        (status, existing["id"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO attendance (student_id, date, status) "
                        "VALUES (?, ?, ?)",
                        (sid, payload.date, status),
                    )
                saved += 1
            conn.commit()
            conn.close()
            return {"date": payload.date, "saved": saved}

        app.post("/api/attendance/mark")(mark_attendance)


for _entity in ENTITIES:
    register_crud(_entity)



# --- Hosted demo: serve the built frontend from this same service -----------
# When frontend/dist exists (production build), FastAPI serves it so the whole
# app runs as ONE service (e.g. Render) with no CORS/proxy setup: the frontend
# already calls relative /api/... paths. Locally (no dist) nothing changes and
# the Vite dev server + proxy are used as before. See render.yaml.
_FRONTEND_DIST = os.path.join(os.path.dirname(BASE_DIR), "frontend", "dist")
if os.path.isdir(_FRONTEND_DIST):
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    _assets_dir = os.path.join(_FRONTEND_DIST, "assets")
    if os.path.isdir(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa_fallback(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        candidate = os.path.normpath(os.path.join(_FRONTEND_DIST, full_path))
        if full_path and candidate.startswith(_FRONTEND_DIST) and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(os.path.join(_FRONTEND_DIST, "index.html"))

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
