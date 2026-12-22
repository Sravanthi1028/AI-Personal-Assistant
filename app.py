
import os
import json
import ast
import operator
import sqlite3
import uuid
import re
import csv
import io
import hashlib
import secrets
import hmac
from datetime import datetime
from contextlib import contextmanager

import requests
import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pypdf import PdfReader
from docx import Document


# =========================================================
# 1. STREAMLIT CONFIGURATION
# =========================================================

st.set_page_config(
    page_title="NEXA | Enterprise AI Copilot",
    page_icon="✦",
    layout="wide",
    initial_sidebar_state="expanded"
)


# =========================================================
# 2. CONFIGURATION
# =========================================================

load_dotenv()

API_KEY = os.getenv("GEMINI_API_KEY")
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")

DB_FILE = "nexa.db"
MAX_AGENT_STEPS = 6

if not API_KEY:
    st.error("Gemini API key not found. Check your .env file.")
    st.stop()

client = genai.Client(api_key=API_KEY)


# =========================================================
# 3. DATABASE
# =========================================================

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def initialize_database():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                completed INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool_name TEXT,
                tool_input TEXT,
                tool_output TEXT,
                status TEXT,
                created_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT 'New conversation',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        # Add ownership columns safely to an existing NEXA 7.0 database.
        for table_name in ("tasks", "activity", "conversations"):
            columns = {
                row["name"] for row in conn.execute(
                    f"PRAGMA table_info({table_name})"
                ).fetchall()
            }
            if "user_id" not in columns:
                conn.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN user_id INTEGER"
                )

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON tasks(user_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_user_id ON activity(user_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_user_id ON conversations(user_id)"
        )


initialize_database()


# =========================================================
# 3A. NEXA 8.0 USER AUTHENTICATION
# =========================================================

PASSWORD_ITERATIONS = 600_000


def hash_password(password, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt),
        PASSWORD_ITERATIONS
    ).hex()
    return digest, salt


def verify_password(password, stored_hash, salt):
    calculated, _ = hash_password(password, salt)
    return hmac.compare_digest(calculated, stored_hash)


def register_user(username, password):
    username = username.strip()

    if len(username) < 3 or len(username) > 40:
        return False, "Username must contain 3 to 40 characters."
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
        return False, "Use letters, numbers, underscore, dot or hyphen in username."
    if len(password) < 8:
        return False, "Password must contain at least 8 characters."

    with get_db() as conn:
        if conn.execute(
            "SELECT 1 FROM users WHERE username = ?", (username,)
        ).fetchone():
            return False, "This username already exists."

        password_hash, salt = hash_password(password)
        conn.execute("""
            INSERT INTO users (username, password_hash, salt, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            username, password_hash, salt,
            datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")
        ))

        user_id = conn.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        ).fetchone()["id"]

        # The first account adopts existing NEXA 7.0 records.
        user_count = conn.execute(
            "SELECT COUNT(*) AS total FROM users"
        ).fetchone()["total"]

        if user_count == 1:
            for table_name in ("tasks", "activity", "conversations"):
                conn.execute(
                    f"UPDATE {table_name} SET user_id = ? WHERE user_id IS NULL",
                    (user_id,)
                )

    return True, "Account created. Please log in."


def authenticate_user(username, password):
    with get_db() as conn:
        user = conn.execute("""
            SELECT id, username, password_hash, salt
            FROM users WHERE username = ?
        """, (username.strip(),)).fetchone()

    if user and verify_password(password, user["password_hash"], user["salt"]):
        return {"id": user["id"], "username": user["username"]}
    return None


def render_authentication_page():
    st.markdown("""
    <div class="hero">
        <div class="hero-title">Welcome to NEXA</div>
        <div class="hero-text">Your secure, intelligent AI workspace.</div>
    </div>
    """, unsafe_allow_html=True)

    spacer_left, auth_col, spacer_right = st.columns([1, 1.2, 1])
    with auth_col:
        login_tab, register_tab = st.tabs(["Login", "Create Account"])

        with login_tab:
            st.markdown("### Sign in to your workspace")
            username = st.text_input("Username", key="auth_login_username")
            password = st.text_input(
                "Password", type="password", key="auth_login_password"
            )
            if st.button("Login", type="primary", use_container_width=True):
                user = authenticate_user(username, password)
                if user:
                    st.session_state.auth_user = user
                    st.session_state.authenticated = True
                    st.session_state.pop("conversation_id", None)
                    st.session_state.pop("messages", None)
                    st.rerun()
                else:
                    st.error("Incorrect username or password.")

        with register_tab:
            st.markdown("### Create your NEXA account")
            new_username = st.text_input(
                "Choose username", key="auth_register_username"
            )
            new_password = st.text_input(
                "Create password", type="password", key="auth_register_password"
            )
            confirm_password = st.text_input(
                "Confirm password", type="password", key="auth_confirm_password"
            )
            if st.button(
                "Create Account", type="primary", use_container_width=True
            ):
                if new_password != confirm_password:
                    st.error("Passwords do not match.")
                else:
                    success, message = register_user(new_username, new_password)
                    if success:
                        st.success(message)
                    else:
                        st.error(message)


def current_user_id():
    user = st.session_state.get("auth_user")
    return user["id"] if user else None


# =========================================================
# 4. TASK AND ACTIVITY DATABASE FUNCTIONS
# =========================================================

def add_activity(name, tool_input, output, status="Success"):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO activity
            (user_id, tool_name, tool_input, tool_output, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            current_user_id(),
            name,
            json.dumps(tool_input, default=str),
            json.dumps(output, default=str),
            status,
            datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")
        ))


def get_tasks():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM tasks
            WHERE user_id = ? ORDER BY id DESC
        """, (current_user_id(),)).fetchall()

    return [dict(row) for row in rows]


# NEXA 7.0: EXPORT TASKS AS CSV

def export_tasks_csv():
    tasks = get_tasks()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Task ID",
        "Task Name",
        "Status",
        "Created Date"
    ])

    for task in tasks:
        status = "Completed" if task["completed"] else "Pending"

        writer.writerow([
            task["id"],
            task["title"],
            status,
            task.get("created_at") or ""
        ])

    return output.getvalue()


def get_activities():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM activity
            WHERE user_id = ?
            ORDER BY id DESC LIMIT 20
        """, (current_user_id(),)).fetchall()

    return [dict(row) for row in rows]


def clear_activities():
    with get_db() as conn:
        conn.execute(
            "DELETE FROM activity WHERE user_id = ?",
            (current_user_id(),)
        )


# =========================================================
# 5. CONVERSATION MANAGEMENT
# =========================================================

def create_conversation():
    conversation_id = str(uuid.uuid4())
    now = datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")

    with get_db() as conn:
        conn.execute("""
            INSERT INTO conversations
            (id, user_id, title, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, (conversation_id, current_user_id(), "New conversation", now, now))

    return conversation_id


def get_conversations():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT id, title, created_at, updated_at
            FROM conversations
            WHERE user_id = ?
            ORDER BY rowid DESC
        """, (current_user_id(),)).fetchall()

    return [dict(row) for row in rows]


def get_conversation_messages(conversation_id):
    with get_db() as conn:
        rows = conn.execute("""
            SELECT m.role, m.content, m.created_at
            FROM chat_messages AS m
            INNER JOIN conversations AS c ON c.id = m.conversation_id
            WHERE m.conversation_id = ? AND c.user_id = ?
            ORDER BY m.id
        """, (conversation_id, current_user_id())).fetchall()

    return [dict(row) for row in rows]


def save_chat_message(conversation_id, role, content):
    now = datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")

    with get_db() as conn:
        owned = conn.execute("""
            SELECT 1 FROM conversations WHERE id = ? AND user_id = ?
        """, (conversation_id, current_user_id())).fetchone()
        if not owned:
            return

        conn.execute("""
            INSERT INTO chat_messages
            (conversation_id, role, content, created_at)
            VALUES (?, ?, ?, ?)
        """, (conversation_id, role, content, now))

        conn.execute("""
            UPDATE conversations
            SET updated_at = ?
            WHERE id = ? AND user_id = ?
        """, (now, conversation_id, current_user_id()))

def update_conversation_title(conversation_id, title):
    clean_title = " ".join(title.strip().split())[:45]

    if not clean_title:
        clean_title = "New conversation"

    with get_db() as conn:
        conn.execute("""
            UPDATE conversations
            SET title = ?
            WHERE id = ? AND user_id = ? AND title = 'New conversation'
        """, (clean_title, conversation_id, current_user_id()))


def delete_conversation(conversation_id):
    with get_db() as conn:
        owned = conn.execute("""
            SELECT 1 FROM conversations WHERE id = ? AND user_id = ?
        """, (conversation_id, current_user_id())).fetchone()
        if not owned:
            return

        conn.execute("""
            DELETE FROM chat_messages
            WHERE conversation_id = ?
        """, (conversation_id,))

        conn.execute("""
            DELETE FROM conversations
            WHERE id = ? AND user_id = ?
        """, (conversation_id, current_user_id()))


# =========================================================
# 6. EXPORT CONVERSATION
# =========================================================

def export_conversation(conversation_id):
    messages = get_conversation_messages(conversation_id)
    conversations = get_conversations()

    title = next(
        (
            item["title"]
            for item in conversations
            if item["id"] == conversation_id
        ),
        "NEXA Conversation"
    )

    content = f"NEXA - {title}\n"
    content += "=" * 60 + "\n\n"

    for message in messages:
        role = message["role"].upper()

        content += f"{role}\n"
        content += "-" * 30 + "\n"
        content += message["content"] + "\n"

        if message.get("created_at"):
            content += f"Date: {message['created_at']}\n"

        content += "\n" + "=" * 60 + "\n\n"

    return content


def get_export_filename(conversation_id):
    conversations = get_conversations()

    title = next(
        (
            item["title"]
            for item in conversations
            if item["id"] == conversation_id
        ),
        "nexa_conversation"
    )

    safe_title = re.sub(r"[^a-zA-Z0-9_-]", "_", title)
    safe_title = safe_title.strip("_")[:40]

    if not safe_title:
        safe_title = "nexa_conversation"

    return f"{safe_title}.txt"


# =========================================================
# 7. PYTHON TOOLS
# =========================================================

def get_current_datetime():
    now = datetime.now()

    return {
        "date": now.strftime("%d %B %Y"),
        "time": now.strftime("%I:%M:%S %p"),
        "day": now.strftime("%A")
    }


def calculate(expression: str):

    allowed_operators = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
        ast.Pow: operator.pow,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos
    }

    def evaluate(node):

        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value

        if isinstance(node, ast.BinOp):

            op_type = type(node.op)

            if op_type not in allowed_operators:
                raise ValueError("Unsupported operator.")

            left = evaluate(node.left)
            right = evaluate(node.right)

            if op_type == ast.Pow and abs(right) > 10:
                raise ValueError("Exponent is too large.")

            return allowed_operators[op_type](left, right)

        if isinstance(node, ast.UnaryOp):

            op_type = type(node.op)

            if op_type not in allowed_operators:
                raise ValueError("Unsupported operator.")

            return allowed_operators[op_type](evaluate(node.operand))

        raise ValueError("Invalid mathematical expression.")

    try:
        tree = ast.parse(expression, mode="eval")
        result = evaluate(tree.body)

        return {
            "expression": expression,
            "result": result
        }

    except Exception as e:
        return {"error": str(e)}


def add_task(title: str):

    title = title.strip()

    if not title:
        return {"error": "Task title cannot be empty."}

    with get_db() as conn:

        cursor = conn.execute("""
            INSERT INTO tasks (user_id, title, completed, created_at)
            VALUES (?, ?, 0, ?)
        """, (
            current_user_id(),
            title,
            datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")
        ))

        task_id = cursor.lastrowid

    return {
        "message": "Task added successfully.",
        "task_id": task_id,
        "title": title
    }


def list_tasks():

    tasks = get_tasks()

    if not tasks:
        return {"message": "There are no tasks currently."}

    return {
        "tasks": [
            {
                "task_id": task["id"],
                "title": task["title"],
                "completed": bool(task["completed"])
            }
            for task in tasks
        ]
    }


def complete_task(task_id: int):

    with get_db() as conn:

        cursor = conn.execute("""
            UPDATE tasks
            SET completed = 1
            WHERE id = ? AND user_id = ?
        """, (task_id, current_user_id()))

    if cursor.rowcount == 0:
        return {"error": f"Task ID {task_id} was not found."}

    return {
        "message": "Task marked as completed.",
        "task_id": task_id
    }


def get_weather(city: str):

    try:

        geo_response = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={
                "name": city,
                "count": 1,
                "language": "en",
                "format": "json"
            },
            timeout=15
        )

        geo_response.raise_for_status()
        geo_data = geo_response.json()

        results = geo_data.get("results", [])

        if not results:
            return {"error": f"Could not find city: {city}"}

        place = results[0]

        weather_response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": (
                    "temperature_2m,"
                    "relative_humidity_2m,"
                    "apparent_temperature,"
                    "precipitation,"
                    "weather_code,"
                    "wind_speed_10m"
                ),
                "timezone": "auto"
            },
            timeout=15
        )

        weather_response.raise_for_status()
        current = weather_response.json()["current"]

        return {
            "city": place.get("name"),
            "country": place.get("country"),
            "temperature_celsius": current.get("temperature_2m"),
            "feels_like_celsius": current.get("apparent_temperature"),
            "humidity_percent": current.get("relative_humidity_2m"),
            "wind_speed_kmh": current.get("wind_speed_10m"),
            "precipitation_mm": current.get("precipitation"),
            "weather_code": current.get("weather_code")
        }

    except Exception as e:
        return {"error": f"Weather service error: {str(e)}"}


# =========================================================
# 7A. GEMINI IMAGE GENERATION
# =========================================================

def generate_image(prompt: str):
    """Generate a real image using the separately configured Gemini image model."""
    prompt = str(prompt or "").strip()
    if not prompt:
        return {"error": "Please describe the image you want."}

    enhanced_prompt = (
        "Create an actual image, not a text explanation. Follow the user's requested "
        "subject, composition, colors and aspect ratio. If visible text is requested, "
        "use the same language and native script as the user's request. Preserve "
        "important visual details. User request: " + prompt
    )

    try:
        response = client.models.generate_content(
            model=IMAGE_MODEL,
            contents=enhanced_prompt,
            config=types.GenerateContentConfig(response_modalities=["TEXT", "IMAGE"])
        )
        parts = getattr(response, "parts", None) or []
        if not parts and getattr(response, "candidates", None):
            parts = response.candidates[0].content.parts

        image_bytes = None
        mime_type = "image/png"
        explanatory_text = ""
        for part in parts:
            if getattr(part, "text", None):
                explanatory_text += part.text + "\n"
            inline_data = getattr(part, "inline_data", None)
            if inline_data and getattr(inline_data, "data", None):
                image_bytes = inline_data.data
                mime_type = getattr(inline_data, "mime_type", None) or mime_type
                break

        if not image_bytes:
            return {"error": explanatory_text.strip() or "The image model did not return image data."}

        if isinstance(image_bytes, str):
            import base64
            image_bytes = base64.b64decode(image_bytes)

        st.session_state.setdefault("generated_images", [])
        record = {
            "prompt": prompt,
            "bytes": image_bytes,
            "mime_type": mime_type,
            "created_at": datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")
        }
        st.session_state.generated_images.append(record)
        return {
            "success": True,
            "message": "The image was generated and is ready to view and download.",
            "image_number": len(st.session_state.generated_images)
        }
    except Exception as error:
        return {
            "error": (
                f"Image generation failed with {IMAGE_MODEL}: {error}. "
                "Check the GEMINI_API_KEY, model availability and API quota."
            )
        }


def get_native_language_code(value: str) -> str:
    """Detect common Indian-language scripts for localized UI confirmations."""
    value = value or ""
    checks = [
        ("te", r"[\u0C00-\u0C7F]"),
        ("hi", r"[\u0900-\u097F]"),
        ("ta", r"[\u0B80-\u0BFF]"),
        ("kn", r"[\u0C80-\u0CFF]"),
        ("ml", r"[\u0D00-\u0D7F]"),
        ("bn", r"[\u0980-\u09FF]")
    ]
    for code, pattern in checks:
        if re.search(pattern, value):
            return code
    return "en"


def localized_image_message(prompt: str, success: bool) -> str:
    language = get_native_language_code(prompt)
    messages = {
        "te": ("చిత్రం విజయవంతంగా రూపొందించబడింది. కింద ప్రదర్శించబడింది. డౌన్‌లోడ్ బటన్‌ను ఉపయోగించి భద్రపరచండి.",
               "చిత్రాన్ని రూపొందించడం సాధ్యపడలేదు. దయచేసి API కీ, మోడల్ అనుమతి, కోటాను తనిఖీ చేయండి."),
        "hi": ("चित्र सफलतापूर्वक तैयार हो गया है और नीचे दिखाई दे रहा है। इसे सहेजने के लिए डाउनलोड बटन दबाएँ।",
               "चित्र तैयार नहीं हो पाया। कृपया API कुंजी, मॉडल की उपलब्धता और कोटा जाँचें।"),
        "ta": ("படம் வெற்றிகரமாக உருவாக்கப்பட்டு கீழே காட்டப்பட்டுள்ளது. சேமிக்க பதிவிறக்க பொத்தானைப் பயன்படுத்தவும்.",
               "படத்தை உருவாக்க முடியவில்லை. API விசை, மாதிரி அணுகல் மற்றும் வரம்பைச் சரிபார்க்கவும்."),
        "kn": ("ಚಿತ್ರವನ್ನು ಯಶಸ್ವಿಯಾಗಿ ರಚಿಸಲಾಗಿದೆ ಮತ್ತು ಕೆಳಗೆ ತೋರಿಸಲಾಗಿದೆ. ಉಳಿಸಲು ಡೌನ್‌ಲೋಡ್ ಬಟನ್ ಬಳಸಿ.",
               "ಚಿತ್ರವನ್ನು ರಚಿಸಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ. API ಕೀ, ಮಾದರಿ ಪ್ರವೇಶ ಮತ್ತು ಮಿತಿಯನ್ನು ಪರಿಶೀಲಿಸಿ."),
        "ml": ("ചിത്രം വിജയകരമായി സൃഷ്ടിച്ചു. താഴെ കാണാം. സംരക്ഷിക്കാൻ ഡൗൺലോഡ് ബട്ടൺ ഉപയോഗിക്കുക.",
               "ചിത്രം സൃഷ്ടിക്കാനായില്ല. API കീ, മോഡൽ ലഭ്യത, പരിധി എന്നിവ പരിശോധിക്കുക."),
        "bn": ("ছবিটি সফলভাবে তৈরি হয়েছে এবং নিচে দেখানো হয়েছে। সংরক্ষণ করতে ডাউনলোড বোতাম ব্যবহার করুন।",
               "ছবি তৈরি করা যায়নি। API কী, মডেলের প্রাপ্যতা এবং সীমা পরীক্ষা করুন।"),
        "en": ("Your image has been generated and is displayed below. Use the download button to save it.",
               "Image generation failed. Check the API key, model access and quota.")
    }
    return messages.get(language, messages["en"])[0 if success else 1]


def is_image_generation_request(prompt: str) -> bool:
    """Deterministic image-intent routing so the chat model cannot ignore the image tool."""
    value = (prompt or "").lower()
    patterns = [
        r"\b(generate|create|draw|design|render|make)\b.{0,100}\b(image|picture|photo|illustration|map|poster|logo|wallpaper|artwork)\b",
        r"\b(image|picture|photo|illustration|map|poster|logo|wallpaper|artwork)\b.{0,100}\b(generate|create|draw|design|render|make)\b",
        r"\b(download|save)\b.{0,80}\b(image|picture|photo|map|poster|wallpaper)\b",
        r"\b(image|picture|photo|map|poster|wallpaper)\b.{0,80}\b(download|save)\b",
        r"చిత్రం|చిత్రాన్ని|బొమ్మ|మ్యాప్|పటాన్ని|చిత్రాలు|బొమ్మలు",
        r"तस्वीर|चित्र|नक्शा|मानचित्र|पोस्टर|फोटो",
        r"படம்|வரைபடம்|புகைப்படம்|போஸ்டர்",
        r"ಚಿತ್ರ|ನಕ್ಷೆ|ಫೋಟೋ|ಪೋಸ್ಟರ್",
        r"ചിത്രം|മാപ്പ്|ഫോട്ടോ|പോസ്റ്റർ",
        r"ছবি|মানচিত্র|পোস্টার"
    ]
    return any(re.search(pattern, value, re.IGNORECASE) for pattern in patterns)


# =========================================================
# 8. GEMINI FUNCTION DECLARATIONS
# =========================================================

TOOL_DECLARATIONS = [

    types.FunctionDeclaration(
        name="get_current_datetime",
        description="Get the current date, time and day.",
        parameters_json_schema={
            "type": "object",
            "properties": {},
            "required": []
        }
    ),

    types.FunctionDeclaration(
        name="calculate",
        description="Calculate a mathematical expression.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": "Mathematical expression."
                }
            },
            "required": ["expression"]
        }
    ),

    types.FunctionDeclaration(
        name="add_task",
        description="Add a task to the user's task list.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"}
            },
            "required": ["title"]
        }
    ),

    types.FunctionDeclaration(
        name="list_tasks",
        description="Get all tasks.",
        parameters_json_schema={
            "type": "object",
            "properties": {},
            "required": []
        }
    ),

    types.FunctionDeclaration(
        name="complete_task",
        description="Complete a task using its ID.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"}
            },
            "required": ["task_id"]
        }
    ),

    types.FunctionDeclaration(
        name="get_weather",
        description="Get current weather for a city.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "city": {"type": "string"}
            },
            "required": ["city"]
        }
    ),

    types.FunctionDeclaration(
        name="generate_image",
        description=(
            "Generate an actual image whenever the user asks to create, draw, design, "
            "render or make a picture, illustration, map, poster, logo or other image. "
            "Do not answer with a text-only explanation."
        ),
        parameters_json_schema={
                        "type": "object",
            "properties": {"prompt": {"type": "string"}},
            "required": ["prompt"]
        }
    )
]

GEMINI_TOOLS = [
    types.Tool(function_declarations=TOOL_DECLARATIONS)
]


# =========================================================
# 9. TOOL EXECUTION
# =========================================================

AVAILABLE_FUNCTIONS = {
    "get_current_datetime": get_current_datetime,
    "calculate": calculate,
    "add_task": add_task,
    "list_tasks": list_tasks,
    "complete_task": complete_task,
    "get_weather": get_weather,
    "generate_image": generate_image
}


def execute_tool(function_name, arguments):

    try:

        function = AVAILABLE_FUNCTIONS.get(function_name)

        if function is None:
            raise ValueError(f"Unknown tool: {function_name}")

        result = function(**arguments)

        status = (
            "Failed"
            if isinstance(result, dict) and "error" in result
            else "Success"
        )

        add_activity(
            function_name,
            arguments,
            result,
            status
        )

        return result

    except Exception as e:

        error_result = {"error": str(e)}

        add_activity(
            function_name,
            arguments,
            error_result,
            "Failed"
        )

        return error_result


# =========================================================
# 10. AGENT INSTRUCTIONS
# =========================================================

SYSTEM_INSTRUCTION = """
You are NEXA, an intelligent multilingual AI personal assistant and creative copilot.

LANGUAGE RULES — MUST FOLLOW:
- Detect the language of the user's latest message and respond in that same language.
- Telugu input: respond entirely in natural Telugu using తెలుగు లిపి. Never write Telugu in English/Roman letters.
- Hindi input: respond entirely in हिन्दी using देवनागरी लिपि. Never transliterate Hindi into English letters.
- Tamil: தமிழ் script; Kannada: ಕನ್ನಡ script; Malayalam: മലയാളം script; Bengali: বাংলা script. Use the correct native script for other languages too.
- English input: respond in English.
- For mixed-language input, use the dominant language and its native script. Preserve code, URLs, technical identifiers and product/model names only when they must remain exact.
- Do not switch to English merely because tool outputs, system instructions or technical terms are in English. Translate explanations and labels into the user's language.
- For voice input, identify the spoken language and answer in that language and native script.

IMAGE GENERATION RULES — MUST FOLLOW:
- When the user asks to generate, create, draw, design, render or make an image, picture, illustration, map, poster, logo or visual artwork, call generate_image.
- Never claim that you are text-only or cannot generate images. Never substitute a written description for an image-generation request.
- After successful generation, state briefly in the user's language that the image is displayed and can be downloaded using the download control.
- If generation fails, report the actual error. Never pretend an image was generated.
- For maps, create a visually clear illustration but do not claim it is an official or cartographically exact map.

AVAILABLE TOOLS:
1. Get current date and time.
2. Perform mathematical calculations.
3. Add, list and complete tasks.
4. Get live weather information.
5. Generate actual downloadable images.

GENERAL RULES:
- Use tools for actions and live information; never pretend an action succeeded without using its tool.
- Use calculate for calculations; get_weather for weather; get_current_datetime for date/time; add_task to create tasks; list_tasks when task IDs are unclear.
- Never invent task IDs, weather information or statistics.
- Explain tool results in the user's language and native script.
- Be helpful, concise and professional.
"""


# =========================================================
# 10A. DOCUMENT, IMAGE AND AUDIO SUPPORT
# =========================================================

def prepare_attachments(uploaded_files):
    """Convert uploaded files into Gemini-readable context."""
    text_sections = []
    media_parts = []

    for uploaded_file in uploaded_files or []:
        file_name = uploaded_file.name
        extension = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
        file_bytes = uploaded_file.getvalue()
        mime_type = uploaded_file.type or "application/octet-stream"

        try:
            if extension == "pdf":
                reader = PdfReader(io.BytesIO(file_bytes))
                extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
                text_sections.append(f"DOCUMENT: {file_name}\n{extracted[:60000]}")

            elif extension == "docx":
                document = Document(io.BytesIO(file_bytes))
                extracted = "\n".join(p.text for p in document.paragraphs)
                text_sections.append(f"DOCUMENT: {file_name}\n{extracted[:60000]}")

            elif extension in ("txt", "md", "csv"):
                extracted = file_bytes.decode("utf-8", errors="replace")
                text_sections.append(f"DOCUMENT: {file_name}\n{extracted[:60000]}")

            elif extension in ("png", "jpg", "jpeg", "webp"):
                media_parts.append(types.Part.from_bytes(data=file_bytes, mime_type=mime_type))
                text_sections.append(f"The user attached image: {file_name}. Analyze the image in the context of the request.")

            else:
                text_sections.append(f"Attachment {file_name} was not processed because its format is not supported.")

        except Exception as error:
            text_sections.append(f"Could not read {file_name}: {error}")

    return "\n\n".join(text_sections), media_parts


# =========================================================
# 11. AGENT LOOP
# =========================================================

def ask_agent(user_prompt, extra_parts=None):

    # Route image requests directly to the image model. This prevents a text-only
    # chat response when Gemini declines to call the image-generation function.
    if is_image_generation_request(user_prompt) and not extra_parts:
        result = execute_tool("generate_image", {"prompt": user_prompt})
        if isinstance(result, dict) and result.get("success"):
            return localized_image_message(user_prompt, True)
        error_detail = str(result.get("error", "Unknown error"))
        return localized_image_message(user_prompt, False) + "\n\n" + error_detail

    contents = []

    previous_messages = st.session_state.messages[:-1][-12:]

    for message in previous_messages:

        role = message["role"]
        gemini_role = "model" if role == "assistant" else role

        if gemini_role not in ("user", "model"):
            continue

        contents.append(
            types.Content(
                role=gemini_role,
                parts=[
                    types.Part.from_text(text=message["content"])
                ]
            )
        )

    user_parts = [types.Part.from_text(text=user_prompt)]
    if extra_parts:
        user_parts.extend(extra_parts)

    contents.append(
        types.Content(
            role="user",
            parts=user_parts
        )
    )

    try:

        for step in range(MAX_AGENT_STEPS):

            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION,
                    tools=GEMINI_TOOLS,
                    temperature=0.3
                )
            )

            function_calls = response.function_calls

            if not function_calls:
                return response.text or "I couldn't generate a response."

            model_content = response.candidates[0].content
            contents.append(model_content)

            function_response_parts = []

            for function_call in function_calls:

                function_name = function_call.name
                arguments = dict(function_call.args or {})

                with st.status(
                    f"Executing: {function_name}",
                    expanded=True
                ) as status:

                    result = execute_tool(function_name, arguments)

                    if isinstance(result, dict) and "error" in result:
                        status.update(
                            label=f"Failed: {function_name}",
                            state="error"
                        )
                    else:
                        status.update(
                            label=f"Completed: {function_name}",
                            state="complete"
                        )

                function_response_parts.append(
                    types.Part.from_function_response(
                        name=function_name,
                        response={"result": result}
                    )
                )

            contents.append(
                types.Content(
                    role="user",
                    parts=function_response_parts
                )
            )

        return "Maximum tool-execution steps reached. Try a simpler request."

    except Exception as e:
        return f"Something went wrong: {str(e)}"


# =========================================================
# 12. UI STYLING
# =========================================================

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;600;700&display=swap');
:root { --bg:#080d19; --panel:#101a2b; --panel2:#142239; --line:rgba(145,174,214,.16); --muted:#91a4c0; --text:#edf4ff; --blue:#69a9ff; --cyan:#64e1e3; }
html, body, [class*="css"] { font-family:'DM Sans',sans-serif; }
.stApp { background: radial-gradient(ellipse at 75% -10%,rgba(58,111,196,.22),transparent 38%), radial-gradient(ellipse at 0% 60%,rgba(35,84,132,.12),transparent 34%),var(--bg); color:var(--text); }
[data-testid="stHeader"] { background:rgba(8,13,25,.72); }
[data-testid="stSidebar"] { background:linear-gradient(180deg,#0d1729 0%,#0a1220 100%); border-right:1px solid var(--line); }
[data-testid="stSidebar"] > div:first-child { padding-top:1.2rem; }
[data-testid="stMainBlockContainer"] { max-width:1600px; padding-top:1.8rem; padding-bottom:3rem; }
h1,h2,h3,h4,p,li,label { color:var(--text); }
.nexa-brand-row { display:flex; align-items:center; gap:11px; margin:4px 0 2px; }
.nexa-logo { width:43px;height:43px;display:flex;align-items:center;justify-content:center;border-radius:15px; background:linear-gradient(135deg,#347fe8,#62d6df); color:#071426; font-family:'Space Grotesk';font-size:25px;font-weight:800;box-shadow:0 8px 26px rgba(52,127,232,.28); }
.nexa-brand { font-family:'Space Grotesk',sans-serif;font-size:27px;font-weight:700;letter-spacing:2px;color:#f4f8ff;line-height:1.05; }
.nexa-subtitle { color:#8198b8;font-size:10px;letter-spacing:1.7px;margin-top:5px;font-weight:700; }
.hero { position:relative;overflow:hidden;background:linear-gradient(115deg,rgba(22,43,72,.98),rgba(16,33,58,.96) 55%,rgba(20,57,79,.92));border:1px solid rgba(116,169,229,.24);padding:26px 30px;border-radius:22px;margin:0 0 22px;box-shadow:0 18px 50px rgba(0,0,0,.16); }
.hero:after { content:'✦';position:absolute;right:38px;top:-26px;font-size:150px;color:rgba(119,190,255,.08);transform:rotate(12deg); }
.hero-title { font-family:'Space Grotesk',sans-serif;font-size:clamp(23px,3vw,32px);font-weight:700;color:#f6f9ff;letter-spacing:-.7px; }
.hero-text { color:#a9bdd8;font-size:14px;margin-top:7px;max-width:720px;line-height:1.6; }
.metric-card { background:linear-gradient(145deg,rgba(20,34,55,.96),rgba(14,25,42,.96));border:1px solid var(--line);border-radius:17px;padding:17px 19px;min-height:105px;box-shadow:0 10px 28px rgba(0,0,0,.10);transition:transform .2s,border-color .2s; }
.metric-card:hover { transform:translateY(-2px);border-color:rgba(105,169,255,.45); }
.metric-label { color:#91a6c3;font-size:10px;font-weight:700;letter-spacing:1.3px; }
.metric-value { color:#f4f8ff;font-family:'Space Grotesk';font-size:29px;font-weight:700;margin-top:7px; }
.section-label { color:#8fc2ff;font-size:10px;font-weight:800;letter-spacing:1.6px;margin:4px 0 13px;text-transform:uppercase; }
div[data-testid="stChatMessage"] { background:linear-gradient(145deg,rgba(18,31,51,.98),rgba(14,25,42,.98));border:1px solid rgba(140,171,211,.15);border-radius:18px;padding:15px 17px;margin-bottom:13px;box-shadow:0 8px 24px rgba(0,0,0,.10); }
div[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] p { line-height:1.65; }
[data-testid="stChatInput"] { border:1px solid rgba(105,169,255,.35)!important;border-radius:18px!important;background:#111e32!important;box-shadow:0 8px 30px rgba(0,0,0,.18); }
[data-testid="stChatInput"] textarea { color:#f4f8ff!important; }
[data-testid="stFileUploader"] section { background:rgba(18,31,51,.72);border:1px dashed rgba(111,166,232,.42);border-radius:15px; }
.stTextInput input,.stTextArea textarea,.stSelectbox div[data-baseweb="select"] { background:#111e32!important;color:#f4f8ff!important;border:1px solid #2b405d!important;border-radius:11px!important; }
.stButton button,.stDownloadButton button { border-radius:11px;border:1px solid rgba(113,157,211,.25);background:linear-gradient(135deg,#172a46,#1b3556);color:#edf5ff;font-weight:600;min-height:40px;transition:all .18s ease; }
.stButton button:hover,.stDownloadButton button:hover { background:linear-gradient(135deg,#24518a,#22617c);border-color:#6eb7ff;color:white;transform:translateY(-1px); }
.stButton button[kind="primary"] { background:linear-gradient(110deg,#347fe8,#26a9b5);border:0;color:white; }
[data-testid="stExpander"] { background:rgba(17,30,50,.72);border:1px solid var(--line);border-radius:13px; }
[data-testid="stMetric"] { background:rgba(17,30,50,.72);padding:12px;border:1px solid var(--line);border-radius:13px; }
[data-testid="stProgress"] > div > div { background:linear-gradient(90deg,#438cf0,#59d5d4); }
hr { border-color:var(--line)!important; }
small,.stCaption { color:var(--muted)!important; }
[data-testid="stSidebar"] .stButton button { width:100%; }
@media(max-width:900px){ [data-testid="stMainBlockContainer"]{padding-left:1rem;padding-right:1rem}.hero{padding:21px}.metric-card{padding:13px} }
</style>
""", unsafe_allow_html=True)


# =========================================================
# 12A. BROWSER TEXT-TO-SPEECH
# =========================================================

def render_speech_controls(text_to_speak, key_suffix):
    """Show browser-native Speak and Stop controls for an AI response."""
    safe_text = json.dumps(str(text_to_speak)).replace("</", "<\\/")
    component_html = f"""
    <div style="display:flex;gap:8px;align-items:center;background:#111c2e;padding:8px;border-radius:10px;">
      <button id="speak_{key_suffix}" style="background:#1d4773;color:white;border:1px solid #4779a8;border-radius:8px;padding:7px 13px;cursor:pointer;">🔊 Speak response</button>
      <button id="stop_{key_suffix}" style="background:#26364b;color:white;border:1px solid #43546b;border-radius:8px;padding:7px 13px;cursor:pointer;">■ Stop</button>
    </div>
    <script>
      const responseText = {safe_text};
      const speakButton = document.getElementById("speak_{key_suffix}");
      const stopButton = document.getElementById("stop_{key_suffix}");
      speakButton.addEventListener("click", () => {{
        if (!("speechSynthesis" in window)) {{ alert("Speech output is not supported by this browser."); return; }}
        window.speechSynthesis.cancel();
        const utterance = new SpeechSynthesisUtterance(responseText);
        utterance.rate = 1;
        window.speechSynthesis.speak(utterance);
      }});
      stopButton.addEventListener("click", () => {{
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
      }});
    </script>
    """
    st.components.v1.html(component_html, height=52, scrolling=False)


# =========================================================
# 13. NEXA 8.0 AUTHENTICATION GATE
# =========================================================

if "authenticated" not in st.session_state:
    st.session_state.authenticated = False

if "auth_user" not in st.session_state:
    st.session_state.auth_user = None

if not st.session_state.authenticated:
    render_authentication_page()
    st.stop()


# =========================================================
# 14. SESSION STATE
# =========================================================

if "current_tool" not in st.session_state:
    st.session_state.current_tool = None

if "generated_images" not in st.session_state:
    st.session_state.generated_images = []

if "conversation_id" not in st.session_state:

    saved_conversations = get_conversations()

    if saved_conversations:
        st.session_state.conversation_id = saved_conversations[0]["id"]
    else:
        st.session_state.conversation_id = create_conversation()

if "messages" not in st.session_state:

    st.session_state.messages = get_conversation_messages(
        st.session_state.conversation_id
    )


# =========================================================
# 14. SIDEBAR AND CONVERSATION MANAGEMENT
# =========================================================

with st.sidebar:

    st.markdown(
        '<div class="nexa-brand-row"><div class="nexa-logo">✦</div>'
        '<div><div class="nexa-brand">NEXA</div>'
        '<div class="nexa-subtitle">YOUR AGENTIC AI COPILOT</div></div></div>',
        unsafe_allow_html=True
    )

    st.caption(f"Signed in: {st.session_state.auth_user['username']}")
    if st.button("↪ Logout", use_container_width=True):
        st.session_state.authenticated = False
        st.session_state.auth_user = None
        st.session_state.pop("conversation_id", None)
        st.session_state.pop("messages", None)
        st.rerun()

    st.divider()

    st.markdown("### Workspace")
    st.markdown("🤖 **NEXA AI Assistant**")
    st.caption("Your intelligent space to think, create and get things done.")

    st.divider()

    st.markdown("### AI Capabilities")

    st.markdown("""
    - Natural language understanding
    - Python function calling
    - Live weather integration
    - Task automation
    - Mathematical computation
    - Date and time intelligence
    - PDF, Word, text and image analysis
    - Voice input and spoken AI responses
    - AI image generation and image downloads
    """)

    st.divider()

    if st.button("＋ New Conversation", use_container_width=True):

        st.session_state.conversation_id = create_conversation()
        st.session_state.messages = []

        st.rerun()

    saved_conversations = get_conversations()

    if saved_conversations:

        conversation_ids = [
            item["id"] for item in saved_conversations
        ]

        conversation_titles = {
            item["id"]: item["title"]
            for item in saved_conversations
        }

        selected_conversation = st.selectbox(
            "Conversation history",
            options=conversation_ids,
            index=(
                conversation_ids.index(st.session_state.conversation_id)
                if st.session_state.conversation_id in conversation_ids
                else 0
            ),
            format_func=lambda item_id: conversation_titles[item_id],
            key="conversation_selector"
        )

        if selected_conversation != st.session_state.conversation_id:

            st.session_state.conversation_id = selected_conversation

            st.session_state.messages = get_conversation_messages(
                selected_conversation
            )

            st.rerun()

        st.divider()

        st.caption("Manage selected conversation")

        if st.button(
            "🗑 Delete This Conversation",
            use_container_width=True
        ):

            delete_conversation(
                st.session_state.conversation_id
            )

            st.session_state.conversation_id = create_conversation()
            st.session_state.messages = []

            st.rerun()

        conversation_text = export_conversation(
            st.session_state.conversation_id
        )

        st.download_button(
            label="⬇ Export Conversation",
            data=conversation_text,
            file_name=get_export_filename(
                st.session_state.conversation_id
            ),
            mime="text/plain",
            use_container_width=True,
            disabled=len(st.session_state.messages) == 0
        )

    if st.button("Clear Chat Activity", use_container_width=True):

        clear_activities()
        st.rerun()

    st.divider()

    st.caption("Powered by Gemini AI | Python Tools")


# =========================================================
# 15. DASHBOARD HEADER
# =========================================================

hero_html = """
<div class="hero">
    <div class="hero-title">
        Meet NEXA — Your AI Workspace
    </div>

    <div class="hero-text">
        One intelligent workspace for conversations, documents, voice, tasks and agent-powered actions. Ask naturally. Get things done.
    </div>
</div>
"""

if hasattr(st, "html"):
    st.html(hero_html)
else:
    st.markdown(hero_html, unsafe_allow_html=True)


# =========================================================
# 16. TASK METRICS
# =========================================================

tasks = get_tasks()

total_tasks = len(tasks)

completed_tasks = sum(
    1 for task in tasks if task["completed"] == 1
)

pending_tasks = total_tasks - completed_tasks

progress = (
    completed_tasks / total_tasks
    if total_tasks > 0
    else 0
)

col1, col2, col3, col4 = st.columns(4)

with col1:

    st.markdown(f"""
    <div class="metric-card">
        <div class="metric-label">TOTAL TASKS</div>
        <div class="metric-value">{total_tasks}</div>
    </div>
    """, unsafe_allow_html=True)

with col2:

    st.markdown(f"""
    <div class="metric-card">
        <div class="metric-label">PENDING</div>
        <div class="metric-value">{pending_tasks}</div>
    </div>
    """, unsafe_allow_html=True)

with col3:

    st.markdown(f"""
    <div class="metric-card">
        <div class="metric-label">COMPLETED</div>
        <div class="metric-value">{completed_tasks}</div>
    </div>
    """, unsafe_allow_html=True)

with col4:

    st.markdown(f"""
    <div class="metric-card">
        <div class="metric-label">PRODUCTIVITY</div>
        <div class="metric-value">{progress * 100:.0f}%</div>
    </div>
    """, unsafe_allow_html=True)


# =========================================================
# 17. MAIN DASHBOARD
# =========================================================

st.write("")

left_column, right_column = st.columns(
    [1.55, 1],
    gap="large"
)


# =========================================================
# 18. CHAT INTERFACE
# =========================================================

with left_column:

    st.markdown(
        '<div class="section-label">AI ASSISTANT</div>',
        unsafe_allow_html=True
    )

    with st.container():

        if not st.session_state.messages:

            st.markdown("""
            ### ✦ Hello! I'm NEXA.

            Your personal AI copilot is ready. I can help you with:

            - Adding and managing tasks
            - Calculations
            - Current date and time
            - Weather information
            - Multi-step tool execution
            - Saved conversation history
            - Exporting conversations

            What would you like me to do?
            """)

        for message_index, message in enumerate(st.session_state.messages):

            with st.chat_message(message["role"], avatar="🤖" if message["role"] == "assistant" else "👤"):
                st.markdown(message["content"])
                if message["role"] == "assistant":
                    render_speech_controls(message["content"], f"history_{message_index}")

    # Show generated images with real download controls.
    for image_index, image_record in enumerate(st.session_state.generated_images):
        image_language = get_native_language_code(image_record["prompt"])
        image_labels = {
            "te": ("రూపొందించిన చిత్రం", "⬇ చిత్రాన్ని డౌన్‌లోడ్ చేయండి"),
            "hi": ("तैयार की गई तस्वीर", "⬇ तस्वीर डाउनलोड करें"),
            "ta": ("உருவாக்கப்பட்ட படம்", "⬇ படத்தைப் பதிவிறக்கவும்"),
            "kn": ("ರಚಿಸಿದ ಚಿತ್ರ", "⬇ ಚಿತ್ರವನ್ನು ಡೌನ್‌ಲೋಡ್ ಮಾಡಿ"),
            "ml": ("സൃഷ്ടിച്ച ചിത്രം", "⬇ ചിത്രം ഡൗൺലോഡ് ചെയ്യുക"),
            "bn": ("তৈরি করা ছবি", "⬇ ছবি ডাউনলোড করুন"),
            "en": ("Generated image", "⬇ Download generated image")
        }
        image_caption, download_label = image_labels.get(image_language, image_labels["en"])
        st.image(
            image_record["bytes"],
            caption=f"{image_caption}: {image_record['prompt'][:120]}",
            use_container_width=True
        )
        extension = "jpg" if "jpeg" in image_record.get("mime_type", "") else "png"
        st.download_button(
            download_label,
            data=image_record["bytes"],
            file_name=f"NEXA_generated_image_{image_index + 1}.{extension}",
            mime=image_record.get("mime_type", "image/png"),
            key=f"download_generated_image_{image_index}"
        )

    uploaded_files = st.file_uploader(
        "📎 Upload documents or images",
        type=["pdf", "docx", "txt", "md", "csv", "png", "jpg", "jpeg", "webp"],
        accept_multiple_files=True,
        help="Upload PDF, Word, text, CSV or image files for NEXA to analyze."
    )

    voice_recording = st.audio_input("🎤 Record a voice message")
    prompt = st.chat_input("Ask NEXA to do something...")
    send_voice = st.button(
        "Send voice message",
        key="send_voice_message",
        disabled=voice_recording is None
    )
    analyze_files = st.button(
        "Analyze uploaded files",
        key="analyze_uploaded_files",
        disabled=not uploaded_files
    )

    if prompt or send_voice or analyze_files:

        attachment_text, attachment_parts = prepare_attachments(uploaded_files)
        extra_parts = list(attachment_parts)

        if send_voice and voice_recording is not None:
            extra_parts.append(
                types.Part.from_bytes(
                    data=voice_recording.getvalue(),
                    mime_type=voice_recording.type or "audio/wav"
                )
            )

        if prompt:
            user_prompt = prompt
        elif send_voice:
            user_prompt = "Listen to the attached voice message, identify the spoken language, understand the request, and respond in that same language using its native writing script. Do not transliterate it into English letters."
        else:
            user_prompt = "Please analyze the uploaded file(s) and explain the important information."

        if attachment_text:
            user_prompt += "\n\nUploaded file content and context:\n" + attachment_text

        display_prompt = prompt or ("🎤 Voice message" if send_voice else "📎 Please analyze my uploaded file(s).")

        update_conversation_title(
            st.session_state.conversation_id,
            display_prompt
        )

        save_chat_message(
            st.session_state.conversation_id,
            "user",
            display_prompt
        )

        st.session_state.messages.append({
            "role": "user",
            "content": display_prompt
        })

        with st.chat_message("user", avatar="👤"):
            st.markdown(display_prompt)
            if uploaded_files:
                st.caption("Attachments: " + ", ".join(f.name for f in uploaded_files))
            if send_voice and voice_recording is not None:
                st.audio(voice_recording)

        with st.chat_message("assistant", avatar="🤖"):

            with st.spinner("NEXA is thinking..."):
                answer = ask_agent(user_prompt, extra_parts=extra_parts)

            st.markdown(answer)
            render_speech_controls(answer, "latest_response")

        save_chat_message(
            st.session_state.conversation_id,
            "assistant",
            answer
        )

        st.session_state.messages.append({
            "role": "assistant",
            "content": answer
        })

        st.rerun()


# =========================================================
# 19. TASK MANAGER
# =========================================================

with right_column:

    st.markdown(
        '<div class="section-label">TASK MANAGEMENT</div>',
        unsafe_allow_html=True
    )

    tasks = get_tasks()

    if not tasks:
        st.info("No tasks added yet.")

    for task in tasks:

        task_col, button_col = st.columns([4, 1])

        with task_col:

            if task["completed"]:

                st.markdown(
                    f"~~{task['title']}~~ "
                    "<span style='color:#65d69b'>✓</span>",
                    unsafe_allow_html=True
                )

            else:
                st.write(f"**{task['title']}**")

            st.caption(f"Task ID: {task['id']}")

        with button_col:

            if not task["completed"]:

                if st.button(
                    "✓",
                    key=f"complete_{task['id']}",
                    help="Mark task completed"
                ):

                    complete_task(task["id"])
                    st.rerun()

    st.progress(progress)

    st.caption(
        f"{completed_tasks} of {total_tasks} tasks completed"
    )

    # NEXA 7.0: CSV TASK REPORT DOWNLOAD

    st.download_button(
        label="⬇ Download Task Report (CSV)",
        data=export_tasks_csv(),
        file_name="NEXA_Task_Report.csv",
        mime="text/csv",
        use_container_width=True,
        disabled=total_tasks == 0
    )

    st.divider()


# =========================================================
# 20. QUICK ACTIONS
# =========================================================

with right_column:

    st.markdown(
        '<div class="section-label">QUICK ACTIONS</div>',
        unsafe_allow_html=True
    )

    quick_actions = [
        ("Get current date and time", "datetime"),
        ("Calculate 125 * 48", "calculate"),
        ("What is the current weather in Hyderabad?", "weather"),
        ("Show my tasks", "tasks")
    ]

    for action_text, action_key in quick_actions:

        if st.button(
            action_text,
            key=f"quick_{action_key}",
            use_container_width=True
        ):

            update_conversation_title(
                st.session_state.conversation_id,
                action_text
            )

            save_chat_message(
                st.session_state.conversation_id,
                "user",
                action_text
            )

            st.session_state.messages.append({
                "role": "user",
                "content": action_text
            })

            with st.spinner("NEXA is thinking..."):
                answer = ask_agent(action_text)

            save_chat_message(
                st.session_state.conversation_id,
                "assistant",
                answer
            )

            st.session_state.messages.append({
                "role": "assistant",
                "content": answer
            })

            st.rerun()


# =========================================================
# 21. AGENT EXECUTION HISTORY
# =========================================================

st.divider()

st.markdown(
    '<div class="section-label">AGENT EXECUTION HISTORY</div>',
    unsafe_allow_html=True
)

activities = get_activities()

if not activities:

    st.caption("No tool executions yet.")

else:

    for activity in activities:

        with st.expander(
            f"{activity['tool_name']} | "
            f"{activity['status']} | "
            f"{activity['created_at']}"
        ):

            st.write("**Input**")
            st.code(activity["tool_input"], language="json")

            st.write("**Output**")
            st.code(activity["tool_output"], language="json")


# =========================================================
# 22. FOOTER
# =========================================================

st.divider()

st.caption(
    "NEXA Enterprise AI Copilot | Python • Streamlit • Gemini "
    "• SQLite • Agentic AI • Conversation Management "
    "• TXT Export • CSV Task Reports • File Upload • Voice Assistant • Image Generation"
)
