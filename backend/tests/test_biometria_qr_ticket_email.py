"""Tests for the biometria-facial QR change in the ticket email.

Covers:
 - _build_tickets_html renders 2 ticket cards with the static biometria-qr.png,
   the 3 biometria steps, and no longer the old 'Apresente o QR Code na entrada'.
 - email_guard._assert_safe_email passes for the generated subject/html.
 - GET {APP_PUBLIC_URL}/biometria-qr.png -> 200 image/png.
 - send_ticket_email -> returns a non-empty message id (managed email).
"""
import os
import asyncio
import importlib

import pytest
import requests
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.abspath(os.path.join(HERE, ".."))
load_dotenv(os.path.join(BACKEND_DIR, ".env"))

import sys
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

email_service = importlib.import_module("email_service")
email_guard = importlib.import_module("email_guard")

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL") or os.environ.get("APP_PUBLIC_URL")
APP_PUBLIC_URL = (os.environ.get("APP_PUBLIC_URL") or "").rstrip("/")

SAMPLE_ORDER = {
    "order_number": "TEST-BIO-0001",
    "customer_name": "TEST Maria Silva",
    "customer_email": "delivered@resend.dev",
    "event_title": "Festival TESTE Bilheteria",
    "venue": "Arena TESTE",
    "session_label": "24/01/2027 · 16:00",
    "sector_name": "CAMAROTE",
    "qty": 2,
    "subtotal": 916,
    "service_fee": 137.4,
    "total": 1053.4,
    "items": [
        {"sector": "CAMAROTE", "ticket": "Solidário", "unit": 458, "fee": 68.7, "qty": 2, "day": "24/01/2027 · 16:00"},
    ],
    "billing": {
        "fullName": "TEST Maria Silva",
        "city": "São Paulo",
        "state": "SP",
        "street": "Rua Teste",
        "number": "100",
    },
}


def test_build_tickets_html_structure():
    html_doc = email_service._build_tickets_html(SAMPLE_ORDER)
    assert isinstance(html_doc, str), "expected html string"

    # 2 ticket cards: indices 1/2 and 2/2
    assert ">1/2<" in html_doc, "missing card index 1/2"
    assert ">2/2<" in html_doc, "missing card index 2/2"
    assert html_doc.count(">1/2<") == 1
    assert html_doc.count(">2/2<") == 1

    # biometria QR static image, https + APP_PUBLIC_URL host
    expected_src = f"{APP_PUBLIC_URL}/biometria-qr.png"
    assert expected_src in html_doc, f"missing biometria-qr src {expected_src}"
    assert expected_src.startswith("https://"), "src must be https"
    # one per card
    assert html_doc.count("/biometria-qr.png") == 2

    # 3 step titles
    for title in ("Escaneie o QR Code", "Cadastre sua biometria facial", "Entre no evento com o rosto"):
        assert title in html_doc, f"missing step title {title}"
    assert "Como cadastrar a biometria facial" in html_doc

    # old phrase gone
    assert "Apresente o QR Code na entrada" not in html_doc

    # unchanged per-ticket info still present
    assert "Festival TESTE Bilheteria" in html_doc
    assert "24 de janeiro de 2027" in html_doc
    assert "Arena TESTE" in html_doc
    assert "CAMAROTE" in html_doc
    assert "Dados do Comprador" in html_doc
    assert "Dados do Portador" in html_doc
    assert "Taxa de conveniência" in html_doc
    assert "458,00" in html_doc  # unit price pt-BR
    assert "68,70" in html_doc   # fee pt-BR


def test_email_guard_passes():
    html_doc = email_service._build_tickets_html(SAMPLE_ORDER)
    subject = f"Seus ingressos — {SAMPLE_ORDER['event_title']} (#{SAMPLE_ORDER['order_number']})"
    # Should not raise
    email_guard._assert_safe_email(subject, html_doc)


def test_biometria_qr_png_served():
    assert BASE_URL, "REACT_APP_BACKEND_URL/APP_PUBLIC_URL not set"
    r = requests.get(f"{BASE_URL.rstrip('/')}/biometria-qr.png", timeout=30)
    assert r.status_code == 200, f"got {r.status_code}"
    assert r.headers.get("content-type", "").startswith("image/png"), r.headers.get("content-type")
    assert len(r.content) > 0


def test_send_ticket_email_returns_id():
    msg_id = asyncio.run(email_service.send_ticket_email(SAMPLE_ORDER))
    assert msg_id, f"expected a non-empty message id, got {msg_id!r}"
    assert isinstance(msg_id, str)
