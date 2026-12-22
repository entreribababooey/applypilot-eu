"""Helpers for the offline scripts: import path and invented sample data."""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = str(REPO / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

RESUME_LINES = [
    "Jeanne Martin", "Chef de projet marketing B2B - Paris", "jeanne.from.cv@example.com",
    "Experience", "2020-2026 Chef de projet marketing, Exemple SA: campagnes CRM Salesforce, reporting KPI.",
    "2018-2020 Chargee de marketing, Modele SARL: emailing, salons professionnels, base de contacts B2B.",
    "Formation", "Master marketing, Universite Exemple, 2018",
    "Langues: francais natif, anglais C1", "Outils: Salesforce, Excel, Marketo",
]


def sample_pdf(lines: list[str] = RESUME_LINES) -> bytes:
    """A one-page PDF with real, extractable text."""
    text = "BT /F1 10 Tf 40 780 Td 14 TL " + " ".join(f"({ln}) Tj T*" for ln in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
