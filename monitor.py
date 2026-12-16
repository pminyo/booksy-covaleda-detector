#!/usr/bin/env python3
"""Vigila los huecos de COVALEDA en El Rancho Babershop (Booksy).

Uso:
    python monitor.py                  una pasada (lo normal desde GitHub Actions)
    python monitor.py --dry-run        muestra lo que haria sin guardar estado ni notificar
    python monitor.py --test-notify    envia un mensaje de prueba a los canales configurados
    python monitor.py --notify-existing  en la primera ejecucion notifica tambien lo ya disponible
    python monitor.py --state ruta.json  usa otro fichero de estado

La configuracion se lee de config.json (ver config.example.json). Las variables de
entorno SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, MAIL_FROM, MAIL_TO,
TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID tienen prioridad.
"""

import argparse
import html as html_module
import json
import logging
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

BASE_DIR = Path(__file__).resolve().parent
API_BASE = "https://es.booksy.com/core/v2/customer_api"
API_KEY = "web-e3d812bf-d7a2-445d-ab38-55589ae6a121"
BOOKING_URL = (
    "https://booksy.com/es-es/167166_el-rancho-babershop_barberia_48776_"
    "cornella-de-llobregat"
)
DEFAULT_BOOKSY = {
    "business_id": 167166,
    "business_name": "El Rancho Babershop",
    "staffer_id": 250855,
    "staffer_name": "COVALEDA",
    "service_variant_id": 2346173,
    "service_name": "Corte de pelo",
    "booking_url": BOOKING_URL,
    "lookahead_days": 7,
    "timezone": "Europe/Madrid",
}

log = logging.getLogger("booksy")


def load_config():
    path = BASE_DIR / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    smtp = cfg.setdefault("smtp", {})
    telegram = cfg.setdefault("telegram", {})
    booksy = cfg.setdefault("booksy", {})
    for key, value in DEFAULT_BOOKSY.items():
        booksy.setdefault(key, value)
    env = os.environ
    for key, name in (
        ("host", "SMTP_HOST"),
        ("port", "SMTP_PORT"),
        ("user", "SMTP_USER"),
        ("password", "SMTP_PASSWORD"),
        ("from", "MAIL_FROM"),
    ):
        if env.get(name):
            smtp[key] = env[name]
    if env.get("MAIL_TO"):
        smtp["to"] = [x.strip() for x in env["MAIL_TO"].split(",") if x.strip()]
    if env.get("TELEGRAM_BOT_TOKEN"):
        telegram["bot_token"] = env["TELEGRAM_BOT_TOKEN"]
    if env.get("TELEGRAM_CHAT_ID"):
        telegram["chat_id"] = env["TELEGRAM_CHAT_ID"]
    for key, name in (
        ("business_id", "BOOKSY_BUSINESS_ID"),
        ("staffer_id", "BOOKSY_STAFFER_ID"),
        ("service_variant_id", "BOOKSY_SERVICE_VARIANT_ID"),
        ("lookahead_days", "BOOKSY_LOOKAHEAD_DAYS"),
        ("timezone", "BOOKSY_TIMEZONE"),
    ):
        if env.get(name):
            booksy[key] = env[name]
    for key in ("business_id", "staffer_id", "service_variant_id", "lookahead_days"):
        if booksy.get(key) is not None:
            booksy[key] = int(booksy[key])
    if smtp.get("port"):
        smtp["port"] = int(smtp["port"])
    if isinstance(smtp.get("to"), str):
        smtp["to"] = [x.strip() for x in smtp["to"].split(",") if x.strip()]
    return cfg


def setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        BASE_DIR / "monitor.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)
    if sys.stdout is not None:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(fmt)
        log.addHandler(stream)


def local_today(tz_name):
    try:
        tz = ZoneInfo(tz_name) if ZoneInfo is not None else None
    except Exception:
        tz = None
    if tz is None:
        tz = timezone(timedelta(hours=1))
    return datetime.now(timezone.utc).astimezone(tz).date()


def api_post(path, body, fingerprint):
    headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "es",
        "cache-control": "no-cache",
        "pragma": "no-cache",
        "content-type": "application/json",
        "sec-ch-ua": '"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "x-api-key": API_KEY,
        "x-app-version": "3.0",
        "x-fingerprint": fingerprint,
        "origin": "https://booksy.com",
        "referer": "https://booksy.com/",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
        ),
    }
    request = urllib.request.Request(
        f"{API_BASE}/{path}",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(
            f"{path}: HTTP {exc.code} {exc.reason}: {detail}"
        ) from None
    if isinstance(payload, str):
        payload = json.loads(payload)
    return payload


def fetch_slots(booksy, start_date, end_date):
    fingerprint = str(uuid.uuid4())
    created = api_post(
        "drafts/create",
        {
            "staffer_id": int(booksy["staffer_id"]),
            "business_id": int(booksy["business_id"]),
            "service_variant_id": int(booksy["service_variant_id"]),
            "meta": {
                "app_version": "3.0",
                "booking_source": "Business_Details",
                "platform": "web",
                "device_type": "Desktop",
            },
        },
        fingerprint,
    )
    draft_id = (created.get("appointment") or {}).get("id")
    if not draft_id:
        raise ValueError("Booksy no devolvio el id del borrador")
    payload = api_post(
        f"drafts/{draft_id}/timeslots",
        {"start": start_date.isoformat(), "end": end_date.isoformat()},
        fingerprint,
    )
    timeslots = payload.get("timeslots") or {}
    slots = set()
    for day, entries in timeslots.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            time_value = (entry or {}).get("t")
            if time_value:
                slots.add((str(day), str(time_value)))
    return sorted(slots)


def weekday_es(day):
    names = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    return names[day.weekday()]


def day_label(day_iso):
    try:
        day = date.fromisoformat(day_iso)
    except ValueError:
        return str(day_iso)
    return f"{weekday_es(day)} {day.strftime('%d/%m/%Y')}"


def group_slots(slots):
    grouped = {}
    for day, time_value in slots:
        grouped.setdefault(day, []).append(time_value)
    return {day: sorted(set(times)) for day, times in sorted(grouped.items())}


def grouped_lines(slots):
    return [
        f"- {day_label(day)}: {', '.join(times)}"
        for day, times in group_slots(slots).items()
    ]


def slot_label(slot):
    day, time_value = slot
    return f"{day_label(day)} a las {time_value}"


def build_message(cfg, new_slots, all_slots):
    booksy = cfg["booksy"]
    staffer = booksy["staffer_name"]
    service = booksy["service_name"]
    business = booksy["business_name"]
    booking_url = booksy["booking_url"]

    if len(new_slots) == 1:
        subject = f"[Booksy] Hueco libre con {staffer}: {slot_label(new_slots[0])}"
    else:
        subject = f"[Booksy] {len(new_slots)} huecos nuevos con {staffer}"

    other_slots = [slot for slot in all_slots if slot not in new_slots]
    text_parts = [
        f"{business}",
        f"Peluquero: {staffer}",
        f"Servicio: {service}",
        "",
        "Nuevos huecos:",
        "\n".join(grouped_lines(new_slots)),
    ]
    if other_slots:
        text_parts.extend(
            ["", "Otros huecos disponibles ahora mismo:", "\n".join(grouped_lines(other_slots))]
        )
    text_parts.extend(
        [
            "",
            f"Reserva aqui: {booking_url}",
            f"Elige '{service}' y '{staffer}' en la pagina de Booksy.",
        ]
    )
    text = "\n".join(text_parts)

    blocks = [
        f"<div style='margin:0 0 18px;padding:12px 14px;border:1px solid #ddd;"
        f"border-radius:8px;font-family:Arial,sans-serif'>"
        f"<div style='font-size:14px;line-height:1.6'>"
        f"<b>{html_module.escape(business)}</b><br>"
        f"Peluquero: {html_module.escape(staffer)}<br>"
        f"Servicio: {html_module.escape(service)}"
        f"</div></div>",
        f"<div style='margin:0 0 14px;font-family:Arial,sans-serif'>"
        f"<h3 style='margin:0 0 8px'>Nuevos huecos</h3>"
        f"<pre style='white-space:pre-wrap;font-family:inherit;font-size:14px;"
        f"margin:0'>{html_module.escape(chr(10).join(grouped_lines(new_slots)))}</pre>"
        f"</div>",
    ]
    if other_slots:
        blocks.append(
            f"<div style='margin:0 0 14px;font-family:Arial,sans-serif'>"
            f"<h3 style='margin:0 0 8px'>Otros huecos disponibles ahora mismo</h3>"
            f"<pre style='white-space:pre-wrap;font-family:inherit;font-size:14px;"
            f"margin:0'>{html_module.escape(chr(10).join(grouped_lines(other_slots)))}</pre>"
            f"</div>"
        )
    blocks.append(
        f"<div style='font-family:Arial,sans-serif;font-size:14px'>"
        f"<a href='{html_module.escape(booking_url)}'>Reservar en Booksy</a><br>"
        f"Elige '{html_module.escape(service)}' y '{html_module.escape(staffer)}' "
        f"en la pagina de Booksy.</div>"
    )
    html = (
        "<div style='font-family:Arial,sans-serif'>"
        f"<h2 style='margin:0 0 14px'>Booksy: {len(new_slots)} hueco(s) nuevo(s)</h2>"
        + "".join(blocks)
        + "</div>"
    )
    return subject, text, html


def send_email(cfg, subject, text, html):
    smtp_cfg = cfg.get("smtp") or {}
    required = ("host", "user", "password", "to")
    if not all(smtp_cfg.get(key) for key in required):
        return False, "email no configurado"
    sender = smtp_cfg.get("from") or smtp_cfg["user"]
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = ", ".join(smtp_cfg["to"])
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    host = smtp_cfg["host"]
    port = int(smtp_cfg.get("port") or 465)
    if port == 465:
        with smtplib.SMTP_SSL(
            host, port, context=ssl.create_default_context(), timeout=30
        ) as server:
            server.login(smtp_cfg["user"], smtp_cfg["password"])
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(smtp_cfg["user"], smtp_cfg["password"])
            server.send_message(message)
    return True, "email enviado"


def send_telegram(cfg, text):
    telegram_cfg = cfg.get("telegram") or {}
    token = telegram_cfg.get("bot_token")
    chat_id = telegram_cfg.get("chat_id")
    if not token or not chat_id:
        return False, "telegram no configurado"
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps(
            {"chat_id": chat_id, "text": text, "disable_web_page_preview": False}
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()
    return True, "telegram enviado"


def notify(cfg, subject, text, html):
    results = []
    if (cfg.get("smtp") or {}).get("user"):
        try:
            results.append(send_email(cfg, subject, text, html))
        except Exception as exc:
            results.append((False, f"email fallo: {exc}"))
    if (cfg.get("telegram") or {}).get("bot_token"):
        try:
            results.append(send_telegram(cfg, f"{subject}\n\n{text}"))
        except Exception as exc:
            results.append((False, f"telegram fallo: {exc}"))
    for ok, detail in results:
        log.info(detail if ok else detail)
    return results


def load_state(path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.warning("estado ilegible, se regenera")
        return None
    raw = data.get("slots")
    if isinstance(raw, dict):
        slots = set()
        for day, times in raw.items():
            if isinstance(times, list):
                for time_value in times:
                    slots.add((str(day), str(time_value)))
        return slots
    log.warning("estado con formato desconocido, se regenera")
    return None


def save_state(path, slots):
    grouped = group_slots(slots)
    data = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "slots": grouped,
    }
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def persist_state(path, slots, previous):
    if previous is not None and previous == set(slots):
        return
    save_state(path, slots)


def main():
    parser = argparse.ArgumentParser(description="Monitor de huecos Booksy para COVALEDA")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--test-notify", action="store_true")
    parser.add_argument("--notify-existing", action="store_true")
    parser.add_argument("--state", type=Path, default=BASE_DIR / "state.json")
    args = parser.parse_args()

    setup_logging()
    cfg = load_config()
    booksy = cfg["booksy"]

    if args.test_notify:
        subject = "[Booksy] Mensaje de prueba"
        text = "Si recibes esto, las notificaciones funcionan."
        results = notify(cfg, subject, text, f"<p>{text}</p>")
        if not results:
            log.error("no hay ningun canal configurado en config.json")
            return 1
        return 0 if any(ok for ok, _ in results) else 1

    tz_name = booksy.get("timezone") or "Europe/Madrid"
    today = local_today(tz_name)
    lookahead_days = int(booksy.get("lookahead_days") or 7)
    start_date = today
    end_date = today + timedelta(days=lookahead_days)

    slots = None
    last_error = None
    for attempt in range(1, 5):
        try:
            slots = fetch_slots(booksy, start_date, end_date)
            break
        except (
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            ValueError,
            RuntimeError,
        ) as exc:
            last_error = exc
            log.warning("fallo consultando Booksy (intento %d/4): %s", attempt, exc)
            if attempt < 4:
                time.sleep(2 * attempt)
    if slots is None:
        log.error(
            "no se pudo consultar Booksy tras varios intentos: %s; se reintentara en la siguiente ejecucion",
            last_error,
        )
        return 0

    log.info(
        "huecos para %s entre %s y %s: %d",
        booksy.get("staffer_name"),
        start_date.isoformat(),
        end_date.isoformat(),
        len(slots),
    )

    state = load_state(args.state)

    if args.dry_run:
        if state is None:
            log.info(
                "primera ejecucion: se guardarian %d hueco(s) existentes sin notificar",
                len(slots),
            )
            if slots:
                print("\n".join(grouped_lines(slots)))
            return 0
        new_slots = [slot for slot in slots if slot not in state]
        log.info("DRY-RUN: se notificarian %d hueco(s) nuevo(s)", len(new_slots))
        if new_slots:
            print("\n".join(grouped_lines(new_slots)))
        else:
            log.info("sin huecos nuevos")
        if slots:
            log.info("huecos disponibles ahora: %d", len(slots))
            print("\n".join(grouped_lines(slots)))
        return 0

    if state is None:
        save_state(args.state, slots)
        if not args.notify_existing:
            log.info("primera ejecucion: %d hueco(s) guardados como vistos", len(slots))
            return 0
        if not slots:
            log.info("sin novedades")
            return 0
        previous = None
        new_slots = slots
    else:
        previous = state
        new_slots = [slot for slot in slots if slot not in previous]

    if not new_slots:
        log.info("sin huecos nuevos")
        persist_state(args.state, slots, previous)
        return 0

    subject, text, html = build_message(cfg, new_slots, slots)
    results = notify(cfg, subject, text, html)
    delivered = any(ok for ok, _ in results)
    if not results:
        log.error("hay huecos nuevos pero no hay canales configurados; no se marcan como vistos")
        return 1
    if not delivered:
        log.error("no se pudo notificar; se reintentara en la siguiente ejecucion")
        return 1

    persist_state(args.state, slots, previous)
    for day, time_value in new_slots:
        log.info("nuevo hueco: %s %s", day_label(day), time_value)
    return 0


if __name__ == "__main__":
    sys.exit(main())
