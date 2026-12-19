from datetime import datetime, timedelta, time as dt_time
import re
from zoneinfo import ZoneInfo

from bson import ObjectId
from flask import Blueprint, jsonify, request
from pymongo import MongoClient
import razorpay


c2c_booking_type = Blueprint("c2c_booking_type", __name__)

client = MongoClient(
    "mongodb+srv://care2connect:connect0011@cluster0.gjjanvi.mongodb.net/?retryWrites=true&w=majority&appName=Cluster0"
)
db = client["caredb"]
doctors = db["doctors"]
appointment = db["appointment"]

RAZORPAY_KEY_ID = "rzp_test_TlMQdAmmaO6PuE"
RAZORPAY_KEY_SECRET = "XwNvd7hpUY5UK06F81X64RCR"
razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


def set_doctors_collection(doctors_col, appointment_col=None):
    """Allow parent blueprint (c2c_app) to share its active collections."""
    global doctors, appointment
    doctors = doctors_col
    if appointment_col is not None:
        appointment = appointment_col


def set_razorpay_client(rzp_client):
    """Allow parent blueprint (c2c_app) to share its Razorpay client."""
    global razorpay_client
    if rzp_client is not None:
        razorpay_client = rzp_client


def _extract_doctor_schedule_sets(doctor):
    """Extract disabled dates and allowed JS weekdays (0=Sun..6=Sat) from a doctor doc."""
    date_config = doctor.get("date") or {}
    if not isinstance(date_config, dict):
        date_config = {}

    disabled_dates = set()
    for item in date_config.get("disabledate") or []:
        if isinstance(item, dict) and item.get("name"):
            disabled_dates.add(str(item["name"]).strip())

    parameter = date_config.get("parameter") or {}
    if not isinstance(parameter, dict):
        parameter = {}

    for item in parameter.get("holiday") or []:
        if isinstance(item, dict) and item.get("name"):
            disabled_dates.add(str(item["name"]).strip())

    raw_week = parameter.get("week") or []
    enabled_weekdays = set()
    for item in raw_week:
        val = item.get("name") if isinstance(item, dict) else item
        try:
            enabled_weekdays.add(int(val))
        except (TypeError, ValueError):
            continue

    return disabled_dates, (enabled_weekdays if enabled_weekdays else None)


def _is_date_available_for_doctor(target_dt, disabled_dates, enabled_weekdays):
    """Check whether target_dt is not disabled and falls on an enabled weekday."""
    date_str = target_dt.strftime("%Y-%m-%d")
    if date_str in disabled_dates:
        return False

    if enabled_weekdays is not None:
        js_weekday = (target_dt.weekday() + 1) % 7
        if js_weekday not in enabled_weekdays:
            return False

    return True


def _is_current_booking_allowed(doctor, now_ist):
    """Mirror app.py stop_current_booking_request(id) logic for any doctor."""
    try:
        copd_data = doctor.get("COPDstoptime") or {}
        if not isinstance(copd_data, dict):
            return True

        stop_time_str = copd_data.get("time")
        if not stop_time_str:
            return True

        stop_time = datetime.strptime(str(stop_time_str).strip(), "%H:%M").time()
        current_date = now_ist.strftime("%Y-%m-%d")

        if (
            copd_data.get("date") == current_date
            and copd_data.get("status") is True
            and stop_time <= now_ist.time()
        ):
            return False
        return True
    except Exception:
        return True


def _parse_time_string(value):
    """Parse common 12h/24h time strings like '2:00PM', '02:00 PM', or '14:00'."""
    if not value:
        return None
    cleaned = " ".join(str(value).strip().upper().split())
    for fmt in ("%I:%M%p", "%I:%M %p", "%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).time()
        except ValueError:
            continue
    return None


def _get_doctor_clinic_end_time(doctor):
    """Return doctor's clinic end time as datetime.time if configured, else None."""
    slots_cfg = doctor.get("slots") or {}
    if not isinstance(slots_cfg, dict):
        return None

    param_endtime = _parse_time_string((slots_cfg.get("parameter") or {}).get("endtime"))
    if param_endtime:
        return param_endtime

    end_times = []
    for slot_item in slots_cfg.get("slotsvalue") or []:
        etime_str = (slot_item.get("slot") or {}).get("etime") if isinstance(slot_item, dict) else None
        parsed = _parse_time_string(etime_str)
        if parsed:
            end_times.append(parsed)

    return max(end_times) if end_times else None


def _build_currentadvance_booking_data(doctor, now_ist):
    """Build current + advance booking options using the app.py hi_reply concept."""
    disabled_dates, enabled_weekdays = _extract_doctor_schedule_sets(doctor)

    today_str = now_ist.strftime("%Y-%m-%d")
    tomorrow_dt = now_ist + timedelta(days=1)

    today_enabled = _is_date_available_for_doctor(now_ist, disabled_dates, enabled_weekdays)
    tomorrow_enabled = _is_date_available_for_doctor(tomorrow_dt, disabled_dates, enabled_weekdays)
    copd_allowed = _is_current_booking_allowed(doctor, now_ist)

    cutoff_start = dt_time(8, 30)
    cutoff_end = dt_time(18, 0)
    now_time = now_ist.time()

    booking_date = tomorrow_dt if now_time >= cutoff_start else now_ist
    booking_date_iso = booking_date.strftime("%Y-%m-%d")
    formatted_date = booking_date.strftime("%d-%m-%Y")

    is_within_current_window = cutoff_start <= now_time < cutoff_end
    current_booking_open = is_within_current_window and today_enabled and copd_allowed

    if current_booking_open:
        prompt_text = "Please choose an option:"
        options = [
            {
                "id": "today",
                "title": "Book for Today",
                "booking_type": "current",
                "date": today_str,
                "formatted_date": now_ist.strftime("%d-%m-%Y"),
                "enabled": True
            }
        ]
        if tomorrow_enabled:
            options.append({
                "id": "tomorrow",
                "title": f"Book for {formatted_date}",
                "booking_type": "advance",
                "date": booking_date_iso,
                "formatted_date": formatted_date,
                "enabled": True
            })
    else:
        prompt_text = "Please Tap below to:"
        advance_enabled = _is_date_available_for_doctor(booking_date, disabled_dates, enabled_weekdays)
        options = [
            {
                "id": "tomorrow",
                "title": f"Book for {formatted_date}",
                "booking_type": "advance",
                "date": booking_date_iso,
                "formatted_date": formatted_date,
                "enabled": advance_enabled
            }
        ]

    return {
        "booking_mode": "currentadvance",
        "prompt_text": prompt_text,
        "current_time_ist": now_ist.isoformat(),
        "booking_window": {
            "current_booking_start": "08:30",
            "current_booking_end": "18:00",
            "is_within_current_window": is_within_current_window,
            "today_enabled": today_enabled,
            "tomorrow_enabled": tomorrow_enabled,
            "copd_booking_allowed": copd_allowed,
            "current_booking_open": current_booking_open
        },
        "options": options
    }


def _build_available_booking_dates(doctor, now_ist):
    """Return only available booking dates for doctors without currentadvance mode."""
    disabled_dates, enabled_weekdays = _extract_doctor_schedule_sets(doctor)

    raw_limit = doctor.get("appointmentdatelimit")
    try:
        days_limit = int(str(raw_limit).strip()) if raw_limit not in (None, "") else 7
    except (ValueError, TypeError):
        days_limit = 7
    days_limit = max(0, min(days_limit, 60))

    raw_today_off = doctor.get("todayadvancebookingoff")
    today_off_time = _parse_time_string(raw_today_off)
    clinic_end_time = _get_doctor_clinic_end_time(doctor)
    available_dates = []

    for offset in range(days_limit + 1):
        target_dt = now_ist + timedelta(days=offset)
        if offset == 0:
            if today_off_time is not None and now_ist.time() >= today_off_time:
                continue
            if clinic_end_time is not None and now_ist.time() >= clinic_end_time:
                continue

        if _is_date_available_for_doctor(target_dt, disabled_dates, enabled_weekdays):
            available_dates.append({
                "date": target_dt.strftime("%Y-%m-%d"),
                "formatted_date": target_dt.strftime("%d-%m-%Y"),
                "day": target_dt.strftime("%A"),
                "is_today": offset == 0
            })

    return {
        "booking_mode": "dates",
        "appointmentdatelimit": days_limit,
        "todayadvancebookingoff": raw_today_off,
        "available_dates": available_dates
    }


@c2c_booking_type.route("/doctors/booking-info", methods=["GET"])
@c2c_booking_type.route("/doctors/booking-info/<string:doctor_id>", methods=["GET"])
def get_doctor_booking_info(doctor_id=None):
    try:
        doctor_id = (
            doctor_id
            or request.args.get("doctor_id")
            or request.args.get("doctorid")
            or ""
        ).strip()

        if not doctor_id:
            return jsonify({
                "success": False,
                "message": "doctor_id is required"
            }), 400

        if ObjectId.is_valid(doctor_id):
            doctor = doctors.find_one({"_id": ObjectId(doctor_id)})
        else:
            doctor = doctors.find_one({"secondaryId": doctor_id.upper()})

        if not doctor:
            return jsonify({
                "success": False,
                "message": "Doctor not found"
            }), 404

        raw_appointment_type = (
            doctor.get("appointment_type")
            or doctor.get("appointmentType")
            or doctor.get("appointmenttype")
            or ""
        )
        appointment_type = str(raw_appointment_type).strip()
        doctor_name = (
            doctor.get("doctor_name")
            or doctor.get("name")
            or "Unknown Doctor"
        )

        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))

        base_data = {
            "doctor_id": str(doctor["_id"]),
            "secondaryId": doctor.get("secondaryId"),
            "doctor_name": doctor_name,
            "specialization": doctor.get("specialization"),
            "appointmentfee": doctor.get("appointmentfee"),
            "appointment_type": appointment_type or None
        }

        if appointment_type.lower() == "currentadvance":
            booking_payload = _build_currentadvance_booking_data(doctor, now_ist)
            message = "Doctor currentadvance booking options fetched successfully"
        else:
            booking_payload = _build_available_booking_dates(doctor, now_ist)
            message = "Doctor available booking dates fetched successfully"

        return jsonify({
            "success": True,
            "message": message,
            "data": {
                **base_data,
                **booking_payload
            }
        }), 200

    except Exception as e:
        print("Get doctor booking info error:", str(e))
        return jsonify({
            "success": False,
            "message": "Failed to fetch doctor booking info",
            "error": str(e)
        }), 500


def _normalize_mobile(raw_mobile):
    """Normalize Indian mobile number to 91XXXXXXXXXX format."""
    digits = re.sub(r"\D", "", str(raw_mobile or ""))
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    return digits


def _get_current_appointment_index(doctor, doctor_id_str, date_str):
    """Compute appointment index for current slot (safe when slots are unconfigured)."""
    slots_cfg = doctor.get("slots") or {}
    xslot = slots_cfg.get("slotsvalue") or [] if isinstance(slots_cfg, dict) else []

    total_length = 0
    for item in xslot:
        if not isinstance(item, dict):
            continue
        try:
            total_length += int(item.get("maxno") or 0)
        except (TypeError, ValueError):
            continue

    existing_count = appointment.count_documents({
        "doctor_phone_id": doctor_id_str,
        "time_slot": "current",
        "date_of_appointment": date_str,
        "amount": {"$gt": -1}
    })
    return existing_count + 1 + total_length


def _generate_appoint_number(doctor_id_str, date_str):
    """Generate YYYYMMDD-<seq> appointment number for the given doctor and date."""
    existing_count = appointment.count_documents({
        "doctor_phone_id": doctor_id_str,
        "date_of_appointment": date_str,
        "amount": {"$gt": -1}
    })
    formatted_date = datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y%m%d")
    return f"{formatted_date}-{existing_count + 1}"


@c2c_booking_type.route("/doctors/book-current-appointment", methods=["POST"])
def book_current_appointment_api():
    """
    Create a current (same-day) appointment for a doctor.
    Mirrors app.py's book_current_appointment flow:
      - Allowed only between 08:30 AM and 06:00 PM IST (and when today is open & not COPD-stopped).
      - Checks for a recent paid appointment (within reappointmentdayslimit, default 2 days back)
        for same phone + patient name + doctor and asks same/different confirmation unless
        patient_choice ('same' / 'different') is provided.
      - 'same' books an immediate free follow-up (amount=0, pay_id='old_<prev_pay_id>').
      - New/different patient creates a Razorpay order and saves appointment with status='created'.
    """
    try:
        data = request.get_json(silent=True) or {}

        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        now_time = now_ist.time()

        if now_time < dt_time(8, 30) or now_time > dt_time(18, 0):
            return jsonify({
                "success": False,
                "message": "8:30 AM ke pahle aur 6 PM ke baad booking allowed nahi hai"
            }), 400

        doctor_id = str(
            data.get("doctor_id")
            or data.get("doctor_phone_id")
            or data.get("doctorid")
            or ""
        ).strip()

        patient_name = str(
            data.get("patient_name")
            or data.get("name")
            or data.get("Patient_Name")
            or ""
        ).strip()

        raw_mobile = (
            data.get("whatsapp_number")
            or data.get("mobile")
            or data.get("phone")
            or ""
        )
        from_number = _normalize_mobile(raw_mobile)

        if not doctor_id or not patient_name or not from_number:
            return jsonify({
                "success": False,
                "message": "doctor_id, patient_name, and whatsapp_number/mobile are required"
            }), 400

        if ObjectId.is_valid(doctor_id):
            doctor = doctors.find_one({"_id": ObjectId(doctor_id)})
        else:
            doctor = doctors.find_one({"secondaryId": doctor_id.upper()})

        if not doctor:
            return jsonify({
                "success": False,
                "message": "Doctor not found"
            }), 404

        disabled_dates, enabled_weekdays = _extract_doctor_schedule_sets(doctor)
        today_enabled = _is_date_available_for_doctor(now_ist, disabled_dates, enabled_weekdays)
        copd_allowed = _is_current_booking_allowed(doctor, now_ist)

        if not today_enabled or not copd_allowed:
            return jsonify({
                "success": False,
                "message": "Today's current booking is closed for this doctor"
            }), 400

        doc_id_str = str(doctor["_id"])
        today_str = now_ist.strftime("%Y-%m-%d")
        slot = "current"

        guardian_name = str(
            data.get("guardian_name")
            or data.get("father_name")
            or data.get("Fathers_name")
            or "none"
        ).strip() or "none"

        dob = str(data.get("date_of_birth") or data.get("dob") or "none").strip() or "none"
        sex = str(data.get("sex") or data.get("gender") or "").strip()
        email = str(data.get("email") or "none").strip() or "none"
        symptoms = str(data.get("symptoms") or "none").strip() or "none"
        age = str(data.get("age") or "none").strip() or "none"
        city = str(data.get("city") or "none").strip() or "none"
        state = str(data.get("state") or "none").strip() or "none"
        pincode = str(data.get("pincode") or "none").strip() or "none"
        address = str(data.get("address") or "none").strip() or "none"
        vaccine = str(data.get("vaccine") or "No").strip() or "No"
        timestamp = str(data.get("timestamp") or int(now_ist.timestamp()))

        dataset = {
            "appointmenttype": "current",
            "patient_name": patient_name,
            "guardian_name": guardian_name,
            "date_of_appointment": today_str,
            "time_slot": slot,
            "doctor_phone_id": doc_id_str,
            "doctor_name": doctor.get("doctor_name") or doctor.get("name") or "",
            "agent_id": str(data.get("agent_id") or "User"),
            "email": email,
            "symptoms": symptoms,
            "age": age,
            "timestamp": timestamp,
            "whatsapp_number": from_number,
            "date_of_birth": dob,
            "city": city,
            "state": state,
            "pincode": pincode,
            "address": address,
            "role": "appointment",
            "status": "created",
            "createdAt": datetime.utcnow(),
            "sex": sex,
            "vaccine": vaccine
        }

        # Check recent paid appointments within reappointment window (app.py uses 2 days back = 3-day window)
        try:
            revisit_days = int(str(doctor.get("reappointmentdayslimit") or 3).strip())
        except (ValueError, TypeError):
            revisit_days = 3
        days_back = max(0, revisit_days - 1)
        from_date_str = (now_ist - timedelta(days=days_back)).strftime("%Y-%m-%d")

        recent_paid = list(
            appointment.find({
                "whatsapp_number": from_number,
                "patient_name": {"$regex": f"^{re.escape(patient_name)}$", "$options": "i"},
                "doctor_phone_id": doc_id_str,
                "amount": {"$gt": 0},
                "date_of_appointment": {"$gte": from_date_str, "$lte": today_str}
            }).sort("date_of_appointment", -1).limit(1)
        )

        raw_choice = data.get("patient_choice")
        if raw_choice is None and "is_same_patient" in data:
            raw_choice = "same" if data.get("is_same_patient") else "different"
        patient_choice = str(raw_choice).strip().lower() if raw_choice is not None else None

        if patient_choice not in (None, "same", "different"):
            return jsonify({
                "success": False,
                "message": "patient_choice must be 'same' or 'different'"
            }), 400

        if recent_paid:
            prev_appt = recent_paid[0]
            if patient_choice is None:
                return jsonify({
                    "success": True,
                    "requires_confirmation": True,
                    "confirmation_type": "same_or_different_patient",
                    "message": (
                        f"We noticed that someone with the same name {patient_name} "
                        "has already booked an appointment. Are you the same patient "
                        "who already booked, or someone different?"
                    ),
                    "previous_appointment": {
                        "appointment_id": str(prev_appt["_id"]),
                        "patient_name": prev_appt.get("patient_name"),
                        "guardian_name": prev_appt.get("guardian_name"),
                        "date_of_appointment": prev_appt.get("date_of_appointment"),
                        "pay_id": prev_appt.get("pay_id")
                    }
                }), 200

            if patient_choice == "same":
                prev_pay_id = str(prev_appt.get("pay_id") or "")
                pay_id = f"old_{prev_pay_id}" if prev_pay_id else "old_followup"
                appoint_number = _generate_appoint_number(doc_id_str, today_str)
                index_number = _get_current_appointment_index(doctor, doc_id_str, today_str)

                dataset.update({
                    "status": "success",
                    "payment_status": "paid",
                    "payment_required": False,
                    "pay_id": pay_id,
                    "appoint_number": appoint_number,
                    "appointment_index": index_number,
                    "amount": 0
                })
                inserted_id = str(appointment.insert_one(dataset).inserted_id)

                return jsonify({
                    "success": True,
                    "requires_confirmation": False,
                    "booking_type": "free_followup",
                    "payment_required": False,
                    "message": "Current appointment booked successfully (free follow-up)",
                    "data": {
                        "appointment_id": inserted_id,
                        "doctor_id": doc_id_str,
                        "doctor_name": dataset["doctor_name"],
                        "patient_name": patient_name,
                        "date_of_appointment": today_str,
                        "time_slot": slot,
                        "appointmenttype": "current",
                        "appoint_number": appoint_number,
                        "appointment_index": index_number,
                        "amount": 0,
                        "pay_id": pay_id,
                        "status": "success"
                    }
                }), 201

        # New or different patient -> Paid (or 0 fee if doctor's fee is 0)
        try:
            fee = float(doctor.get("appointmentfee") or 0)
        except (ValueError, TypeError):
            fee = 0.0

        if fee <= 0:
            appoint_number = _generate_appoint_number(doc_id_str, today_str)
            index_number = _get_current_appointment_index(doctor, doc_id_str, today_str)
            dataset.update({
                "status": "success",
                "payment_status": "not_required",
                "payment_required": False,
                "appoint_number": appoint_number,
                "appointment_index": index_number,
                "amount": 0.0
            })
            inserted_id = str(appointment.insert_one(dataset).inserted_id)

            return jsonify({
                "success": True,
                "requires_confirmation": False,
                "booking_type": "free",
                "payment_required": False,
                "message": "Current appointment booked successfully",
                "data": {
                    "appointment_id": inserted_id,
                    "doctor_id": doc_id_str,
                    "doctor_name": dataset["doctor_name"],
                    "patient_name": patient_name,
                    "date_of_appointment": today_str,
                    "time_slot": slot,
                    "appointmenttype": "current",
                    "appoint_number": appoint_number,
                    "appointment_index": index_number,
                    "amount": 0.0,
                    "status": "success"
                }
            }), 201

        amount_in_paisa = int(round(fee * 100))
        order_data = {
            "amount": amount_in_paisa,
            "currency": "INR",
            "receipt": f"cur_{int(now_ist.timestamp())}"
        }
        order = razorpay_client.order.create(order_data)

        dataset.update({
            "razorpay_url": order["id"],
            "payment_status": "link generated",
            "payment_required": True,
            "itype": "test"
        })
        inserted_id = str(appointment.insert_one(dataset).inserted_id)

        return jsonify({
            "success": True,
            "requires_confirmation": False,
            "booking_type": "paid",
            "payment_required": True,
            "message": "Current appointment created, complete payment to confirm",
            "data": {
                "appointment_id": inserted_id,
                "doctor_id": doc_id_str,
                "doctor_name": dataset["doctor_name"],
                "patient_name": patient_name,
                "date_of_appointment": today_str,
                "time_slot": slot,
                "appointmenttype": "current",
                "amount": fee,
                "payment_status": "link generated",
                "status": "created",
                "order": {
                    "id": order["id"],
                    "amount": order.get("amount", amount_in_paisa),
                    "currency": order.get("currency", "INR")
                }
            }
        }), 201

    except Exception as e:
        print("Book current appointment error:", str(e))
        return jsonify({
            "success": False,
            "message": "Failed to book current appointment",
            "error": str(e)
        }), 500
