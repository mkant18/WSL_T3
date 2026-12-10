"""Reel acquisition: yt-dlp -> audio -> faster-whisper. Deterministic, zero LLM tokens. Fixtures supported."""
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

from .config import ROOT

IG = re.compile(r"instagram\.com/(?:[\w.]+/)?(reels?|p|tv)/([A-Za-z0-9_-]+)")


def shortcode(url: str) -> str:
    if url.startswith("fixture://"):
        return "fx_" + url[len("fixture://"):]
    m = IG.search(url)
    if m:
        return m.group(2)
    import hashlib
    return "web_" + hashlib.sha1(url.split("#")[0].encode()).hexdigest()[:10]


def canonical(url: str) -> str:
    if url.startswith("fixture://"):
        return url
    m = IG.search(url)
    if not m:
        return url.split("#")[0]
    return f"https://www.instagram.com/{'p' if m.group(1) == 'p' else 'reel'}/{m.group(2)}/"


def _embed_caption(sc):
    import html
    import urllib.request
    try:
        t = urllib.request.urlopen(urllib.request.Request(f"https://www.instagram.com/p/{sc}/embed/captioned/",
                                   headers={"User-Agent": "Mozilla/5.0"}), timeout=20).read().decode("utf8", "ignore")
        m = re.search(r'class="Caption".*?</div>', t, re.S)
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(0)))).strip() if m else ""
    except Exception:
        return ""


def _transcribe(wav, cfg):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None
    a = cfg["acquire"]
    dev = a["whisper_device"]
    try:
        model = WhisperModel(a["whisper_model"], device=dev, compute_type="int8_float16" if dev != "cpu" else "int8")
    except Exception:
        model = WhisperModel(a["whisper_model"], device="cpu", compute_type="int8")
    segs, _ = model.transcribe(str(wav), vad_filter=True, beam_size=1)
    return " ".join(s.text.strip() for s in segs)


def acquire(url: str, cfg: dict) -> dict:
    sc = shortcode(url)
    if url.startswith("fixture://"):
        d = ROOT / "fixtures" / url[len("fixture://"):]
        info = json.loads((d / "info.json").read_text())
        return {"shortcode": sc, "url": info.get("webpage_url", url), "caption": info.get("description", ""),
                "uploader": info.get("uploader", ""), "transcript": (d / "transcript.txt").read_text(),
                "source": "fixture", "fixture": url[len("fixture://"):]}
    mdir = cfg["paths"]["state_dir"] / "media" / sc
    mdir.mkdir(parents=True, exist_ok=True)
    if sc.startswith("web_") or not IG.search(url):
        return _web(url, sc, mdir, cfg)
    if IG.search(url).group(1) == "p":  # post: carousel/image (anonymous embed) or video post
        r = _carousel(url, sc, mdir)
        if r:
            return r
    return _video(url, sc, mdir, cfg)


def _ytdlp(url, mdir, cfg):
    """Anonymous first; retry with cookies_file / cookies_browser only if IG demands login."""
    base = ["yt-dlp", "--no-playlist", "-q", "-x", "--audio-format", "wav", "--postprocessor-args", "ffmpeg:-ar 16000 -ac 1",
            "--write-info-json", "-o", str(mdir / "media.%(ext)s"), url]
    a = cfg["acquire"]
    tries = [[]]
    if a.get("cookies_file") and Path(a["cookies_file"]).expanduser().exists():
        tries.append(["--cookies", str(Path(a["cookies_file"]).expanduser())])
    if a.get("cookies_browser"):
        tries.append(["--cookies-from-browser", a["cookies_browser"]])
    err = ""
    for extra in tries:
        r = subprocess.run(base[:1] + extra + base[1:], capture_output=True, text=True)
        if r.returncode == 0:
            return None
        err = r.stderr.strip()[-300:]
        if "No video formats" in err:
            return err
    raise RuntimeError("yt-dlp failed (login needed? see README 'Instagram login'): " + err)


def _video(url, sc, mdir, cfg):
    info_f, tr_f = mdir / "info.json", mdir / "transcript.txt"
    if not info_f.exists():
        err = _ytdlp(canonical(url), mdir, cfg)
        if err:
            raise RuntimeError("no video found: " + err)
        (mdir / "media.info.json").rename(info_f)
    info = json.loads(info_f.read_text())
    caption = info.get("description") or info.get("title") or ""
    if tr_f.exists():
        transcript, src = tr_f.read_text(), "whisper"
    elif (mdir / "media.wav").exists():
        t = _transcribe(mdir / "media.wav", cfg)
        transcript, src = (t, "whisper") if t is not None else ("", "caption(no faster-whisper: uv sync --extra gpu)")
        if t is not None:
            tr_f.write_text(t)
    else:
        transcript, src = "", "caption"
    (mdir / "media.wav").unlink(missing_ok=True)
    return {"shortcode": sc, "url": canonical(url), "caption": caption, "uploader": info.get("uploader", ""),
            "transcript": transcript, "source": src}


def _ocr_engine():
    global _OCR
    if _OCR is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
            _OCR = RapidOCR()
        except Exception:
            _OCR = False
    return _OCR


_OCR = None


def _carousel(url, sc, mdir):
    """Image carousel / single image: anonymous embed JSON -> slide images -> local OCR (0 LLM tokens)."""
    import urllib.request
    ocr_f, cap_f = mdir / "ocr.txt", mdir / "caption.txt"
    if ocr_f.exists():
        return {"shortcode": sc, "url": canonical(url), "caption": cap_f.read_text(), "uploader": "",
                "transcript": ocr_f.read_text(), "source": "ocr(cached)"}
    ua = {"User-Agent": "Mozilla/5.0"}
    try:
        t = urllib.request.urlopen(urllib.request.Request(f"https://www.instagram.com/p/{sc}/embed/captioned/", headers=ua), timeout=20).read().decode("utf8", "ignore")
    except Exception:
        return None
    m = re.search(r'"contextJSON":"((?:[^"\\]|\\.)*)"', t)
    if not m:
        return None
    try:
        media = json.loads(json.loads('"' + m.group(1) + '"'))["gql_data"]["shortcode_media"]
    except Exception:
        return None
    nodes = [e["node"] for e in media.get("edge_sidecar_to_children", {}).get("edges", [])] or [media]
    if all(n.get("is_video") for n in nodes):
        return None
    cap = (media.get("edge_media_to_caption", {}).get("edges") or [{"node": {"text": ""}}])[0]["node"]["text"]
    eng = _ocr_engine()
    texts = []
    for i, n in enumerate(nodes, 1):
        if n.get("is_video") or not n.get("display_url"):
            continue
        img = mdir / f"slide{i}.jpg"
        if not img.exists():
            img.write_bytes(urllib.request.urlopen(urllib.request.Request(n["display_url"], headers=ua), timeout=30).read())
        if eng:
            res, _ = eng(str(img))
            texts.append(f"[slide {i}] " + " ".join(r[1] for r in (res or [])))
        else:
            texts.append(f"[slide {i}] (OCR unavailable: uv sync)")
    ocr = "\n".join(texts)
    ocr_f.write_text(ocr)
    cap_f.write_text(cap)
    return {"shortcode": sc, "url": canonical(url), "caption": cap, "uploader": media.get("owner", {}).get("username", ""),
            "transcript": ocr, "source": f"ocr({len(texts)} slides)"}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out, self.skip, self.title = [], 0, ""
        self._t = False

    def handle_starttag(self, tag, attrs):
        self.skip += tag in ("script", "style", "nav", "footer", "svg", "noscript")
        self._t = tag == "title"

    def handle_endtag(self, tag):
        self.skip -= tag in ("script", "style", "nav", "footer", "svg", "noscript") and self.skip > 0
        self._t = False

    def handle_data(self, d):
        if self._t:
            self.title += d
        elif not self.skip and d.strip():
            self.out.append(d.strip())


def _web(url, sc, mdir, cfg):
    """Any other URL: video sites via yt-dlp (+whisper), otherwise readable page text."""
    import urllib.request
    if not (mdir / "page.txt").exists():
        err = _ytdlp(url, mdir, cfg) if re.search(r"youtu|tiktok|vimeo|twitter|x\.com|facebook|reddit", url) else "skip"
        if not err and (mdir / "media.info.json").exists():
            (mdir / "media.info.json").rename(mdir / "info.json")
            return _video(url, sc, mdir, cfg)
        html = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=25).read().decode("utf8", "ignore")
        p = _Text()
        p.feed(html)
        (mdir / "page.txt").write_text(p.title.strip() + "\n" + " ".join(p.out)[:20000])
    title, _, body = (mdir / "page.txt").read_text().partition("\n")
    return {"shortcode": sc, "url": url.split("#")[0], "caption": title, "uploader": "", "transcript": body, "source": "web"}
