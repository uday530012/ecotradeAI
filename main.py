import os
import sqlite3
import smtplib
from email.message import EmailMessage
from typing import Literal, List
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

load_dotenv()

app = FastAPI(title="EcoTrade AI — Full-Stack Vision & Logistics")
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

DB_PATH = "ecotrade.db"

MARKET_RATES = {
    "Plastic": 30,
    "Paper": 18,
    "Metal": 90,
    "Glass": 12,
    "E-Waste": 150,
}

GRADE_MULTIPLIERS = {
    "Grade A (Clean & Dry)": 0.55,
    "Grade B (Minor Labels/Dust)": 0.50,
    "Grade C (Wet/Contaminated)": 0.35,
}

class DetectedWasteItem(BaseModel):
    label: str = Field(description="Specific item label, e.g., 'Crushed PET Bottle' or 'Cardboard Box'")
    material_type: Literal["Plastic", "Paper", "Metal", "Glass", "E-Waste"]
    estimated_weight_kg: float = Field(description="Estimated weight in kg for this detected object/cluster")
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

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            material TEXT NOT NULL,
            weight REAL NOT NULL,
            seller TEXT NOT NULL,
            notes TEXT,
            market_price INTEGER NOT NULL,
            eco_price INTEGER NOT NULL,
            lat REAL NOT NULL,
            lng REAL NOT NULL
        )
    """)
    cursor.execute("SELECT COUNT(*) FROM listings")
    if cursor.fetchone()[0] == 0:
        seed_data = [
            ("Sorted PET Bottles Lot (Grade A)", "Plastic", 10.0, "GreenHome Society, MVP Colony", "Grade A (Clean & Dry) • 100% sorted PET", 300, 165, 17.7447, 83.3311),
            ("Corrugated Cardboard Boxes (Grade A)", "Paper", 25.0, "Metro Stationery, Gajuwaka", "Grade A (Clean & Dry) • Flattened dry cartons", 450, 248, 17.6868, 83.2185),
            ("Aluminum Cans & Scrap (Grade B)", "Metal", 8.0, "Ravi Workshop, Madhapur", "Grade B (Minor Labels/Dust) • High-grade aluminum", 720, 360, 17.4483, 78.3915),
        ]
        cursor.executemany(
            """INSERT INTO listings 
               (title, material, weight, seller, notes, market_price, eco_price, lat, lng) 
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            seed_data,
        )
    conn.commit()
    conn.close()

init_db()

# 1. Real-Time AI Vision Analysis Endpoint
@app.post("/api/analyze-waste")
async def analyze_waste(image: UploadFile = File(...)):
    if not os.getenv("GEMINI_API_KEY"):
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is missing in .env")

    image_bytes = await image.read()
    mime_type = image.content_type or "image/jpeg"

    prompt = (
        "Perform real-time recyclable waste object detection and quality grading on this image. "
        "Detect each prominent recyclable object or distinct pile (up to 10 items) and return its "
        "2D bounding box [ymin, xmin, ymax, xmax] normalized to 0-1000, material category "
        "(Plastic, Paper, Metal, Glass, or E-Waste), and estimated weight in kg. "
        "Also assign an overall cleanliness/contamination grade and a short sorting tip."
    )

    try:
        response = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=AdvancedWasteAnalysis,
                temperature=0.2,
            ),
        )
        analysis = AdvancedWasteAnalysis.model_validate_json(response.text)

        total_weight = 0.0
        total_market_price = 0.0

        for item in analysis.detected_items:
            w = max(0.2, item.estimated_weight_kg)
            total_weight += w
            rate = MARKET_RATES.get(item.material_type, 25)
            total_market_price += rate * w

        if total_weight == 0:
            total_weight = 1.0
            total_market_price = MARKET_RATES.get(analysis.primary_material, 25)

        multiplier = GRADE_MULTIPLIERS.get(analysis.quality_grade, 0.50)
        market_price = max(10, round(total_market_price))
        eco_price = max(5, round(market_price * multiplier))

        return {
            "primary_material": analysis.primary_material,
            "bundle_title": analysis.bundle_title or f"Mixed {analysis.primary_material} Recyclable Lot",
            "quality_grade": analysis.quality_grade,
            "discount_percent": round((1 - multiplier) * 100),
            "recyclability_notes": analysis.recyclability_notes,
            "total_weight_kg": round(total_weight, 2),
            "market_price": market_price,
            "eco_price": eco_price,
            "detected_items": [item.model_dump() for item in analysis.detected_items],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI Vision failed: {str(e)}")

# 2. Send Waste Quote & Pickup Details to Customer Email
@app.post("/api/send-email")
async def send_customer_email(
    recipient_email: str = Form(...),
    title: str = Form(...),
    material: str = Form(...),
    weight: float = Form(...),
    notes: str = Form(""),
    seller: str = Form(...),
    market_price: str = Form(...),
    eco_price: str = Form(...),
    lat: float = Form(17.7231),
    lng: float = Form(83.3013),
):
    smtp_user = os.getenv("SMTP_EMAIL")
    smtp_pass = os.getenv("SMTP_APP_PASSWORD")

    if not smtp_user or not smtp_pass:
        raise HTTPException(
            status_code=500,
            detail="SMTP_EMAIL or SMTP_APP_PASSWORD is missing in your .env file."
        )

    maps_link = f"https://www.google.com/maps/search/?api=1&query={lat},{lng}"

    msg = EmailMessage()
    msg["Subject"] = f"♻️ EcoTrade AI Waste Quote & Pickup Details: {title}"
    msg["From"] = smtp_user
    msg["To"] = recipient_email

    body = f"""Hello,

Here are your AI-verified recyclable waste details from EcoTrade AI:

• Listing / Bundle Title: {title}
• Primary Material: {material}
• Estimated Total Weight: {weight} kg
• AI Cleanliness & Sorting Note: {notes or "Standard recyclable condition"}

Pricing Breakdown:
• Standard Market Value: {market_price}
• EcoTrade AI Offer Price: {eco_price}

Pickup Location Details:
• Seller / Location: {seller}
• GPS Coordinates: {lat:.4f}, {lng:.4f}
• Google Maps Pickup Pin: {maps_link}

Thank you for recycling and reducing pollution with EcoTrade AI!
"""
    msg.set_content(body)

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(smtp_user, smtp_pass)
            smtp.send_message(msg)
        return {"status": "sent", "recipient": recipient_email}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to send email: {str(e)}")

# 3. Save Listing to SQLite
@app.post("/api/listings")
async def create_listing(
    title: str = Form(...),
    material: str = Form(...),
    weight: float = Form(...),
    seller: str = Form(...),
    notes: str = Form(""),
    lat: float = Form(17.7231),
    lng: float = Form(83.3013),
):
    rate = MARKET_RATES.get(material, 25)
    market_price = max(10, round(rate * weight))
    eco_price = max(5, round(market_price * 0.5))

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO listings 
           (title, material, weight, seller, notes, market_price, eco_price, lat, lng) 
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (title, material, weight, seller, notes, market_price, eco_price, lat, lng),
    )
    conn.commit()
    new_id = cursor.lastrowid
    conn.close()
    return {"id": new_id, "message": "Listing saved"}

# 4. Get All Listings
@app.get("/api/listings")
def get_listings():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM listings ORDER BY id DESC").fetchall()
    conn.close()
    return [dict(row) for row in rows]

# 5. Checkout
@app.post("/api/checkout")
def checkout_items(item_ids: list[int]):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.executemany("DELETE FROM listings WHERE id = ?", [(i,) for i in item_ids])
    conn.commit()
    conn.close()
    return {"status": "confirmed"}

app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
def read_index():
    return FileResponse("static/index.html")