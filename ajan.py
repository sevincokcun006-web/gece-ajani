import datetime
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
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class FihristParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self._in_item = False
        self._item_depth = 0
        self._in_link = False
        self._current_href = ""
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "div":
            classes = attr_map.get("class", "").split()
            if not self._in_item and "fihrist-item" in classes:
                self._in_item = True
                self._item_depth = 1
                return
            if self._in_item:
                self._item_depth += 1
        if self._in_item and tag.lower() == "a" and not self._in_link:
            href = attr_map.get("href", "").strip()
            if href:
                self._in_link = True
                self._current_href = href
                self._text_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_item and t == "a" and self._in_link:
            title = re.sub(r"\s+", " ", "".join(self._text_parts)).strip()
            title = re.sub(r"^[–—\-•\s]+", "", title).strip()
            if title and self._current_href:
                self.items.append((title, self._current_href))
            self._in_link = False
            self._current_href = ""
            self._text_parts = []
        if self._in_item and t == "div":
            self._item_depth -= 1
            if self._item_depth <= 0:
                self._in_item = False
                self._item_depth = 0

    def handle_data(self, data: str) -> None:
        if self._in_item and self._in_link:
            self._text_parts.append(data)


class PlainTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        text = " ".join(self._parts)
        return re.sub(r"\s+", " ", html.unescape(text)).strip()


def get_istanbul_now() -> datetime.datetime:
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz)


def read_lines_file(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def http_get_bytes(url: str, timeout: int = 30, retries: int = 2) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"GET başarısız ({url}): {last_err}")


def decode_html_bytes(raw: bytes, url: str) -> str:
    if "/eskiler/" in url:
        try:
            return raw.decode("windows-1254", errors="replace")
        except Exception:
            pass
    for enc in ("utf-8", "windows-1254"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def clean_summary(text: str, limit: int = 200) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def fetch_resmi_gazete(date_str: str, today_tr: str) -> tuple[list[dict], str]:
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_str}"
    try:
        raw = http_get_bytes(url, timeout=30, retries=2)
        text = decode_html_bytes(raw, url)
        parser = FihristParser()
        parser.feed(text)
        items: list[dict] = []
        for title, href in parser.items:
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            items.append(
                {
                    "title": title,
                    "url": full_url,
                    "date": today_tr,
                    "source": "Resmî Gazete",
                    "description": "",
                }
            )
        return items, f"{len(items)} madde"
    except Exception as exc:
        return [], f"Hata: {exc}"


def parse_rss_items(raw: bytes, source_name: str, fallback_date: str, limit: int) -> list[dict]:
    root = ET.fromstring(raw)
    entries: list[dict] = []

    channel_entries = root.findall("./channel/item")
    if not channel_entries:
        channel_entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")

    for elem in channel_entries:
        title = ""
        link = ""
        pub_date = fallback_date
        desc = ""

        title_el = elem.find("title")
        if title_el is None:
            title_el = elem.find("{http://www.w3.org/2005/Atom}title")
        if title_el is not None and title_el.text:
            title = re.sub(r"\s+", " ", html.unescape(title_el.text)).strip()

        link_el = elem.find("link")
        if link_el is not None and link_el.text:
            link = link_el.text.strip()
        else:
            atom_link = elem.find("{http://www.w3.org/2005/Atom}link")
            if atom_link is not None:
                link = (atom_link.attrib.get("href") or "").strip()

        for tag_name in ("pubDate", "dc:date", "{http://www.w3.org/2005/Atom}updated"):
            d_el = elem.find(tag_name)
            if d_el is not None and d_el.text and d_el.text.strip():
                pub_date = d_el.text.strip()[:25]
                break

        for tag_name in ("description", "{http://www.w3.org/2005/Atom}summary"):
            s_el = elem.find(tag_name)
            if s_el is not None and s_el.text:
                desc = clean_summary(s_el.text, 200)
                break

        if title and link:
            entries.append(
                {
                    "title": title,
                    "url": link,
                    "date": pub_date,
                    "source": source_name,
                    "description": desc,
                }
            )
        if len(entries) >= limit:
            break
    return entries


def fetch_ogm_rss(today_tr: str) -> tuple[list[dict], str]:
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = http_get_bytes(url, timeout=30, retries=2)
        items = parse_rss_items(raw, "OGM Duyurular", today_tr, 15)
        return items, f"{len(items)} madde"
    except Exception as exc:
        return [], f"Hata: {exc}"


def fetch_google_news(interests: list[str], today_tr: str) -> tuple[list[dict], str]:
    items: list[dict] = []
    errors: list[str] = []
    for interest in interests:
        query = urllib.parse.quote_plus(interest)
        url = f"https://news.google.com/rss/search?q={query}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        try:
            raw = http_get_bytes(url, timeout=30, retries=2)
            found = parse_rss_items(raw, f"Google Haberler ({interest})", today_tr, 5)
            items.extend(found)
        except Exception as exc:
            errors.append(f"{interest}: {exc}")
    status = f"{len(items)} madde"
    if errors:
        status += f" (kısmi hata: {'; '.join(errors)})"
    return items, status


def fetch_extra_rss(sources: list[str], today_tr: str) -> tuple[list[dict], dict[str, str]]:
    items: list[dict] = []
    statuses: dict[str, str] = {}
    for src in sources:
        try:
            raw = http_get_bytes(src, timeout=30, retries=2)
            found = parse_rss_items(raw, src, today_tr, 10)
            items.extend(found)
            statuses[src] = f"{len(found)} madde"
        except Exception as exc:
            statuses[src] = f"Hata: {exc}"
    return items, statuses


def fetch_previous_issue_urls(repo: str, token: str) -> set[str]:
    urls: set[str] = set()
    if not repo or not token:
        return urls
    api_url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    try:
        req = urllib.request.Request(
            api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in data:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                urls.add(match.rstrip(".,;"))
    except Exception as exc:
        print(f"Önceki issue bağlantıları okunamadı: {exc}", flush=True)
    return urls


def call_gemini_single_model(model: str, api_key: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                    "User-Agent": USER_AGENT,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
            candidates = body.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates döndü")
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            if not text:
                raise RuntimeError("Boş metin döndü")
            return text
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(20)
    raise RuntimeError(f"{model} hatası: {last_err}")


def call_gemini(prompt: str, primary_model: str, fallback_model: str, api_key: str) -> tuple[str, str, str]:
    if not api_key:
        return "", primary_model, "GEMINI_API_KEY tanımlı değil"
    try:
        text = call_gemini_single_model(primary_model, api_key, prompt)
        return text, primary_model, ""
    except Exception as primary_err:
        print(f"Birincil model başarısız ({primary_model}), yedek deneniyor...", flush=True)
        try:
            text = call_gemini_single_model(fallback_model, api_key, prompt)
            return text, fallback_model, f"Birincil hata: {primary_err}"
        except Exception as fallback_err:
            return "", fallback_model, f"Birincil: {primary_err} | Yedek: {fallback_err}"


def extract_json_array(text: str) -> list[dict] | None:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    snippet = text[start : end + 1]
    try:
        parsed = json.loads(snippet)
        if isinstance(parsed, list):
            return parsed
    except Exception:
        return None
    return None


def fetch_page_excerpt(url: str, fallback_title: str, fallback_desc: str) -> str:
    try:
        raw = http_get_bytes(url, timeout=30, retries=2)
        html_text = decode_html_bytes(raw, url)
        parser = PlainTextParser()
        parser.feed(html_text)
        plain = parser.get_text()
        if plain:
            return plain[:1500]
    except Exception:
        pass
    return f"{fallback_title}. {fallback_desc}".strip()


def send_email(subject: str, plain_body: str, html_body: str) -> str:
    addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    app_pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not addr or not app_pw:
        return "Atlandı (Gmail kimlik bilgileri eksik)"
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = addr
        msg["To"] = addr
        msg.attach(MIMEText(plain_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        context = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
            server.login(addr, app_pw)
            server.sendmail(addr, [addr], msg.as_string())
        return "Gönderildi"
    except Exception as exc:
        print(f"E-posta gönderilemedi: {exc}", flush=True)
        return f"Hata: {exc}"


def markdown_to_simple_html(md_text: str, issue_url: str) -> str:
    lines = md_text.splitlines()
    out: list[str] = ["<html><body>"]
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("### "):
            out.append(f"<h3>{html.escape(s[4:])}</h3>")
        elif s.startswith("## "):
            out.append(f"<h2>{html.escape(s[3:])}</h2>")
        else:
            escaped = html.escape(s)
            escaped = re.sub(
                r"\[([^\]]+)\]\((https?://[^\s\)]+)\)",
                r'<a href="\2">\1</a>',
                escaped,
            )
            escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
            out.append(f"<p>{escaped}</p>")
    if issue_url:
        out.append(f'<p><a href="{html.escape(issue_url)}">GitHub Issue Bağlantısı</a></p>')
    out.append("</body></html>")
    return "\n".join(out)


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    payload: dict = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return data.get("html_url", "")


def main() -> None:
    now_tr = get_istanbul_now()
    iso_date = now_tr.strftime("%Y-%m-%d")
    dot_date = now_tr.strftime("%d.%m.%Y")

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

    print("İlgi alanları okunuyor...", flush=True)
    interests = read_lines_file("ilgi_alanlari.txt")
    extra_sources = read_lines_file("kaynaklar.txt")

    source_statuses: list[str] = []
    raw_items: list[dict] = []

    print("Resmî Gazete okunuyor...", flush=True)
    rg_items, rg_status = fetch_resmi_gazete(iso_date, dot_date)
    print(f"Resmî Gazete: {rg_status}", flush=True)
    source_statuses.append(f"- Resmî Gazete: {rg_status}")
    raw_items.extend(rg_items)

    print("OGM RSS okunuyor...", flush=True)
    ogm_items, ogm_status = fetch_ogm_rss(dot_date)
    print(f"OGM RSS: {ogm_status}", flush=True)
    source_statuses.append(f"- OGM Duyurular: {ogm_status}")
    raw_items.extend(ogm_items)

    print("Google Haberler RSS okunuyor...", flush=True)
    gn_items, gn_status = fetch_google_news(interests, dot_date)
    print(f"Google Haberler: {gn_status}", flush=True)
    source_statuses.append(f"- Google Haberler: {gn_status}")
    raw_items.extend(gn_items)

    if extra_sources:
        print("Ek RSS kaynakları okunuyor...", flush=True)
        extra_items, extra_status_map = fetch_extra_rss(extra_sources, dot_date)
        raw_items.extend(extra_items)
        for src, st in extra_status_map.items():
            print(f"Ek RSS ({src}): {st}", flush=True)
            source_statuses.append(f"- {src}: {st}")
    else:
        source_statuses.append("- Ek RSS kaynakları: Yok/boş (atlandı)")

    print("Önceki issue bağlantıları kontrol ediliyor...", flush=True)
    seen_urls = fetch_previous_issue_urls(repo, token)

    unique_items: list[dict] = []
    batch_urls: set[str] = set()
    for item in raw_items:
        u = item["url"]
        if u in batch_urls or u in seen_urls:
            continue
        batch_urls.add(u)
        unique_items.append(item)
        if len(unique_items) >= 60:
            break

    print(f"{len(unique_items)} madde alındı", flush=True)

    status_block = "\n## Kaynak durumu\n" + "\n".join(source_statuses)
    issue_title = f"Günlük bülten - {dot_date}"

    if not unique_items:
        body = "Bugün listelenecek yeni madde bulunamadı." + status_block
        issue_url = create_github_issue(repo, token, owner, issue_title, body)
        print(f"Issue açıldı: {issue_url}", flush=True)
        return

    numbered_catalog = [
        {
            "numara": idx + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["description"],
        }
        for idx, it in enumerate(unique_items)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre maddeleri seç.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç; toplamda en fazla 10 madde seç.\n"
        "Listede olmayan numara UYDURMA.\n"
        "Yalnızca şu JSON dizisini döndür:\n"
        '[{"ilgi_alani": "...", "maddeler": [numara, numara]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(numbered_catalog, ensure_ascii=False)}"
    )

    print("Gemini seçim yapıyor...", flush=True)
    sel_text, sel_model, sel_err = call_gemini(selection_prompt, primary_model, fallback_model, api_key)
    parsed_selection = extract_json_array(sel_text) if sel_text else None

    if not parsed_selection:
        fallback_list = "\n".join(
            f"- {it['title']} ({it['source']}, {it['date']})" for it in unique_items[:20]
        )
        err_msg = sel_err or "JSON ayrıştırılamadı"
        body = (
            f"Model: `{sel_model}`\n"
            f"Hata: {err_msg}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{fallback_list}"
            f"{status_block}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        print(f"Hata issue'su açıldı: {issue_url}", flush=True)
        return

    print("Seçim sonrası 5 saniye bekleniyor...", flush=True)
    time.sleep(5)

    selected_by_interest: list[tuple[str, list[dict]]] = []
    chosen_indices: list[int] = []
    chosen_set: set[int] = set()

    for entry in parsed_selection:
        if not isinstance(entry, dict):
            continue
        interest_name = str(entry.get("ilgi_alani") or "").strip()
        nums = entry.get("maddeler") or []
        bucket: list[dict] = []
        for raw_num in nums:
            try:
                idx = int(raw_num) - 1
            except Exception:
                continue
            if 0 <= idx < len(unique_items) and len(chosen_set) < 10:
                item = unique_items[idx]
                bucket.append(item)
                if idx not in chosen_set:
                    chosen_set.add(idx)
                    chosen_indices.append(idx)
                if len(bucket) >= 3:
                    break
        if interest_name:
            selected_by_interest.append((interest_name, bucket))

    if not chosen_indices:
        body = "Bugün seçilecek uygun madde bulunamadı." + status_block
        issue_url = create_github_issue(repo, token, owner, issue_title, body)
        print(f"Issue açıldı: {issue_url}", flush=True)
        return

    print(f"{len(chosen_indices)} madde için içerik getiriliyor...", flush=True)
    excerpts: dict[int, str] = {}
    for idx in chosen_indices:
        it = unique_items[idx]
        excerpts[idx] = fetch_page_excerpt(it["url"], it["title"], it["description"])

    summary_payload = []
    for interest_name, bucket in selected_by_interest:
        m_list = []
        for it in bucket:
            idx = unique_items.index(it)
            m_list.append(
                {
                    "baslik": it["title"],
                    "baglanti": it["url"],
                    "kaynak": it["source"],
                    "tarih": it["date"],
                    "metin": excerpts.get(idx, it["description"]),
                }
            )
        summary_payload.append({"ilgi_alani": interest_name, "maddeler": m_list})

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe günlük bülten (Markdown) yaz. Bilgi uydurma.\n"
        "Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim:\n"
        "- Her ilgi alanı bir ara başlık (### ...).\n"
        "- Her madde: *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        '- İçeriği olmayan ilgi alanı için "Bugün yeni bir şey yok." yaz.\n\n'
        f"Veri:\n{json.dumps(summary_payload, ensure_ascii=False)}"
    )

    print("Gemini özet hazırlıyor...", flush=True)
    sum_text, sum_model, sum_err = call_gemini(summary_prompt, primary_model, fallback_model, api_key)

    if not sum_text:
        fallback_list = "\n".join(
            f"- {it['title']} ({it['source']}, {it['date']})" for it in unique_items[:20]
        )
        body = (
            f"Model: `{sum_model}`\n"
            f"Hata: {sum_err or 'Özet üretilemedi'}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{fallback_list}"
            f"{status_block}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        print(f"Hata issue'su açıldı: {issue_url}", flush=True)
        return

    model_note = f"\n\nModel: `{sum_model}`" + (f" ({sum_err})" if sum_err else "")
    final_body = sum_text.strip() + model_note + status_block

    print("GitHub issue açılıyor...", flush=True)
    issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
    print(f"Issue açıldı: {issue_url}", flush=True)

    print("E-posta kontrol ediliyor...", flush=True)
    plain_mail = f"{final_body}\n\nIssue: {issue_url}"
    html_mail = markdown_to_simple_html(sum_text.strip() + status_block, issue_url)
    mail_status = send_email(issue_title, plain_mail, html_mail)
    print(f"E-posta durumu: {mail_status}", flush=True)


if __name__ == "__main__":
    main()
