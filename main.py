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
from email.message import EmailMessage
from typing import Literal, List, Optional
import dns.resolver
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, UploadFile, HTTPException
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

load_dotenv()

app = FastAPI(title="EcoTrade AI — Live Editable Weight, Market-Rate & Custom Pricing")
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "ecotrade.db")
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))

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

# --- DATABASE CONNECTION HELPER (NEON POSTGRES + SQLITE FALLBACK) ---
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

def send_email_message(recipient: str, subject: str, body: str):
    if os.getenv("GMAIL_WEBHOOK_URL"):
        send_via_google_script(recipient, subject, body)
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
            payment_method TEXT DEFAULT 'PhonePe UPI QR',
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

# --- BUYER PHONEPE / UPI QR PAYMENT & PDF RECEIPT ENDPOINT ---
@app.post("/api/payments/confirm")
async def confirm_upi_payment(
    receipt_no: str = Form(""),
    recipient_email: str = Form(...),
    payer_name: str = Form("EcoTrade Buyer"),
    seller: str = Form("EcoTrade Seller"),
    title: str = Form("Recyclable Waste Lot"),
    material: str = Form("Plastic"),
    weight: float = Form(1.0),
    amount: float = Form(...),
    utr_number: str = Form(""),
    elapsed_seconds: int = Form(0),
    listing_ids_json: str = Form("[]"),
    paid_at: str = Form(""),
    receipt_pdf: Optional[UploadFile] = File(None),
):
    if elapsed_seconds > 125:
        raise HTTPException(
            status_code=400,
            detail="Payment session timed out (2-minute limit exceeded). Please reopen Make Payment."
        )

    clean_email = validate_real_email(recipient_email)
    final_amount = max(1, round(amount))

    final_receipt_no = receipt_no.strip() or f"RCT-{time.strftime('%Y%m%d')}-{secrets.randbelow(9000) + 1000}"
    final_txn_ref = utr_number.strip() or f"UPI-{time.strftime('%Y%m%d')}-{secrets.randbelow(900000) + 100000}"
    final_paid_at = paid_at.strip() or time.strftime("%d %b %Y, %I:%M %p IST")
    p = placeholder()

    conn = get_db()
    cursor = conn.cursor()

    if USE_POSTGRES:
        cursor.execute(
            f"""INSERT INTO payments 
               (receipt_no, payer_email, payer_name, seller, title, material, weight, amount, utr_number, payment_method)
               VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}) RETURNING id""",
            (final_receipt_no, clean_email, payer_name.strip(), seller.strip(), title.strip(), material, weight, final_amount, final_txn_ref, "PhonePe UPI QR"),
        )
        payment_id = cursor.fetchone()["id"]
    else:
        cursor.execute(
            f"""INSERT INTO payments 
               (receipt_no, payer_email, payer_name, seller, title, material, weight, amount, utr_number, payment_method)
               VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})""",
            (final_receipt_no, clean_email, payer_name.strip(), seller.strip(), title.strip(), material, weight, final_amount, final_txn_ref, "PhonePe UPI QR"),
        )
        payment_id = cursor.lastrowid

    try:
        paid_ids = json.loads(listing_ids_json)
    except Exception:
        paid_ids = []

    if isinstance(paid_ids, list) and paid_ids:
        for item_id in paid_ids:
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
    conn.close()

    subject = f"🧾 PDF Payment Receipt ({final_receipt_no}) — ₹{final_amount} Paid to EcoTrade AI"
    body = f"""Hello {payer_name},

Your PhonePe / UPI payment for EcoTrade AI has been successfully completed. Your official PDF payment receipt is attached to this email.

Receipt Summary:
- Receipt Number: {final_receipt_no}
- Payment Status: PAYMENT SUCCESSFULLY COMPLETED
- Amount Paid: ₹{final_amount}
- Payment Mode: PhonePe / UPI QR
- Transaction Ref: {final_txn_ref}
- Payment Date & Time: {final_paid_at}

Recyclable Lot Details:
- Item / Bundle: {title}
- Material Category: {material}
- Estimated Weight: {weight} kg
- Seller / Pickup Location: {seller}

Thank you for recycling and reducing CO2 emissions with EcoTrade AI!
"""

    pdf_bytes = None
    filename = f"{final_receipt_no}.pdf"
    if receipt_pdf is not None:
        pdf_bytes = await receipt_pdf.read()
        if pdf_bytes:
            filename = receipt_pdf.filename or f"{final_receipt_no}.pdf"

    if os.getenv("GMAIL_WEBHOOK_URL"):
        attachment_data = None
        if pdf_bytes:
            attachment_data = {
                "attachment_b64": base64.b64encode(pdf_bytes).decode("utf-8"),
                "attachment_name": filename,
                "attachment_mime": "application/pdf",
            }
        send_via_google_script(clean_email, subject, body, attachment_data)
    else:
        send_email_message(clean_email, subject, body)

    return {
        "status": "paid",
        "payment_id": payment_id,
        "receipt_no": final_receipt_no,
        "txn_ref": final_txn_ref,
        "amount": final_amount,
        "recipient": clean_email,
        "paid_at": final_paid_at,
    }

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

    if os.getenv("GMAIL_WEBHOOK_URL"):
        attachment_data = None
        if img_bytes:
            attachment_data = {
                "attachment_b64": base64.b64encode(img_bytes).decode("utf-8"),
                "attachment_name": filename,
                "attachment_mime": content_type,
            }
        send_via_google_script(recipient_email, subject, body, attachment_data)
        return {
            "status": "sent",
            "recipient": recipient_email,
            "attached_photo": bool(img_bytes),
        }

    smtp_user = os.getenv("SMTP_EMAIL")
    smtp_pass = os.getenv("SMTP_APP_PASSWORD")
    if not smtp_user or not smtp_pass:
        raise HTTPException(
            status_code=500,
            detail="GMAIL_WEBHOOK_URL or SMTP credentials are missing in your environment variables."
        )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = recipient_email
    msg.set_content(body)

    attached_photo = False
    if img_bytes:
        maintype, _, subtype = content_type.partition("/")
        if not subtype:
            maintype, subtype = "image", "jpeg"
        msg.add_attachment(img_bytes, maintype=maintype, subtype=subtype, filename=filename)
        attached_photo = True

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(smtp_user, smtp_pass)
            smtp.send_message(msg)
        return {
            "status": "sent",
            "recipient": recipient_email,
            "attached_photo": attached_photo,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to send email: {str(e)}")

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

@app.post("/api/checkout")
def checkout_items(item_ids: list[int]):
    p = placeholder()
    conn = get_db()
    cursor = conn.cursor()

    for item_id in item_ids:
        cursor.execute(f"SELECT * FROM listings WHERE id = {p}", (item_id,))
        row = cursor.fetchone()
        if row:
            co2_saved = round(float(row["weight"]) * CO2_SAVINGS_PER_KG.get(row["material"], 1.2), 2)
            cursor.execute(
                f"""INSERT INTO completed_orders (title, material, weight, co2_saved_kg, eco_price)
                   VALUES ({p}, {p}, {p}, {p}, {p})""",
                (row["title"], row["material"], row["weight"], co2_saved, row["eco_price"]),
            )
            cursor.execute(f"DELETE FROM listings WHERE id = {p}", (item_id,))

    conn.commit()
    conn.close()
    return {"status": "confirmed"}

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