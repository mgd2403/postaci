Python
import datetime
import email.utils
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText


USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TR_TZ = datetime.timezone(datetime.timedelta(hours=3))


class FihristHTMLParser(HTMLParser):
    """Extracts <a> links inside <div class="fihrist-item ..."> blocks."""

    def __init__(self) -> None:
        super().__init__()
        self.fihrist_depth = 0
        self.in_anchor = False
        self.current_href = ""
        self.current_text: list[str] = []
        self.items: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = dict(attrs)
        if tag == "div":
            if self.fihrist_depth > 0:
                self.fihrist_depth += 1
            else:
                classes = (attr_dict.get("class") or "").split()
                if "fihrist-item" in classes:
                    self.fihrist_depth = 1
        elif tag == "a" and self.fihrist_depth > 0:
            self.in_anchor = True
            self.current_href = (attr_dict.get("href") or "").strip()
            self.current_text = []

    def handle_data(self, data: str) -> None:
        if self.in_anchor:
            self.current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.in_anchor:
            title = "".join(self.current_text).strip()
            if title and self.current_href:
                self.items.append((title, self.current_href))
            self.in_anchor = False
            self.current_href = ""
            self.current_text = []
        elif tag == "div" and self.fihrist_depth > 0:
            self.fihrist_depth -= 1


class PlainTextHTMLParser(HTMLParser):
    """Strips HTML tags and non-content blocks to produce clean plain text."""

    SKIP_TAGS = {"script", "style", "noscript", "head", "svg", "iframe"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self.SKIP_TAGS:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            cleaned = data.strip()
            if cleaned:
                self.chunks.append(cleaned)


def html_to_text(raw_html: str) -> str:
    parser = PlainTextHTMLParser()
    parser.feed(raw_html)
    text = html.unescape(" ".join(parser.chunks))
    return re.sub(r"\s+", " ", text).strip()


def decode_bytes(raw_bytes: bytes, force_win1254: bool = False) -> str:
    if force_win1254:
        return raw_bytes.decode("windows-1254", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("windows-1254", errors="replace")


def fetch_url(
    url: str,
    timeout: int = 30,
    retries: int = 2,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    method: str | None = None,
) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url, data=data, headers=req_headers, method=method
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"İstek başarısız ({url}): {last_exc}")


def read_lines_file(filepath: str) -> list[str]:
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def parse_pub_date(date_str: str) -> datetime.datetime | None:
    if not date_str:
        return None
    text = date_str.strip()
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        pass

    iso_candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def is_within_24_hours(dt_utc: datetime.datetime | None, now_utc: datetime.datetime) -> bool:
    if dt_utc is None:
        return True
    diff = (now_utc - dt_utc).total_seconds()
    return -7200 <= diff <= 86400


def parse_feed_items(
    xml_bytes: bytes,
    default_source: str,
    max_items: int,
    now_utc: datetime.datetime,
    filter_24h: bool = True,
) -> list[dict[str, str]]:
    xml_text = decode_bytes(xml_bytes)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        sanitized = re.sub(
            r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)",
            "&amp;",
            xml_text,
        )
        root = ET.fromstring(sanitized)

    entries = []
    for elem in root.iter():
        local_name = elem.tag.split("}")[-1].lower()
        if local_name in ("item", "entry"):
            entries.append(elem)

    results: list[dict[str, str]] = []
    for entry in entries:
        if len(results) >= max_items:
            break

        title = ""
        link = ""
        pub_date_raw = ""
        description = ""
        source_name = default_source

        for child in entry:
            tag = child.tag.split("}")[-1].lower()
            text_val = "".join(child.itertext()).strip()
            if tag == "title" and not title:
                title = html_to_text(text_val)
            elif tag == "link":
                href = (child.attrib.get("href") or "").strip()
                rel = (child.attrib.get("rel") or "alternate").strip()
                if href and rel == "alternate":
                    link = href
                elif not link and text_val:
                    link = text_val
                elif not link and href:
                    link = href
            elif tag in ("pubdate", "published", "updated", "date") and not pub_date_raw:
                pub_date_raw = text_val
            elif tag in ("description", "summary", "content") and not description:
                description = html_to_text(text_val)[:200]
            elif tag == "source" and text_val:
                source_name = f"{default_source} ({html_to_text(text_val)})"

        if not title or not link:
            continue

        dt_utc = parse_pub_date(pub_date_raw)
        if filter_24h and not is_within_24_hours(dt_utc, now_utc):
            continue

        if dt_utc is not None:
            formatted_date = dt_utc.astimezone(TR_TZ).strftime("%d.%m.%Y")
        else:
            formatted_date = now_utc.astimezone(TR_TZ).strftime("%d.%m.%Y")

        results.append(
            {
                "title": title,
                "url": link.strip(),
                "date": formatted_date,
                "source": source_name,
                "description": description[:200],
            }
        )

    return results


def fetch_resmi_gazete(
    today_tr: datetime.datetime, source_status: list[str]
) -> list[dict[str, str]]:
    print("Resmî Gazete okunuyor...", flush=True)
    date_param = today_tr.strftime("%Y-%m-%d")
    display_date = today_tr.strftime("%d.%m.%Y")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_param}"
    try:
        raw_bytes = fetch_url(url, timeout=30, retries=2)
        page_html = decode_bytes(raw_bytes)
        parser = FihristHTMLParser()
        parser.feed(page_html)

        items: list[dict[str, str]] = []
        for raw_title, raw_href in parser.items:
            if raw_href.startswith("#") or raw_href.lower().startswith("javascript:"):
                continue
            clean_title = re.sub(
                r"^[\s\u2013\u2014\-]+", "", html.unescape(raw_title)
            ).strip()
            clean_title = re.sub(r"\s+", " ", clean_title)
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", raw_href)
            if clean_title:
                items.append(
                    {
                        "title": clean_title,
                        "url": full_url,
                        "date": display_date,
                        "source": "Resmî Gazete",
                        "description": "",
                    }
                )
        print(f"Resmî Gazete: {len(items)} madde alındı.", flush=True)
        source_status.append(f"- **Resmî Gazete ({display_date}):** {len(items)} madde")
        return items
    except Exception as exc:
        print(f"Resmî Gazete hatası: {exc}", flush=True)
        source_status.append(f"- **Resmî Gazete ({display_date}):** Hata ({exc})")
        return []


def fetch_ogm_rss(
    now_utc: datetime.datetime, source_status: list[str]
) -> list[dict[str, str]]:
    print("OGM duyuruları okunuyor...", flush=True)
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw_bytes = fetch_url(url, timeout=30, retries=2)
        items = parse_feed_items(
            raw_bytes,
            default_source="MEB OGM",
            max_items=15,
            now_utc=now_utc,
            filter_24h=True,
        )
        print(f"MEB OGM: {len(items)} madde alındı.", flush=True)
        source_status.append(f"- **MEB OGM Duyurular:** {len(items)} madde")
        return items
    except Exception as exc:
        print(f"MEB OGM hatası: {exc}", flush=True)
        source_status.append(f"- **MEB OGM Duyurular:** Hata ({exc})")
        return []


def fetch_google_news(
    interests: list[str], now_utc: datetime.datetime, source_status: list[str]
) -> list[dict[str, str]]:
    all_items: list[dict[str, str]] = []
    for interest in interests:
        print(f"Google Haberler aranıyor: {interest}...", flush=True)
        encoded_query = urllib.parse.quote_plus(interest)
        url = (
            f"https://news.google.com/rss/search?"
            f"q={encoded_query}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        )
        try:
            raw_bytes = fetch_url(url, timeout=30, retries=2)
            items = parse_feed_items(
                raw_bytes,
                default_source="Google Haberler",
                max_items=5,
                now_utc=now_utc,
                filter_24h=True,
            )
            print(f"Google Haberler ({interest}): {len(items)} madde alındı.", flush=True)
            source_status.append(
                f"- **Google Haberler ({interest}):** {len(items)} madde"
            )
            all_items.extend(items)
        except Exception as exc:
            print(f"Google Haberler ({interest}) hatası: {exc}", flush=True)
            source_status.append(
                f"- **Google Haberler ({interest}):** Hata ({exc})"
            )
    return all_items


def fetch_extra_rss(
    now_utc: datetime.datetime, source_status: list[str]
) -> list[dict[str, str]]:
    rss_urls = read_lines_file("kaynaklar.txt")
    if not rss_urls:
        print("Ek RSS kaynağı bulunamadı veya dosya boş, atlanıyor.", flush=True)
        return []

    all_items: list[dict[str, str]] = []
    for rss_url in rss_urls:
        print(f"Ek RSS okunuyor: {rss_url}...", flush=True)
        host = urllib.parse.urlparse(rss_url).netloc or rss_url
        try:
            raw_bytes = fetch_url(rss_url, timeout=30, retries=2)
            items = parse_feed_items(
                raw_bytes,
                default_source=host,
                max_items=10,
                now_utc=now_utc,
                filter_24h=True,
            )
            print(f"Ek RSS ({host}): {len(items)} madde alındı.", flush=True)
            source_status.append(f"- **Ek RSS ({host}):** {len(items)} madde")
            all_items.extend(items)
        except Exception as exc:
            print(f"Ek RSS ({host}) hatası: {exc}", flush=True)
            source_status.append(f"- **Ek RSS ({host}):** Hata ({exc})")
    return all_items


def fetch_previous_issue_urls(
    repo: str, github_token: str, source_status: list[str]
) -> set[str]:
    if not repo or not github_token:
        return set()
    print("Önceki issue bağlantıları kontrol ediliyor...", flush=True)
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw_bytes = fetch_url(url, timeout=30, retries=2, headers=headers)
        issues = json.loads(decode_bytes(raw_bytes))
        seen_urls: set[str] = set()
        if isinstance(issues, list):
            for issue in issues:
                body = issue.get("body") or ""
                found = re.findall(r"https?://[^\s\)\]>\"\'<]+", body)
                for link in found:
                    seen_urls.add(link.rstrip(".,;:"))
        print(f"Önceki issue'lardan {len(seen_urls)} bağlantı alındı.", flush=True)
        return seen_urls
    except Exception as exc:
        print(f"Önceki issue'lar okunamadı: {exc}", flush=True)
        source_status.append(f"- **Geçmiş Issue Kontrolü:** Hata ({exc})")
        return set()


def call_gemini_single(prompt: str, api_key: str, model_name: str) -> str:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model_name)}:generateContent"
    )
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = json.dumps(
        {"contents": [{"parts": [{"text": prompt}]}]}, ensure_ascii=False
    ).encode("utf-8")

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=180) as resp:
        resp_data = json.loads(resp.read().decode("utf-8"))

    candidates = resp_data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini boş aday listesi döndürdü: {resp_data}")

    parts = (candidates[0].get("content") or {}).get("parts") or []
    text_chunks = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    combined = "".join(text_chunks).strip()
    if not combined:
        raise RuntimeError("Gemini yanıtında metin alanı bulunamadı.")
    return combined


def call_gemini_with_fallback(
    prompt: str,
    api_key: str,
    primary_model: str,
    fallback_model: str,
) -> tuple[str, str, list[str]]:
    errors: list[str] = []

    for attempt in range(3):
        try:
            text = call_gemini_single(prompt, api_key, primary_model)
            return text, primary_model, errors
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            errors.append(f"{primary_model} (deneme {attempt + 1}): HTTP {exc.code} {err_body}")
        except Exception as exc:
            errors.append(f"{primary_model} (deneme {attempt + 1}): {exc}")

        if attempt < 2:
            print("Gemini hata verdi, 20 saniye bekleniyor...", flush=True)
            time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        print(f"Yedek model deneniyor: {fallback_model}...", flush=True)
        try:
            text = call_gemini_single(prompt, api_key, fallback_model)
            return text, fallback_model, errors
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            errors.append(f"{fallback_model} (yedek): HTTP {exc.code} {err_body}")
        except Exception as exc:
            errors.append(f"{fallback_model} (yedek): {exc}")

    raise RuntimeError(" | ".join(errors))


def extract_json_array(raw_text: str) -> list[dict]:
    start = raw_text.find("[")
    end = raw_text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise ValueError("Yanıtta JSON dizisi ([ ... ]) bulunamadı.")
    json_slice = raw_text[start : end + 1]
    parsed = json.loads(json_slice)
    if not isinstance(parsed, list):
        raise ValueError("JSON çıktısı liste formatında değil.")
    return parsed


def fetch_article_text(url: str) -> str:
    try:
        raw_bytes = fetch_url(url, timeout=30, retries=2)
        is_rg_eskiler = "resmigazete.gov.tr" in url.lower() and "/eskiler/" in url.lower()
        decoded = decode_bytes(raw_bytes, force_win1254=is_rg_eskiler)
        plain = html_to_text(decoded)
        return plain[:1500]
    except Exception:
        return ""


def markdown_to_simple_html(md_text: str, issue_url: str) -> str:
    lines = md_text.splitlines()
    html_lines = [
        "<html><body style='font-family: Arial, sans-serif; line-height: 1.5; color: #222;'>"
    ]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            html_lines.append("<br>")
            continue
        escaped = html.escape(stripped)
        # Convert markdown links [text](url)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\)]+)\)",
            r'<a href="\2" target="_blank">\1</a>',
            escaped,
        )
        # Convert *italic* and **bold**
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)

        if escaped.startswith("### "):
            html_lines.append(f"<h3 style='margin-top: 18px; color: #1a4b84;'>{escaped[4:]}</h3>")
        elif escaped.startswith("## "):
            html_lines.append(f"<h2 style='margin-top: 22px; color: #111;'>{escaped[3:]}</h2>")
        elif escaped.startswith("- "):
            html_lines.append(f"<p style='margin: 4px 0 4px 12px;'>• {escaped[2:]}</p>")
        else:
            html_lines.append(f"<p style='margin: 6px 0;'>{escaped}</p>")

    if issue_url:
        safe_url = html.escape(issue_url)
        html_lines.append(
            f"<hr><p>GitHub Issue bağlantısı: <a href='{safe_url}'>{safe_url}</a></p>"
        )
    html_lines.append("</body></html>")
    return "\n".join(html_lines)


def send_gmail(subject: str, md_body: str, issue_url: str) -> None:
    gmail_address = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    gmail_password = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()

    if not gmail_address or not gmail_password:
        print("Gmail bilgileri tanımlı değil, e-posta atlanıyor.", flush=True)
        return

    print("E-posta gönderiliyor...", flush=True)
    plain_body = md_body
    if issue_url:
        plain_body += f"\n\n---\nGitHub Issue: {issue_url}\n"

    html_body = markdown_to_simple_html(md_body, issue_url)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = gmail_address
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=context) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, [gmail_address], msg.as_string())
        print("E-posta başarıyla gönderildi.", flush=True)
    except Exception as exc:
        print(f"E-posta gönderilemedi: {exc}", flush=True)


def create_github_issue(
    repo: str,
    github_token: str,
    owner: str,
    title: str,
    body: str,
) -> str:
    if not repo or not github_token:
        print("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik, issue açılamadı.", flush=True)
        return ""

    print(f"GitHub issue açılıyor: {title}...", flush=True)
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload_dict: dict[str, object] = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]

    payload = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    raw_bytes = fetch_url(url, timeout=30, retries=2, headers=headers, data=payload, method="POST")
    resp_json = json.loads(decode_bytes(raw_bytes))
    issue_url = resp_json.get("html_url") or ""
    print(f"GitHub issue açıldı: {issue_url}", flush=True)
    return issue_url


def build_fallback_report(
    error_message: str,
    model_info: str,
    source_status: list[str],
    items: list[dict[str, str]],
) -> str:
    lines = [
        "Gemini yanıt vermediği veya geçerli seçim üretmediği için otomatik özet oluşturulamadı.",
        "",
        f"**Hata mesajı:** {error_message}",
        f"**Kullanılan model bilgisi:** {model_info}",
        "",
        "## Toplanan Başlıklar (En Fazla 20)",
    ]
    if not items:
        lines.append("Bugün yeni başlık toplanamadı.")
    else:
        for item in items[:20]:
            lines.append(
                f"- [{item['title']}]({item['url']}) ({item['source']} · {item['date']})"
            )

    lines.extend(["", "## Kaynak durumu", *source_status])
    return "\n".join(lines)


def main() -> None:
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    today_tr = now_utc.astimezone(TR_TZ)
    today_str = today_tr.strftime("%d.%m.%Y")

    github_repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    github_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo_owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").strip()
    if not repo_owner and "/" in github_repo:
        repo_owner = github_repo.split("/", 1)[0]

    gemini_api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    primary_model = (os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen").strip()
    fallback_model = (os.environ.get("GEMINI_FALLBACK_MODEL") or "gemini-3.8-flash").strip()

    print("1. İlgi alanları okunuyor...", flush=True)
    interests = read_lines_file("ilgi_alanlari.txt")
    if not interests:
        print("ilgi_alanlari.txt boş veya bulunamadı.", flush=True)
        interests = ["Genel Gündem"]

    source_status: list[str] = []

    print("2. Kaynaklardan veriler toplanıyor...", flush=True)
    raw_items: list[dict[str, str]] = []
    raw_items.extend(fetch_resmi_gazete(today_tr, source_status))
    raw_items.extend(fetch_ogm_rss(now_utc, source_status))
    raw_items.extend(fetch_google_news(interests, now_utc, source_status))
    raw_items.extend(fetch_extra_rss(now_utc, source_status))

    seen_issue_urls = fetch_previous_issue_urls(github_repo, github_token, source_status)

    unique_items: list[dict[str, str]] = []
    seen_batch_urls: set[str] = set()
    for item in raw_items:
        norm_url = item["url"].strip().rstrip(".,;:")
        if not norm_url or norm_url in seen_batch_urls or norm_url in seen_issue_urls:
            continue
        seen_batch_urls.add(norm_url)
        item["url"] = norm_url
        item["description"] = item.get("description", "")[:200]
        unique_items.append(item)

    items = unique_items[:60]
    print(f"Tekilleştirme sonrası toplam {len(items)} madde hazır.", flush=True)

    if not items:
        body = (
            "Bugün ilgi alanlarınızla eşleşen yeni bir kayıt bulunamadı.\n\n"
            "## Kaynak durumu\n" + "\n".join(source_status)
        )
        title = f"Günlük bülten - {today_str}"
        issue_url = create_github_issue(github_repo, github_token, repo_owner, title, body)
        send_gmail(title, body, issue_url)
        print("İşlem tamamlandı.", flush=True)
        return

    if not gemini_api_key:
        err_msg = "GEMINI_API_KEY ortam değişkeni tanımlı değil."
        body = build_fallback_report(err_msg, "Tanımsız", source_status, items)
        title = "Gemini'ye ulaşılamadı"
        issue_url = create_github_issue(github_repo, github_token, repo_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    print("3. Gemini seçim yapıyor...", flush=True)
    catalog_lines = []
    for idx, item in enumerate(items, start=1):
        desc_part = f" | Açıklama: {item['description']}" if item["description"] else ""
        catalog_lines.append(
            f"{idx}. Başlık: {item['title']} | Kaynak: {item['source']} | Tarih: {item['date']}{desc_part}"
        )

    selection_prompt = (
        "Aşağıdaki ilgi alanları ve haber/duyuru listesini incele.\n"
        "Her ilgi alanı için en ilgili EN FAZLA 3 madde seç. Tüm ilgi alanları genelinde "
        "seçilen toplam madde sayısı EN FAZLA 10 olsun.\n"
        "Listede olmayan bir numara kesinlikle uydurma. İlgili madde yoksa o ilgi alanı için boş liste [] ver.\n"
        "Yanıtı YALNIZCA geçerli bir JSON dizisi olarak döndür, başka hiçbir açıklama yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 4]}]\n\n'
        "İlgi alanları:\n"
        + "\n".join(f"- {ilgi}" for ilgi in interests)
        + "\n\nMadde listesi:\n"
        + "\n".join(catalog_lines)
    )

    used_models: list[str] = []
    try:
        selection_raw, model_used_1, errs_1 = call_gemini_with_fallback(
            selection_prompt, gemini_api_key, primary_model, fallback_model
        )
        used_models.append(f"Seçim: {model_used_1}")
        if errs_1:
            used_models.append(f"Seçim ara hataları: {' ; '.join(errs_1)}")
        selection_data = extract_json_array(selection_raw)
    except Exception as exc:
        print(f"Gemini seçim aşamasında başarısız oldu: {exc}", flush=True)
        model_note = ", ".join(used_models) if used_models else f"{primary_model} / {fallback_model}"
        body = build_fallback_report(str(exc), model_note, source_status, items)
        title = "Gemini'ye ulaşılamadı"
        issue_url = create_github_issue(github_repo, github_token, repo_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    # Normalize selection: max 3 per interest, max 10 unique items total
    selected_by_interest: dict[str, list[int]] = {ilgi: [] for ilgi in interests}
    all_selected_indices: list[int] = []
    seen_indices: set[int] = set()

    for entry in selection_data:
        if not isinstance(entry, dict):
            continue
        area = str(entry.get("ilgi_alani") or "").strip()
        matched_area = next(
            (ilgi for ilgi in interests if ilgi.lower() == area.lower()), area
        )
        if matched_area not in selected_by_interest:
            selected_by_interest[matched_area] = []

        raw_nums = entry.get("maddeler") or []
        if not isinstance(raw_nums, list):
            continue

        for num in raw_nums:
            if len(selected_by_interest[matched_area]) >= 3:
                break
            if isinstance(num, int) and 1 <= num <= len(items):
                if num in seen_indices:
                    if num not in selected_by_interest[matched_area]:
                        selected_by_interest[matched_area].append(num)
                elif len(seen_indices) < 10:
                    seen_indices.add(num)
                    all_selected_indices.append(num)
                    selected_by_interest[matched_area].append(num)

    print(f"Gemini toplam {len(all_selected_indices)} benzersiz madde seçti.", flush=True)

    if not all_selected_indices:
        print("Seçilen madde olmadığı için 2. Gemini çağrısı atlanıyor.", flush=True)
        empty_sections = [f"### {ilgi}\nBugün yeni bir şey yok." for ilgi in interests]
        source_status.append(f"- **Gemini Modeli:** {', '.join(used_models)}")
        body = "\n\n".join(empty_sections) + "\n\n## Kaynak durumu\n" + "\n".join(source_status)
        title = f"Günlük bülten - {today_str}"
        issue_url = create_github_issue(github_repo, github_token, repo_owner, title, body)
        send_gmail(title, body, issue_url)
        print("İşlem tamamlandı.", flush=True)
        return

    print("Kota koruması için 5 saniye bekleniyor...", flush=True)
    time.sleep(5)

    print("4. Seçilen maddelerin sayfa içerikleri getiriliyor...", flush=True)
    fetched_texts: dict[int, str] = {}
    for idx in all_selected_indices:
        item = items[idx - 1]
        print(f"İçerik okunuyor ({idx}): {item['title'][:60]}...", flush=True)
        page_text = fetch_article_text(item["url"])
        if page_text:
            fetched_texts[idx] = page_text
        else:
            fetched_texts[idx] = item["description"] or "(Tam metin alınamadı, yalnızca başlık mevcut.)"

    print("5. Gemini bülten özetini yazıyor...", flush=True)
    grouped_blocks: list[str] = []
    for ilgi in interests:
        nums = selected_by_interest.get(ilgi, [])
        if not nums:
            grouped_blocks.append(f"İlgi Alanı: {ilgi}\nSeçilen madde yok.")
            continue
        block_lines = [f"İlgi Alanı: {ilgi}"]
        for num in nums:
            it = items[num - 1]
            block_lines.append(
                f"- Başlık: {it['title']}\n"
                f"  Bağlantı: {it['url']}\n"
                f"  Kaynak: {it['source']}\n"
                f"  Tarih: {it['date']}\n"
                f"  Metin: {fetched_texts.get(num, '')}"
            )
        grouped_blocks.append("\n".join(block_lines))

    summary_prompt = (
        "Aşağıdaki ilgi alanlarına göre gruplanmış maddeleri kullanarak Türkçe bir günlük bülten (Markdown) hazırla.\n\n"
        "KESİN KURALLAR:\n"
        "1. Yalnızca aşağıda verilen metinlere ve bilgilere dayan; kesinlikle dışarıdan bilgi ekleme veya uydurma.\n"
        "2. Verilen başlıkları ve bağlantıları (URL'leri) tek karakter bile değiştirmeden aynen koru.\n"
        "3. Yabancı dildeki haberleri akıcı Türkçeyle özetle.\n"
        "4. Her ilgi alanı için bir üçüncü düzey başlık kullan: `### İlgi Alanı Adı`\n"
        "5. Seçilen madde olmayan ilgi alanının altına yalnızca şunu yaz: `Bugün yeni bir şey yok.`\n"
        "6. Her maddeyi tam olarak şu şablonda yaz:\n"
        "*[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "Altına 2-3 cümlelik Türkçe özet yaz; son cümle mutlaka 'bu neden benim için önemli' sorusuna yanıt versin.\n"
        "7. Bülten dışında giriş veya kapanış cümlesi yazma.\n\n"
        "VERİLER:\n\n"
        + "\n\n---\n\n".join(grouped_blocks)
    )

    try:
        bulletin_md, model_used_2, errs_2 = call_gemini_with_fallback(
            summary_prompt, gemini_api_key, primary_model, fallback_model
        )
        used_models.append(f"Özet: {model_used_2}")
        if errs_2:
            used_models.append(f"Özet ara hataları: {' ; '.join(errs_2)}")
    except Exception as exc:
        print(f"Gemini özet aşamasında başarısız oldu: {exc}", flush=True)
        model_note = ", ".join(used_models) if used_models else f"{primary_model} / {fallback_model}"
        body = build_fallback_report(str(exc), model_note, source_status, items)
        title = "Gemini'ye ulaşılamadı"
        issue_url = create_github_issue(github_repo, github_token, repo_owner, title, body)
        send_gmail(title, body, issue_url)
        return

    source_status.append(f"- **Gemini Modeli:** {', '.join(used_models)}")
    final_body = f"{bulletin_md.strip()}\n\n---\n\n## Kaynak durumu\n" + "\n".join(source_status)
    issue_title = f"Günlük bülten - {today_str}"

    print("6-7. Issue oluşturuluyor ve e-posta gönderiliyor...", flush=True)
    issue_url = create_github_issue(
        github_repo, github_token, repo_owner, issue_title, final_body
    )
    send_gmail(issue_title, final_body, issue_url)
    print("Tüm adımlar başarıyla tamamlandı.", flush=True)


if __name__ == "__main__":
    main()
