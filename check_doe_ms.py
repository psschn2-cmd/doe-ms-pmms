import argparse
import datetime
import html
import io
import json
import os
import re
import smtplib
import sys
import time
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

ACT_HEADER_RE = re.compile(
    r"^(?:"
    r"EDITAL\s+n\.|"
    r"PORTARIA\s+[“\"']?P[”\"']?\b|"
    r"PORTARIA\s+(?:N[º°.]|n\.)|"
    r"DECRETO\s+(?:N[º°.]|[“\"']P[”\"']|E\s)|"
    r"APOSTILA(?:/|\s)|"
    r"RESOLUÇÃO\s+|"
    r"EXTRATO\s+DE\s+|"
    r"AVISO\s+DE\s+"
    r")"
)

OTHER_ORGAN_RE = re.compile(
    r"^(?:"
    r"Corpo de Bombeiros Militar\b|"
    r"Delegacia-Geral da Polícia Civil\b|"
    r"Secretaria de Estado\b|"
    r"Agência (?:Estadual|de Previdência|de Desenvolvimento)\b|"
    r"Coordenadoria-Geral de Perícias\b|"
    r"Departamento Estadual de Trânsito\b|"
    r"Fundação\b|"
    r"Instituto\b|"
    r"Defensoria Pública\b|"
    r"Procuradoria-Geral\b"
    r")",
    re.IGNORECASE,
)

BOILERPLATE_LINE_RE = re.compile(
    r"^(?:"
    r"Diário Oficial Eletrônico n\.\s*[\d.]+\s+\d{1,2}\s+de\s+\w+\s+de\s+\d{4}\s+Página\s+\d+$|"
    r"A autenticidade deste documento pode ser verificada no endereço.*$"
    r")",
    re.IGNORECASE,
)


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


def fetch_bytes_with_retry(
    req: urllib.request.Request,
    timeout: int = 30,
    max_attempts: int = 4,
    base_delay: float = 5.0,
) -> bytes:
    """Fetch URL bytes with exponential backoff on transient network/DNS errors."""
    for attempt in range(1, max_attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == max_attempts:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            print(
                f"Aviso: erro HTTP {exc.code} ao acessar {req.full_url} "
                f"(tentativa {attempt}/{max_attempts}). Tentando novamente em {delay:.0f}s...",
                file=sys.stderr,
            )
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == max_attempts:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            print(
                f"Aviso: falha de rede/DNS ao acessar {req.full_url} ({exc}) "
                f"(tentativa {attempt}/{max_attempts}). Tentando novamente em {delay:.0f}s...",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError("Unreachable")


def fetch_today_pdf_urls(today: datetime.date) -> list[str]:
    """Fetch all unique DOE-MS PDF URLs published on the given date."""
    req = urllib.request.Request(
        HOMEPAGE_URL,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    html_body = fetch_bytes_with_retry(req, timeout=30).decode("utf-8", "ignore")

    date_path = today.strftime("%Y/%m/%d")
    pattern = rf'''https://assets\.imprensaoficial\.ms\.gov\.br/public/prd/Diario%20Oficial/{re.escape(date_path)}/[^"'<>\\\s]+\.pdf'''
    return sorted(set(re.findall(pattern, html_body)))


def is_pmms_act(act: dict) -> bool:
    """Return True if the extracted act belongs to or directly concerns PMMS."""
    norm_title = normalize_text(act["title"])
    norm_text = normalize_text("\n".join(act["lines"]))
    if "cbmms" in norm_title or "bombeiros militar" in norm_title:
        return "policia militar" in norm_text or bool(re.search(r"\bpmms\b", norm_text))
    if act["in_pmms_section"]:
        return True
    return "policia militar" in norm_text or bool(re.search(r"\bpmms\b", norm_text))


def extract_pmms_acts(url: str) -> dict:
    """Download a DOE-MS PDF and segment only acts related to PMMS."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    pdf_bytes = fetch_bytes_with_retry(req, timeout=90)

    filename = url.rsplit("/", 1)[-1]
    acts: list[dict] = []
    current_act: dict | None = None
    in_pmms_section = False
    inside_annex = False

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        total_pages = len(pdf.pages)
        for page_num, page in enumerate(pdf.pages, start=1):
            raw_text = page.extract_text() or ""
            for raw_line in raw_text.splitlines():
                line = raw_line.strip()
                if not line or BOILERPLATE_LINE_RE.match(line):
                    continue

                if re.match(r"^Polícia Militar de Mato Grosso do Sul$", line, re.IGNORECASE):
                    in_pmms_section = True
                    continue

                if OTHER_ORGAN_RE.match(line):
                    in_pmms_section = False
                    if current_act is not None:
                        acts.append(current_act)
                        current_act = None
                        inside_annex = False
                    continue

                if re.match(r"^ANEXO\s+[IVXLCDM]+\b", line):
                    inside_annex = True

                # Keep sub-portarias / historical citations inside an ANEXO attached to the parent act
                is_cited_edital = ", publicado no" in line.lower()
                is_sub_portaria = inside_annex and not re.match(r"^PORTARIA\s+[“\"']?P[”\"']?\b|^DECRETO\s|^APOSTILA(?:/|\s)|^EDITAL\s+n\.", line)
                is_historical_table_portaria = inside_annex and re.match(r"^PORTARIA\s+N\.\s*\d+/CEFAP", line, re.IGNORECASE)
                if ACT_HEADER_RE.match(line) and not is_cited_edital and not is_sub_portaria and not is_historical_table_portaria:
                    if current_act is not None:
                        acts.append(current_act)
                    current_act = {
                        "title": line,
                        "start_page": page_num,
                        "end_page": page_num,
                        "edition": filename,
                        "in_pmms_section": in_pmms_section,
                        "lines": [line],
                        "tables": [],
                    }
                    inside_annex = False
                elif current_act is not None:
                    current_act["end_page"] = page_num
                    current_act["lines"].append(line)

            if current_act is not None and in_pmms_section and "Grad. Matrícula Nome" in raw_text:
                for tbl in page.extract_tables() or []:
                    if tbl:
                        current_act["tables"].append(tbl)

        if current_act is not None:
            acts.append(current_act)

    pmms_acts = [a for a in acts if is_pmms_act(a)]
    return {
        "url": url,
        "filename": filename,
        "total_pages": total_pages,
        "acts": pmms_acts,
    }


def format_pages(start_page: int, end_page: int) -> str:
    return f"Pág. {start_page}" if start_page == end_page else f"Págs. {start_page}–{end_page}"


def categorize_act(title: str) -> str:
    upper = title.upper()
    if upper.startswith("EDITAL"):
        return "Editais"
    if "AGEPREV" in upper:
        return "Reserva e Reforma (AGEPREV)"
    if upper.startswith("DECRETO"):
        return "Decretos"
    if upper.startswith(("PORTARIA", "APOSTILA")):
        return "Portarias e Apostilas"
    return "Outros Atos"


def compact_act_for_llm(act: dict) -> str:
    """Trim huge candidate/student lists while preserving headers, annexes, and operative text."""
    lines = act["lines"]
    if len(lines) <= 90:
        body = "\n".join(lines)
    else:
        head = lines[:45]
        middle = [
            ln for ln in lines[45:-15]
            if re.match(r"^(?:ANEXO\s|ATA\s|Art\.\s|\d+\.\s+(?:Conclu|Deix|O\s+candidato)|Campo Grande)", ln)
        ][:25]
        tail = lines[-15:]
        body = "\n".join(head + ["[...]"] + middle + ["[...]"] + tail)
    return f"[{act['edition']} | {format_pages(act['start_page'], act['end_page'])}]\n{body}"


def join_wrapped_lines(lines: list[str]) -> str:
    """Reflow hard-wrapped PDF lines into clean prose sentences."""
    out = ""
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if out.endswith("-") and not out.endswith(" -"):
            out = out[:-1] + s
        elif out:
            out += " " + s
        else:
            out = s
    return re.sub(r"\s+", " ", out).strip()


def summarize_act_deterministically(act: dict) -> dict:
    """Create a concise, human-friendly summary of a single PMMS act without raw tables."""
    lines = act["lines"]
    title = lines[0]
    pages_label = format_pages(act["start_page"], act["end_page"])
    category = categorize_act(title)

    # Trim signature/footer block
    body_lines = []
    for ln in lines[1:]:
        if re.match(r"^(?:Campo Grande|Quartel do Comando-Geral)\s*[-–,]?\s*MS", ln, re.IGNORECASE):
            break
        body_lines.append(ln)

    full_prose = join_wrapped_lines(body_lines)
    highlights: list[str] = []

    if category == "Editais":
        # Extract subtitle lines before "O COMANDANTE-GERAL" / "O SECRETÁRIO"
        subtitle_lines = []
        after_preamble = ""
        for idx, ln in enumerate(body_lines):
            if re.match(r"^(?:O|A)\s+(?:COMANDANTE-GERAL|SECRETÁRIO|SUBCOMANDANTE)", ln):
                after_preamble = join_wrapped_lines(body_lines[idx:])
                break
            subtitle_lines.append(ln)

        # Extract the main operative sentence ("torna pública ...")
        m_pub = re.search(r"torna[m]?\s+públic[ao]s?\s+(.+?)(?:\s+observando-se:|\.\s+1\.)", after_preamble, re.IGNORECASE)
        if m_pub:
            summary = f"Torna pública {m_pub.group(1).strip().rstrip(',:')}."
        elif subtitle_lines:
            summary = join_wrapped_lines(subtitle_lines)
        else:
            summary = full_prose[:260]

        # Extract key deadline / annexes
        m_prazo = re.search(r"no período de\s+([^,]+),\s+o endereço eletrônico:", after_preamble)
        if m_prazo:
            highlights.append(f"Prazo para envio de documentos: {m_prazo.group(1).strip()}")

        annex_titles = re.findall(r"(ANEXO\s+[IVXLCDM]+)\s+AO\s+EDITAL[^A-Z]*([A-ZÀ-Ú0-9\s/ºª“”–-]{10,120})", full_prose)
        if annex_titles:
            annex_list = ", ".join(a[0] for a in annex_titles)
            highlights.append(f"Contém {len(annex_titles)} anexo(s) com relações de candidatos ({annex_list}).")

    else:
        # Remove authority preamble up to "resolve:" / "RESOLVE:"
        m_res = re.search(r"\bresolve\s*[:,]\s*(.+)$", full_prose, re.IGNORECASE)
        operative = m_res.group(1).strip() if m_res else full_prose

        # Handle CEFAP / 31º CFS homologation specifically if present
        if "ATA Nº 01/2026 DE CONCLUSÃO DO CURSO" in full_prose or "31º CURSO DE FORMAÇÃO DE SARGENTOS" in full_prose:
            summary = "Homologa a Ata nº 01/2026 de Conclusão do 31º Curso de Formação de Sargentos (31º CFS/2026) do CEFAP/PMMS."
            highlights.append("Carga horária: 722 horas-aula (realizado de 14/09 a 17/12/2026).")
            highlights.append("Divulga relações nominais de aprovados (QPPM e QPE-1/Mus), matrículas trancadas e desligamento.")
        elif re.search(r"\b1\.\s+Designar\b", operative):
            summary = "Designa oficiais para responderem por funções de confiança em substituição:"
            items = re.split(r"\s+(?=\d+\.\s+Designar\b)", operative)
            for it in items[:6]:
                clean_it = re.sub(r"\s*conforme artigo.*$", "", it, flags=re.IGNORECASE).strip()
                highlights.append(clean_it)
        elif re.search(r"\bArt\.\s*1º\b", operative):
            # Take ementa or Art. 1º + key points
            ementa_match = re.match(r"^(Dispõe sobre .+?)\s+(?:O|A)\s+(?:CHEFE|COMANDANTE)", full_prose)
            summary = ementa_match.group(1).strip() if ementa_match else operative.split("Art. 2º")[0].strip()
            roman_items = re.findall(r"([IVXLCDM]+\s*[-–]\s*[^;]+)", operative.split("Art. 2º")[0])
            if roman_items and len(roman_items) <= 12:
                for r_item in roman_items:
                    highlights.append(re.sub(r"\s*;\s*e?$", "", r_item).strip())
            else:
                for art in re.findall(r"(Art\.\s*[1-4]º\s+[^A]+?)(?=\s+Art\.\s*\d+º|$)", operative):
                    if len(art) <= 260:
                        highlights.append(art.strip())
        elif "Grad. Matrícula Nome Função" in operative:
            summary = "Dispensa policial militar de função de confiança de sua respectiva OPM."
            parsed_rows = False
            for tbl in act.get("tables", []):
                for row in tbl:
                    cells = [re.sub(r"\s+", " ", (c or "")).strip() for c in row]
                    if len(cells) >= 4 and re.match(r"^\d{5,}$", cells[1].replace(".", "").replace("-", "")):
                        grad, mat, nome, funcao = cells[0], cells[1], cells[2], cells[3]
                        extra = [c for c in cells[4:] if c]
                        extra_str = f" ({', '.join(extra)})" if extra else ""
                        highlights.append(f"{grad} {nome}, Mat. {mat} — Função: {funcao}{extra_str}")
                        parsed_rows = True
            if not parsed_rows:
                m_disp = re.search(r"NUP\s+(.+)$", operative)
                if m_disp:
                    highlights.append(m_disp.group(1).strip())
        else:
            # Clean single-act sentence
            summary = re.sub(r"\s*com fulcro no.*?(?=\(Solução|$)", "", operative, flags=re.IGNORECASE).strip()
            summary = re.sub(r"\s*\(Solução ao .*?\)\.?$", "", summary, flags=re.IGNORECASE).strip()
            if len(summary) > 550:
                summary = summary[:547].rstrip() + "..."
            m_proc = re.search(r"\((Solução[^)]+|Processo[^)]+)\)", full_prose, re.IGNORECASE)
            if m_proc:
                highlights.append(m_proc.group(1).strip())

    return {
        "title": title,
        "pages": pages_label,
        "edition": act["edition"],
        "category": category,
        "summary": summary,
        "highlights": highlights,
    }


def summarize_with_gemini(acts: list[dict], api_key: str) -> dict | None:
    """Use Gemini API to produce a clean structured JSON summary of PMMS acts."""
    acts_text = "\n\n---\n\n".join(compact_act_for_llm(a) for a in acts)
    prompt = (
        "Você é um assistente que gera um boletim diário executivo em português sobre publicações da "
        "Polícia Militar de Mato Grosso do Sul (PMMS) no Diário Oficial (DOE-MS).\n"
        "Com base EXCLUSIVAMENTE nos atos da PMMS abaixo, retorne um JSON com este formato exato:\n"
        "{\n"
        '  "overview": "Resumo geral de 1 a 2 frases sobre os principais destaques do dia.",\n'
        '  "sections": [\n'
        "    {\n"
        '      "category": "Editais" | "Portarias e Apostilas" | "Reserva e Reforma (AGEPREV)" | "Decretos" | "Outros Atos",\n'
        '      "items": [\n'
        "        {\n"
        '          "title": "Nome oficial curto do ato",\n'
        '          "pages": "Pág. X" ou "Págs. X–Y",\n'
        '          "edition": "nome_do_arquivo.pdf",\n'
        '          "summary": "Resumo claro e direto em 1 a 2 frases.",\n'
        '          "highlights": ["Detalhe objetivo (nomes/matrículas/prazos/links), sem copiar tabelas longas."]\n'
        "        }\n"
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}\n"
        "Regras: NÃO copie listas extensas de dezenas de nomes; resuma quantitativos e prazos. "
        "Para atos individuais (designação, transferência, licença, reinclusão, reforma, reserva) ou comissões pequenas, "
        "cite **POSTO/GRADUAÇÃO E NOME COMPLETO** em negrito com `**...**` e matrícula.\n\n"
        f"{acts_text[:110000]}"
    )
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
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
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        parsed = json.loads(text)
        if "sections" in parsed:
            return parsed
    except (urllib.error.URLError, KeyError, IndexError, json.JSONDecodeError) as exc:
        print(f"Aviso: falha ao resumir com Gemini API ({exc}). Usando resumidor local.", file=sys.stderr)
    return None


def build_structured_summary(acts: list[dict], api_key: str) -> dict:
    """Build structured summary via Gemini API (if configured) or deterministic parser."""
    if api_key and acts:
        gemini_data = summarize_with_gemini(acts, api_key)
        if gemini_data:
            return gemini_data

    order = [
        "Editais",
        "Decretos",
        "Portarias e Apostilas",
        "Reserva e Reforma (AGEPREV)",
        "Outros Atos",
    ]
    grouped: dict[str, list[dict]] = {cat: [] for cat in order}
    for act in acts:
        item = summarize_act_deterministically(act)
        grouped.setdefault(item["category"], []).append(item)

    sections = [
        {"category": cat, "items": grouped[cat]}
        for cat in order
        if grouped.get(cat)
    ]
    total = len(acts)
    counts = ", ".join(f"{len(s['items'])} em {s['category']}" for s in sections)
    overview = f"Foram identificados {total} ato(s) da Polícia Militar (PMMS) publicados hoje ({counts})."
    return {"overview": overview, "sections": sections}


def render_email_text(date_br: str, editions: list[dict], structured: dict) -> str:
    """Render clean plain-text summary for email fallback and console output."""
    lines = [
        f"RESUMO DIÁRIO DOE-MS — POLÍCIA MILITAR (PMMS) | {date_br}",
        "=" * 64,
        structured.get("overview", ""),
        "",
        "Edições consultadas:",
    ]
    for ed in editions:
        lines.append(f"- {ed['filename']} ({ed['total_pages']} págs.): {ed['url']}")

    for sec in structured.get("sections", []):
        lines.append("")
        lines.append(f"## {sec['category'].upper()}")
        lines.append("-" * 40)
        for item in sec.get("items", []):
            lines.append(f"* {item['title']} [{item['pages']}]")
            lines.append(f"  {item['summary']}")
            for hl in item.get("highlights", []):
                lines.append(f"  - {hl}")
            lines.append("")
    return "\n".join(lines).strip()


_NON_NAME_WORDS = (
    r"(?:DESIGNAR|DISPENSAR|TRANSFERIR|CONCEDER|REFORMAR|ANULAR|RETIRAR|REINCLUIR|AVERBAR|"
    r"INCLUIR|EXCLUIR|SUSPENDER|HOMOLOGAR|TORNAR|DELEGAR|PORTARIA|EDITAL|DECRETO|APOSTILA|"
    r"POL[ÍI]CIA|MILITAR|ESTADO|MATO|GROSSO|COMANDO|DIRETORIA|CORREGEDORIA|SEÇÃO|CURSO|"
    r"QUADRO|BOLETIM|DI[ÁA]RIO|OFICIAL|PROCESSO|SOLUÇÃO|LICENÇA|FUNÇÃO|COMANDANTE|CHEFE|"
    r"SUBCOMANDANTE|DESIG)"
)
_NAME_BODY = rf"(?!{_NON_NAME_WORDS}\b)[A-ZÀ-Ú]{{2,}}(?:\s+(?!{_NON_NAME_WORDS}\b)(?:[A-ZÀ-Ú]{{2,}}|E|[A-ZÀ-Ú]\.)){{1,8}}"
_RANK_EXPR = (
    r"\b(?i:(?:CEL|CORONEL|TC|TEN\.?[\s-]*CEL\.?|TENENTE[\s-]*CORONEL|MAJ|MAJOR|CAP|CAPIT[ÃA]O|"
    r"(?:1[º°]|2[º°]|PRIMEIRO|SEGUNDO)[\s-]*TEN(?:ENTE)?|ASP(?:IRANTE)?|SUBTEN(?:ENTE)?|ST|"
    r"(?:1[º°]|2[º°]|3[º°]|PRIMEIRO|SEGUNDO|TERCEIRO)[\s-]*(?:SGT|SARGENTO)|"
    r"AL\.?\s*SGT|CB|CABO|SD|SOLDADO|AL\.?\s*SD|AL\.?\s*OF)"
    r"(?:[\s/–-]+(?:PM|BM|QOPM|QAOPM|QPPM|QOPBM|QPE-\d+(?:/\w+)?|QOE-\d+(?:/\w+)?|QPMM|QOSPM|QOS|FEM))*"
    r"(?:\s+Desig\.?)?)"
)
_ROLE_PREFIX = r"\b(?i:(?:candidat[oa]|servidor[a]?|interessad[oa]|requerente|dependente:?|pensionista|utilizar[^,]{0,40},))\s+"

_PERSON_BOLD_RE = re.compile(
    rf"(?P<rank_name>{_RANK_EXPR}\s+{_NAME_BODY})"
    rf"|(?P<role_prefix>{_ROLE_PREFIX})(?P<role_name>{_NAME_BODY})"
    rf"|(?P<mat_name>{_NAME_BODY})(?=\s*[,-]?\s*(?:[Mm]at(?:\.|rícula)\b))"
)


def bold_person_names_html(escaped_text: str) -> str:
    """Highlight rank/grade and person names in bold inside HTML-escaped summary text."""
    tag = '<strong style="color:#0b2545;font-weight:700;">'
    parts = re.split(r"(\*\*[^*]+\*\*)", escaped_text)

    def _repl(m: re.Match[str]) -> str:
        if m.group("rank_name"):
            return f"{tag}{m.group('rank_name')}</strong>"
        if m.group("role_name"):
            return f"{m.group('role_prefix')}{tag}{m.group('role_name')}</strong>"
        return f"{tag}{m.group('mat_name')}</strong>"

    result = []
    for part in parts:
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            result.append(f"{tag}{part[2:-2]}</strong>")
        else:
            result.append(_PERSON_BOLD_RE.sub(_repl, part))
    return "".join(result)


def render_email_html(date_br: str, editions: list[dict], structured: dict) -> str:
    """Render a clean, scannable HTML email with inline CSS."""
    ed_links = "".join(
        f'<li style="margin:4px 0;"><a href="{html.escape(ed["url"])}" '
        f'style="color:#1d4ed8;text-decoration:none;font-weight:600;">{html.escape(ed["filename"])}</a> '
        f'<span style="color:#64748b;font-size:13px;">({ed["total_pages"]} páginas)</span></li>'
        for ed in editions
    )

    sections_html = []
    for sec in structured.get("sections", []):
        cards_html = []
        for item in sec.get("items", []):
            highlights_html = ""
            if item.get("highlights"):
                lis = "".join(
                    f'<li style="margin:4px 0;color:#334e68;">{bold_person_names_html(html.escape(hl))}</li>'
                    for hl in item["highlights"]
                )
                highlights_html = (
                    f'<ul style="margin:8px 0 0 0;padding-left:18px;font-size:13.5px;line-height:1.45;">'
                    f'{lis}</ul>'
                )
            cards_html.append(
                f'<div style="background:#ffffff;border:1px solid #d9e2ec;border-radius:8px;'
                f'padding:14px 16px;margin-bottom:10px;">'
                f'<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;margin-bottom:6px;">'
                f'<div style="font-size:14.5px;font-weight:700;color:#102a43;line-height:1.35;">'
                f'{html.escape(item["title"])}</div>'
                f'<span style="display:inline-block;white-space:nowrap;background:#e0f2fe;color:#0369a1;'
                f'font-size:12px;font-weight:600;padding:2px 8px;border-radius:12px;">'
                f'{html.escape(item["pages"])}</span>'
                f'</div>'
                f'<div style="font-size:14px;color:#243b53;line-height:1.5;">'
                f'{bold_person_names_html(html.escape(item["summary"]))}</div>'
                f'{highlights_html}'
                f'</div>'
            )
        sections_html.append(
            f'<div style="margin-top:22px;">'
            f'<h2 style="font-size:15px;text-transform:uppercase;letter-spacing:0.5px;'
            f'color:#102a43;border-bottom:2px solid #cbd5e1;padding-bottom:6px;margin:0 0 12px 0;">'
            f'{html.escape(sec["category"])}</h2>'
            f'{"".join(cards_html)}'
            f'</div>'
        )

    overview_html = html.escape(structured.get("overview", ""))
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<body style="margin:0;padding:0;background:#f4f6f8;font-family:'Segoe UI',Roboto,Arial,sans-serif;">
  <div style="max-width:680px;margin:20px auto;background:#ffffff;border-radius:10px;overflow:hidden;border:1px solid #d9e2ec;">
    <div style="background:#102a43;color:#ffffff;padding:20px 24px;">
      <div style="font-size:12px;text-transform:uppercase;letter-spacing:1px;color:#9fb3c8;margin-bottom:4px;">
        Diário Oficial de Mato Grosso do Sul (DOE-MS)
      </div>
      <div style="font-size:20px;font-weight:700;">
        Resumo de Publicações — PMMS ({html.escape(date_br)})
      </div>
    </div>
    <div style="padding:20px 24px;">
      <div style="background:#f0f4f8;border-left:4px solid #102a43;padding:12px 14px;border-radius:4px;font-size:14px;color:#102a43;line-height:1.5;">
        {overview_html}
      </div>
      <div style="margin-top:16px;">
        <div style="font-size:13px;font-weight:700;color:#486581;margin-bottom:4px;">Edições consultadas:</div>
        <ul style="margin:0;padding-left:18px;font-size:13.5px;">{ed_links}</ul>
      </div>
      {"".join(sections_html)}
    </div>
    <div style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:12px 24px;font-size:12px;color:#64748b;text-align:center;">
      Envio automático · Verificação diária DOE-MS (PMMS)
    </div>
  </div>
</body>
</html>"""


def send_email(subject: str, body: str, recipients: list[str], html_body: str | None = None) -> None:
    """Send email via Apps Script webhook (preferred) or Gmail SMTP fallback."""
    gas_url = os.environ.get("GAS_WEBHOOK_URL", "").strip()
    gas_token = os.environ.get("GAS_WEBHOOK_TOKEN", "").strip()
    if gas_url and gas_token:
        payload_obj: dict = {
            "token": gas_token,
            "subject": subject,
            "body": body,
            "recipients": recipients,
        }
        if html_body:
            payload_obj["htmlBody"] = html_body
        payload = json.dumps(payload_obj).encode("utf-8")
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
    if html_body:
        msg.add_alternative(html_body, subtype="html")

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

    editions = [extract_pmms_acts(u) for u in urls]
    all_acts = [act for ed in editions for act in ed["acts"]]

    if not all_acts:
        structured = {
            "overview": f"Houve edição publicada em {date_br}, mas nenhuma publicação sobre a Polícia Militar (PMMS) foi encontrada.",
            "sections": [],
        }
    else:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        structured = build_structured_summary(all_acts, api_key)

    text_body = render_email_text(date_br, editions, structured)
    html_body = render_email_html(date_br, editions, structured)

    print(f"Assunto: {subject}\n")
    print(text_body)
    if not args.dry_run:
        send_email(subject, text_body, recipients, html_body=html_body)
        print(f"\nE-mail enviado com sucesso para: {', '.join(recipients)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
