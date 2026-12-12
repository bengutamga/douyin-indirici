"""Kullanıcının yapıştırdığı metinden Douyin linkini bulur ve türünü anlar.

Desteklenen biçimler:
  - https://www.douyin.com/user/<sec_uid>                 → profil
  - https://www.douyin.com/user/<sec_uid>?modal_id=<id>   → gönderi (+ sahibinin profili)
  - https://www.douyin.com/video/<id>                     → gönderi
  - https://www.douyin.com/note/<id>  (/slides/, /gallery/) → resimli gönderi
  - https://www.douyin.com/?recommend=1&modal_id=<id>     → akışta açılmış gönderi
  - https://www.douyin.com/jingxuan?modal_id=<id>         → akışta açılmış gönderi
  - https://v.douyin.com/xxxx/                            → kısa link (açılınca anlaşılır)
  - https://www.iesdouyin.com/share/video/<id>            → paylaşım linki
  - Uygulamadan kopyalanan Çince paylaşım metni (içindeki link bulunur)
  - Sadece gönderi numarası (19 haneli sayı)
  - https://www.douyin.com/collection/<id>  (/mix/detail/<id>) → koleksiyon (合集)
  - https://www.douyin.com/music/<id>                     → müzik (o sesi kullanan videolar)
  - https://live.douyin.com/<oda>                         → canlı yayın (kaydedilir)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional
from urllib.parse import parse_qs, urlparse

from .i18n import Msg, msg

PROFILE = "profile"
POST = "post"
SHORT = "short"
MIX = "mix"
MUSIC = "music"
LIVE = "live"
LIST_KINDS = (MIX, MUSIC)

_URL_RE = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)*(?:douyin|iesdouyin)\.com[^\s，。！？、\"'<>]*", re.I)
_ID_RE = re.compile(r"^\d{15,22}$")
_SEC_UID_RE = re.compile(r"^[A-Za-z0-9_\-]{20,}$")


@dataclass
class ParsedLink:
    kind: Optional[str]          # PROFILE / POST / SHORT / None
    url: str = ""
    aweme_id: str = ""
    sec_uid: str = ""
    list_id: str = ""            # koleksiyon / müzik kimliği ya da canlı yayın odası
    error: Optional[Msg] = None

    @property
    def ok(self) -> bool:
        return self.kind is not None

    def describe(self) -> Msg:
        if self.kind == PROFILE:
            return msg("link.profile_detected")
        if self.kind == POST:
            return msg("link.post_detected")
        if self.kind == SHORT:
            return msg("link.short_detected")
        if self.kind == MIX:
            return msg("link.mix_detected")
        if self.kind == MUSIC:
            return msg("link.music_detected")
        if self.kind == LIVE:
            return msg("link.live_detected")
        return self.error or msg("link.no_target")


def _first_query(qs: dict, key: str) -> str:
    values = qs.get(key) or []
    value = values[0].strip() if values else ""
    return value


def parse_link(text: str) -> ParsedLink:
    text = (text or "").strip()
    if not text:
        return ParsedLink(None, error=msg("link.empty"))

    if _ID_RE.match(text):
        return ParsedLink(POST, url=f"https://www.douyin.com/video/{text}", aweme_id=text)

    match = _URL_RE.search(text)
    if not match:
        if "tiktok.com" in text.lower():
            return ParsedLink(None, error=msg("link.tiktok"))
        return ParsedLink(None, error=msg("link.not_found"))

    url = match.group(0).rstrip(".,;)]}")
    if not url.lower().startswith("http"):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    qs = parse_qs(parsed.query)

    if host in ("v.douyin.com", "v.iesdouyin.com"):
        if len(path.strip("/")) < 3:
            return ParsedLink(None, error=msg("link.short_incomplete"))
        return ParsedLink(SHORT, url=url)

    if host == "live.douyin.com" or "/live/" in path or path.startswith("/follow/live"):
        m = re.search(r"/(\d{6,20})(?:[/?#]|$)", path)
        if m:
            return ParsedLink(LIVE, url=f"https://live.douyin.com/{m.group(1)}", list_id=m.group(1))
        return ParsedLink(None, error=msg("link.live_no_room"))

    modal_id = _first_query(qs, "modal_id")
    if modal_id and not modal_id.isdigit():
        modal_id = ""

    m = re.match(r"^/(?:share/)?user/([^/?#]+)", path)
    if m:
        sec_uid = m.group(1)
        if sec_uid == "self":
            if modal_id:
                return ParsedLink(POST, url=f"https://www.douyin.com/video/{modal_id}", aweme_id=modal_id)
            return ParsedLink(None, error=msg("link.self"))
        if not _SEC_UID_RE.match(sec_uid):
            return ParsedLink(None, error=msg("link.profile_broken"))
        if modal_id:
            return ParsedLink(POST, url=f"https://www.douyin.com/video/{modal_id}", aweme_id=modal_id, sec_uid=sec_uid)
        return ParsedLink(PROFILE, url=f"https://www.douyin.com/user/{sec_uid}", sec_uid=sec_uid)

    m = re.match(r"^/(?:share/)?(video|note|slides|gallery)/(\d+)", path)
    if m:
        aweme_id = m.group(2)
        kind_path = "video" if m.group(1) == "video" else "note"
        return ParsedLink(POST, url=f"https://www.douyin.com/{kind_path}/{aweme_id}", aweme_id=aweme_id)

    if modal_id:
        return ParsedLink(POST, url=f"https://www.douyin.com/video/{modal_id}", aweme_id=modal_id)

    for key in ("aweme_id", "vid", "item_id"):
        value = _first_query(qs, key)
        if value.isdigit() and len(value) >= 15:
            return ParsedLink(POST, url=f"https://www.douyin.com/video/{value}", aweme_id=value)

    m = re.match(r"^/(?:share/)?(?:collection|mix(?:/detail)?)/(\d+)", path)
    if m:
        return ParsedLink(MIX, url=f"https://www.douyin.com/collection/{m.group(1)}", list_id=m.group(1))
    m = re.match(r"^/(?:share/)?music/(\d+)", path)
    if m:
        return ParsedLink(MUSIC, url=f"https://www.douyin.com/music/{m.group(1)}", list_id=m.group(1))
    if re.match(r"^/(?:collection|mix)/", path):
        return ParsedLink(None, error=msg("link.collection"))
    if path.startswith("/music/"):
        return ParsedLink(None, error=msg("link.music"))

    return ParsedLink(None, error=msg("link.no_target"))


def split_links(text: str) -> List[str]:
    """Metindeki bütün Douyin linklerini (ve satırda tek başına duran gönderi numaralarını) sırayla döndürür.

    Birden çok link yapıştırıldığında sırayla indirmek için kullanılır. Aynı link iki kez yazılmışsa bir kez
    döner. Uygulamadan kopyalanan paylaşım metinleri art arda yapıştırılsa da her birinin linki bulunur.
    """
    found: List[str] = []
    seen = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if _ID_RE.match(line):
            items = [line]
        else:
            items = [m.group(0).rstrip(".,;)]}") for m in _URL_RE.finditer(line)]
        for item in items:
            rest = item.split("://", 1)[-1].rstrip("/")
            host, sep, tail = rest.partition("/")
            key = host.lower().removeprefix("www.") + sep + tail       # yol büyük/küçük harfe duyarlı kalır
            if key not in seen:
                seen.add(key)
                found.append(item)
    return found


def parse_for_ui(text: str) -> dict:
    """Arayüzün link kutusu için: tek link mi, birden çok link mi; türü ve gösterilecek mesaj."""
    many = split_links(text)
    if len(many) > 1:
        kinds = [parse_link(x) for x in many]
        good = [k for k in kinds if k.ok]
        profiles = sum(1 for k in good if k.kind == PROFILE)
        if not good:
            return {"ok": False, "kind": None, "message": msg("link.multi_none", n=len(many)).to_json(),
                    "has_owner": False, "count": len(many)}
        return {"ok": True, "kind": "multi", "count": len(many), "has_owner": False,
                "message": msg("link.multi_detected_bad" if len(many) > len(good) else "link.multi_detected",
                               n=len(many), profiles=profiles,
                               posts=len(good) - profiles, bad=len(many) - len(good)).to_json(),
                "bad": len(many) - len(good)}
    parsed = parse_link(text)
    return {"ok": parsed.ok, "kind": parsed.kind, "message": parsed.describe().to_json(),
            "has_owner": bool(parsed.sec_uid), "count": 1 if parsed.ok else 0}


_POST_PATH_RE = re.compile(r"/(?:share/)?(?:video|note|slides|gallery)/(\d+)")
_USER_PATH_RE = re.compile(r"/(?:share/)?user/([A-Za-z0-9_\-]{20,})")


def classify_final_url(url: str) -> ParsedLink:
    """Kısa link açıldıktan sonra tarayıcının vardığı adresi yorumlar."""
    parsed = parse_link(url)
    if parsed.ok and parsed.kind != SHORT:
        return parsed
    m = _POST_PATH_RE.search(url)
    if m:
        return ParsedLink(POST, url=url, aweme_id=m.group(1))
    m = _USER_PATH_RE.search(url)
    if m:
        return ParsedLink(PROFILE, url=url, sec_uid=m.group(1))
    return ParsedLink(None, error=msg("link.short_bad"))
