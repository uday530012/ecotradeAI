import os
import re
import time
import json
import base64
import sqlite3
import smtplib
import hashlib
import secrets
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Literal, List, Optional
import dns.resolver
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

try:
    import razorpay
except ImportError:
    razorpay = None

load_dotenv()

app = FastAPI(title="EcoTrade AI — Full-Stack Vision, Separate Portals, Razorpay & Neon Postgres")
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "ecotrade.db")
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))

IST = timezone(timedelta(hours=5, minutes=30))

PENDING_OTPS = {}
PENDING_RESET_OTPS = {}

DISPOSABLE_DOMAINS = {
    "mailinator.com", "tempmail.com", "guerrillamail.com", "10minutemail.com",
    "yopmail.com", "throwawaymail.com", "trashmail.com", "fakeinbox.com"
}

# Standard scrap market rates (₹ per kg)
MARKET_RATES = {
    "Plastic": 15,
    "Paper": 12,
    "Metal": 45,
    "Glass": 5,
    "E-Waste": 40,
}

CO2_SAVINGS_PER_KG = {
    "Plastic": 1.5,
    "Paper": 1.1,
    "Metal": 9.0,
    "Glass": 0.3,
    "E-Waste": 4.5,
}


class DetectedWasteItem(BaseModel):
    label: str = Field(description="Specific item label, e.g., 'PET Bottles Cluster' or 'Cardboard Box'")
    material_type: Literal["Plastic", "Paper", "Metal", "Glass", "E-Waste"]
    estimated_weight_kg: float = Field(description="Realistic estimated weight in kg for this detected object/cluster")
    box_2d: List[int] = Field(description="2D bounding box [ymin, xmin, ymax, xmax] normalized to 0-1000")


class AdvancedWasteAnalysis(BaseModel):
    primary_material: Literal["Plastic", "Paper", "Metal", "Glass", "E-Waste"]
    bundle_title: str = Field(description="Clear marketplace title summarizing all detected items")
    quality_grade: Literal[
        "Grade A (Clean & Dry)",
        "Grade B (Minor Labels/Dust)",
        "Grade C (Wet/Contaminated)"
    ]
    recyclability_notes: str = Field(description="1-sentence sorting, contamination, or preparation tip")
    detected_items: List[DetectedWasteItem] = Field(
        description="List of individual recyclable objects or piles detected in the frame (up to 10)"
    )


# --- HELPERS ---
def format_ist_now() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")


def get_db():
    if USE_POSTGRES:
        if psycopg is None:
            raise RuntimeError("psycopg[binary] is not installed. Run: pip install 'psycopg[binary]'")
        return psycopg.connect(DATABASE_URL, row_factory=dict_row)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def placeholder() -> str:
    return "%s" if USE_POSTGRES else "?"


def normalize_account_type(role_str: str) -> str:
    lower = (role_str or "").strip().lower()
    if "buyer" in lower or "collector" in lower or "recycling company" in lower:
        return "buyer"
    return "seller"


def is_razorpay_test_mode() -> bool:
    return os.getenv("RAZORPAY_KEY_ID", "").strip().startswith("rzp_test_")


def get_razorpay_client():
    if razorpay is None:
        raise HTTPException(status_code=500, detail="razorpay package is not installed. Run: pip install razorpay")
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not key_id or not key_secret:
        raise HTTPException(
            status_code=500,
            detail="RAZORPAY_KEY_ID or RAZORPAY_KEY_SECRET is missing in environment variables."
        )
    return razorpay.Client(auth=(key_id, key_secret))


# --- SECURITY & EMAIL HELPERS ---
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    pwd_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    return f"{salt}:{pwd_hash}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, original_hash = stored_hash.split(":")
        check_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
        return secrets.compare_digest(check_hash, original_hash)
    except Exception:
        return False


def validate_real_email(email: str) -> str:
    clean_email = email.strip().lower()
    pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    if not re.match(pattern, clean_email):
        raise HTTPException(status_code=400, detail="Invalid email format. Please enter a valid email address.")

    domain = clean_email.split("@")[1]
    if domain in DISPOSABLE_DOMAINS:
        raise HTTPException(status_code=400, detail="Disposable/temporary email addresses are not allowed.")

    try:
        mx_records = dns.resolver.resolve(domain, "MX")
        if not mx_records:
            raise HTTPException(status_code=400, detail=f"The email domain '{domain}' cannot receive emails.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=400,
            detail=f"Could not verify email domain '{domain}'. Please check for typos (e.g., gmail.com)."
        )

    return clean_email


def send_via_google_script(recipient: str, subject: str, body: str, attachment: Optional[dict] = None):
    webhook_url = os.getenv("GMAIL_WEBHOOK_URL")
    if not webhook_url:
        raise HTTPException(status_code=500, detail="GMAIL_WEBHOOK_URL is missing in environment variables.")

    payload = {
        "to": recipient,
        "subject": subject,
        "body": body,
    }
    if attachment:
        payload.update(attachment)

    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw_text = resp.read().decode("utf-8", errors="ignore")
            if raw_text.lstrip().startswith("<"):
                raise HTTPException(
                    status_code=500,
                    detail="Google Apps Script returned an HTML page. Ensure 'Who has access' is set to 'Anyone'."
                )
            result = json.loads(raw_text)
            if result.get("status") != "sent":
                raise HTTPException(status_code=500, detail="Google Apps Script failed to send email.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to deliver email via Google Script: {str(e)}")


def send_email_message(recipient: str, subject: str, body: str, attachment: Optional[dict] = None):
    if os.getenv("GMAIL_WEBHOOK_URL"):
        send_via_google_script(recipient, subject, body, attachment)
        return

    smtp_user = os.getenv("SMTP_EMAIL")
    smtp_pass = os.getenv("SMTP_APP_PASSWORD")
    if not smtp_user or not smtp_pass:
        raise HTTPException(
            status_code=500,
            detail="GMAIL_WEBHOOK_URL or SMTP credentials are missing in environment variables."
        )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = recipient
    msg.set_content(body)

    if attachment and attachment.get("attachment_b64"):
        raw = base64.b64decode(attachment["attachment_b64"])
        mime = attachment.get("attachment_mime", "application/pdf")
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(
            raw,
            maintype=maintype or "application",
            subtype=subtype or "pdf",
            filename=attachment.get("attachment_name", "receipt.pdf"),
        )

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(smtp_user, smtp_pass)
            smtp.send_message(msg)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to deliver email: {str(e)}")


def send_otp_email(recipient: str, full_name: str, otp_code: str, account_label: str):
    subject = f"🔐 {otp_code} is your EcoTrade AI {account_label} Verification Code"
    body = f"""Hello {full_name},

Welcome to EcoTrade AI ({account_label} Portal)! Use the 6-digit One-Time Password (OTP) below to verify your email address and activate your account:

    OTP Code: {otp_code}

This code expires in 10 minutes. If you did not request this account, please ignore this email.

— EcoTrade AI Security Team
"""
    send_email_message(recipient, subject, body)


def send_reset_otp_email(recipient: str, full_name: str, otp_code: str):
    subject = f"🔑 {otp_code} is your EcoTrade AI Password Reset Code"
    body = f"""Hello {full_name},

We received a request to reset your EcoTrade AI account password. Enter the 6-digit One-Time Password (OTP) below to verify your identity and set a new password:

    Reset OTP Code: {otp_code}

This code expires in 10 minutes. If you did not request a password reset, you can safely ignore this email.

— EcoTrade AI Security Team
"""
    send_email_message(recipient, subject, body)


# --- DATABASE SCHEMA INITIALIZATION ---
def init_db():
    conn = get_db()
    cursor = conn.cursor()
    pk_type = "SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    float_type = "DOUBLE PRECISION" if USE_POSTGRES else "REAL"
    p = placeholder()

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            id {pk_type},
            full_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            role TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            is_verified INTEGER DEFAULT 1,
            session_token TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS listings (
            id {pk_type},
            title TEXT NOT NULL,
            material TEXT NOT NULL,
            weight {float_type} NOT NULL,
            seller TEXT NOT NULL,
            notes TEXT,
            market_price INTEGER NOT NULL,
            eco_price INTEGER NOT NULL,
            lat {float_type} NOT NULL,
            lng {float_type} NOT NULL
        )
    """)

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS completed_orders (
            id {pk_type},
            title TEXT NOT NULL,
            material TEXT NOT NULL,
            weight {float_type} NOT NULL,
            co2_saved_kg {float_type} NOT NULL,
            eco_price INTEGER NOT NULL,
            completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS payments (
            id {pk_type},
            receipt_no TEXT UNIQUE NOT NULL,
            payer_email TEXT NOT NULL,
            payer_name TEXT NOT NULL,
            seller TEXT NOT NULL,
            title TEXT NOT NULL,
            material TEXT NOT NULL,
            weight {float_type} NOT NULL,
            amount INTEGER NOT NULL,
            utr_number TEXT NOT NULL,
            payment_method TEXT DEFAULT 'Razorpay Online',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS razorpay_orders (
            order_id TEXT PRIMARY KEY,
            receipt_ref TEXT NOT NULL,
            amount_inr INTEGER NOT NULL,
            amount_paise INTEGER NOT NULL,
            recipient_email TEXT NOT NULL,
            payer_name TEXT NOT NULL,
            seller TEXT NOT NULL,
            title TEXT NOT NULL,
            material TEXT NOT NULL,
            weight {float_type} NOT NULL,
            listing_ids_json TEXT NOT NULL,
            status TEXT DEFAULT 'created',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("SELECT COUNT(*) AS cnt FROM listings")
    if cursor.fetchone()["cnt"] == 0:
        seed_data = [
            ("Sorted PET Bottles Lot (Grade A)", "Plastic", 10.0, "GreenHome Society, MVP Colony", "Market Rate ₹15/kg • Clean sorted PET bottles", 150, 150, 17.7447, 83.3311),
            ("Corrugated Cardboard Boxes (Grade A)", "Paper", 25.0, "Metro Stationery, Gajuwaka", "Market Rate ₹12/kg • Flattened dry cartons", 300, 300, 17.6868, 83.2185),
            ("Mixed Metal & Aluminum Scrap (Grade B)", "Metal", 8.0, "Ravi Workshop, Madhapur", "Market Rate ₹45/kg • Clean metal scrap", 360, 360, 17.4483, 78.3915),
        ]
        cursor.executemany(
            f"""INSERT INTO listings
               (title, material, weight, seller, notes, market_price, eco_price, lat, lng)
               VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})""",
            seed_data,
        )

    cursor.execute("SELECT COUNT(*) AS cnt FROM completed_orders")
    if cursor.fetchone()["cnt"] == 0:
        seed_orders = [
            ("Community PET Bottle Drive", "Plastic", 42.0, round(42.0 * 1.5, 2), 630),
            ("Office Archive Cardboard Lot", "Paper", 65.0, round(65.0 * 1.1, 2), 780),
            ("Workshop Aluminum Scrap", "Metal", 18.0, round(18.0 * 9.0, 2), 810),
        ]
        cursor.executemany(
            f"INSERT INTO completed_orders (title, material, weight, co2_saved_kg, eco_price) VALUES ({p}, {p}, {p}, {p}, {p})",
            seed_orders,
        )

    conn.commit()
    conn.close()


init_db()


# --- SEPARATE SELLER & BUYER AUTHENTICATION ENDPOINTS ---
@app.post("/api/signup/request-otp")
async def request_signup_otp(
    full_name: str = Form(...),
    email: str = Form(...),
    account_type: str = Form("seller"),
    role: str = Form(""),
    password: str = Form(...),
):
    if len(full_name.strip()) < 2:
        raise HTTPException(status_code=400, detail="Please enter your full name or organization.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")

    clean_type = "buyer" if account_type.strip().lower() == "buyer" else "seller"
    display_role = role.strip() or ("Waste Buyer / Recycler" if clean_type == "buyer" else "Waste Seller")
    clean_email = validate_real_email(email)
    p = placeholder()

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(f"SELECT id, role FROM users WHERE email = {p}", (clean_email,))
    existing = cursor.fetchone()
    conn.close()
    if existing:
        existing_type = normalize_account_type(existing["role"]).capitalize()
        raise HTTPException(
            status_code=400,
            detail=f"This email is already registered as a {existing_type} account. Please log in under the {existing_type} tab."
        )

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    PENDING_OTPS[clean_email] = {
        "otp": otp_code,
        "expires_at": time.time() + 600,
        "full_name": full_name.strip(),
        "account_type": clean_type,
        "role": display_role,
        "password_hash": hash_password(password),
    }

    send_otp_email(clean_email, full_name.strip(), otp_code, clean_type.capitalize())
    return {"status": "otp_sent", "email": clean_email, "account_type": clean_type}


@app.post("/api/signup/verify-otp")
async def verify_signup_otp(
    email: str = Form(...),
    otp: str = Form(...),
):
    clean_email = email.strip().lower()
    record = PENDING_OTPS.get(clean_email)

    if not record:
        raise HTTPException(status_code=400, detail="No pending verification found for this email. Please request a new OTP.")

    if time.time() > record["expires_at"]:
        del PENDING_OTPS[clean_email]
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")

    if not secrets.compare_digest(otp.strip(), record["otp"]):
        raise HTTPException(status_code=400, detail="Incorrect OTP code. Please check your email and try again.")

    token = secrets.token_urlsafe(32)
    p = placeholder()
    conn = get_db()
    cursor = conn.cursor()
    try:
        if USE_POSTGRES:
            cursor.execute(
                f"""INSERT INTO users (full_name, email, role, password_hash, is_verified, session_token)
                   VALUES ({p}, {p}, {p}, {p}, 1, {p}) RETURNING id""",
                (record["full_name"], clean_email, record["role"], record["password_hash"], token),
            )
            user_id = cursor.fetchone()["id"]
        else:
            cursor.execute(
                f"""INSERT INTO users (full_name, email, role, password_hash, is_verified, session_token)
                   VALUES ({p}, {p}, {p}, {p}, 1, {p})""",
                (record["full_name"], clean_email, record["role"], record["password_hash"], token),
            )
            user_id = cursor.lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail="Email already registered.")
    conn.close()

    del PENDING_OTPS[clean_email]

    return {
        "id": user_id,
        "full_name": record["full_name"],
        "email": clean_email,
        "account_type": record["account_type"],
        "role": record["role"],
        "token": token,
    }


@app.post("/api/login")
async def login_user(
    email: str = Form(...),
    password: str = Form(...),
    expected_type: str = Form(""),
):
    clean_email = email.strip().lower()
    p = placeholder()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(f"SELECT * FROM users WHERE email = {p}", (clean_email,))
    user = cursor.fetchone()
    if not user or not verify_password(password, user["password_hash"]):
        conn.close()
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    actual_type = normalize_account_type(user["role"])
    req_type = expected_type.strip().lower()
    if req_type in ("seller", "buyer") and actual_type != req_type:
        conn.close()
        raise HTTPException(
            status_code=403,
            detail=f"This email belongs to a {actual_type.upper()} account. Please switch to the {actual_type.capitalize()} Portal tab to log in."
        )

    token = secrets.token_urlsafe(32)
    cursor.execute(f"UPDATE users SET session_token = {p} WHERE id = {p}", (token, user["id"]))
    conn.commit()
    conn.close()

    return {
        "id": user["id"],
        "full_name": user["full_name"],
        "email": user["email"],
        "account_type": actual_type,
        "role": user["role"],
        "token": token,
    }


# --- FORGOT PASSWORD / OTP RESET ENDPOINTS ---
@app.post("/api/password/request-otp")
async def request_password_reset_otp(email: str = Form(...)):
    clean_email = validate_real_email(email)
    p = placeholder()

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(f"SELECT id, full_name FROM users WHERE email = {p}", (clean_email,))
    user = cursor.fetchone()
    conn.close()

    if not user:
        raise HTTPException(status_code=400, detail="No registered account found with this email address.")

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    PENDING_RESET_OTPS[clean_email] = {
        "otp": otp_code,
        "expires_at": time.time() + 600,
        "verified": False,
    }

    send_reset_otp_email(clean_email, user["full_name"], otp_code)
    return {"status": "otp_sent", "email": clean_email}


@app.post("/api/password/verify-otp")
async def verify_password_reset_otp(
    email: str = Form(...),
    otp: str = Form(...),
):
    clean_email = email.strip().lower()
    record = PENDING_RESET_OTPS.get(clean_email)

    if not record:
        raise HTTPException(status_code=400, detail="No password reset request found. Please request an OTP first.")

    if time.time() > record["expires_at"]:
        del PENDING_RESET_OTPS[clean_email]
        raise HTTPException(status_code=400, detail="Reset OTP has expired. Please request a new code.")

    if not secrets.compare_digest(otp.strip(), record["otp"]):
        raise HTTPException(status_code=400, detail="Incorrect OTP code. Please check your email and try again.")

    record["verified"] = True
    return {"status": "otp_verified", "email": clean_email}


@app.post("/api/password/reset")
async def reset_password_with_otp(
    email: str = Form(...),
    otp: str = Form(...),
    new_password: str = Form(...),
):
    clean_email = email.strip().lower()
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters long.")

    record = PENDING_RESET_OTPS.get(clean_email)
    if not record or not record.get("verified"):
        raise HTTPException(status_code=400, detail="Please verify your OTP code first before setting a new password.")

    if time.time() > record["expires_at"]:
        del PENDING_RESET_OTPS[clean_email]
        raise HTTPException(status_code=400, detail="Session expired. Please request a new OTP.")

    if not secrets.compare_digest(otp.strip(), record["otp"]):
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    new_hash = hash_password(new_password)
    p = placeholder()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(f"UPDATE users SET password_hash = {p} WHERE email = {p}", (new_hash, clean_email))
    conn.commit()
    conn.close()

    del PENDING_RESET_OTPS[clean_email]
    return {"status": "password_updated", "email": clean_email}


# --- RAZORPAY TEST / LIVE PAYMENT & WEBHOOK ENDPOINTS ---
@app.get("/api/payments/config")
def get_payments_config():
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    configured = bool(key_id and os.getenv("RAZORPAY_KEY_SECRET", "").strip())
    mode = "test" if key_id.startswith("rzp_test_") else ("live" if key_id.startswith("rzp_live_") else "unconfigured")
    return {"configured": configured, "mode": mode}


def fulfill_verified_payment(
    payment_id: str,
    order_id: str,
    amount_inr: int,
    recipient_email: str,
    payer_name: str,
    seller: str,
    title: str,
    material: str,
    weight: float,
    listing_ids: list[int],
    pdf_bytes: Optional[bytes] = None,
    pdf_filename: Optional[str] = None,
):
    """Idempotently records verified payment, moves sold listings, and emails PDF receipt."""
    p = placeholder()
    test_mode = is_razorpay_test_mode()
    suffix = payment_id.replace("pay_", "")[-8:].upper()
    receipt_no = f"RCT-{time.strftime('%Y%m%d')}-{suffix}"
    paid_at = format_ist_now()
    method_label = "Razorpay (Test Mode)" if test_mode else "Razorpay Online"

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute(f"SELECT id, receipt_no FROM payments WHERE utr_number = {p}", (payment_id,))
        existing = cursor.fetchone()
        if existing:
            return {
                "status": "already_processed",
                "receipt_no": existing["receipt_no"],
                "payment_id": payment_id,
                "order_id": order_id,
                "amount": amount_inr,
                "paid_at": paid_at,
                "email_sent": True,
                "test_mode": test_mode,
            }

        cursor.execute(
            f"""INSERT INTO payments
               (receipt_no, payer_email, payer_name, seller, title, material, weight, amount, utr_number, payment_method)
               VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})""",
            (receipt_no, recipient_email, payer_name, seller, title, material, weight, amount_inr, payment_id, method_label),
        )

        cursor.execute(f"UPDATE razorpay_orders SET status = {p} WHERE order_id = {p}", ("paid", order_id))

        for item_id in listing_ids:
            cursor.execute(f"SELECT * FROM listings WHERE id = {p}", (int(item_id),))
            row = cursor.fetchone()
            if row:
                co2_saved = round(float(row["weight"]) * CO2_SAVINGS_PER_KG.get(row["material"], 1.2), 2)
                cursor.execute(
                    f"""INSERT INTO completed_orders (title, material, weight, co2_saved_kg, eco_price)
                       VALUES ({p}, {p}, {p}, {p}, {p})""",
                    (row["title"], row["material"], row["weight"], co2_saved, row["eco_price"]),
                )
                cursor.execute(f"DELETE FROM listings WHERE id = {p}", (int(item_id),))

        conn.commit()
    except Exception:
        conn.rollback()
        cursor.execute(f"SELECT id, receipt_no FROM payments WHERE utr_number = {p}", (payment_id,))
        existing = cursor.fetchone()
        if existing:
            return {
                "status": "already_processed",
                "receipt_no": existing["receipt_no"],
                "payment_id": payment_id,
                "order_id": order_id,
                "amount": amount_inr,
                "paid_at": paid_at,
                "email_sent": True,
                "test_mode": test_mode,
            }
        raise
    finally:
        conn.close()

    email_sent = False
    email_error = None
    mode_tag = " [TEST DEMO]" if test_mode else ""
    subject = f"🧾 Payment Receipt ({receipt_no}){mode_tag} — ₹{amount_inr} Paid on EcoTrade AI"
    body = f"""Hello {payer_name},

Your payment on EcoTrade AI has been automatically verified via {method_label}.

Receipt Summary:
- Receipt Number: {receipt_no}
- Payment Status: VERIFIED & CAPTURED{mode_tag}
- Razorpay Order ID: {order_id}
- Razorpay Payment ID: {payment_id}
- Amount Paid: ₹{amount_inr}
- Date & Time: {paid_at}

Recyclable Lot Details:
- Item / Bundle: {title}
- Material Category: {material}
- Net Weight: {weight} kg
- Seller / Pickup Location: {seller}

Thank you for recycling with EcoTrade AI!
"""
    attachment = None
    if pdf_bytes:
        attachment = {
            "attachment_b64": base64.b64encode(pdf_bytes).decode("utf-8"),
            "attachment_name": pdf_filename or f"{receipt_no}.pdf",
            "attachment_mime": "application/pdf",
        }

    try:
        if recipient_email:
            send_email_message(recipient_email, subject, body, attachment)
            email_sent = True
    except Exception as exc:
        email_error = str(exc)

    return {
        "status": "paid",
        "receipt_no": receipt_no,
        "payment_id": payment_id,
        "order_id": order_id,
        "amount": amount_inr,
        "paid_at": paid_at,
        "email_sent": email_sent,
        "email_error": email_error,
        "test_mode": test_mode,
    }


@app.post("/api/payments/razorpay/create-order")
async def create_razorpay_order(
    recipient_email: str = Form(...),
    payer_name: str = Form("EcoTrade Buyer"),
    seller: str = Form("EcoTrade Seller"),
    title: str = Form("Recyclable Waste Lot"),
    material: str = Form("Plastic"),
    weight: float = Form(1.0),
    amount: float = Form(0),
    listing_ids_json: str = Form("[]"),
):
    clean_email = validate_real_email(recipient_email)
    try:
        listing_ids = [int(x) for x in json.loads(listing_ids_json)]
    except Exception:
        listing_ids = []

    p = placeholder()
    if listing_ids:
        conn = get_db()
        cursor = conn.cursor()
        placeholders = ",".join([p] * len(listing_ids))
        cursor.execute(
            f"SELECT id, eco_price, title, material, weight, seller FROM listings WHERE id IN ({placeholders})",
            tuple(listing_ids),
        )
        rows = cursor.fetchall()
        conn.close()
        if not rows:
            raise HTTPException(status_code=400, detail="Selected listing(s) are no longer available.")
        final_amount_inr = max(1, int(round(sum(float(r["eco_price"]) for r in rows))))
        weight = round(sum(float(r["weight"]) for r in rows), 2)
        material = rows[0]["material"]
        seller = ", ".join(sorted({r["seller"] for r in rows}))[:200]
        title = rows[0]["title"][:200] if len(rows) == 1 else f"{len(rows)} Recyclable Lots Bundle"
        listing_ids = [int(r["id"]) for r in rows]
    else:
        final_amount_inr = max(1, int(round(amount)))

    amount_paise = final_amount_inr * 100
    receipt_ref = f"eco_{int(time.time())}_{secrets.token_hex(3)}"  # <= 40 chars

    rzp = get_razorpay_client()
    try:
        order = rzp.order.create(data={
            "amount": amount_paise,
            "currency": "INR",
            "receipt": receipt_ref,
            "notes": {
                "email": clean_email[:200],
                "payer_name": payer_name[:120],
                "seller": seller[:150],
                "title": title[:150],
                "material": material[:50],
                "weight": str(weight),
                "listing_ids": json.dumps(listing_ids)[:200],
            },
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create Razorpay order: {str(e)}")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        f"""INSERT INTO razorpay_orders
           (order_id, receipt_ref, amount_inr, amount_paise, recipient_email, payer_name, seller, title, material, weight, listing_ids_json, status)
           VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})""",
        (
            order["id"], receipt_ref, final_amount_inr, order["amount"], clean_email,
            payer_name[:120], seller[:200], title[:200], material, float(weight),
            json.dumps(listing_ids), "created",
        ),
    )
    conn.commit()
    conn.close()

    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    return {
        "order_id": order["id"],
        "amount_paise": order["amount"],
        "amount_inr": final_amount_inr,
        "currency": order["currency"],
        "key_id": key_id,
        "is_test_mode": key_id.startswith("rzp_test_"),
    }


@app.post("/api/payments/razorpay/verify")
async def verify_razorpay_payment(
    razorpay_order_id: str = Form(...),
    razorpay_payment_id: str = Form(...),
    razorpay_signature: str = Form(...),
    receipt_pdf: Optional[UploadFile] = File(None),
):
    p = placeholder()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(f"SELECT * FROM razorpay_orders WHERE order_id = {p}", (razorpay_order_id.strip(),))
    stored_order = cursor.fetchone()
    conn.close()

    if not stored_order:
        raise HTTPException(status_code=404, detail="Order not found on server.")

    rzp = get_razorpay_client()
    try:
        rzp.utility.verify_payment_signature({
            "razorpay_order_id": stored_order["order_id"],
            "razorpay_payment_id": razorpay_payment_id.strip(),
            "razorpay_signature": razorpay_signature.strip(),
        })
    except Exception:
        raise HTTPException(status_code=400, detail="Payment signature verification failed.")

    pdf_bytes = await receipt_pdf.read() if receipt_pdf is not None else None
    pdf_name = receipt_pdf.filename if receipt_pdf is not None else None

    try:
        listing_ids = json.loads(stored_order["listing_ids_json"] or "[]")
    except Exception:
        listing_ids = []

    return fulfill_verified_payment(
        payment_id=razorpay_payment_id.strip(),
        order_id=stored_order["order_id"],
        amount_inr=int(stored_order["amount_inr"]),
        recipient_email=stored_order["recipient_email"],
        payer_name=stored_order["payer_name"],
        seller=stored_order["seller"],
        title=stored_order["title"],
        material=stored_order["material"],
        weight=float(stored_order["weight"]),
        listing_ids=listing_ids,
        pdf_bytes=pdf_bytes,
        pdf_filename=pdf_name,
    )


@app.post("/api/webhooks/razorpay")
async def razorpay_webhook(request: Request, background_tasks: BackgroundTasks):
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        raise HTTPException(status_code=500, detail="RAZORPAY_WEBHOOK_SECRET is not configured.")

    raw_bytes = await request.body()
    raw_body_str = raw_bytes.decode("utf-8")
    signature = request.headers.get("X-Razorpay-Signature", "")
    if not signature:
        raise HTTPException(status_code=400, detail="Missing X-Razorpay-Signature header.")

    rzp = get_razorpay_client()
    try:
        rzp.utility.verify_webhook_signature(raw_body_str, signature, webhook_secret)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    payload = json.loads(raw_body_str)
    event = payload.get("event")
    pay_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    order_id = pay_entity.get("order_id", "")
    payment_id = pay_entity.get("id", "")
    notes = pay_entity.get("notes") or {}

    if event in ("payment.captured", "order.paid") and payment_id and order_id:
        p = placeholder()
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(f"SELECT * FROM razorpay_orders WHERE order_id = {p}", (order_id,))
        stored_order = cursor.fetchone()
        conn.close()

        if stored_order:
            try:
                l_ids = json.loads(stored_order["listing_ids_json"] or "[]")
            except Exception:
                l_ids = []
            background_tasks.add_task(
                fulfill_verified_payment,
                payment_id=payment_id,
                order_id=stored_order["order_id"],
                amount_inr=int(stored_order["amount_inr"]),
                recipient_email=stored_order["recipient_email"],
                payer_name=stored_order["payer_name"],
                seller=stored_order["seller"],
                title=stored_order["title"],
                material=stored_order["material"],
                weight=float(stored_order["weight"]),
                listing_ids=l_ids,
            )
        else:
            try:
                l_ids = json.loads(notes.get("listing_ids", "[]"))
            except Exception:
                l_ids = []
            background_tasks.add_task(
                fulfill_verified_payment,
                payment_id=payment_id,
                order_id=order_id,
                amount_inr=round(pay_entity.get("amount", 0) / 100),
                recipient_email=notes.get("email", pay_entity.get("email", "")),
                payer_name=notes.get("payer_name", "EcoTrade Buyer"),
                seller=notes.get("seller", "EcoTrade Seller"),
                title=notes.get("title", "Recyclable Waste Lot"),
                material=notes.get("material", "Plastic"),
                weight=float(notes.get("weight", 1.0)),
                listing_ids=l_ids,
            )
    elif event == "payment.failed" and order_id:
        p = placeholder()
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            f"UPDATE razorpay_orders SET status = {p} WHERE order_id = {p} AND status != {p}",
            ("failed", order_id, "paid"),
        )
        conn.commit()
        conn.close()

    return {"status": "ok"}


# --- MARKET RATES, AI VISION, EMAIL & LISTINGS ENDPOINTS ---
@app.get("/api/market-rates")
def get_market_rates():
    return {"rates": MARKET_RATES}


@app.post("/api/analyze-waste")
async def analyze_waste(image: UploadFile = File(...)):
    if not os.getenv("GEMINI_API_KEY"):
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is missing in environment variables.")

    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    prompt = (
        "Perform real-time recyclable waste object detection and quality grading on this image. "
        "Detect each prominent recyclable object or distinct pile (up to 10 items) and return its "
        "2D bounding box [ymin, xmin, ymax, xmax] normalized to 0-1000, material category "
        "(Plastic, Paper, Metal, Glass, or E-Waste), and realistic estimated weight in kg. "
        "Also assign an overall cleanliness/contamination grade and a short sorting tip."
    )

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=AdvancedWasteAnalysis,
                temperature=0.1,
            ),
        )
        analysis = AdvancedWasteAnalysis.model_validate_json(response.text)

        total_weight = 0.0
        exact_market_total = 0.0
        for item in analysis.detected_items:
            w = max(0.01, float(item.estimated_weight_kg))
            total_weight += w
            exact_market_total += w * MARKET_RATES.get(item.material_type, 15)

        if total_weight <= 0:
            total_weight = 1.0
            exact_market_total = float(MARKET_RATES.get(analysis.primary_material, 15))

        total_weight = round(total_weight, 2)
        rate_per_kg = MARKET_RATES.get(analysis.primary_material, 15)
        rounded_market_price = max(1, round(exact_market_total))

        return {
            "primary_material": analysis.primary_material,
            "bundle_title": analysis.bundle_title or f"{analysis.primary_material} Recyclable Lot",
            "quality_grade": analysis.quality_grade,
            "recyclability_notes": analysis.recyclability_notes,
            "total_weight_kg": total_weight,
            "rate_per_kg": rate_per_kg,
            "exact_market_price": round(exact_market_total, 2),
            "market_price": rounded_market_price,
            "eco_price": rounded_market_price,
            "detected_items": [item.model_dump() for item in analysis.detected_items],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI Vision failed: {str(e)}")


@app.post("/api/send-email")
async def send_customer_email(
    recipient_email: str = Form(...),
    title: str = Form("Recyclable Waste Lot"),
    material: str = Form("Plastic"),
    weight: float = Form(1.0),
    notes: str = Form(""),
    seller: str = Form("EcoTrade Seller"),
    market_price: str = Form("₹0"),
    eco_price: str = Form("₹0"),
    lat: float = Form(17.7231),
    lng: float = Form(83.3013),
    image: Optional[UploadFile] = File(None),
):
    maps_link = f"https://www.google.com/maps/search/?api=1&query={lat},{lng}"
    co2_prevented = round(weight * CO2_SAVINGS_PER_KG.get(material, 1.2), 2)
    subject = f"♻️ EcoTrade AI Waste Quote & Photo: {title}"

    body = f"""Hello,

Here are your recyclable waste quote details from EcoTrade AI (scanned photo attached):

- Listing / Bundle Title: {title}
- Primary Material: {material}
- Net Weight: {weight} kg
- Estimated CO2 Emissions Prevented: {co2_prevented} kg CO2e
- Notes / Pricing Basis: {notes or "Standard market rate"}

Pricing Breakdown:
- Standard Market Value: {market_price}
- Listing / Quote Price: {eco_price}

Pickup Location Details:
- Seller / Location: {seller}
- GPS Coordinates: {lat:.4f}, {lng:.4f}
- Google Maps Pickup Pin: {maps_link}

Thank you for recycling and reducing pollution with EcoTrade AI!
"""

    img_bytes = None
    content_type = "image/jpeg"
    filename = "ecotrade_scan.jpg"
    if image is not None:
        img_bytes = await image.read()
        if img_bytes:
            content_type = image.content_type or "image/jpeg"
            filename = image.filename or "ecotrade_scan.jpg"

    attachment_data = None
    if img_bytes:
        attachment_data = {
            "attachment_b64": base64.b64encode(img_bytes).decode("utf-8"),
            "attachment_name": filename,
            "attachment_mime": content_type,
        }

    send_email_message(recipient_email, subject, body, attachment_data)
    return {
        "status": "sent",
        "recipient": recipient_email,
        "attached_photo": bool(img_bytes),
    }


@app.post("/api/listings")
async def create_listing(
    title: str = Form("Recyclable Waste Lot"),
    material: str = Form("Plastic"),
    weight: float = Form(1.0),
    seller: str = Form("Local Seller"),
    notes: str = Form(""),
    market_price_override: Optional[float] = Form(None),
    custom_price: Optional[float] = Form(None),
    lat: float = Form(17.7231),
    lng: float = Form(83.3013),
):
    clean_weight = max(0.01, float(weight))
    default_rate = float(MARKET_RATES.get(material, 15))
    if market_price_override is not None and market_price_override > 0:
        market_price = max(1, round(float(market_price_override)))
    else:
        market_price = max(1, round(clean_weight * default_rate))

    if custom_price is not None and custom_price > 0:
        listing_price = max(1, round(float(custom_price)))
        price_tag = f"Custom Seller Price ₹{listing_price}"
    else:
        listing_price = market_price
        price_tag = f"Market Price ₹{market_price}"

    final_notes = f"{price_tag} • {notes}".strip(" •")
    p = placeholder()

    conn = get_db()
    cursor = conn.cursor()
    if USE_POSTGRES:
        cursor.execute(
            f"""INSERT INTO listings
               (title, material, weight, seller, notes, market_price, eco_price, lat, lng)
               VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}) RETURNING id""",
            (title, material, clean_weight, seller, final_notes, market_price, listing_price, lat, lng),
        )
        new_id = cursor.fetchone()["id"]
    else:
        cursor.execute(
            f"""INSERT INTO listings
               (title, material, weight, seller, notes, market_price, eco_price, lat, lng)
               VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})""",
            (title, material, clean_weight, seller, final_notes, market_price, listing_price, lat, lng),
        )
        new_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return {
        "id": new_id,
        "market_price": market_price,
        "listing_price": listing_price,
        "message": "Listing saved",
    }


@app.get("/api/listings")
def get_listings():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM listings ORDER BY id DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


@app.get("/api/impact")
def get_environmental_impact():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            COUNT(*) AS total_orders,
            COALESCE(SUM(weight), 0) AS total_kg,
            COALESCE(SUM(co2_saved_kg), 0) AS total_co2_kg,
            COALESCE(SUM(eco_price), 0) AS total_value
        FROM completed_orders
    """)
    totals = cursor.fetchone()

    cursor.execute("""
        SELECT
            material,
            COALESCE(SUM(weight), 0) AS kg,
            COALESCE(SUM(co2_saved_kg), 0) AS co2_kg
        FROM completed_orders
        GROUP BY material
        ORDER BY co2_kg DESC
    """)
    by_material_rows = cursor.fetchall()

    cursor.execute("""
        SELECT title, material, weight, co2_saved_kg, completed_at
        FROM completed_orders
        ORDER BY id DESC
        LIMIT 5
    """)
    recent_rows = cursor.fetchall()
    conn.close()

    total_kg = round(float(totals["total_kg"]), 1)
    total_co2 = round(float(totals["total_co2_kg"]), 1)
    trees_equivalent = round(total_co2 / 21.0, 1)

    return {
        "total_orders": int(totals["total_orders"]),
        "total_kg": total_kg,
        "total_co2_kg": total_co2,
        "trees_equivalent": trees_equivalent,
        "by_material": [
            {"material": r["material"], "kg": float(r["kg"]), "co2_kg": float(r["co2_kg"])}
            for r in by_material_rows
        ],
        "recent_orders": [
            {
                "title": r["title"],
                "material": r["material"],
                "weight": float(r["weight"]),
                "co2_saved_kg": float(r["co2_saved_kg"]),
                "completed_at": str(r["completed_at"]),
            }
            for r in recent_rows
        ],
    }


@app.get("/api/community-config")
def get_community_config():
    return {
        "whatsapp_url": os.getenv(
            "WHATSAPP_COMMUNITY_URL",
            "https://chat.whatsapp.com/IJdgFBqLxfwHsFSvPYsKzD?mode=gi_t"
        )
    }


app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def read_index():
    return FileResponse("static/index.html")