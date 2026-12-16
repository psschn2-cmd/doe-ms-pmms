import argparse
import datetime
import io
import json
import os
import re
import smtplib
import sys
import unicodedata
import urllib.error
import urllib.request
from email.message import EmailMessage
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pdfplumber

HOMEPAGE_URL = "https://www.diariooficial.ms.gov.br"
try:
    TZ_MS: datetime.tzinfo = ZoneInfo("America/Campo_Grande")
except ZoneInfoNotFoundError:
    TZ_MS = datetime.timezone(datetime.timedelta(hours=-4))
DEFAULT_RECIPIENTS = [
    "psschn2@gmail.com",
    "ffgroecinger66@gmail.com",
    "kolberandrea@gmail.com",
    "policlinicadapmms@gmail.com",
]


def normalize_text(text: str) -> str:
    """Remove diacritics and lowercase text for accent-insensitive search."""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def easter_date(year: int) -> datetime.date:
    """Calculate Easter Sunday (Gregorian) using Butcher's algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def get_holiday_name(date: datetime.date) -> str | None:
    """Return holiday name if date is a Brazilian national or MS state holiday."""
    fixed = {
        (1, 1): "Confraternização Universal",
        (4, 21): "Tiradentes",
        (5, 1): "Dia do Trabalho",
        (9, 7): "Independência do Brasil",
        (10, 11): "Criação do Estado de Mato Grosso do Sul",
        (10, 12): "Nossa Senhora Aparecida",
        (11, 2): "Finados",
        (11, 15): "Proclamação da República",
        (11, 20): "Dia Nacional de Zumbi e da Consciência Negra",
        (12, 25): "Natal",
    }
    if (date.month, date.day) in fixed:
        return fixed[(date.month, date.day)]

    easter = easter_date(date.year)
    movable = {
        easter - datetime.timedelta(days=48): "Carnaval (segunda-feira)",
        easter - datetime.timedelta(days=47): "Carnaval (terça-feira)",
        easter - datetime.timedelta(days=2): "Sexta-feira Santa",
        easter + datetime.timedelta(days=60): "Corpus Christi",
    }
    return movable.get(date)


def fetch_today_pdf_urls(today: datetime.date) -> list[str]:
    """Fetch all unique DOE-MS PDF URLs published on the given date."""
    req = urllib.request.Request(
        HOMEPAGE_URL,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        html = resp.read().decode("utf-8", "ignore")

    date_path = today.strftime("%Y/%m/%d")
    pattern = rf'''https://assets\.imprensaoficial\.ms\.gov\.br/public/prd/Diario%20Oficial/{re.escape(date_path)}/[^"'<>\\\s]+\.pdf'''
    return sorted(set(re.findall(pattern, html)))


def search_pdf_for_pmms(url: str) -> dict:
    """Download a DOE-MS PDF and extract pages mentioning Polícia Militar / PMMS."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        pdf_bytes = resp.read()

    matches = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        total_pages = len(pdf.pages)
        for idx, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            norm = normalize_text(text)
            if "policia militar" in norm or re.search(r"\bpmms\b", norm):
                matches.append({"page": idx, "text": text.strip()})

    return {
        "url": url,
        "filename": url.rsplit("/", 1)[-1],
        "total_pages": total_pages,
        "matches": matches,
    }


def build_raw_report(today: datetime.date, results: list[dict]) -> str:
    """Build a structured plain-text/markdown report from matched PDF pages."""
    lines = [
        f"Diário Oficial de Mato Grosso do Sul (DOE-MS) — {today.strftime('%d/%m/%Y')}",
        f"Edições consultadas ({len(results)}):",
    ]
    for r in results:
        lines.append(f"- {r['filename']} ({r['total_pages']} páginas): {r['url']}")

    any_match = any(r["matches"] for r in results)
    if not any_match:
        lines.append("\nNenhuma menção à Polícia Militar (PMMS) encontrada nas edições de hoje.")
        return "\n".join(lines)

    for r in results:
        if not r["matches"]:
            continue
        lines.append(f"\n=== {r['filename']} ===")
        for m in r["matches"]:
            lines.append(f"\n[Página {m['page']}]\n{m['text']}")
    return "\n".join(lines)


def summarize_with_gemini(raw_report: str, api_key: str) -> str | None:
    """Summarize the raw DOE-MS report in Portuguese using the Gemini API."""
    prompt = (
        "Com base exclusivamente nos trechos extraídos do Diário Oficial de Mato Grosso do Sul (DOE-MS) abaixo, "
        "elabore um resumo organizado em português com todos os atos encontrados sobre a Polícia Militar (PMMS), "
        "incluindo:\n"
        "- Identificação da(s) edição(ões) e links dos PDFs;\n"
        "- Editais, portarias, decretos e demais atos agrupados por tipo;\n"
        "- Números das páginas e detalhes principais (nomes, matrículas, datas, objetos e processos).\n"
        "Se não houver menção relevante à PMMS, informe em uma frase clara.\n\n"
        f"{raw_report[:120000]}"
    )
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
    ).encode("utf-8")

    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={api_key}"
    )
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (urllib.error.URLError, KeyError, IndexError, json.JSONDecodeError) as exc:
        print(f"Aviso: falha ao resumir com Gemini API ({exc}). Usando relatório bruto.", file=sys.stderr)
        return None


def send_email(subject: str, body: str, recipients: list[str]) -> None:
    """Send email via Apps Script webhook (preferred) or Gmail SMTP fallback."""
    max_bytes = 180_000
    encoded = body.encode("utf-8")
    if len(encoded) > max_bytes:
        body = (
            encoded[:max_bytes].decode("utf-8", errors="ignore")
            + "\n\n[Texto truncado pelo limite de tamanho do e-mail — consulte os links dos PDFs no topo para a íntegra.]"
        )

    gas_url = os.environ.get("GAS_WEBHOOK_URL", "").strip()
    gas_token = os.environ.get("GAS_WEBHOOK_TOKEN", "").strip()
    if gas_url and gas_token:
        payload = json.dumps(
            {
                "token": gas_token,
                "subject": subject,
                "body": body,
                "recipients": recipients,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            gas_url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise RuntimeError(f"Falha no webhook Apps Script: {data}")
        return

    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not gmail_user or not gmail_pass:
        raise RuntimeError(
            "Configure GAS_WEBHOOK_URL/GAS_WEBHOOK_TOKEN ou GMAIL_USER/GMAIL_APP_PASSWORD para envio de e-mail."
        )

    msg = EmailMessage()
    msg["From"] = gmail_user
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(gmail_user, gmail_pass)
        smtp.send_message(msg)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Verifica publicações da PMMS no DOE-MS.")
    parser.add_argument("--date", help="Data no formato YYYY-MM-DD (padrão: hoje em Campo Grande/MS)")
    parser.add_argument("--dry-run", action="store_true", help="Apenas exibe o resultado, sem enviar e-mail")
    args = parser.parse_args()

    today = (
        datetime.date.fromisoformat(args.date)
        if args.date
        else datetime.datetime.now(TZ_MS).date()
    )
    date_br = today.strftime("%d/%m/%Y")
    subject = f"DOE-MS PMMS - {date_br}"

    recipients_env = os.environ.get("EMAIL_RECIPIENTS", "").strip()
    recipients = (
        [r.strip() for r in recipients_env.split(",") if r.strip()]
        if recipients_env
        else DEFAULT_RECIPIENTS
    )

    if today.weekday() >= 5:
        body = f"Não houve execução hoje ({date_br}): fim de semana."
        print(body)
        if not args.dry_run:
            send_email(subject, body, recipients)
        return 0

    holiday = get_holiday_name(today)
    if holiday:
        body = f"Não houve execução hoje ({date_br}): feriado ({holiday})."
        print(body)
        if not args.dry_run:
            send_email(subject, body, recipients)
        return 0

    urls = fetch_today_pdf_urls(today)
    if not urls:
        body = f"Nenhuma edição do Diário Oficial de Mato Grosso do Sul foi publicada hoje ({date_br})."
        print(body)
        if not args.dry_run:
            send_email(subject, body, recipients)
        return 0

    results = [search_pdf_for_pmms(u) for u in urls]
    raw_report = build_raw_report(today, results)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    summary = summarize_with_gemini(raw_report, api_key) if (api_key and any(r["matches"] for r in results)) else None
    body = summary or raw_report

    print(f"Assunto: {subject}")
    print(body)
    if not args.dry_run:
        send_email(subject, body, recipients)
        print(f"\nE-mail enviado com sucesso para: {', '.join(recipients)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
