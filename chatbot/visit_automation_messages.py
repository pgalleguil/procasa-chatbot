"""Deterministic, short messages for the visit workflow.

The caller must validate the live case, assignment, evidence and send rights.
Never use raw LLM-generated links, RUT, OTP or customer data in outbound text.
"""
from __future__ import annotations
import re

from .visit_automation_policy import REQUIRED_CLIENT_FIELDS, valid_client_field

BASE_URL = "https://procasa-chatbot-yr8d.onrender.com"
FIELD_LABELS = {"nombre": "nombre completo", "rut": "RUT", "email": "correo electrónico"}


def _name(value):
    value = " ".join(str(value or "").split())
    return value.split()[0] if valid_client_field("nombre", value) else ""


def _salutation(name):
    first = _name(name)
    return f"Hola, {first}." if first else "Hola."


def _code(value):
    code = str(value or "")
    if not re.fullmatch(r"[0-9]{1,15}", code):
        raise ValueError("invalid_property_code")
    return code


def _join(items):
    return ", ".join(items[:-1]) + " y " + items[-1] if len(items) > 1 else items[0]


def owner_availability_message(*, property_code, operation, name=None, recheck=False):
    code = _code(property_code)
    if operation not in {"Venta", "Arriendo"}:
        raise ValueError("invalid_operation")
    op = "venta" if operation == "Venta" else "arriendo"
    first = _name(name)
    greeting = f"Hola, {first}, ¿cómo está?" if first else "Hola, ¿cómo está?"
    reason = ("Tenemos una nueva solicitud de visita para su propiedad"
              if recheck else "Le escribo porque tenemos una persona interesada en visitar su propiedad")
    return (f"{greeting} {reason}.\n\n"
            f"¿Sigue disponible para {op}?\n\n"
            f"https://www.procasa.cl/{code}\n\nMuchas gracias.")


def owner_clarification_message(*, property_code, operation):
    code = _code(property_code)
    if operation not in {"Venta", "Arriendo"}:
        raise ValueError("invalid_operation")
    return (f"Me refiero a esta propiedad:\nhttps://www.procasa.cl/{code}\n\n"
            f"¿Sigue disponible para {operation.lower()}?")


def client_request_message(*, verified_values, outstanding_fields=(),
                           schedule_known=False, schedule_pending=False,
                           confirmed_available=False, digital_declined=False):
    if not confirmed_available or digital_declined:
        return None
    values = verified_values or {}
    if not valid_client_field("phone", values.get("phone")):
        raise ValueError("unverified_customer_phone")
    outstanding = set(outstanding_fields)
    missing = [k for k in REQUIRED_CLIENT_FIELDS if k in FIELD_LABELS
               and not valid_client_field(k, values.get(k)) and k not in outstanding]
    ask_schedule = not schedule_known and not schedule_pending
    if not missing and not ask_schedule:
        return None
    parts = [_salutation(values.get("nombre")), "Le confirmo que la propiedad sigue disponible."]
    if missing:
        fields = _join([FIELD_LABELS[k] for k in missing])
        parts.append(f"Para preparar su orden de visita a su nombre y enviarle una copia, ¿me podría indicar su {fields}?")
    if ask_schedule:
        parts.append("¿Qué días y horarios le acomodan para visitarla? Así coordinamos con el propietario.")
    return " ".join(parts)



def manual_signature_invitation(*, property_code, link):
    """Neutral opening for an order invitation, with or without prior conversation."""
    return (
        "Le comparto la Orden de Visita de la siguiente propiedad:\n"
        f"https://www.procasa.cl/{property_code}\n\n"
        "Para continuar con la coordinación, por favor revise y firme electrónicamente el documento aquí:\n"
        f"{link}\n\n"
        "🔒 Este enlace es personal, confidencial e intransferible. Al ingresar y firmar el documento, usted confirma ser el titular de este número telefónico y acepta las condiciones asociadas a la visita.\n\n"
        "La firma electrónica utilizada en este proceso se encuentra respaldada por la Ley N° 19.799 sobre Documentos y Firma Electrónica."
    )


def signature_invitation(*, name, property_code, token, executive_name):
    code = _code(property_code)
    # The token must be the existing document service's issued token.
    if not re.fullmatch(r"[0-9a-f]{32}", str(token or "")):
        raise ValueError("invalid_document_token")
    executive = " ".join(str(executive_name or "").split())
    if not valid_client_field("nombre", executive):
        raise ValueError("unverified_executive_name")
    return (
        f"Le comparto la Orden de Visita de la siguiente propiedad:\n"
        f"https://www.procasa.cl/{code}\n\n"
        "Puede revisarla y firmarla electrónicamente en tres sencillos pasos:\n"
        "1. Revise la orden y acepte sus condiciones.\n"
        "2. Ingrese su RUT para verificar su identidad.\n"
        "3. Ingrese el código de 4 dígitos que recibirá por WhatsApp en la página y confirme la firma.\n\n"
        "Aquí puede acceder a su orden de visita (enlace personal):\n"
        f"{BASE_URL}/visitas/view/{token}\n\n"
        "Si tiene alguna dificultad o prefiere firmarla presencialmente, me avisa y lo coordinamos.\n\n"
        f"Saludos, {executive} – PROCASA."
    )


def signature_otp_message(otp):
    """Keep the established OTP expiry and explain where to enter it."""
    return (
        f"Código de verificación de su Orden de Visita: *{otp}*\n\n"
        "Ingréselo en la página de firma. Es válido por 5 minutos.\n"
        "Por su seguridad, no comparta este código con nadie."
    )


def signature_completion_message(*, email_sent=False):
    """A completed signature is not a confirmed appointment or email delivery."""
    message = (
        "Gracias. Su Orden de Visita quedó firmada electrónicamente y registrada "
        "conforme a la Ley N° 19.799.\n\n"
    )
    if email_sent:
        message += "Ya se envió una copia del documento firmado a su correo registrado.\n\n"
    return message + "Seguimos con la coordinación de su visita."
