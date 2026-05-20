import os
import re
import json
import requests
import threading
from flask import Flask, request, jsonify, render_template

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
from serpapi import GoogleSearch

app = Flask(__name__)

MESSENGER_TOKEN = os.environ.get("MESSENGER_TOKEN", "")
VERIFY_TOKEN    = os.environ.get("VERIFY_TOKEN", "flight_bot_secret")
SERPAPI_KEY     = os.environ.get("SERPAPI_KEY", "")
GROQ_API_KEY    = os.environ.get("GROQ_API_KEY", "")

USD_TO_EGP = 53.10  # سعر الصرف الثابت

# Thread-local storage to capture bot responses for web users during a request
web_messages = threading.local()


# ─── Messenger Webhook Verification ────────────────────────────────────────────

@app.route("/webhook", methods=["GET"])
def verify():
    if request.args.get("hub.verify_token") == VERIFY_TOKEN:
        return request.args.get("hub.challenge", ""), 200
    return "Forbidden", 403


# ─── Receive Messages ──────────────────────────────────────────────────────────

@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json(silent=True)
    if data and data.get("object") == "page":
        for entry in data.get("entry", []):
            for event in entry.get("messaging", []):
                if "message" in event and not event["message"].get("is_echo"):
                    sender_id = event["sender"]["id"]
                    text = event["message"].get("text", "").strip()
                    if text:
                        handle_message(sender_id, text)
    return jsonify({"status": "ok"}), 200


# Known IATA codes (used by fallback only when Groq is unavailable)
KNOWN_IATA = {
    "CAI", "DXB", "LHR", "JED", "RUH", "CDG", "JFK", "LAX", "IST",
    "DOH", "AUH", "KWI", "BAH", "MCT", "AMM", "BEY", "TUN", "ALG",
    "CMN", "SIN", "KUL", "BKK", "HKG", "NRT", "SYD", "YYZ",
    "FRA", "AMS", "MXP", "BCN", "MAD", "MUC", "FCO", "DUS", "GVA",
    "HBE", "SSH", "HRG", "LXR", "ASW",
}


# ─── Groq: Unified Handler (conversation + flight extraction) ──────────────────

def call_groq(system: str, user: str) -> str | None:
    """Call Groq API and return the raw text response, or None on failure."""
    if not GROQ_API_KEY or len(GROQ_API_KEY) < 20:
        return None
    try:
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}",
                     "Content-Type": "application/json"},
            json={
                "model": "groq/compound-mini",
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user},
                ],
                "temperature": 0.3,
                "max_tokens": 512,
            },
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"[Groq Error] {e}")
        return None


# ─── Main Logic ────────────────────────────────────────────────────────────────

def handle_message(sender_id: str, text: str):
    from datetime import date
    today = date.today().isoformat()   # e.g. 2026-05-20
    today_day = int(today.split("-")[2])
    today_month = int(today.split("-")[1])
    today_year = int(today.split("-")[0])

    system_prompt = f"""أنت المساعد الذكي لشركة "أفيزا" (Avisa) للسياحة والسفر. اسمك هو "Avisa". بتكلم العميل بالعامية المصرية بطريقة ودية، مهذبة، واحترافية جداً تليق بشركتنا.

النهارده تاريخ اليوم الحالي هو: {today} (اليوم: {today_day}، الشهر: {today_month}، السنة: {today_year})

قاعدتك الأساسية:
- لو العميل بيتكلم عادي أو بيستفسر عن الأوزان أو الشركة → رد عليه كـ ممثل لشركة Avisa بالعامية المصرية بأسلوب لبق وتذكر اسم شركتنا "Avisa". ردك يكون نص عادي.
- لو العميل بيطلب رحلة أو سعر سفر (حتى لو بالعامية أو بتواريخ غير رسمية) → استخرج التفاصيل وارجع JSON فقط بالشكل ده:
{{"departure_id":"CAI","arrival_id":"DXB","outbound_date":"2026-06-22","return_date":null,"type":"1"}}

قواعد استخراج الرحلة وتحديد التفاصيل (مهم جداً لتسهيل الحجز):
1. إذا لم يذكر العميل مطار أو مدينة المغادرة → افترض دائماً وبشكل تلقائي أن المغادرة من القاهرة (CAI). لا تسأل العميل عن مدينة المغادرة أبداً.
2. حوّل أسماء المدن لأكواد IATA (القاهرة→CAI، دبي→DXB، لندن→LHR، الرياض→RUH، جدة→JED، الدوحة→DOH، أبوظبي→AUH، إسطنبول→IST، باريس→CDG، نيويورك→JFK، ميلان→MXP)
3. التواريخ: 
  * إذا ذكر العميل يوماً فقط (مثال: "يوم 20" أو "يوم 21"):
    - إذا كان اليوم المذكور مساوياً ليوم النهارده ({today_day}) أو اليوم التالي مباشرة ({today_day + 1}): لا ترجع JSON نهائياً! بدلاً من ذلك، اكتب رداً نصياً بالعامية المصرية تطلب فيه بلطف من العميل توضيح الشهر الذي يقصد السفر فيه بالضبط (مثال: "هل تقصد السفر في شهر {today_month} الحالي أم في شهر {today_month + 1 if today_month < 12 else 1} القادم؟").
    - إذا كان اليوم المذكور أصغر من يوم النهارده ({today_day}) → يعني السفر الشهر القادم (مثال: لو النهارده {today_day} مايو وهو قال "يوم 19" فيعني 19 يونيو).
    - إذا كان اليوم المذكور أكبر من يوم النهارده ({today_day + 1}) → يعني السفر في الشهر الحالي (مثال: لو النهارده {today_day} مايو وهو قال "يوم 25" فيعني 25 مايو).
- type: "1" ذهاب فقط، "2" ذهاب وإياب.
- لا تكتب أي شيء غير JSON لو كان طلب رحلة (ولا نقطة ولا مسافة ولا تفسير قبل أو بعد الـ JSON).

جدول سياسات أمتعة وحقائب السفر لشركات الطيران (استخدمه بدقة للرد فوراً على أسئلة العميل عن أوزان الشنط في رسالة منسقة):
| شركة الطيران | حقيبة اليد (Cabin) | الحقيبة المسجلة (Checked) | ملاحظات |
|---|---|---|---|
| مصر للطيران (EgyptAir) | 8 كجم | قطعتين (23 كجم لكل منهما) | للدرجة السياحية |
| الخطوط السعودية (Saudia) | 7 كجم | قطعتين (23 كجم لكل منهما) | للدرجة السياحية |
| طيران الإمارات (Emirates) | 7 كجم | حقيبة مسجلة حتى 30 كجم | تختلف حسب درجة التذكرة |
| طيران ناس (Flynas) | 7 كجم | حقيبة مسجلة 20 كجم | حسب فئة الحجز (Value/Plus) |
| طيران أديل (Flyadeal) | 7 كجم | غير شاملة (مدفوعة) | يمكن إضافة 15 أو 25 كجم رسوم إضافية |
| إير كايرو (Air Cairo) | 7 كجم | حقيبة واحدة 23 كجم | حسب الوجهة وفئة الحجز |
| طيران الخليج (Gulf Air) | 6 كجم | حقيبة واحدة 23 كجم | قد تختلف لبعض الوجهات |
| الخطوط القطرية (Qatar Airways) | 7 كجم | حقيبة من 25 إلى 35 كجم | حسب فئة الدرجة السياحية |
| الاتحاد للطيران (Etihad Airways) | 7 كجم | حقيبة واحدة 23 كجم | تختلف للدرجات الأعلى |
| العربية للطيران (Air Arabia) | 10 كجم | غير شاملة (مدفوعة) | يفضل شراؤها مسبقاً (20/30/40 كجم) |
| ويز إير (Wizz Air) | حقيبة ظهر صغيرة (مجاناً) | غير شاملة (مدفوعة) | حقيبة اليد الكبيرة 10 كجم والمسجلة مدفوعة |

قاعدة تحويل الاستفسارات غير المتوقعة أو المعقدة:
- إذا سألك العميل سؤالاً خارج نطاق الطيران والشنط، أو طلب إجراء الدفع، أو سألك سؤالاً غير متوقع أو معقد لا تملك له إجابة واضحة وموثوقة → رد عليه فوراً وبأدب بالعامية المصرية بأنه سيتم تحويله للمسؤول المختص للمساعدة (مثال: "ثواني يا فندم، هحول استفسارك حالاً للمسؤول المختص من فريق خدمة عملاء Avisa وهيتم التواصل معاك فوراً لمساعدتك! 🧑‍💼✨").
"""

    ai_response = call_groq(system_prompt, text)

    if ai_response is None:
        # Groq unavailable → simple fallback
        send_message(sender_id,
            "معلش في مشكلة في الاتصال بالذكاء الاصطناعي 😔\n"
            "جرب تبعت رسالتك تاني بعد ثانية."
        )
        return

    # Try to parse as JSON (flight request)
    flight_info = None
    json_match = re.search(r'\{[^{}]+\}', ai_response, re.DOTALL)
    if json_match:
        try:
            flight_info = json.loads(json_match.group())
            # Validate it has required flight fields
            if not all(k in flight_info for k in ("departure_id", "arrival_id", "outbound_date")):
                flight_info = None
        except (json.JSONDecodeError, ValueError):
            flight_info = None

    if flight_info:
        # It's a flight search
        dep  = flight_info.get("departure_id", "CAI")
        arr  = flight_info.get("arrival_id", "")
        date_out = flight_info.get("outbound_date", "")
        date_ret = flight_info.get("return_date")
        is_roundtrip = flight_info.get("type") == "2" and date_ret

        send_message(sender_id, f"🔍 بدور على رحلات من {dep} لـ {arr}، انتظر ثانية...")

        if is_roundtrip:
            send_message(sender_id, search_single_flight(dep, arr, date_out, "🛫 رحلة الذهاب"))
            send_message(sender_id, search_single_flight(arr, dep, date_ret,  "🛬 رحلة العودة"))
        else:
            send_message(sender_id, search_single_flight(dep, arr, date_out, "🛫 رحلة الذهاب"))
        
        # Add friendly closing note
        send_message(sender_id, "💡 لو حابب تسافر من مدينة تانية أو تعدل أي تفاصيل، قولنا وهنساعدك فوراً! ✈️")
    else:
        # It's a conversation reply from the AI
        send_message(sender_id, ai_response)


# ─── Fallback: Extract Flight Info without AI ─────────────────────────────────

def extract_flight_info(text: str) -> dict | None:
    """Used only when Groq is unavailable."""
    iata_in_text = [w for w in re.findall(r'\b[A-Z]{3}\b', text) if w in KNOWN_IATA]
    CITY_MAP = {
        "القاهرة": "CAI", "قاهرة": "CAI", "الإسكندرية": "HBE", "اسكندرية": "HBE",
        "دبي": "DXB", "أبوظبي": "AUH", "ابوظبي": "AUH", "لندن": "LHR",
        "باريس": "CDG", "نيويورك": "JFK", "الرياض": "RUH", "رياض": "RUH",
        "جدة": "JED", "جده": "JED", "الدوحة": "DOH", "دوحة": "DOH",
        "الكويت": "KWI", "كويت": "KWI", "البحرين": "BAH", "مسقط": "MCT",
        "عمان": "AMM", "بيروت": "BEY", "اسطنبول": "IST", "إسطنبول": "IST",
        "شرم الشيخ": "SSH", "شرم": "SSH", "الغردقة": "HRG", "غردقة": "HRG",
    }
    detected = [code for city, code in CITY_MAP.items() if city in text]
    all_codes = iata_in_text + [c for c in detected if c not in iata_in_text]
    if len(all_codes) < 2:
        return None
    dates = re.findall(r'\b\d{4}-\d{2}-\d{2}\b', text)
    if not dates:
        return None
    return {
        "departure_id": all_codes[0],
        "arrival_id":   all_codes[1],
        "outbound_date": dates[0],
        "return_date":  dates[1] if len(dates) > 1 else None,
        "type":         "2" if len(dates) > 1 else "1",
    }


def fallback_extract_info(text: str) -> dict | None:
    """
    Local regex parser: only extracts flight info if the message actually contains
    enough clues (IATA codes or city names + a date). Returns None if unclear.
    """
    # Extract uppercase 3-letter IATA codes explicitly mentioned
    iata_in_text = [w for w in re.findall(r'\b[A-Z]{3}\b', text) if w in KNOWN_IATA]

    # Arabic city → IATA map
    CITY_MAP = {
        "القاهرة": "CAI", "قاهرة": "CAI",
        "الإسكندرية": "HBE", "اسكندرية": "HBE",
        "دبي": "DXB",
        "أبوظبي": "AUH", "ابوظبي": "AUH",
        "لندن": "LHR",
        "باريس": "CDG",
        "نيويورك": "JFK",
        "الرياض": "RUH", "رياض": "RUH",
        "جدة": "JED", "جده": "JED",
        "الدوحة": "DOH", "دوحة": "DOH",
        "الكويت": "KWI", "كويت": "KWI",
        "البحرين": "BAH", "بحرين": "BAH",
        "مسقط": "MCT",
        "عمان": "AMM", "بيروت": "BEY",
        "اسطنبول": "IST", "إسطنبول": "IST",
        "فرانكفورت": "FRA", "امستردام": "AMS",
        "شرم الشيخ": "SSH", "شرم": "SSH",
        "الغردقة": "HRG", "غردقة": "HRG",
    }

    detected_cities = []
    for city, code in CITY_MAP.items():
        if city in text:
            detected_cities.append(code)

    # Build departure/arrival from IATA codes first, then city names
    all_codes = iata_in_text + [c for c in detected_cities if c not in iata_in_text]

    if len(all_codes) < 2:
        # Not enough location info — can't build a flight query
        return None

    departure = all_codes[0]
    arrival   = all_codes[1]

    # Extract dates
    dates = re.findall(r'\b\d{4}-\d{2}-\d{2}\b', text)
    if not dates:
        # Can't search without a date
        return None

    outbound    = dates[0]
    return_date = dates[1] if len(dates) > 1 else None

    # Detect round-trip keywords
    if not return_date:
        roundtrip_words = ["وأرجع", "وارجع", "رجوع", "ذهاب وعودة", "وعودة"]
        if any(w in text for w in roundtrip_words):
            # User mentioned return but no date — leave return_date as None
            pass

    trip_type = "2" if return_date else "1"

    return {
        "departure_id": departure,
        "arrival_id":   arrival,
        "outbound_date": outbound,
        "return_date":  return_date,
        "type":         trip_type,
    }


# ─── SerpAPI: Search Single Flight (one direction) ────────────────────────────

def usd_to_egp(usd) -> str:
    """Convert USD price to EGP string."""
    try:
        egp = int(float(usd) * USD_TO_EGP)
        return f"{egp:,} جنيه"
    except (ValueError, TypeError):
        return str(usd)


def format_duration_hours(total_minutes) -> str:
    """Format total minutes cleanly into Arabic hours and minutes."""
    try:
        mins = int(total_minutes)
        hours = mins // 60
        rem_mins = mins % 60
        parts = []
        if hours > 0:
            if hours == 1:
                parts.append("ساعة")
            elif hours == 2:
                parts.append("ساعتين")
            elif 3 <= hours <= 10:
                parts.append(f"{hours} ساعات")
            else:
                parts.append(f"{hours} ساعة")
        if rem_mins > 0:
            parts.append(f"{rem_mins} دقيقة")
        return " و ".join(parts) if parts else "0 دقيقة"
    except Exception:
        return f"{total_minutes} دقيقة"


def get_transit_visa_rule(airport_code: str) -> str:
    """Return transit visa rule for Egyptian passport holders at a given hub airport."""
    code = airport_code.upper().strip()
    if code in ("LHR", "LGW", "MAN", "STN"):
        return "⚠️ قد تحتاج فيزا ترانزيت (DATV) للمصريين (إلا لو معاك فيزا أمريكا/شنغن سارية)."
    if code in ("FRA", "AMS", "CDG", "MUC", "FCO", "MAD", "BCN", "MXP", "ATH", "VIE", "ZRH", "BRU"):
        return "⚠️ قد تحتاج فيزا ترانزيت مطار (ATV) للمصريين (إلا لو معاك فيزا أمريكا/شنغن سارية)."
    if code in ("JFK", "LAX", "ORD", "MIA", "SFO", "DFW", "ATL", "IAH"):
        return "❌ أمريكا لا تسمح بالترانزيت بدون فيزا (تحتاج فيزا C-1 أو فيزا دخول سارية)."
    if code in ("YYZ", "YVR", "YUL"):
        return "⚠️ تحتاج فيزا ترانزيت كندا (إلا لو معاك فيزا أمريكية سارية)."
    if code in ("BAH", "DXB", "AUH", "DOH", "KWI", "MCT", "RUH", "JED", "SHJ"):
        return "✅ لا تحتاج فيزا (طالما الترانزيت جوي أقل من 12-24 ساعة والشنط منقولة)."
    if code in ("IST", "SAW"):
        return "✅ لا تحتاج فيزا ترانزيت (طالما ترانزيت داخلي airside أقل من 24 ساعة)."
    return "✅ ترانزيت جوي (غالباً لا تحتاج فيزا طالما لن تخرج من المطار والترانزيت قصير)."


def search_single_flight(dep: str, arr: str, date: str, label: str) -> str:
    """Search for the cheapest single one-way flight and return a formatted string."""
    params = {
        "engine": "google_flights",
        "departure_id": dep,
        "arrival_id": arr,
        "outbound_date": date,
        "currency": "USD",
        "type": "2",          # SerpAPI: type=2 = one-way, type=1 = round-trip
        "api_key": SERPAPI_KEY,
        "hl": "en",
    }

    if not SERPAPI_KEY or len(SERPAPI_KEY) < 20:
        return get_mock_single_flight(dep, arr, date, label)

    try:
        results = GoogleSearch(params).get_dict()
        if "error" in results:
            print(f"[SerpAPI Error] {results['error']}")
            return get_mock_single_flight(dep, arr, date, label)
    except Exception as e:
        print(f"[SerpAPI Error] {e}")
        return get_mock_single_flight(dep, arr, date, label)

    all_flights = results.get("best_flights", []) + results.get("other_flights", [])

    if not all_flights:
        return f"😕 مش لاقي رحلات من {dep} لـ {arr} يوم {date}."

    # Pick cheapest
    cheapest = min(all_flights, key=lambda f: f.get("price", 99999))
    price_usd = cheapest.get("price", "?")
    duration  = cheapest.get("total_duration", "?")
    legs      = cheapest.get("flights", [])
    airline   = legs[0].get("airline", "—") if legs else "—"
    stops     = len(legs) - 1 if legs else 0
    stop_txt  = "مباشر" if stops == 0 else f"{stops} توقف"

    # Extract departure and arrival times (format: YYYY-MM-DD HH:MM)
    departure_time = legs[0].get("departure_airport", {}).get("time", "") if legs else ""
    arrival_time   = legs[-1].get("arrival_airport", {}).get("time", "") if legs else ""
    
    dep_time_formatted = departure_time.split(" ")[-1] if " " in departure_time else departure_time
    arr_time_formatted = arrival_time.split(" ")[-1] if " " in arrival_time else arrival_time

    lines = [
        f"{label}",
        f"✈️  {dep} → {arr}",
        f"📅  {date}",
        f"🏆  {airline}",
        f"💰  {usd_to_egp(price_usd)}  (${price_usd})",
        f"⏱   {format_duration_hours(duration)}  •  {stop_txt}",
        f"🛫  الإقلاع: {dep_time_formatted}",
        f"🛬  الهبوط: {arr_time_formatted}"
    ]

    # Handle layovers
    layovers = cheapest.get("layovers", [])
    if layovers:
        for lay in layovers:
            lay_code = lay.get("id", "")
            lay_name = lay.get("name", "")
            lay_dur  = lay.get("duration", 0)
            visa     = get_transit_visa_rule(lay_code)
            lines.append(f"📍  الترانزيت: {lay_name} ({lay_code})")
            lines.append(f"⏳  مدة الترانزيت: {format_duration_hours(lay_dur)}")
            lines.append(f"🛂  الفيزا للترانزيت: {visa}")

    return "\n".join(lines)


def get_mock_single_flight(dep: str, arr: str, date: str, label: str) -> str:
    """Return a realistic mock flight when SerpAPI is unavailable."""
    import random
    airlines  = ["مصر للطيران 🇪🇬", "طيران الإمارات 🇦🇪", "الخطوط السعودية 🇸🇦",
                 "الاتحاد للطيران 🇦🇪", "فلاي دبي 🇦🇪"]
    prices_usd = [190, 210, 240, 260, 310]
    durations  = ["165", "180", "155", "195", "170"]

    random.seed(len(dep) + len(arr) + len(date))
    idx      = random.randint(0, len(airlines) - 1)
    airline  = airlines[idx]
    price_usd = prices_usd[idx] + random.randint(-10, 30)
    duration = durations[idx]
    
    # Layover configuration for mock
    has_layover = random.random() > 0.4
    if has_layover:
        if "الإمارات" in airline or "فلاي دبي" in airline:
            layover_code = "DXB"
            layover_name = "مطار دبي الدولي"
        elif "السعودية" in airline:
            layover_code = "JED"
            layover_name = "مطار الملك عبد العزيز الدولي"
        elif "الاتحاد" in airline:
            layover_code = "AUH"
            layover_name = "مطار أبوظبي الدولي"
        else:
            layover_code = "BAH"
            layover_name = "مطار البحرين الدولي"
        layover_dur = random.randint(60, 180) # 1 to 3 hours
        stop_txt = "1 توقف"
    else:
        stop_txt = "مباشر"

    # Generate departure and landing times
    dep_hour = random.randint(1, 23)
    dep_minute = random.choice([0, 15, 30, 45])
    dep_time_formatted = f"{dep_hour:02d}:{dep_minute:02d}"
    
    total_mins = int(duration)
    if has_layover:
        total_mins += layover_dur
    
    arr_hour = (dep_hour + (dep_minute + total_mins) // 60) % 24
    arr_minute = (dep_minute + total_mins) % 60
    arr_time_formatted = f"{arr_hour:02d}:{arr_minute:02d}"

    lines = [
        f"{label}  ⚠️ [وضع محاكاة]",
        f"✈️  {dep} → {arr}",
        f"📅  {date}",
        f"🏆  {airline}",
        f"💰  {usd_to_egp(price_usd)}  (${price_usd})",
        f"⏱   {format_duration_hours(total_mins)}  •  {stop_txt}",
        f"🛫  الإقلاع: {dep_time_formatted}",
        f"🛬  الهبوط: {arr_time_formatted}"
    ]

    if has_layover:
        visa = get_transit_visa_rule(layover_code)
        lines.append(f"📍  الترانزيت: {layover_name} ({layover_code})")
        lines.append(f"⏳  مدة الترانزيت: {format_duration_hours(layover_dur)}")
        lines.append(f"🛂  الفيزا للترانزيت: {visa}")

    return "\n".join(lines)


# ─── Send Messenger Message ────────────────────────────────────────────────────

def send_message(recipient_id: str, text: str):
    if recipient_id == "web_user":
        if not hasattr(web_messages, "list"):
            web_messages.list = []
        web_messages.list.append(text)
        return

    # Messenger has a 2000-char limit per message
    chunks = [text[i:i+2000] for i in range(0, len(text), 2000)]
    for chunk in chunks:
        try:
            requests.post(
                "https://graph.facebook.com/v19.0/me/messages",
                params={"access_token": MESSENGER_TOKEN},
                json={"recipient": {"id": recipient_id}, "message": {"text": chunk}},
                timeout=10,
            )
        except Exception as e:
            print(f"[Messenger Error] {e}")


# ─── Web Interface Routes ──────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def home():
    return render_template("index.html", has_rapid=bool(GROQ_API_KEY), has_serp=bool(SERPAPI_KEY))


@app.route("/api/chat", methods=["POST"])
def api_chat():
    data = request.get_json(silent=True) or {}
    message = data.get("message", "").strip()
    if not message:
        return jsonify({"responses": ["من فضلك اكتب رسالة واضحة ✈️"]}), 400
    
    # Initialize the list for this request's thread
    web_messages.list = []
    
    try:
        handle_message("web_user", message)
    except Exception as e:
        print(f"[Chat Error] {e}")
        return jsonify({"responses": ["❌ حصل خطأ أثناء معالجة الطلب، حاول مرة أخرى."]}), 500
        
    responses = getattr(web_messages, "list", [])
    return jsonify({"responses": responses})


# ─── Entry Point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port, debug=True)
