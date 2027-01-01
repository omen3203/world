"""Берёт новости с мировых сайтов (RSS), переводит на русский и публикует с фото. Плюс песни из открытых Telegram-каналов.
Команды: check (показать, ничего не публикуя), pick (выбрать пост), send (опубликовать), id (узнать номер чата)."""
import email.utils, urllib.parse
import datetime as dt, html, json, os, random, re, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
P = lambda n: os.path.join(HERE, n)
A, B = "\x01", "\x02"  # границы ссылки, ведущей в Telegram
ALIEN = "\x03"  # метка: ссылка ведёт не на сам канал, а на чужой канал, бота или сайт


def load(name, default=None):
    if not os.path.exists(P(name)):
        return default
    with open(P(name), encoding="utf-8") as f:
        return json.load(f)


def save(name, data):
    with open(P(name) + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(P(name) + ".tmp", P(name))


# ---------- чтение канала ----------
class TextOf(HTMLParser):
    """Текст первого блока js-message_text."""
    def __init__(self, ch):
        super().__init__()
        self.own = re.compile(r"(https?://)?(t|telegram)\.me/(s/)?" + re.escape(ch) + r"(/|\?|$)", re.I)
        self.out, self.depth, self.done, self.tg = [], 0, False, []

    def handle_starttag(self, tag, at):
        at = dict(at)
        if self.done:
            return
        if not self.depth:
            if tag == "div" and "js-message_text" in (at.get("class") or "").split():
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
        elif tag == "br":
            self.out.append("\n")
        elif tag == "a":
            h = at.get("href") or ""
            t = bool(re.match(r"(https?://)?(t\.me|telegram\.me)/|tg://", h))
            self.tg.append(t)
            if h and not h.startswith("?") and not self.own.match(h):
                self.out.append(ALIEN)
            if t:
                self.out.append(A)

    def handle_endtag(self, tag):
        if not self.depth or self.done:
            return
        if tag == "a" and self.tg and self.tg.pop():
            self.out.append(B)
        if tag == "div":
            self.depth -= 1
            self.done = not self.depth

    def handle_data(self, d):
        if self.depth and not self.done:
            self.out.append(d)


key = lambda x: " ".join(re.findall(r"\w+", x.lower()))


def parse(page):
    posts = []
    title = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    title = html.unescape(title.group(1)) if title else ""
    for b in re.split(r'<div class="tgme_widget_message_wrap', page)[1:]:
        m = re.search(r'data-post="([^"/]+)/(\d+)"', b)
        when = re.search(r'<time datetime="([^"]+)"', b)
        if not m or not when or "service_message" in b.split(">", 3)[2]:
            continue
        t = TextOf(m.group(1))
        t.feed(b)
        posts.append({
            "id": int(m.group(2)), "title": title, "raw": "".join(t.out).strip(),
            "time": when.group(1), "button": "inline_button" in b,
            "photos": [html.unescape(u) for u in re.findall(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'\)", b)],
            "video": bool(re.search(r"<video|message_video_player|message_roundvideo", b)),
            "videos": list(dict.fromkeys(html.unescape(u) for u in re.findall(r'<video[^>]*\ssrc="([^"]+)"', b))),
            "audio": bool(re.search(r"document_icon[^\"]*audio", b)),
            "other": bool(re.search(r"message_poll|sticker_wrap|document_wrap|message_location", b)),
        })
    # строки, которые канал ставит почти в каждый пост, — это его подпись или реклама
    seen = {}
    for p in posts:
        for k in {key(x) for x in p["raw"].split("\n")}:
            seen[k] = seen.get(k, 0) + 1
    footer = {k for k, n in seen.items() if k and n >= 3}
    for p in posts:
        p["raw"] = "\n".join(x for x in p["raw"].split("\n") if key(x) not in footer).strip()
        p["ad"] = ALIEN in p["raw"] or p["button"]
        p["raw"] = p["raw"].replace(ALIEN, "")
    return sorted(posts, key=lambda p: p["id"])


def fetch(ch):
    r = urllib.request.Request(f"https://t.me/s/{ch}", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(r, timeout=30) as f:
        return parse(f.read().decode("utf-8", "replace"))


def posted(ch, i):
    """Когда вышел пост с таким номером в открытом канале. None, если такого поста нет."""
    r = urllib.request.Request(f"https://t.me/{ch}/{i}?embed=1&mode=tme", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(r, timeout=30) as f:
        s = f.read().decode("utf-8", "replace")
    t = re.findall(r'datetime="([^"]+)"', s)
    return t[-1] if t and "tgme_widget_message_error" not in s else None


def songs(ch, start, st, hours, now):
    """Одна самая свежая песня, которой ещё не было. Старое не берём никогда."""
    last = max(st["last"].get(ch, start), start)
    wait = st.setdefault("wait", {}).get(ch, [])  # новые, но ещё не опубликованные: [номер, время]
    with ThreadPoolExecutor(10) as pool:
        for a in range(last + 1, last + 151, 25):  # проверяем по 25 номеров сразу
            block = range(a, a + 25)
            hit = [[i, t] for i, t in zip(block, pool.map(lambda i: posted(ch, i), block)) if t]
            if not hit:
                break
            wait += hit
            last = hit[-1][0]
    st["last"][ch] = last
    st.get("used", {}).pop(ch, None)
    wait = [w for w in wait if now - dt.datetime.fromisoformat(w[1]) <= dt.timedelta(hours=hours)]
    out = [wait.pop()[0]] if wait else []
    st["wait"][ch] = wait
    return out


# ---------- сайты (RSS) и перевод ----------
def get(u, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout) as f:
        return f.read().decode("utf-8", "replace")


def untag(x):
    x = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", x or "", flags=re.S)
    x = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(x)))
    return re.sub(r"\s+", " ", x).strip()


def feed(u):
    out = []
    for it in re.findall(r"<item[\s>].*?</item>", get(u), re.S):
        g = lambda t: (re.search(rf"<{t}[^>]*>(.*?)</{t}>", it, re.S) or [None, ""])[1]
        img = re.search(r'<(?:media:content|media:thumbnail|enclosure)[^>]*url="([^"]+)"', it)
        try:
            when = email.utils.parsedate_to_datetime(untag(g("pubDate")))
        except Exception:
            continue
        out.append({"link": untag(g("link")) or untag(g("guid")), "title": untag(g("title")), "desc": untag(g("description")),
                    "img": html.unescape(img.group(1)) if img else "", "time": when})
    return out


def og_image(link):
    try:
        m = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', get(link, 20)) or re.search(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', get(link, 20))
        return html.unescape(m.group(1)) if m else ""
    except Exception:
        return ""


def translate(text, to="ru"):
    parts, out = re.split(r"(?<=[.!?])\s+", text), []
    chunk = ""
    for p in parts + [None]:
        if p is None or len(chunk) + len(p) > 1500:
            if chunk:
                r = json.loads(get("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=" + to + "&dt=t&q=" + urllib.parse.quote(chunk), 30))
                out.append("".join(x[0] for x in r[0] if x[0]))
            chunk = ""
        if p:
            chunk += (" " if chunk else "") + p
    return " ".join(out).strip()


def world_news(st, cfg, now):
    """Одна свежая новость с сайтов, по очереди с разных сайтов."""
    sites = cfg.get("сайты") or {}
    names = list(sites)
    seen = st.setdefault("ссылки", [])
    start = st.get("сайт_по_очереди", 0)
    for k in range(len(names)):
        name = names[(start + k) % len(names)]
        try:
            items = feed(sites[name])
        except Exception as e:
            print(f"{name}: не открылся ({type(e).__name__})")
            continue
        for it in sorted(items, key=lambda x: x["time"], reverse=True):
            if it["link"] in seen or now - it["time"] > dt.timedelta(hours=cfg["новости_не_старше_часов"]):
                continue
            if any(low(w) in low(it["title"] + " " + it["desc"]) for w in cfg["пропускать_посты_со_словами"]):
                continue
            img = it["img"] or og_image(it["link"])
            if not img:
                continue
            desc = cut(re.sub(r"\s*(\[…\]|\[\.\.\.\]|…|\.\.\.)\s*$", "", it["desc"]), 600) if it["desc"] != it["title"] else ""
            if desc and not desc.endswith((".", "!", "?", "\"", "»")):  # не обрываем на полуслове
                k = max(desc.rfind(". "), desc.rfind("! "), desc.rfind("? "))
                desc = desc[: k + 1] if k > 0 else ""
            try:
                title, body = translate(it["title"]), translate(desc) if desc else ""
            except Exception as e:
                print("перевод не удался:", type(e).__name__)
                return None
            st["ссылки"] = (seen + [it["link"]])[-500:]
            st["сайт_по_очереди"] = (start + k + 1) % len(names)
            return {"channel": name, "kind": "новости", "text": ("📰 " + title + ("\n\n" + body if body else "")).strip(),
                    "id": it["link"], "photos": [img], "videos": [], "audio": False}
        print(f"{name}: свежего нет")
    return None


# ---------- чистка ----------
TAG = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/\S+|(?<![\w.])@\w{4,}", re.I)
SITE = re.compile(r"https?://\S+|\bwww\.\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|info|ua|ru|news|media|tv|io|me)\b(?:/\S*)?", re.I)
HASH = re.compile(r"(?<!\w)#\w+")
SOCIAL = re.compile(r"\b(?:google|youtube|threads|facebook|instagram|tiktok|viber|whatsapp|twitter|telegram|x)\b", re.I)
low = lambda s: s.lower().replace("ё", "е")


def clean(raw, title, cfg):
    cutlines = [low(x) for x in cfg["вырезать_строки_со_словами"]]
    names = [n for n in {title, title.split("|")[0].strip(), title.split("/")[0].strip(), re.split(r"\s[-–—:]\s|[.:,]", title)[0].strip()} if len(n) >= 4]
    lines = raw.replace("\xa0", " ").split("\n")
    out = []
    for i, ln in enumerate(lines):
        plain = ln.replace(A, "").replace(B, "").strip()
        tagged = A in ln or TAG.search(ln)
        if len(plain) <= 90 and any(w in low(plain) for w in cutlines):
            continue
        if len(plain) <= 120 and len(SOCIAL.findall(plain)) >= 2:  # «Google | X | YouTube»
            continue
        if tagged:
            rest = TAG.sub("", re.sub(f"{A}[^{B}]*{B}", "", ln))
            # строка состоит в основном из ссылок на каналы
            if len(re.findall(r"\w", rest)) < 12 and (i > 0 or len(lines) == 1):
                continue
            ln = re.sub(f"{A}([^{B}]*){B}", lambda m: "" if any(low(n) in low(m.group(1)) for n in names) else m.group(1), ln)
        ln = TAG.sub("", ln.replace(A, "").replace(B, ""))
        ln = HASH.sub("", ln)
        if SITE.search(ln):  # ссылки на сайты тоже выдают источник
            ln = SITE.sub("", ln)
            if len(re.findall(r"\w", ln)) < 25 and i > 0:
                continue
        for n in names + cfg["вырезать_фразы"]:
            ln = re.sub(r"(?<!\w)" + re.escape(n) + r"(?!\w)", "", ln, flags=re.I)
        ln = re.sub(r"[ \t]{2,}", " ", ln).strip(" \t|•·—–-" if tagged else " \t")
        if plain and not re.search(r"\w", ln) and (tagged or HASH.search(plain)):
            continue
        out.append(ln)
    s = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    while s and not re.search(r"\w", s.split("\n")[-1]):  # хвост из одних значков
        s = "\n".join(s.split("\n")[:-1]).strip()
    return s


def cut(s, n):
    if len(s.encode("utf-16-le")) // 2 <= n:
        return s
    s = s[: n - 60]
    k = max(s.rfind(". "), s.rfind("\n"), s.rfind("! "), s.rfind("? "))
    return (s[: k + 1] if k > n // 3 else s).strip()


words = lambda s: set(re.findall(r"\w{4,}", low(s)))


def same(a, b):
    a, b = words(a), set(b)
    return len(a) > 4 and len(b) > 4 and len(a & b) / min(len(a), len(b)) > 0.6


def suitable(p, kind, st, cfg, now):
    text = clean(p["raw"], p["title"], cfg)
    if p["ad"]:
        return None, "реклама"
    if any(low(w) in low(p["raw"]) for w in cfg["пропускать_посты_со_словами"]):
        return None, "реклама"
    if p["video"] and not p["videos"]:
        return None, "видео слишком большое"
    if p["other"] or p["audio"]:
        return None, "не новость"
    if now - dt.datetime.fromisoformat(p["time"]) > dt.timedelta(hours=cfg["новости_не_старше_часов"]):
        return None, "старая"
    if len(text) < (10 if p["videos"] or p["photos"] else 40):
        return None, "мало текста"
    if any(same(text, o) for o in st["recent"]):
        return None, "уже было"
    return text, ""


# ---------- выбор поста ----------
def pick(force=False):
    cfg, now = load("config.json"), dt.datetime.now(dt.timezone.utc)
    here = now.astimezone(ZoneInfo(cfg["часовой_пояс"]))
    st = load("state.json") or {"last": {}, "recent": [], "day": "", "count": 0}
    if os.path.exists(P("pending.json")):
        os.remove(P("pending.json"))
    if st["day"] != str(here.date()):
        st["day"], st["count"], st["digest"] = str(here.date()), 0, []
    a, b = cfg["тихие_часы"] or (0, 0)
    quiet = a <= here.hour < b if a <= b else here.hour >= a or here.hour < b
    stop = "тихие часы" if quiet and not force else "дневной лимит" if st["count"] >= cfg["максимум_постов_в_день"] else ""

    queue = []
    turn = st.get("сейчас", "новости") if cfg.get("по_очереди") else "всё"  # новость, потом песня, потом новость...
    m = cfg.get("доброе_утро") or {}
    if m.get("включено") and st.get("утро") != str(here.date()) and m["с_часа"] <= here.hour < m["до_часа"]:
        n = here.timetuple().tm_yday
        days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
        text = (f"☀️ Доброе утро!\nСегодня {days[here.weekday()]}, {here.day} {months[here.month - 1]}.\n\n"
                + m["пожелания"][n % len(m["пожелания"])])
        queue.append({"kind": "утро", "text": text})
        st["утро"] = str(here.date())
    for kind in ("новости",):
        for ch in [c.strip().lstrip("@").split("/")[-1].lower() for c in cfg.get(kind, [])]:
            first = ch not in st["last"]
            try:
                posts = fetch(ch)
            except Exception as e:
                print(f"{ch}: не открылся ({type(e).__name__})")
                continue
            if not posts:
                print(f"{ch}: постов не видно, канал закрытый или адрес неверный")
                continue
            if first:  # старое не публикуем
                st["last"][ch] = posts[-1]["id"]
                print(f"{ch}: запомнил, жду новых постов")
                if not force:
                    continue
            if stop or st["count"] >= cfg["максимум_постов_в_день"]:
                continue
            new = posts if first else [p for p in posts if p["id"] > st["last"][ch]]
            for p in reversed(new):  # самый свежий подходящий, один с канала
                text, why = suitable(p, kind, st, cfg, now)
                if text is None:
                    continue
                queue.append({"channel": ch, "kind": kind, "text": text, **{x: p[x] for x in ("id", "photos", "videos", "audio")}})
                st["last"][ch] = max(st["last"][ch], p["id"])
                st["count"] += 1
                if kind == "новости":
                    st["recent"] = (st["recent"] + [sorted(words(text))[:80]])[-100:]
                    st["digest"] = (st.get("digest", []) + [text.strip().split("\n", 1)[0][:120]])[-30:]
                break
    for _ in range(cfg.get("новостей_с_сайтов_за_раз", 0) if turn != "музыка" else 0):
        if stop or st["count"] >= cfg["максимум_постов_в_день"]:
            break
        w = world_news(st, cfg, now)
        if not w:
            break
        queue.append(w)
        st["count"] += 1
    tracks = []
    for ch, start in (cfg["музыка"].items() if turn != "новости" else []):
        if tracks or stop or st["count"] >= cfg["максимум_постов_в_день"]:
            break
        try:
            ids_ = songs(ch, start, st, cfg.get("музыка_не_старше_часов", 24), now)
        except Exception as e:
            print(f"{ch}: не открылся ({type(e).__name__})")
            continue
        if ids_:
            tracks.append({"channel": ch, "kind": "музыка", "ids": ids_})
            st["count"] += 1
    # чередуем: новость, песня, новость, песня...
    if turn != "всё" and not stop:
        st["сейчас"] = "музыка" if turn == "новости" else "новости"
    mixed = [q for q in queue if q["kind"] == "утро"]
    queue = [q for q in queue if q["kind"] != "утро"]
    while queue or tracks:
        mixed += queue[:1] + tracks[:1]
        queue, tracks = queue[1:], tracks[1:]
    queue = mixed
    save("state.json", st)
    if queue:
        save("pending.json", queue)
        print("Выбрано:", ", ".join(f"{p.get('channel', 'утро')}/{p.get('id', '')}" for p in queue))
    else:
        print("Публиковать нечего" + (f": {stop}" if stop else ""))


# ---------- отправка ----------
class Refused(Exception):
    pass


def api(method, files=None, **kw):
    if files:  # отправка файлов
        mark = "----" + os.urandom(12).hex()
        body = b""
        for k, v in kw.items():
            body += f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, (name, data) in files.items():
            body += f'--{mark}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode() + data + b"\r\n"
        body, kind = body + f"--{mark}--\r\n".encode(), f"multipart/form-data; boundary={mark}"
    else:
        body, kind = json.dumps(kw).encode(), "application/json"
    r = urllib.request.Request(f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/{method}", body, {"Content-Type": kind})
    try:
        with urllib.request.urlopen(r, timeout=180) as f:
            return json.load(f)["result"]
    except urllib.error.HTTPError as e:  # Telegram точно отказал, поста в чате нет
        try:
            d = json.load(e).get("description", "")
        except Exception:
            d = ""
        raise Refused(f"{e.code} {d}") from None


def download(u):
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=120) as f:
            data = f.read(49_000_000)
    except Exception as e:
        raise Refused(f"файл не скачался ({type(e).__name__})") from None
    if len(data) >= 49_000_000:
        raise Refused("файл больше 49 МБ")
    return data


def upload(method, items, chat, cap, pm=None, kb=None):
    files = {f"f{i}": (f"{i}.{'mp4' if k == 'video' else 'jpg'}",
                       watermark_video(download(u)) if k == "video" else watermark(download(u)))
             for i, (k, u) in enumerate(items)}
    if method == "sendMediaGroup":  # у альбома кнопок не бывает
        first = {"caption": cap, **({"parse_mode": pm} if pm else {})}
        media = [{"type": k, "media": f"attach://f{i}", **(first if not i else {})} for i, (k, u) in enumerate(items)]
        return api(method, files, chat_id=chat, media=json.dumps(media, ensure_ascii=False))
    extra = {}
    if pm:
        extra["parse_mode"] = pm
    if kb:
        extra["reply_markup"] = json.dumps(kb, ensure_ascii=False)
    return api(method, {items[0][0]: files["f0"]}, chat_id=chat, caption=cap, **extra)


def footer():
    c = str(load("config.json")["куда_публиковать"]).strip()
    if c.startswith("@"):
        return '\n\n<a href="https://t.me/%s">Mirror Talk News</a>' % c[1:]
    return "\n\nMirror Talk News"


def tagged(text, limit):
    body = cut(text or "", limit - 20)
    return html.escape(body, quote=False) + footer()


def markup():
    """Кнопки «Подписаться» и «Поделиться» под постом (только для публичного @-канала)."""
    c = str(load("config.json")["куда_публиковать"]).strip()
    if not c.startswith("@"):
        return None
    name = c[1:]
    return {"inline_keyboard": [[
        {"text": "📣 Подписаться", "url": "https://t.me/%s" % name},
        {"text": "🔗 Поделиться", "url": "https://t.me/share/url?url=https://t.me/%s" % name},
    ]]}


def watermark(data):
    """Впечатывает круглый логотип канала в правый нижний угол фото. Если не вышло — отдаёт фото как было."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        mk = Image.open(P("mark.png")).convert("RGBA")
        w = max(40, int(im.width * 0.16))
        mk = mk.resize((w, w))
        mk.putalpha(mk.split()[3].point(lambda p: int(p * 0.82)))
        m = int(im.width * 0.015)
        im.paste(mk, (im.width - w - m, im.height - w - m), mk)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception as e:
        print("водяной знак не наложился:", type(e).__name__)
        return data


def watermark_video(data):
    """Накладывает логотип на видео через ffmpeg. Очень большие ролики не трогаем, чтобы не тормозить."""
    if len(data) > 25_000_000:
        return data
    import subprocess, tempfile
    inp = out = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            f.write(data)
            inp = f.name
        out = inp + ".wm.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-i", inp, "-i", P("mark.png"),
             "-filter_complex",
             "[1][0]scale2ref=w=main_w*0.16:h=main_w*0.16[wm][vid];[vid][wm]overlay=W-w-W*0.03:H-h-H*0.03",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-c:a", "copy", "-movflags", "+faststart", out],
            check=True, capture_output=True, timeout=300)
        with open(out, "rb") as f:
            return f.read()
    except Exception as e:
        print("знак на видео не встал:", type(e).__name__)
        return data
    finally:
        for p in (inp, out):
            try:
                if p:
                    os.remove(p)
            except Exception:
                pass


def logo_card(chat, cap, kb):
    """Шлёт логотип канала картинкой с подписью — для постов без фото и для «Доброе утро»."""
    extra = {"parse_mode": "HTML"}
    if kb:
        extra["reply_markup"] = json.dumps(kb, ensure_ascii=False)
    with open(P("logo.jpg"), "rb") as f:
        return api("sendPhoto", {"photo": ("logo.jpg", f.read())}, chat_id=chat, caption=cap, **extra)


def send():
    queue = load("pending.json")
    if not queue:
        return
    os.remove(P("pending.json"))
    ok = 0
    for i, p in enumerate(queue):
        if i:
            time.sleep(1.5)
        ok += send_one(p)
    if not ok:
        sys.exit("Ничего не опубликовано, см. причину выше")


def send_song(p):
    """Telegram сам берёт песню по ссылке на пост. Если в посте не песня, пробуем следующий."""
    chat = (os.environ.get("CHAT_ID") or str(load("config.json")["куда_публиковать"])).strip()
    for i in p["ids"]:
        try:
            m = api("sendAudio", chat_id=chat, audio=f"https://t.me/{p['channel']}/{i}")
        except Refused as e:
            print(f"{p['channel']}/{i}: не песня ({e})")
            continue
        except Exception as e:
            print("Связь прервалась, не повторяю:", type(e).__name__)
            return 0
        a = m.get("audio") or {}
        label = " ".join(str(a.get(k) or "") for k in ("title", "performer", "file_name"))
        if not a or TAG.search(label) or p["channel"] in low(label):  # имя канала внутри файла
            print(f"{p['channel']}/{i}: видно источник, убираю")
            api("deleteMessage", chat_id=chat, message_id=m["message_id"])
            continue
        print("Опубликована песня:", a.get("performer"), "-", a.get("title"))
        return 1
    return 0


def send_one(p):
    if p["kind"] == "утро":
        chat = (os.environ.get("CHAT_ID") or str(load("config.json")["куда_публиковать"])).strip()
        try:
            logo_card(chat, tagged(p["text"], 1024), markup())
        except Refused as e:
            print("Фото не ушло:", e)
            try:
                api("sendMessage", chat_id=chat, text=tagged(p["text"], 4096), parse_mode="HTML", reply_markup=markup())
            except Exception as e:
                print("Доброе утро не ушло:", e)
                return 0
        except Exception as e:
            print("Связь прервалась, не повторяю:", type(e).__name__)
            return 0
        print("Опубликовано: доброе утро")
        return 1
    if p["kind"] == "музыка":
        return send_song(p)
    chat, text = (os.environ.get("CHAT_ID") or str(load("config.json")["куда_публиковать"])).strip(), p["text"]
    kb = markup()
    say = lambda: api("sendMessage", chat_id=chat, text=tagged(text, 4096), parse_mode="HTML", link_preview_options={"is_disabled": True}, reply_markup=kb)
    cap = tagged(text, 1024)
    ways = []
    items = [("video", u) for u in p["videos"]] + [("photo", u) for u in p["photos"]]
    if len(items) > 1:
        ways.append(lambda: upload("sendMediaGroup", items[:10], chat, cap, "HTML"))
    if items:
        ways.append(lambda: upload("sendVideo" if items[0][0] == "video" else "sendPhoto", items[:1], chat, cap, "HTML", kb))
    if p["audio"]:
        ways.append(lambda: api("copyMessage", chat_id=chat, from_chat_id="@" + p["channel"], message_id=p["id"], caption=cap, parse_mode="HTML", reply_markup=kb))
    else:
        if not items and len(text or "") <= 1000:  # без фото — ставим логотип канала картинкой
            ways.append(lambda: logo_card(chat, cap, kb))
        ways.append(say)
    for w in ways:
        try:
            w()
            print("Опубликовано:", p["channel"])
            return 1
        except Refused as e:
            print("Telegram отказал:", e)
        except Exception as e:  # ответа нет: пост мог уйти, поэтому не повторяем
            print("Связь прервалась, не повторяю:", type(e).__name__)
            return 0
    return 0


def ids():
    seen = {}
    for u in api("getUpdates", allowed_updates=["message", "channel_post", "my_chat_member"]):
        for v in u.values():
            if isinstance(v, dict) and "chat" in v:
                seen[v["chat"]["id"]] = v["chat"].get("title") or "личка"
    print("\n".join(f"{i}  {n}" for i, n in seen.items()) or "Пока ничего. Напишите в группе с ботом: /start")


def check():
    cfg, now = load("config.json"), dt.datetime.now(dt.timezone.utc)
    for ch in cfg["новости"]:
        posts = fetch(ch)
        print(f"\n######## {ch}: постов {len(posts)}")
        for p in posts[-8:]:
            t, why = suitable(p, "новости", {"recent": []}, cfg, now)
            print(f"\n--- {p['id']} фото {len(p['photos'])} видео {len(p['videos'])} {why}\n{t or ''}")


def digest():
    """Вечерние итоги дня: заголовки опубликованных за день новостей одним постом."""
    st = load("state.json") or {}
    items = st.get("digest", [])
    if not items:
        print("Дайджест пуст — за день новостей не было")
        return
    chat = (os.environ.get("CHAT_ID") or str(load("config.json")["куда_публиковать"])).strip()
    body = "\n\n".join("▪️ " + html.escape(h, quote=False) for h in items[-10:])
    text = "🗞 <b>Главное за день</b>\n\n" + body + footer()
    api("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
        link_preview_options={"is_disabled": True}, reply_markup=markup())
    st["digest"] = []
    save("state.json", st)
    print("Дайджест опубликован, заголовков:", len(items))


QUOTES = [
    "Делай что можешь, с тем что есть, там где ты есть.",
    "Дорогу осилит идущий.",
    "Не бойся медленно идти — бойся стоять на месте.",
    "Великие дела начинаются с маленького шага.",
    "Кто хочет — ищет возможности, кто не хочет — ищет причины.",
    "Самое тёмное время — перед рассветом.",
    "Терпение и труд всё перетрут.",
    "Жизнь — это то, что с нами происходит, пока мы строим планы.",
    "Умён не тот, кто не ошибается, а тот, кто умеет исправлять ошибки.",
    "Падать не стыдно — стыдно не подниматься.",
    "Будущее принадлежит тем, кто верит в красоту своей мечты.",
    "Счастье не в том, чтобы иметь много, а в том, чтобы радоваться малому.",
    "Начни там, где стоишь. Используй то, что имеешь. Делай то, что можешь.",
    "Сильные люди не те, кто не падает, а те, кто встаёт снова.",
    "Каждый день — новый шанс всё изменить.",
    "Не откладывай на завтра то, что можно сделать сегодня.",
    "Лучшее время посадить дерево было 20 лет назад. Второе лучшее — сегодня.",
    "Спокойствие — это сила.",
    "Доброе слово и кошке приятно.",
    "Делай добро и бросай его в воду.",
    "Мечты не работают, пока не работаешь ты.",
    "Маленькими шагами — к большой цели.",
    "Верь в себя, даже когда никто не верит.",
    "Всё, что ни делается, — к лучшему.",
]


def quote():
    """Цитата дня."""
    chat = (os.environ.get("CHAT_ID") or str(load("config.json")["куда_публиковать"])).strip()
    q = random.choice(QUOTES)
    text = "💬 <b>Цитата дня</b>\n\n<i>" + html.escape(q, quote=False) + "</i>" + footer()
    api("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
        link_preview_options={"is_disabled": True}, reply_markup=markup())
    print("Цитата опубликована")


def greet():
    """Новогоднее поздравление подписчикам — логотипом канала, с подписью и кнопками."""
    chat = (os.environ.get("CHAT_ID") or str(load("config.json")["куда_публиковать"])).strip()
    text = ("🎄 <b>С Новым 2027 годом!</b> 🎄\n\n"
            "Дорогие подписчики, спасибо, что вы с нами! 🤍\n\n"
            "Пусть новый год принесёт мир, здоровье и только добрые новости. "
            "Пусть сбудется всё, что загадаете под бой курантов. ✨\n\n"
            "🥂 С праздником!")
    logo_card(chat, text + footer(), markup())
    print("Поздравление опубликовано")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    {"check": check, "pick": pick, "now": lambda: pick(True), "send": send, "id": ids,
     "digest": digest, "quote": quote, "greet": greet}[cmd]()
