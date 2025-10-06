# ig_scanner.py
import asyncio
import time
import sys, json
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

STORAGE_FILE = "storage_state.json"
BASE = "https://www.instagram.com"
SCROLL_PAUSE = 0.8  # jeda antar scroll untuk mengurangi deteksi
MAX_SCROLLS = 200   # batas aman agar tidak infinite loop

def login_and_save_state():
    """Buka browser agar kamu bisa login manual sekali; simpan storage state ke file."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)  # headful supaya kamu bisa input 2FA
        context = browser.new_context()
        page = context.new_page()
        page.goto(BASE + "/accounts/login/")
        print("Silakan login di window yang terbuka. Setelah selesai, tekan Enter di terminal.")
        input("Tekan Enter setelah selesai login (masukkan 2FA jika diminta di browser)...")
        # cek login dengan membuka homepage
        page.goto(BASE + "/")
        time.sleep(2)
        # simpan storage (cookies + localStorage)
        context.storage_state(path=STORAGE_FILE)
        print(f"Storage saved to {STORAGE_FILE}")
        browser.close()

def load_context_from_storage(playwright):
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context(storage_state=STORAGE_FILE, locale="en-US")
    return context

def is_private_or_blocked(page):
    """Deteksi apakah akun private dan akun kita tidak follow (pesan biasanya muncul di profile)."""
    try:
        # Tekst yang muncul di profil private: "This Account is Private"
        el = page.locator("text=This Account is Private")
        return el.count() > 0
    except PlaywrightTimeout:
        return False

def get_user_id_from_profile(page):
    """Ambil user id dari HTML (fallback) — tidak selalu diperlukan."""
    try:
        content = page.content()
        # di tag <script type="application/ld+json"> biasanya ada user id for some pages
        # ini fallback; kalau perlu bisa parsing json embedded
        return None
    except Exception:
        return None
    
def close_popups(page):
    try:
        page.click('button:has-text("Not Now")', timeout=3000)
        print("Popup 'Not Now' ketutup")
    except:
        pass
    try:
        page.click('div[role="dialog"] button:has-text("Cancel")', timeout=3000)
        print("Popup dialog ketutup")
    except:
        pass

def open_follow_modal(page, which="followers"):
    assert which in ("followers", "following")
    try:
        page.click(f'a[href$="/{which}/"]', force=True, timeout=5000)
        # sekarang modal followers/following isinya bukan <ul> tapi div.scrollable
        page.wait_for_selector("div[role='dialog'] div[style*='overflow']", timeout=7000)
        print(f"Modal {which} kebuka")

        page.wait_for_selector("div[role='dialog']")

        html = page.query_selector("div[role='dialog']").inner_html()
        print(html[:1000])  # print 1000 karakter pertama

        return True
    except Exception as e:
        print(f"Gagal buka modal {which}:", e)
        page.screenshot(path=f"error_{which}.png")
        return False

# ----- letakkan ini menggantikan fungsi extract_usernames_from_modal lama -----
from urllib.parse import urlparse

def _normalize_username_from_href(href: str):
    """Normalisasi href jadi username (lower, tanpa @, tanpa query, tanpa slash)."""
    if not href:
        return None
    # jika full url, ambil path
    if href.startswith("http://") or href.startswith("https://"):
        path = urlparse(href).path
    else:
        path = href
    path = path.split("?")[0].strip("/")  # hapus query + slash di pinggir
    if not path:
        return None
    username = path.split("/")[0]         # ambil segmen pertama
    username = username.lstrip("@").strip().lower()
    return username or None

def extract_usernames_from_modal(page, max_items=1000):
    """
    Ambil username unik dari modal (preserve order).
    Mengandalkan href pada <a href="/username/"> untuk konsistensi.
    """
    page.wait_for_selector("div[role='dialog']")
    modal = page.query_selector("div[role='dialog']")

    usernames = []
    seen = set()
    last_count = 0
    same_count_rounds = 0

    while True:
        # ambil semua <a ...> di dialog
        items = page.query_selector_all("div[role='dialog'] a[href]")
        for item in items:
            href = item.get_attribute("href") or ""
            username = _normalize_username_from_href(href)
            if username and username not in seen:
                seen.add(username)
                usernames.append(username)

        # debug print (bisa dihapus nanti)
        print(f"Loaded {len(usernames)} usernames...")

        if len(usernames) >= max_items:
            break

        # scroll modal (usahakan mouse wheel di area modal agar IG load lebih banyak)
        try:
            box = modal.bounding_box()
            if box:
                page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                page.mouse.wheel(0, 600)
            else:
                page.keyboard.press("PageDown")
        except Exception:
            # fallback ke evaluate scroll pada container bila perlu
            try:
                scrollable = page.query_selector("div[role='dialog'] div[style*='maxHeight'], div[role='dialog'] div[style*='overflow']")
                if scrollable:
                    page.evaluate("el => el.scrollTop = el.scrollTop + 400", scrollable)
                else:
                    page.keyboard.press("PageDown")
            except:
                pass

        page.wait_for_timeout(1200)

        # stop if nothing new after a few attempts
        if len(usernames) == last_count:
            same_count_rounds += 1
        else:
            same_count_rounds = 0
        last_count = len(usernames)

        if same_count_rounds >= 4:
            break

    return usernames[:max_items]
# ---------------------------------------------------------------------------

def scrape_follow_list(page, max_count=1000):
    selector_scroll = "div[role='dialog'] div[style*='overflow']"
    scrollable = page.query_selector(selector_scroll)
    users = set()

    while len(users) < max_count:
        items = page.query_selector_all("div[role='dialog'] a[role='link'][href*='/']")
        for item in items:
            href = item.get_attribute("href")
            if href and href.startswith("/") and href.count("/") == 2:
                username = href.strip("/")
                users.add(username)
        # scroll ke bawah
        page.evaluate("(el) => el.scrollBy(0, el.scrollHeight)", scrollable)
        page.wait_for_timeout(1000)
        if len(items) >= max_count:
            break

    return list(users)[:max_count]

def fetch_follow_lists(target_username, max_followers=None, max_following=None):
    """Main routine: return followers and following lists (or None if not accessible)."""
    with sync_playwright() as p:
        # load context using saved storage
        try:
            context = load_context_from_storage(p)
        except Exception as e:
            raise RuntimeError("Storage state tidak ditemukan. Jalankan login_and_save_state() dulu.") from e

        page = context.new_page()
        page.goto(f"{BASE}/{target_username}/", timeout=15000)
        time.sleep(2)

        # deteksi private
        if is_private_or_blocked(page):
            print("Akun private atau dibatasi untuk akun ini.")
            context.close()
            return None, None

        close_popups(page)

        # followers
        followers = []
        if open_follow_modal(page, "followers"):
            followers = extract_usernames_from_modal(page, max_items=max_followers)
            # tutup modal (klik X)
            try:
                page.click("div[role='dialog'] svg[aria-label='Close']", force=True)
            except:
                pass
            time.sleep(1)

        # following
        following = []
        if open_follow_modal(page, "following"):
            following = extract_usernames_from_modal(page, max_items=max_following)
            try:
                page.click("div[role='dialog'] svg[aria-label='Close']", force=True)
            except:
                pass

        context.close()
        return followers, following
    
        page.screenshot(path=f"debug_{which}.png")

if __name__ == "__main__":
    # jalankan sekali untuk login manual:
    if len(sys.argv) >= 2 and sys.argv[1] == "login":
        login_and_save_state()
        sys.exit(0)

    # contoh usage: python ig_scanner.py targetusername
    if len(sys.argv) < 2:
        print("Usage: python ig_scanner.py <target_username>")
        print("First run: python ig_scanner.py login  -> login manual dan simpan storage_state.json")
        sys.exit(1)

    target = sys.argv[1]
    print("Fetching for", target)
    followers, following = fetch_follow_lists(target, max_followers=1000, max_following=1000)
        # --- setelah fetch_follow_lists dipanggil ---
    if followers is None:
        print("Tidak bisa mengakses follower/following — kemungkinan akun private atau dibatasi.")
    else:
        # pastikan followers & following sudah berupa list username ter-normalisasi dan unik
        followers_unique = followers
        following_unique = following

        # buat set untuk cek keanggotaan cepat
        followers_set = set(followers_unique)
        following_set = set(following_unique)

        # mutuals: yang ada di keduanya (urut mengikuti urutan 'following' agar konsisten)
        mutuals = [u for u in following_unique if u in followers_set]

        # not_following_back: yang kamu follow tapi tidak follow balik
        not_following_back = [u for u in following_unique if u not in followers_set]

        # only_followers: yang hanya follower (mereka follow kamu, tapi kamu gak follow balik)
        only_followers = [u for u in followers_unique if u not in following_set]

        print("Followers (unique):", len(followers_unique))
        print("Following (unique):", len(following_unique))
        print("Mutuals:", len(mutuals))
        print("Not following back:", len(not_following_back))

        # Simpan ke results.json rapi
        results = {
            "username": target,
            "followers_count": len(followers_unique),
            "following_count": len(following_unique),
            "followers": followers_unique,
            "following": following_unique,
            "mutuals": mutuals,
            "not_following_back": not_following_back,
            "only_followers": only_followers
        }

        with open("results.json", "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)

        print("Hasil scan tersimpan di results.json ✅")