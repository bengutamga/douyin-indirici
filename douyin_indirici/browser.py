"""Gerçek bir tarayıcı (Edge/Chrome) penceresi üzerinden Douyin verisini toplar.

Douyin doğrudan program isteklerini imza/doğrulama ile engelliyor. Bu yüzden
sayfayı gerçek bir tarayıcıda açıyoruz ve sayfanın kendi yüklediği gönderi
listelerini (aweme/post, aweme/detail yanıtlarını) yakalıyoruz.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import unquote

from . import links, winbrowsers
from .i18n import Msg, msg
from .media import aweme_id_of, choose_video_urls, find_post_dicts, is_gallery

POST_API = "/aweme/v1/web/aweme/post/"
LIST_MIX = "mix"
LIST_MUSIC = "music"
LIST_HOT = "hot"
DETAIL_API = "/aweme/v1/web/aweme/detail/"
PROFILE_API = "/aweme/v1/web/user/profile/other/"

# Sayfada GÖRÜNÜR bir doğrulama (bulmaca) var mı? Varsa kısa bir sebep, yoksa boş metin döner.
# Gerçek Douyin sayfalarında görünmez güvenlik çerçeveleri ve boş doğrulama kutuları hep bulunur;
# bunlar doğrulama sayılmaz. Android sürümündeki WebDouyin.BLOCK_JS ile birebir aynı olmalı
# (tests/test_units.py bunu denetler).
# Douyin'in giriş penceresini bulup kapatır (gerçek Douyin'de denendi: pencere #login-panel-new,
# kapatma düğmesi sağ üstte, imleci "pointer" olan küçük kutu). Sınıf adları sürekli değiştiği için
# önce sabit kimliklere, olmazsa pencerenin yazısına bakar. Android'deki DISMISS_JS ile aynı.
DISMISS_JS = r"""() => {
  const TEXTS = ['登录后免费畅享高清视频', '登录', '扫码登录', 'Log in to Douyin', 'Scan to Log In'];
  const visible = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 200 && r.height > 40 && s.visibility !== 'hidden' && s.display !== 'none'; };
  let start = document.querySelector('#login-panel-new, #douyin-login-new-id, #douyin_login_comp_flat_panel, [id^="douyin_login"], .douyin_login_new_class');
  if (start && !visible(start)) start = null;
  if (!start) {
    start = [...document.querySelectorAll('div,span,p,h1,h2')].find(e => e.children.length === 0
      && TEXTS.some(t => e.textContent.trim() === t) && visible(e)) || null;
  }
  if (!start) return { found: false, clicked: false };
  // Başlıktan yukarı doğru çık; sağ üstte imleci "pointer" olan küçük kutu (X) olan ilk kutuyu kullan.
  let box = start;
  for (let i = 0; i < 9 && box && box !== document.body; i++, box = box.parentElement) {
    const pr = box.getBoundingClientRect();
    if (pr.width < 300 || pr.height < 150) continue;
    if (pr.width > innerWidth * 0.97 && pr.height > innerHeight * 0.97) break;      // tam ekran perde: pencere değil
    const x = [...box.querySelectorAll('*')].find(e => { const r = e.getBoundingClientRect();
      return r.width >= 12 && r.width <= 56 && r.height >= 12 && r.height <= 56
        && r.right > pr.right - 90 && r.top < pr.top + 90 && getComputedStyle(e).cursor === 'pointer'; });
    if (x) { x.click(); return { found: true, clicked: true }; }
  }
  return { found: true, clicked: false };
}"""


BLOCK_JS = """(function(){
  function vis(el){
    if (!el) return false;
    var r = el.getBoundingClientRect();
    if (r.width <= 40 || r.height <= 40) return false;
    if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) return false;
    var e = el;
    while (e && e.nodeType === 1) {
      var cs = getComputedStyle(e);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
      e = e.parentElement;
    }
    return true;
  }
  var t = document.title || '';
  if (t.indexOf('验证码') >= 0 || t.indexOf('安全验证') >= 0) return 'title:' + t.slice(0, 40);
  var u = location.href.toLowerCase().split('?')[0];
  if (u.indexOf('verifycenter') >= 0 || u.indexOf('/captcha') >= 0) return 'url';
  var hints = ['verifycenter', 'captcha', '/verify'];
  var frames = document.querySelectorAll('iframe');
  for (var i = 0; i < frames.length; i++) {
    var s = (frames[i].getAttribute('src') || '').toLowerCase();
    for (var j = 0; j < hints.length; j++) if (s.indexOf(hints[j]) >= 0 && vis(frames[i])) return 'iframe:' + s.slice(0, 80);
  }
  var sel = "#captcha_container, #captcha-verify-image, .captcha_verify_container, .captcha-verify-container, [class*='captcha-verify'], [id^='captcha_']";
  var els = document.querySelectorAll(sel);
  for (var k = 0; k < els.length; k++) if (vis(els[k])) return 'el:' + String(els[k].id || els[k].className).slice(0, 60);
  return '';
})()
"""


class BrowserError(Exception):
    """Kullanıcıya gösterilecek, çevrilebilir açıklamalı hata."""

    def __init__(self, message: Msg) -> None:
        super().__init__(message.key)
        self.message = message

    def __str__(self) -> str:
        return self.message.render()


def base_url() -> str:
    return os.environ.get("DOUYIN_INDIRICI_BASE", "https://www.douyin.com").rstrip("/")


def _rebase(url: str) -> str:
    """Testlerde gerçek Douyin yerine sahte sunucuya yönlendirmek için."""
    base = base_url()
    if base == "https://www.douyin.com":
        return url
    return re.sub(r"^https?://(?:www\.|live\.)?douyin\.com", base, url)


@dataclass
class ProfileResult:
    author_name: str = ""
    reported_count: int = 0
    collected: int = 0
    reason: str = "end"          # end | limit | cancel | login_wall | private | empty | stalled | up_to_date
    private: bool = False
    sec_uid: str = ""


@dataclass
class _ProfileState:
    items: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    order: List[str] = field(default_factory=list)
    has_more: Optional[int] = None
    responses: int = 0
    author_name: str = ""
    reported_count: int = -1
    private: bool = False
    known_run: int = 0           # üst üste kaç bilinen gönderi görüldü
    up_to_date: bool = False     # yeni gönderilerin sonuna gelindi
    date_passed: bool = False    # tarih aralığının başından daha eski gönderilere gelindi
    last_change: float = field(default_factory=time.monotonic)


class DouyinBrowser:
    def __init__(
        self,
        data_dir: Path,
        *,
        log: Callable[[str, Any], None],
        cancel: threading.Event,
        on_captcha: Callable[[bool], None],
        is_paused: Callable[[], bool] = lambda: False,
    ) -> None:
        self.data_dir = data_dir
        self.log = log
        self.cancel = cancel
        self.on_captcha = on_captcha
        self.is_paused = is_paused
        self._pw = None
        self.context = None
        self.page = None
        self.user_agent = ""
        self.channel_name = ""

    # ------------------------------------------------------------ açılış
    async def __aenter__(self) -> "DouyinBrowser":
        winbrowsers.prepare_playwright_env()
        try:
            from playwright.async_api import async_playwright
        except Exception as exc:  # pragma: no cover
            raise BrowserError(msg("browser.load_failed", error=str(exc)))

        self._pw = await async_playwright().start()
        errors: List[str] = []
        for channel in self._channel_order():
            if self.cancel.is_set():
                break
            if await self._try_launch(channel, errors):
                break
            if channel == "chromium" and winbrowsers.bundled_chromium_exe() is None:
                # Kendi tarayıcımız henüz indirilmemiş: indir ve bir kez daha dene.
                ok = await asyncio.to_thread(winbrowsers.install_bundled_chromium, self.log)
                if ok and await self._try_launch(channel, errors):
                    break
        if self.context is None:
            await self._close_pw()
            raise BrowserError(msg("browser.none", detail=" | ".join(errors)))

        await self.context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        pages = self.context.pages
        self.page = pages[0] if pages else await self.context.new_page()
        for extra in pages[1:]:
            try:
                await extra.close()
            except Exception:
                pass
        try:
            self.user_agent = await self.page.evaluate("navigator.userAgent")
        except Exception:
            self.user_agent = ""
        self.log("info", msg("browser.opened", name=self.channel_name))
        return self

    def _channel_order(self) -> List[str]:
        wanted = os.environ.get("DOUYIN_INDIRICI_BROWSER", "")
        if wanted:
            return [wanted]
        order: List[str] = []
        if winbrowsers.healthy_edge():
            order.append("msedge")
        elif winbrowsers.find_edge():
            self.log("warn", msg("browser.edge_broken"))
        if winbrowsers.healthy_chrome():
            order.append("chrome")
        order.append("chromium")
        return order

    async def _try_launch(self, channel: str, errors: List[str]) -> bool:
        headless = os.environ.get("DOUYIN_INDIRICI_HEADLESS") == "1"
        profile_dir = self.data_dir / f"tarayici-{channel or 'chromium'}"
        profile_dir.mkdir(parents=True, exist_ok=True)
        kwargs: Dict[str, Any] = dict(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled", "--no-first-run",
                  "--no-default-browser-check", "--window-size=1100,860"],
            ignore_default_args=["--enable-automation"],
            no_viewport=True,
            locale="zh-CN",
            accept_downloads=False,
            timeout=60000,
        )
        if channel and channel != "chromium":
            kwargs["channel"] = channel
        elif not os.environ.get("DOUYIN_INDIRICI_BROWSER"):
            exe = winbrowsers.bundled_chromium_exe()
            if not exe:
                errors.append("chromium: not downloaded")
                return False
            kwargs["executable_path"] = exe
        try:
            self.context = await self._pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)
        except Exception as exc:
            text = str(exc)
            errors.append(f"{channel}: {text.splitlines()[0] if text else exc}")
            if "ProcessSingleton" in text or "already in use" in text:
                await self._close_pw()
                raise BrowserError(msg("browser.profile_in_use"))
            return False
        self.channel_name = {"msedge": "Microsoft Edge", "chrome": "Google Chrome"}.get(channel, "Chromium")
        return True

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def close(self) -> None:
        if self.context is not None:
            try:
                await self.context.close()
            except Exception:
                pass
            self.context = None
        await self._close_pw()

    async def _close_pw(self) -> None:
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    @property
    def closed(self) -> bool:
        return self.page is None or self.page.is_closed()

    def _check_alive(self) -> None:
        if self.closed:
            raise BrowserError(msg("browser.closed"))

    # ------------------------------------------------------------ doğrulama
    async def _block_reason(self, page) -> str:
        try:
            return str(await page.evaluate(BLOCK_JS) or "")
        except Exception:
            return ""

    async def wait_if_blocked(self, page, timeout: float = 900, satisfied=None) -> bool:
        """Doğrulama varsa kullanıcının çözmesini bekler. Doğrulama olduysa True döner.

        satisfied: beklenen veri bu arada geldiyse (sayfa aslında engellenmemiş) beklemeyi bırakır.
        """
        done = satisfied or (lambda: False)
        if done():
            return False
        reason = await self._block_reason(page)
        if not reason or done():
            return False
        self.on_captcha(True)
        self.log("warn", msg("browser.captcha"))
        self.log("info", msg("browser.captcha_reason", reason=reason))
        try:
            await page.bring_to_front()
        except Exception:
            pass
        start = time.monotonic()
        try:
            while time.monotonic() - start < timeout:
                if self.cancel.is_set():
                    return True
                self._check_alive()
                await asyncio.sleep(1.5)
                if done():
                    return False
                if not await self._block_reason(page):
                    self.log("ok", msg("browser.captcha_done"))
                    await asyncio.sleep(1.5)
                    return True
            raise BrowserError(msg("browser.captcha_timeout"))
        finally:
            self.on_captcha(False)

    # ------------------------------------------------------------ yardımcılar
    @staticmethod
    async def _json(response) -> Optional[Any]:
        try:
            return await response.json()
        except Exception:
            try:
                return json.loads(await response.text())
            except Exception:
                return None

    async def _embedded_posts(self, page, aweme_id: str) -> List[Dict[str, Any]]:
        """Sayfaya gömülü veriden (RENDER_DATA / _ROUTER_DATA / SSR) gönderiyi çıkarır."""
        try:
            blobs = await page.evaluate(
                """() => {
                    const out = [];
                    const rd = document.getElementById('RENDER_DATA');
                    if (rd) out.push(['uri', rd.textContent]);
                    for (const key of ['_ROUTER_DATA', 'SSR_HYDRATED_DATA', '__INITIAL_STATE__']) {
                        try { if (window[key]) out.push(['json', JSON.stringify(window[key])]); } catch (e) {}
                    }
                    return out;
                }"""
            )
        except Exception:
            return []
        posts: List[Dict[str, Any]] = []
        for kind, text in blobs or []:
            if not text:
                continue
            try:
                data = json.loads(unquote(text) if kind == "uri" else text)
            except Exception:
                continue
            posts.extend(find_post_dicts(data, aweme_id, limit=5))
        return posts

    async def _goto(self, page, url: str) -> None:
        try:
            await page.goto(_rebase(url), wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            if self.cancel.is_set():
                return
            if page.is_closed():
                raise BrowserError(msg("browser.closed"))
            message = str(exc).splitlines()[0]
            if "net::ERR_INTERNET_DISCONNECTED" in message or "ERR_NAME_NOT_RESOLVED" in message:
                raise BrowserError(msg("browser.no_internet"))
            if "Timeout" not in message:
                raise BrowserError(msg("browser.page_failed", error=message))
            self.log("warn", msg("browser.slow"))

    # ------------------------------------------------------------ kısa link
    async def resolve(self, parsed: links.ParsedLink) -> links.ParsedLink:
        """Kısa linki açıp gerçek adresi bulur."""
        if parsed.kind != links.SHORT:
            return parsed
        self._check_alive()
        page = self.page
        self.log("info", msg("browser.short_opening"))
        await self._goto(page, parsed.url)
        for _ in range(30):
            result = links.classify_final_url(page.url)
            if result.ok:
                return result
            if await self.wait_if_blocked(page, satisfied=lambda: links.classify_final_url(page.url).ok):
                continue
            await asyncio.sleep(0.5)
        raise BrowserError(msg("browser.short_failed"))

    # ------------------------------------------------------------ tek gönderi
    async def get_post(self, aweme_id: str, url: str = "", *, page=None, quiet: bool = False) -> Dict[str, Any]:
        self._check_alive()
        page = page or self.page
        found: Dict[str, Any] = {}
        not_found = {"flag": False}
        tasks: List[asyncio.Task] = []

        async def handle(response):
            if DETAIL_API not in response.url and POST_API not in response.url:
                return
            data = await self._json(response)
            if not isinstance(data, dict):
                return
            detail = data.get("aweme_detail")
            if isinstance(detail, dict) and aweme_id_of(detail) == aweme_id:
                found.setdefault("item", detail)
                return
            if DETAIL_API in response.url and data.get("aweme_detail") is None and data.get("filter_detail"):
                not_found["flag"] = True
            for item in data.get("aweme_list") or []:
                if isinstance(item, dict) and aweme_id_of(item) == aweme_id:
                    found.setdefault("item", item)

        def on_response(response):
            tasks.append(asyncio.ensure_future(handle(response)))

        page.on("response", on_response)
        try:
            target = url or f"https://www.douyin.com/video/{aweme_id}"
            if not quiet:
                self.log("info", msg("browser.post_opening"))
            await self._goto(page, target)
            deadline = time.monotonic() + 25
            embedded_checked = 0.0
            while time.monotonic() < deadline:
                if self.cancel.is_set():
                    raise asyncio.CancelledError()
                self._check_alive()
                if "item" in found:
                    return found["item"]
                if await self.wait_if_blocked(page, satisfied=lambda: "item" in found):
                    deadline = time.monotonic() + 25
                    await self._goto(page, target)
                    continue
                now = time.monotonic()
                if now - embedded_checked > 2:
                    embedded_checked = now
                    await self._dismiss_popups(page)    # giriş penceresi sayfa açıldıktan biraz sonra çıkıyor
                    posts = await self._embedded_posts(page, aweme_id)
                    if posts:
                        return posts[0]
                if not_found["flag"]:
                    break
                await asyncio.sleep(0.5)
        finally:
            page.remove_listener("response", on_response)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        if "item" in found:
            return found["item"]
        raise BrowserError(msg("browser.post_failed"))

    # ------------------------------------------------------------ profil
    async def collect_profile(
        self,
        sec_uid: str,
        *,
        limit: int,
        on_items: Callable[[List[Dict[str, Any]]], None],
        idle_seconds: Optional[float] = None,
        known_ids: Optional[set] = None,
        stop_after_known: int = 0,
        stop_before: int = 0,
    ) -> ProfileResult:
        """stop_before > 0: bu tarihten (epoch sn) eski, başa sabitlenmemiş bir gönderi görülünce tarama biter
        (profil yeniden eskiye sıralı olduğu için sonrası hep daha eskidir)."""
        if idle_seconds is None:
            idle_seconds = float(os.environ.get("DOUYIN_INDIRICI_IDLE", "25"))
        self._check_alive()
        page = self.page
        st = _ProfileState()
        known_ids = known_ids or set()
        tasks: List[asyncio.Task] = []

        def accept(items: List[Any]) -> None:
            new = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                aid = aweme_id_of(item)
                if not aid or aid in st.items:
                    continue
                if limit and len(st.order) >= limit:
                    break
                st.items[aid] = item
                st.order.append(aid)
                new.append(item)
                if aid in known_ids:
                    st.known_run += 1
                    if stop_after_known and st.known_run >= stop_after_known:
                        st.up_to_date = True
                else:
                    st.known_run = 0
                if stop_before and not item.get("is_top"):
                    try:
                        if 0 < int(item.get("create_time") or 0) < stop_before:
                            st.date_passed = True
                    except (TypeError, ValueError):
                        pass
            if new:
                st.last_change = time.monotonic()
                if not st.author_name:
                    author = new[0].get("author") if isinstance(new[0].get("author"), dict) else {}
                    st.author_name = str(author.get("nickname") or "")
                on_items(new)

        async def handle(response):
            url = response.url
            if POST_API in url:
                data = await self._json(response)
                if not isinstance(data, dict):
                    return
                st.responses += 1
                if "has_more" in data:
                    try:
                        st.has_more = int(data.get("has_more") or 0)
                    except (TypeError, ValueError):
                        st.has_more = None
                accept(data.get("aweme_list") or [])
            elif PROFILE_API in url:
                data = await self._json(response)
                user = data.get("user") if isinstance(data, dict) else None
                if isinstance(user, dict):
                    st.author_name = str(user.get("nickname") or st.author_name)
                    try:
                        st.reported_count = int(user.get("aweme_count"))
                    except (TypeError, ValueError):
                        pass
                    if user.get("secret") in (1, True) or user.get("private_status") in (1, True):
                        st.private = True

        def on_response(response):
            tasks.append(asyncio.ensure_future(handle(response)))

        page.on("response", on_response)
        result = ProfileResult(sec_uid=sec_uid)
        try:
            self.log("info", msg("browser.profile_opening"))
            await self._goto(page, f"https://www.douyin.com/user/{sec_uid}")
            await asyncio.sleep(2)
            if await self.wait_if_blocked(page, satisfied=lambda: bool(st.order)):
                await self._goto(page, f"https://www.douyin.com/user/{sec_uid}")
                await asyncio.sleep(2)

            # Sayfaya gömülü ilk gönderiler (bazı sürümlerde ilk sayfa böyle gelir).
            if not st.order:
                accept(await self._embedded_posts(page, ""))

            result.reason = await self._scroll_loop(page, st, limit, idle_seconds)

            # Hiç liste yanıtı yakalanamadıysa: sayfadaki bağlantılardan tek tek dene.
            if not st.order and result.reason not in ("cancel", "private", "empty"):
                ids = await self._ids_from_dom(page)
                if ids:
                    self.log("info", msg("browser.dom_fallback", n=len(ids)))
                    for aid in ids:
                        if self.cancel.is_set() or (limit and len(st.order) >= limit):
                            break
                        try:
                            accept([await self.get_post(aid, quiet=True)])
                        except BrowserError as exc:
                            self.log("warn", msg("engine.download_failed", name=aid, error=exc.message))
                    result.reason = "cancel" if self.cancel.is_set() else "end"
        finally:
            page.remove_listener("response", on_response)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        result.author_name = st.author_name
        result.reported_count = max(st.reported_count, 0)
        result.collected = len(st.order)
        result.private = st.private
        if st.private and not st.order:
            result.reason = "private"
        elif st.reported_count == 0 and not st.order:
            result.reason = "empty"
        return result

    async def _scroll_loop(self, page, st: _ProfileState, limit: int, idle_seconds: float) -> str:
        try:
            size = await page.evaluate("[window.innerWidth, window.innerHeight]")
            await page.mouse.move(size[0] * 0.6, size[1] * 0.7)
        except Exception:
            pass
        while True:
            if self.cancel.is_set():
                return "cancel"
            self._check_alive()
            if limit and len(st.order) >= limit:
                return "limit"
            if st.up_to_date:
                return "up_to_date"
            if st.date_passed:
                return "date_end"
            if st.has_more == 0 and st.responses > 0:
                return "end"
            if st.private and not st.order:
                return "private"
            if st.reported_count == 0 and time.monotonic() - st.last_change > 6:
                return "empty"
            if self.is_paused():
                while self.is_paused() and not self.cancel.is_set():
                    await asyncio.sleep(0.3)
                st.last_change = time.monotonic()
                continue
            before = len(st.order)
            if await self.wait_if_blocked(page, satisfied=lambda: len(st.order) > before):
                st.last_change = time.monotonic()
                continue
            await self._dismiss_popups(page)
            try:
                await page.mouse.wheel(0, 2400)
                await page.evaluate(
                    """() => {
                        window.scrollBy(0, 2400);
                        for (const el of document.querySelectorAll('[data-e2e="user-post-list"], [class*="scroll"], main')) {
                            if (el.scrollHeight > el.clientHeight + 50) el.scrollTop += 2400;
                        }
                    }"""
                )
            except Exception:
                pass
            await asyncio.sleep(1.3)
            if time.monotonic() - st.last_change > idle_seconds:
                if st.has_more == 1:
                    return "login_wall"
                return "stalled" if st.responses == 0 else "end"

    # ------------------------------------------------------------ koleksiyon, müzik, gündem, canlı
    async def fetch_json(self, url: str, page=None) -> Optional[Dict[str, Any]]:
        """Douyin'in kendi sayfasının içinden (çerezleriyle) istek atıp JSON döndürür."""
        page = page or self.page
        try:
            got = await page.evaluate(
                """async (u) => { try { const r = await fetch(u, {credentials: 'include'});
                    return [r.status, await r.text()]; } catch (e) { return [0, String(e)]; } }""",
                _rebase(url),
            )
        except Exception as exc:
            self.log("debug", f"fetch_json: {exc}")
            return None
        status, text = got
        try:
            data = json.loads(text)
        except Exception:
            self.log("debug", f"fetch_json {status}: {str(text)[:200]}")
            return None
        return data if isinstance(data, dict) else None

    async def _ensure_douyin_page(self, page) -> None:
        if not re.match(r"^https?://", page.url or "") or (
                "douyin.com" not in page.url and base_url() not in page.url) or "live.douyin.com" in page.url:
            await self._goto(page, "https://www.douyin.com/")
            await asyncio.sleep(2)
            await self.wait_if_blocked(page)

    async def collect_list(
        self,
        kind: str,
        list_id: str,
        *,
        limit: int,
        on_items: Callable[[List[Dict[str, Any]]], None],
    ) -> ProfileResult:
        """Koleksiyonun (MIX), müziğin (MUSIC) ya da gündemin (HOT) videolarını sayfa sayfa toplar."""
        self._check_alive()
        page = self.page
        await self._ensure_douyin_page(page)
        result = ProfileResult()
        seen: set = set()
        cursor = 0
        common = ("device_platform=webapp&aid=6383&channel=channel_pc_web&pc_client_type=1"
                  "&version_code=290100&version_name=29.1.0&cookie_enabled=true&platform=PC")
        empty_pages = 0
        for page_no in range(1, 1000):
            if self.cancel.is_set():
                result.reason = "cancel"
                break
            while self.is_paused() and not self.cancel.is_set():
                await asyncio.sleep(0.3)
            if kind == LIST_MIX:
                url = f"https://www.douyin.com/aweme/v1/web/mix/aweme/?mix_id={list_id}&cursor={cursor}&count=20&{common}"
            elif kind == LIST_MUSIC:
                url = f"https://www.douyin.com/aweme/v1/web/music/aweme/?music_id={list_id}&cursor={cursor}&count=20&{common}"
            else:
                url = f"https://www.douyin.com/aweme/v1/web/channel/hotspot?count=20&refresh_index={page_no}&{common}"
            data = await self.fetch_json(url, page)
            if data is None:
                if await self.wait_if_blocked(page):
                    continue
                result.reason = "stalled"
                break
            if data.get("status_code") not in (None, 0):
                self.log("debug", f"liste: {data.get('status_code')} {data.get('status_msg')}")
                result.reason = "stalled"
                break
            items = [x for x in (data.get("aweme_list") or []) if isinstance(x, dict)]
            new = []
            for item in items:
                aid = aweme_id_of(item)
                if not aid or aid in seen:
                    continue
                if limit and result.collected >= limit:
                    break
                if not is_gallery(item) and choose_video_urls(item.get("video") or {}) is None:
                    # gündem listesi video adreslerini şifreli verir: gönderinin kendi bilgisini iste
                    detail = await self.fetch_json(
                        f"https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={aid}&{common}", page)
                    full = (detail or {}).get("aweme_detail")
                    if isinstance(full, dict) and aweme_id_of(full) == aid:
                        item = full
                    await asyncio.sleep(0.3)
                seen.add(aid)
                result.collected += 1
                new.append(item)
            if new:
                if not result.author_name:
                    first = new[0]
                    if kind == LIST_MIX:
                        result.author_name = str((first.get("mix_info") or {}).get("mix_name") or "")
                        stat = (first.get("mix_info") or {}).get("statis") or {}
                        try:
                            result.reported_count = int(stat.get("updated_to_episode") or 0)
                        except (TypeError, ValueError):
                            pass
                    elif kind == LIST_MUSIC:
                        result.author_name = str((first.get("music") or {}).get("title") or "")
                on_items(new)
                empty_pages = 0
            else:
                empty_pages += 1
            if limit and result.collected >= limit:
                result.reason = "limit"
                break
            if kind == LIST_HOT:
                if empty_pages >= 2 or page_no >= 30:
                    result.reason = "end"
                    break
                await asyncio.sleep(0.8)
                continue
            if not int(data.get("has_more") or 0):
                result.reason = "end"
                break
            try:
                nxt = int(data.get("cursor") or 0)
            except (TypeError, ValueError):
                nxt = 0
            cursor = nxt if nxt > cursor else cursor + len(items)
            if not items:
                result.reason = "end"
                break
            await asyncio.sleep(0.8)
        if not result.collected and result.reason == "end":
            result.reason = "empty"
        return result

    async def live_room(self, web_rid: str) -> Dict[str, Any]:
        """Canlı yayın odasının durumu ve yayın adresleri: {status, title, nickname, flv: {kalite: adres}}.
        status 2 = yayında."""
        self._check_alive()
        page = self.page
        self.log("info", msg("browser.live_opening"))
        await self._goto(page, f"https://live.douyin.com/{web_rid}")
        await asyncio.sleep(2)
        await self.wait_if_blocked(page)
        url = ("https://live.douyin.com/webcast/room/web/enter/?aid=6383&app_name=douyin_web&live_id=1"
               "&device_platform=web&language=zh-CN&enter_from=web_live&browser_language=zh-CN"
               f"&browser_platform=Win32&browser_name=Chrome&browser_version=120&web_rid={web_rid}")
        data = await self.fetch_json(url, page)
        info: Dict[str, Any] = {"status": 0, "title": "", "nickname": "", "flv": {}}
        try:
            room = (data or {})["data"]["data"][0]
        except (KeyError, IndexError, TypeError):
            room = None
        user = ((data or {}).get("data") or {}).get("user") if isinstance((data or {}).get("data"), dict) else None
        if isinstance(user, dict):
            info["nickname"] = str(user.get("nickname") or "")
        if isinstance(room, dict):
            info["status"] = int(room.get("status") or 0)
            info["title"] = str(room.get("title") or "")
            owner = room.get("owner") if isinstance(room.get("owner"), dict) else {}
            info["nickname"] = info["nickname"] or str(owner.get("nickname") or "")
            stream = room.get("stream_url") if isinstance(room.get("stream_url"), dict) else {}
            flv = stream.get("flv_pull_url") if isinstance(stream.get("flv_pull_url"), dict) else {}
            info["flv"] = {str(k): str(v) for k, v in flv.items() if v}
        return info

    async def _dismiss_popups(self, page) -> bool:
        """Giriş yap kutusu gibi kaydırmayı engelleyen pencereyi kapatır. Kapattıysa True."""
        try:
            result = await page.evaluate(DISMISS_JS)
        except Exception:
            return False
        if isinstance(result, dict) and result.get("clicked"):
            self.log("info", msg("browser.popup_closed"))
            return True
        if isinstance(result, dict) and result.get("found"):
            # X bulunamadı: Esc dene. (Pencerenin dışına tıklamayı bilerek denemiyoruz: sayfadaki bir bağlantıya
            # denk gelip programı başka sayfaya götürebilir.)
            try:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.4)
                if not (await page.evaluate(DISMISS_JS) or {}).get("found"):
                    self.log("info", msg("browser.popup_closed"))
                    return True
            except Exception:
                pass
        return False

    async def _ids_from_dom(self, page) -> List[str]:
        try:
            hrefs = await page.evaluate(
                "() => [...document.querySelectorAll('a[href]')].map(a => a.getAttribute('href'))"
            )
        except Exception:
            return []
        ids: List[str] = []
        for href in hrefs or []:
            m = re.search(r"/(?:video|note)/(\d{15,22})", href or "")
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
        return ids

    # ------------------------------------------------------------ indirme yedeği
    async def download_via_browser(self, url: str, headers: Dict[str, str]) -> Optional[tuple]:
        """Normal indirme reddedilirse tarayıcının kendi bağlantısıyla dener."""
        if self.context is None:
            return None
        try:
            response = await self.context.request.get(url, headers=headers, timeout=120000)
            if response.ok:
                body = await response.body()
                content_type = response.headers.get("content-type", "")
                if body and not content_type.startswith(("text/", "application/json")):
                    return body, content_type
        except Exception:
            return None
        return None

    # ------------------------------------------------------------ giriş
    async def login_session(self) -> None:
        """Kullanıcının isteğe bağlı olarak Douyin'e giriş yapması için pencereyi açık tutar."""
        page = self.page
        await self._goto(page, "https://www.douyin.com/")
        self.log("info", msg("browser.login_open"))
        while not page.is_closed() and not self.cancel.is_set():
            await asyncio.sleep(1)
