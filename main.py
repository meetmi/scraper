"""
Multi-site car scraper — main entrypoint (Chrome for Testing version)
=========================================================================
Supports:
    - webuycars.co.za
    - cars.co.za
    - autotrader.co.za

Add new sites by implementing a SiteAdapter subclass in adapters/
and registering it in adapters/__init__.py.

Firestore target document:
    scrape_config/car_scrape_targets

Modes:
    python scraper.py            -> normal scrape run; after every page scraped it
                                    re-checks some older cars for stale listings
                                    (see --cleanup-mode for other behaviours)
    python scraper.py --watch    -> worker for the admin page: manual "add car
                                    by link" and "remove sold cars" requests
                                    (Firestore collection: scrape_requests)
"""

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import time
import uuid
import argparse
from datetime import datetime, UTC
from urllib.parse import urlparse

import requests

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from selenium import webdriver
from selenium.common.exceptions import WebDriverException, InvalidSessionIdException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from adapters import get_adapter


# =============================================================================
# Paths
# =============================================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

# Chrome for Testing + matching ChromeDriver, unzipped next to this file.
#   Windows : chrome-win64\\chrome.exe        and chromedriver-win64\\chromedriver.exe
#   Mac     : chrome-mac-x64\\Google Chrome for Testing.app   and chromedriver-mac-x64/chromedriver
if os.name == "nt":
    CHROME_PATH = os.path.join(BASE_DIR, "chrome-win64", "chrome.exe")
    DRIVER_PATH = os.path.join(BASE_DIR, "chromedriver-win64", "chromedriver.exe")
else:
    CHROME_PATH = os.path.join(
        BASE_DIR,
        "chrome-mac-x64",
        "Google Chrome for Testing.app",
        "Contents",
        "MacOS",
        "Google Chrome for Testing",
    )
    DRIVER_PATH = os.path.join(
        BASE_DIR,
        "chromedriver-mac-x64",
        "chromedriver",
    )

FIREBASE_CREDENTIALS = os.path.join(BASE_DIR, "nram2.json")

SELENIUM_PROFILE = os.path.join(BASE_DIR, ".selenium_profile")

LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)


# =============================================================================
# Logging
# =============================================================================

_run_ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
LOG_FILE = os.path.join(LOG_DIR, f"run_{_run_ts}.log")

_fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")

_console_handler = logging.StreamHandler()
_console_handler.setFormatter(_fmt)

_file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(_fmt)

logger = logging.getLogger()
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(_console_handler)
logger.addHandler(_file_handler)


# =============================================================================
# Firebase
# =============================================================================

if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(FIREBASE_CREDENTIALS))

db = firestore.client()


# =============================================================================
# Scraper settings
# =============================================================================

FLUSH_EVERY = 10
MAX_PAGES_OVERRIDE = None  # set by --max-pages
PAGE_LOAD_TIMEOUT = 60
SCRIPT_TIMEOUT = 60


# =============================================================================
# Vehicle makes
# =============================================================================

MAKES = [
    "Toyota", "BMW", "Ford", "Mercedes-Benz", "Mercedes", "Audi",
    "Volkswagen", "VW", "Nissan", "Honda", "Hyundai", "Kia", "Mazda",
    "Isuzu", "Chevrolet", "Renault", "Suzuki", "Jeep", "Volvo",
    "Land Rover", "Lexus", "Porsche", "Mini", "Peugeot", "Mitsubishi",
    "Subaru", "Fiat", "Jaguar", "Haval", "Chery", "Mahindra", "Opel",
    "Alfa Romeo",
]


# =============================================================================
# Chrome helpers
# =============================================================================

def get_binary_version(path: str) -> str:
    try:
        result = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=15,
        )
        return result.stdout.strip() or result.stderr.strip()
    except Exception as exc:
        return f"Unable to determine version: {exc}"


def check_chrome_installation():
    logger.info("🔍 Checking Chrome installation...")

    if not os.path.isfile(CHROME_PATH):
        raise FileNotFoundError(f"Chrome for Testing not found:\n{CHROME_PATH}")

    if not os.path.isfile(DRIVER_PATH):
        raise FileNotFoundError(f"ChromeDriver not found:\n{DRIVER_PATH}")

    if not os.access(DRIVER_PATH, os.X_OK):
        logger.info("🔧 ChromeDriver is not executable. Fixing permissions...")
        os.chmod(DRIVER_PATH, 0o755)

    logger.info(f"   Chrome exists : {CHROME_PATH}")
    logger.info(f"   Driver exists : {DRIVER_PATH}")

    chrome_version = get_binary_version(CHROME_PATH)
    driver_version = get_binary_version(DRIVER_PATH)

    logger.info(f"   Chrome       : {chrome_version}")
    logger.info(f"   ChromeDriver : {driver_version}")

    return chrome_version, driver_version


def clean_selenium_profile(profile_dir: str = SELENIUM_PROFILE):
    if os.path.exists(profile_dir):
        logger.info(f"🧹 Removing old Selenium profile: {profile_dir}")
        try:
            shutil.rmtree(profile_dir)
        except Exception as exc:
            logger.warning(f"⚠️ Could not completely remove Selenium profile: {exc}")


def create_driver(profile_dir: str = SELENIUM_PROFILE):
    check_chrome_installation()
    clean_selenium_profile(profile_dir)
    os.makedirs(profile_dir, exist_ok=True)

    logger.info("=" * 70)
    logger.info("🌐 STARTING CHROME")
    logger.info(f"   Chrome     : {CHROME_PATH}")
    logger.info(f"   Driver     : {DRIVER_PATH}")
    logger.info(f"   Profile    : {profile_dir}")
    logger.info("=" * 70)

    options = Options()
    options.binary_location = CHROME_PATH
    options.add_argument("--headless")
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-breakpad")
    options.add_argument("--disable-component-update")
    options.add_argument("--disable-default-apps")
    options.add_argument("--disable-features=Translate,MediaRouter")
    options.add_argument("--disable-hang-monitor")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--disable-prompt-on-repost")
    options.add_argument("--disable-sync")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--window-size=1920,1080")

    # Deliberately NOT setting --remote-debugging-port. ChromeDriver's
    # own log recommends letting it use its default pipe-based
    # communication channel instead of forcing TCP.

    options.add_argument(
        "--user-agent=Mozilla/5.0 "
        "(Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 "
        "(KHTML, like Gecko) "
        "Chrome/150.0.0.0 "
        "Safari/537.36"
    )
    options.add_argument("--log-level=3")
    options.add_argument("--disable-session-crashed-bubble")

    prefs = {
        "profile.default_content_setting_values.notifications": 2,
        "profile.default_content_setting_values.geolocation": 2,
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
    }
    options.add_experimental_option("prefs", prefs)
    options.add_experimental_option("excludeSwitches", ["enable-automation"])

    service = Service(
        executable_path=DRIVER_PATH,
        log_output=os.path.join(LOG_DIR, "chromedriver.log"),
    )

    driver = None

    try:
        logger.info("🚀 Launching ChromeDriver...")
        driver = webdriver.Chrome(service=service, options=options)
        logger.info("✅ Chrome WebDriver started successfully.")

        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
        driver.set_script_timeout(SCRIPT_TIMEOUT)

        try:
            driver.set_window_size(1920, 1080)
        except Exception:
            pass

        logger.info("🔎 Testing Chrome session...")
        current_url = driver.current_url
        logger.info(f"✅ Chrome session OK | current_url={current_url}")

        return driver

    except Exception:
        logger.exception("❌ Chrome WebDriver failed to start.")

        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass

        logger.error(f"Check ChromeDriver log: {os.path.join(LOG_DIR, 'chromedriver.log')}")
        raise


# =============================================================================
# Shared helpers
# =============================================================================

def extract_year(title: str = "") -> int | None:
    if not title:
        return None
    match = re.search(r"\b(19|20)\d{2}\b", title)
    return int(match.group()) if match else None


def extract_make(title: str = "") -> str | None:
    if not title:
        return None
    title_lower = title.lower()
    sorted_makes = sorted(MAKES, key=len, reverse=True)
    for make in sorted_makes:
        pattern = r"\b" + re.escape(make.lower()) + r"\b"
        if re.search(pattern, title_lower):
            return make
    return None


def extract_model(title: str = "") -> str | None:
    if not title:
        return None
    parts = title.strip().split()
    if not parts:
        return None
    if re.match(r"^(19|20)\d{2}$", parts[0]):
        parts.pop(0)
    make = extract_make(title)
    if make:
        make_words = make.split()
        for word in make_words:
            if parts and parts[0].lower() == word.lower():
                parts.pop(0)
    return parts[0] if parts else None


def parse_price(p) -> int | None:
    if p is None or isinstance(p, bool):
        return None
    if isinstance(p, (int, float)):
        return int(p)
    cleaned = re.sub(r"[^\d]", "", str(p))
    return int(cleaned) if cleaned else None


def parse_mileage(m) -> int | None:
    if m is None or isinstance(m, bool):
        return None
    if isinstance(m, (int, float)):
        return int(m)
    cleaned = re.sub(r"[^\d]", "", str(m))
    return int(cleaned) if cleaned else None


def parse_engine_size(e) -> int | None:
    if e is None or isinstance(e, bool):
        return None
    if isinstance(e, (int, float)):
        return int(e)
    cleaned = re.sub(r"[^\d]", "", str(e))
    return int(cleaned) if cleaned else None


def today_sast() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def encode_label(label: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", label)


# =============================================================================
# Canonical car schema
# =============================================================================

def build_canonical_car(item: dict, run_id: str) -> dict:
    title = item.get("title", "")
    mileage = item.get("mileage")
    color = item.get("color")
    engine_size = item.get("engineSize")

    images = item.get("imageUrls", [])
    if not isinstance(images, list):
        images = []

    branch = item.get("branch")
    nav_url = item.get("navigationUrl")
    stock_id = item.get("stock_id")

    scraped_date = datetime.now(UTC).strftime("%d-%m-%y")

    make = item.get("make") or extract_make(title)
    model = item.get("model") or extract_model(title)
    year = item.get("year") or extract_year(title) or None

    return {
        "id": stock_id or "",
        "externalId": stock_id or None,
        "title": title,
        "description": item.get("description"),
        "make": make,
        "model": model,
        "variant": item.get("variant"),
        "year": year,
        "price": parse_price(item.get("price")),
        "currency": "ZAR",
        "bodyType": item.get("bodyType"),
        "fuelType": item.get("fuelType"),
        "transmission": item.get("transmission"),
        "drivetrain": None,
        "engineSize": parse_engine_size(engine_size),
        "enginePower": None,
        "cylinders": None,
        "doors": item.get("doors"),
        "seats": None,
        "mileage": parse_mileage(mileage),
        "mileageUnit": ("KM" if mileage and "km" in str(mileage).lower() else None),
        "condition": item.get("condition", "Used"),
        "serviceHistory": None,
        "accidentHistory": None,
        "ownersCount": None,
        "color": color,
        "interiorColor": None,
        "exteriorColor": color,
        "paintType": None,
        "upholstery": None,
        "features": item.get("features", []),
        "safetyFeatures": [],
        "comfortFeatures": [],
        "techFeatures": [],
        "fuelConsumption": None,
        "fuelEfficiency": None,
        "range": None,
        "emissionClass": None,
        "location": (branch or item.get("location") or "South Africa"),
        "city": item.get("city"),
        "province": item.get("province"),
        "country": "South Africa",
        "coordinates": None,
        "dealershipName": (item.get("dealerName") or branch),
        "sellerType": item.get("sellerType", "Dealer"),
        "priceType": "Fixed",
        "priceNegotiable": None,
        "priceHistory": None,
        "marketValueEstimate": None,
        "images": images,
        "imageCount": len(images),
        "videoUrl": None,
        "has360View": False,
        "sourceUrl": nav_url,
        "navigationUrl": nav_url,
        "listingSource": item.get("listingSource", "unknown"),
        "targetLabel": item.get("targetLabel"),
        "runId": run_id,
        "scrapedAt": firestore.SERVER_TIMESTAMP,
        "scrapedDate": scraped_date,
        "createdAt": datetime.now(UTC).isoformat(),
        "updatedAt": None,
        "listedAt": None,
        "popularityScore": None,
        "clickCount": 0,
        "viewCount": 0,
        "conversionScore": None,
        "boostScore": None,
        "freshnessScore": None,
        "dealScore": None,
        "aiSummary": None,
        "aiTags": [],
        "riskFlags": [],
        "priceInsight": None,
        "recommendedUseCase": None,
        "category": "car",
        "subCategory": None,
        "vehicleType": "car",
        "segment": None,
        "usageType": None,
        "raw": item,
    }


# =============================================================================
# Firestore helpers
# =============================================================================

def get_targets() -> list[dict]:
    doc = db.collection("scrape_config").document("car_scrape_targets").get()

    if not doc.exists:
        logger.error("❌ scrape_config/car_scrape_targets not found in Firestore.")
        return []

    data = doc.to_dict() or {}
    targets = data.get("targets", [])
    enabled = [t for t in targets if t.get("enabled", True)]

    logger.info(f"📋 Loaded {len(enabled)} enabled target(s) from Firestore.")
    return enabled


def get_start_page(label: str) -> int | None:
    ref = db.collection("scrape_progress").document(encode_label(label))
    doc = ref.get()

    if not doc.exists:
        return 1

    data = doc.to_dict() or {}

    if data.get("exhausted"):
        logger.info(f"⏭️ '{label}' already exhausted — skipping.")
        return None

    return int(data.get("lastPageScraped", 0)) + 1


def save_progress(label: str, last_page_scraped: int, exhausted: bool):
    db.collection("scrape_progress").document(encode_label(label)).set({
        "label": label,
        "lastPageScraped": last_page_scraped,
        "exhausted": exhausted,
        "date": today_sast(),
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

    logger.info(f"📌 Progress: '{label}' | lastPage={last_page_scraped} | exhausted={exhausted}")


def find_existing_car_ref(stock_id, source):
    if not stock_id or not source:
        return None
    query = (
        db.collection("cars")
        .where(filter=FieldFilter("externalId", "==", stock_id))
        .where(filter=FieldFilter("listingSource", "==", source))
        .limit(1)
    )
    for doc in query.stream():
        return doc.reference
    return None


def upsert_car(item: dict, run_id: str):
    """Insert or update one car. Returns (doc_id, created, canonical_car)."""
    car = build_canonical_car(item, run_id)
    ref = find_existing_car_ref(car["externalId"], car["listingSource"])

    if ref is None:
        ref = db.collection("cars").document()
        if not car["id"]:
            car["id"] = ref.id
        ref.set(car)
        return ref.id, True, car

    # Existing car: refresh scraped data but keep its history/counters.
    for key in ("createdAt", "clickCount", "viewCount"):
        car.pop(key, None)
    car["updatedAt"] = datetime.now(UTC).isoformat()
    ref.set(car, merge=True)
    return ref.id, False, car


def save_cars_to_firestore(cars: list[dict], run_id: str):
    saved = 0
    for item in cars:
        try:
            upsert_car(item, run_id)
            saved += 1
        except Exception:
            logger.exception(f"❌ Could not save car {item.get('stock_id', '?')}")
    logger.info(f"✅ Saved {saved} car(s) to Firestore.")
    return saved


# =============================================================================
# Stale listing cleanup (reuses the SAME driver as the scraping run —
# no second Chrome process, no profile/resource conflicts)
# =============================================================================

REQUEST_TIMEOUT = 15

CLEANUP_AUDIT_LOG = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "logs", "cleanup_deleted_audit.log",
)

# NOTE: "404" was removed from this list. It matched ordinary page text
# (prices, IDs) and caused live cars to be treated as sold.
GONE_PHRASES = [
    "no longer available", "listing not found", "vehicle not found",
    "this vehicle has been sold", "page not found",
]

HOMEPAGE_URLS = {
    "https://www.webuycars.co.za",
    "https://www.webuycars.co.za/buy-a-car",
    "https://www.cars.co.za",
    "https://www.cars.co.za/usedcars",
    "https://www.autotrader.co.za",
}


def quick_check(url: str):
    """
    Fast plain-HTTP check, before falling back to the browser.
    Returns True (exists), False (gone), or None (inconclusive).
    """
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/150.0.0.0 Safari/537.36"
                )
            },
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        logger.warning(f"   ⚠️ Request failed for {url}: {exc}")
        return None

    if resp.status_code in (404, 410):
        return False

    if resp.status_code != 200:
        return None

    if resp.url.rstrip("/") in HOMEPAGE_URLS:
        return False

    page_text = resp.text.lower()

    if any(phrase in page_text for phrase in GONE_PHRASES):
        return False

    return None


def browser_check_webuycars(driver, url: str) -> bool:
    driver.get(url)
    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.XPATH, "//div[contains(text(), 'Make:')]"))
        )
        return True
    except Exception:
        return False


def browser_check_carsza(driver, url: str) -> bool:
    driver.get(url)
    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "[class*='price'], [class*='Price']"))
        )
        return True
    except Exception:
        return False


BROWSER_CHECKERS = {
    "webuycars": browser_check_webuycars,
    "carsza": browser_check_carsza,
}


CLEANUP_STATE_DOC = ("scrape_config", "cleanup_state")

# How the cleanup is spread over runs (see get_cleanup_mode):
#   inline = after every page scraped, re-check that target's older cars
#   full   = once at the end of the run, sweep every car in the database
INLINE_CLEANUP_LIMIT = 20  # stale checks after every page that adds cars
FULL_CLEANUP_LIMIT = 1000
CLEANUP_RECHECK_DAYS = 1  # re-check a car at most once per day


def get_cleanup_mode(requested: str = "auto") -> str:
    """
    'inline', 'full' or 'both' are used as given. 'auto' alternates between
    inline and full on every run, remembered in Firestore
    (scrape_config/cleanup_state).
    """
    if requested in ("inline", "full", "both"):
        return requested

    last = None
    try:
        snap = db.collection(CLEANUP_STATE_DOC[0]).document(CLEANUP_STATE_DOC[1]).get()
        if snap.exists:
            last = (snap.to_dict() or {}).get("lastMode")
    except Exception:
        logger.exception("⚠️ Could not read cleanup state - starting with inline.")

    mode = "full" if last == "inline" else "inline"

    try:
        db.collection(CLEANUP_STATE_DOC[0]).document(CLEANUP_STATE_DOC[1]).set(
            {"lastMode": mode, "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True,
        )
    except Exception:
        logger.exception("⚠️ Could not save cleanup state.")

    return mode


def browser_exists_twice(checker, driver, url: str) -> bool:
    """Only report 'gone' when two browser checks in a row agree."""
    if checker(driver, url):
        return True
    time.sleep(3)
    return bool(checker(driver, url))


def cleanup_stale_cars(
    driver,
    confirm: bool,
    limit: int | None = None,
    recheck_after_days: int = CLEANUP_RECHECK_DAYS,
    restart_every: int = 200,
    sources: list[str] | None = None,
    target_label: str | None = None,
    scope: str = "all cars",
):
    """
    Checks cars not scraped today and removes ones whose source listing no
    longer exists. Reuses the driver already open from the main run.

    sources / target_label narrow which cars are checked (used for the quick
    "inline" pass right after a target added new cars).

    Cars are checked oldest-check-first, so a big backlog is worked through
    fairly across runs. A car checked within `recheck_after_days` is skipped.

    Safety: a car only counts as gone when the plain HTTP check says so, or two
    browser checks in a row agree. Deletions happen at the end, and are skipped
    entirely if more than MAX_GONE_RATIO of the checked cars look gone (usually
    means the site is blocking us).

    Chrome is recycled every `restart_every` browser checks, and once more if
    it crashes.

    Returns (driver, removed): the current (possibly recreated) driver so the
    caller can close the right one, and how many cars were removed.
    """
    today = datetime.now(UTC).strftime("%d-%m-%y")
    recheck_cutoff = datetime.now(UTC).timestamp() - (recheck_after_days * 86400)

    logger.info("=" * 70)
    logger.info("🧹 STALE LISTING CLEANUP")
    logger.info(f"   Scope          : {scope}")
    logger.info(f"   Mode           : {'DELETE (auto)' if confirm else 'DRY RUN (no deletes)'}")
    logger.info(f"   Today          : {today}")
    logger.info(f"   Recheck after  : {recheck_after_days} day(s)")
    logger.info(f"   Chrome restart : every {restart_every} browser checks")
    logger.info("=" * 70)

    query = db.collection("cars")
    if sources:
        if len(sources) == 1:
            query = query.where(filter=FieldFilter("listingSource", "==", sources[0]))
        else:
            query = query.where(filter=FieldFilter("listingSource", "in", list(sources)))
    if target_label:
        query = query.where(filter=FieldFilter("targetLabel", "==", target_label))

    docs = list(query.stream())

    ranked = []
    skipped_recently_checked = 0

    for doc in docs:
        data = doc.to_dict() or {}

        if data.get("scrapedDate") == today:
            continue

        last_checked_ts = 0.0
        last_checked = data.get("lastCleanupCheck")

        if last_checked is not None:
            try:
                last_checked_ts = last_checked.timestamp()
                if last_checked_ts > recheck_cutoff:
                    skipped_recently_checked += 1
                    continue
            except AttributeError:
                last_checked_ts = 0.0

        ranked.append((last_checked_ts, doc))

    ranked.sort(key=lambda pair: pair[0])
    candidates = [doc for _, doc in ranked]

    logger.info(
        f"📋 {len(docs)} cars in scope | "
        f"{len(candidates)} eligible (not scraped today, not recently checked) | "
        f"{skipped_recently_checked} skipped (checked within last {recheck_after_days}d)."
    )

    effective_limit = limit if limit is not None else FULL_CLEANUP_LIMIT

    if len(candidates) > effective_limit:
        candidates = candidates[:effective_limit]
        logger.info(
            f"   Capped to {effective_limit} for this pass — "
            f"the rest is picked up on future runs."
        )

    checked = 0
    kept = 0
    gone = []
    skipped_no_url = 0
    skipped_no_checker = 0
    browser_checks_since_restart = 0
    chrome_restarts = 0

    for doc in candidates:
        data = doc.to_dict() or {}

        url = data.get("navigationUrl") or data.get("sourceUrl")
        source = data.get("listingSource", "")
        title = data.get("title", "unknown")

        if not url:
            skipped_no_url += 1
            continue

        checked += 1

        exists = quick_check(url)

        if exists is None:
            checker = BROWSER_CHECKERS.get(source)

            if not checker:
                logger.warning(f"   ⚠️ No checker for source '{source}' ({doc.id}) — skipping.")
                skipped_no_checker += 1
                continue

            # Proactively recycle Chrome before it destabilizes.
            if browser_checks_since_restart >= restart_every:
                logger.info(
                    f"   🔄 Restarting Chrome after {restart_every} browser "
                    f"checks (preventive, avoids long-session crashes)..."
                )

                try:
                    driver.quit()
                except Exception as exc:
                    logger.warning(f"   ⚠️ Error quitting Chrome for restart: {exc}")

                try:
                    driver = create_driver()
                    chrome_restarts += 1
                    browser_checks_since_restart = 0
                    logger.info("   ✅ Chrome restarted successfully.")
                except Exception:
                    logger.exception(
                        "❌ Could not restart Chrome mid-cleanup. Stopping this cleanup pass early."
                    )
                    break

            try:
                exists = browser_exists_twice(checker, driver, url)
                browser_checks_since_restart += 1
            except InvalidSessionIdException:
                logger.error(
                    "❌ Chrome session died mid-cleanup (invalid session id). "
                    "Attempting one restart before giving up on this pass..."
                )

                try:
                    driver = create_driver()
                    chrome_restarts += 1
                    browser_checks_since_restart = 0
                    logger.info("   ✅ Chrome restarted after crash — continuing.")

                    try:
                        exists = browser_exists_twice(checker, driver, url)
                        browser_checks_since_restart += 1
                    except Exception as retry_exc:
                        logger.warning(
                            f"   ⚠️ Retry after restart also failed for {doc.id}: {retry_exc}"
                        )
                        continue

                except Exception:
                    logger.exception(
                        "❌ Could not restart Chrome after crash. Stopping this cleanup pass early."
                    )
                    break
            except WebDriverException as exc:
                if "invalid session id" in str(exc).lower() or "chrome not reachable" in str(exc).lower():
                    logger.error(
                        f"❌ Chrome appears to have crashed mid-cleanup: {exc}. "
                        "Stopping this cleanup pass early."
                    )
                    break
                logger.warning(f"   ⚠️ Browser check failed for {doc.id}: {exc}")
                continue
            except Exception as exc:
                logger.warning(f"   ⚠️ Browser check failed for {doc.id}: {exc}")
                continue

        if exists:
            kept += 1
            try:
                doc.reference.update({"lastCleanupCheck": firestore.SERVER_TIMESTAMP})
            except Exception as exc:
                logger.warning(f"   ⚠️ Could not update lastCleanupCheck for {doc.id}: {exc}")
            continue

        gone.append((doc, title, url))

    # ---- Decide what to do with the cars that look gone -----------------------
    decided = kept + len(gone)
    blocked = decided >= MIN_CHECKED_FOR_RATIO and (len(gone) / decided) > MAX_GONE_RATIO

    removed = 0

    if blocked:
        logger.warning(
            f"⚠️ {len(gone)} of {decided} checked cars look gone (over "
            f"{int(MAX_GONE_RATIO * 100)}%). The site is probably blocking the "
            f"scraper, so NOTHING was removed this pass."
        )
    else:
        for doc, title, url in gone:
            if confirm:
                try:
                    doc.reference.delete()
                except Exception as exc:
                    logger.warning(f"   ⚠️ Could not delete {doc.id}: {exc}")
                    continue

                logger.info(f"   🗑️ Removed: '{title}' ({doc.id}) — {url}")

                try:
                    with open(CLEANUP_AUDIT_LOG, "a", encoding="utf-8") as f:
                        f.write(f"{datetime.now().isoformat()} | {doc.id} | {title} | {url}\n")
                except Exception as exc:
                    logger.warning(f"   ⚠️ Could not write audit log entry: {exc}")
            else:
                logger.info(f"   🔎 Would remove: '{title}' ({doc.id}) — {url}")

            removed += 1

    logger.info("=" * 70)
    logger.info("🏁 CLEANUP FINISHED")
    logger.info(f"   Scope                : {scope}")
    logger.info(f"   Checked this pass    : {checked}")
    logger.info(f"   Kept (still live)    : {kept}")
    logger.info(f"   {'Removed' if confirm else 'Would remove'}         : {removed}")
    logger.info(f"   Skipped (no URL)     : {skipped_no_url}")
    logger.info(f"   Skipped (no checker) : {skipped_no_checker}")
    logger.info(f"   Skipped (recent)     : {skipped_recently_checked}")
    logger.info(f"   Chrome restarts      : {chrome_restarts}")
    logger.info("=" * 70)

    if not confirm and removed > 0:
        logger.info("ℹ️  Dry run — nothing deleted.")

    return driver, removed


# =============================================================================
# Adapter wrapper helpers
# =============================================================================

def scrape_listing_page(adapter, base_url: str, page_number: int):
    try:
        result = adapter.scrape_listing_page(base_url, page_number)

        if not result:
            return [], False

        cars_on_page, has_results = result

        if cars_on_page is None:
            cars_on_page = []

        return cars_on_page, bool(has_results)

    except Exception:
        logger.exception(f"❌ Listing page failed | page={page_number} | url={base_url}")
        return [], False


def scrape_detail_page(adapter, car: dict):
    return adapter.scrape_detail_page(car)


# =============================================================================
# MANUAL IMPORT + STOCK CHECK  (used by --watch)
# =============================================================================

REQUESTS_COLLECTION = "scrape_requests"
WATCH_PROFILE = os.path.join(BASE_DIR, ".selenium_profile_watch")
WATCH_IDLE_QUIT_SECONDS = 600

SITE_HOSTS = {
    "carsza": "cars.co.za",
    "webuycars": "webuycars.co.za",
    "autotrader": "autotrader.co.za",
}

# Image hosts each adapter already filters on.
SITE_IMAGE_HOSTS = {
    "carsza": "img-ik.cars.co.za",
    "webuycars": "photos.webuycars.co.za",
    "autotrader": "img.autotrader.co.za",
}

# Price selectors: carsza/autotrader come from the adapters; webuycars is a guess
# based on the listing card (.price-text span) and may need adjusting.
PRICE_SELECTORS = {
    "carsza": ["h3.vehicle-price", "[class*='price']"],
    "autotrader": ["h2[class*='e-price__']"],
    "webuycars": [".price-text span", "[class*='price-text']", "[class*='price']"],
}

# Only phrases that can't plausibly appear on a live listing.
SAFE_GONE_PHRASES = [
    "no longer available",
    "listing not found",
    "vehicle not found",
    "this vehicle has been sold",
]

# If more than this share of checked cars look gone, assume we're being
# blocked / the site is down and delete nothing.
MAX_GONE_RATIO = 0.4
MIN_CHECKED_FOR_RATIO = 10


# ---- URL helpers -------------------------------------------------------------

def clean_listing_url(url: str) -> str:
    """Drop query string and fragment (tracking params etc.)."""
    p = urlparse(url.strip())
    return f"{p.scheme}://{p.netloc}{p.path}"


def stock_id_from_url(site: str, url: str):
    """Same rules the adapters use to build stock_id from a listing URL."""
    path = urlparse(url).path
    if site == "carsza":
        m = re.search(r"/(\d{6,})(?:/|$)", path)
        return m.group(1) if m else None
    if site == "autotrader":
        m = re.search(r"/(\d{5,})(?:/|$)", path)
        return m.group(1) if m else None
    if site == "webuycars":
        # /buy-a-car/<make>/<model>/<stock_id>
        seg = [s for s in path.split("/") if s]
        return seg[-1] if len(seg) >= 4 and seg[0] == "buy-a-car" else None
    return None


# ---- Reading title / price / images from an already-loaded detail page --------
# The adapters' scrape_detail_page() only reads specs; title, price and images
# normally come from the listing card, which a pasted link doesn't have.

def _jsonld_items(driver) -> list[dict]:
    items: list[dict] = []
    try:
        blobs = driver.execute_script(
            "return Array.from(document.querySelectorAll("
            "'script[type=\"application/ld+json\"]')).map(s => s.textContent);"
        )
    except Exception:
        return items

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            items.append(node)
            graph = node.get("@graph")
            if isinstance(graph, list):
                walk(graph)

    for blob in blobs or []:
        try:
            walk(json.loads(blob))
        except Exception:
            pass
    return items


def _meta(driver, prop: str):
    try:
        el = driver.find_element(
            By.CSS_SELECTOR, f'meta[property="{prop}"], meta[name="{prop}"]'
        )
        return (el.get_attribute("content") or "").strip() or None
    except Exception:
        return None


def _clean_title(text):
    if not text:
        return None
    text = re.sub(r"\s*[|\-–—]\s*(cars\.co\.za|autotrader|webuycars).*$", "", text, flags=re.I)
    text = re.sub(r"\s+for sale\b.*$", "", text, flags=re.I)
    text = re.sub(r"^\s*(used|new)\s+", "", text, flags=re.I)
    return text.strip() or None


def fill_from_loaded_page(driver, site: str, car: dict) -> None:
    """Fill title / price / images from the page currently loaded in `driver`."""
    ld = [
        i for i in _jsonld_items(driver)
        if any(t in str(i.get("@type", "")) for t in ("Vehicle", "Car", "Product"))
    ]
    ld0 = ld[0] if ld else {}

    # ---- title
    if not car.get("title"):
        h1 = None
        try:
            h1 = driver.find_element(By.TAG_NAME, "h1").text
        except Exception:
            pass
        for candidate in (ld0.get("name"), h1, _meta(driver, "og:title"), driver.title):
            cleaned = _clean_title(candidate if isinstance(candidate, str) else None)
            if cleaned:
                car["title"] = cleaned
                break

    # webuycars last resort: build it from the URL + registration year
    if not car.get("title") and site == "webuycars":
        seg = [s for s in urlparse(car["navigationUrl"]).path.split("/") if s]
        if len(seg) >= 4:
            year_match = re.search(r"\b(19|20)\d{2}\b", car.get("registrationYear") or "")
            parts = [
                year_match.group() if year_match else "",
                seg[1].replace("-", " "),
                seg[2].replace("-", " "),
            ]
            car["title"] = " ".join(p for p in parts if p)

    # ---- price
    if not car.get("price"):
        offers = ld0.get("offers")
        if isinstance(offers, list):
            offers = offers[0] if offers else None
        price = offers.get("price") if isinstance(offers, dict) else None
        price = price or _meta(driver, "product:price:amount") or _meta(driver, "og:price:amount")

        if not price:
            for sel in PRICE_SELECTORS.get(site, []):
                for el in driver.find_elements(By.CSS_SELECTOR, sel)[:5]:
                    txt = el.text.strip()
                    if re.search(r"\d{4,}", re.sub(r"[\s,.]", "", txt)):
                        price = txt
                        break
                if price:
                    break
        if price:
            car["price"] = price

    # ---- images
    if not car.get("imageUrls"):
        imgs: list[str] = []

        def add(src):
            if isinstance(src, str) and src.startswith("http") and src not in imgs:
                imgs.append(src)

        ld_img = ld0.get("image")
        for src in ld_img if isinstance(ld_img, list) else [ld_img]:
            add(src.get("url") if isinstance(src, dict) else src)
        add(_meta(driver, "og:image"))

        if len(imgs) < 2:  # gallery fallback (may include "similar cars" photos)
            host = SITE_IMAGE_HOSTS.get(site, "")
            for img in driver.find_elements(By.TAG_NAME, "img"):
                src = img.get_attribute("src") or img.get_attribute("data-src")
                if src and host in src:
                    add(src)
                if len(imgs) >= 10:
                    break

        car["imageUrls"] = imgs


def dump_page_for_debug(driver, name: str):
    try:
        path = os.path.join(LOG_DIR, f"{name}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(driver.page_source)
        logger.info(f"💾 Page HTML saved for debugging: {path}")
    except Exception as exc:
        logger.warning(f"Could not save debug HTML: {exc}")


# ---- Existence checks ---------------------------------------------------------

def quick_check_safe(url: str):
    """True = exists, False = definitely gone, None = unsure."""
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/150.0.0.0 Safari/537.36"},
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        logger.warning(f"   ⚠️ Request failed for {url}: {exc}")
        return None

    if resp.status_code in (404, 410):
        return False
    if resp.status_code != 200:
        return None
    if resp.url.rstrip("/") in HOMEPAGE_URLS:
        return False
    text = resp.text.lower()
    if any(p in text for p in SAFE_GONE_PHRASES):
        return False
    return None


def browser_check_autotrader(driver, url: str) -> bool:
    # Selector copied from the adapter's detail-page price fallback; unverified
    # as a "listing is live" signal, so run a dry run first.
    driver.get(url)
    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "h2[class*='e-price__']"))
        )
        return True
    except Exception:
        return False


# Kept separate from BROWSER_CHECKERS on purpose, so the OLD scheduled cleanup
# keeps skipping AutoTrader instead of deleting on an unverified check.
STOCK_CHECKERS = {**BROWSER_CHECKERS, "autotrader": browser_check_autotrader}


def listing_exists(driver, source: str, url: str) -> bool:
    """Conservative: only returns False when gone is confirmed twice."""
    quick = quick_check_safe(url)
    if quick is not None:
        return quick

    checker = STOCK_CHECKERS.get(source)
    if not checker:
        return True  # can't tell -> keep the car

    if checker(driver, url):
        return True
    time.sleep(3)
    return bool(checker(driver, url))


# ---- Request handlers ---------------------------------------------------------

def process_import_url(driver, req: dict, run_id: str) -> dict:
    site = req.get("site")
    host = SITE_HOSTS.get(site)
    if not host:
        raise ValueError(f"'{site}' isn't supported by the scraper.")

    raw = (req.get("url") or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme != "https" or (parsed.hostname or "").removeprefix("www.") != host:
        raise ValueError(f"That doesn't look like a {host} link.")

    url = clean_listing_url(raw)
    stock_id = stock_id_from_url(site, url)
    if not stock_id:
        raise ValueError("That looks like a search page. Paste the link to a single car's page.")

    if quick_check_safe(url) is False:
        raise ValueError("That listing is no longer available on the site.")

    adapter = get_adapter(site, driver)
    if not adapter:
        raise ValueError(f"No adapter registered for '{site}'.")

    seed = {
        "stock_id": stock_id,
        "navigationUrl": url,
        "listingSource": site,
        "imageUrls": [],
        "targetLabel": "manual",
    }

    # Adapter reads the specs (and loads the page); then we read title/price/images.
    enriched = scrape_detail_page(adapter, seed) or seed
    enriched["stock_id"] = stock_id
    enriched["navigationUrl"] = url
    enriched["listingSource"] = site
    enriched["targetLabel"] = "manual"
    fill_from_loaded_page(driver, site, enriched)

    # Does it look like a real, live listing?
    if site == "webuycars" and not any(
        enriched.get(k) for k in ("mileage", "variant", "transmission")
    ):
        dump_page_for_debug(driver, f"manual_import_{site}_{stock_id}")
        raise ValueError("Couldn't read this listing. It may have been sold or removed.")
    if not enriched.get("title"):
        dump_page_for_debug(driver, f"manual_import_{site}_{stock_id}")
        raise ValueError("Couldn't read this listing's title. It may be sold, or the page layout changed.")

    doc_id, created, car = upsert_car(enriched, run_id)
    images = car.get("images") or []
    missing = [name for name, ok in (("price", car.get("price")), ("photos", images)) if not ok]

    logger.info(f"{'🆕 Created' if created else '♻️ Updated'} car {doc_id} from {url} | missing={missing}")
    return {
        "carId": doc_id,
        "title": car.get("title"),
        "price": car.get("price"),
        "image": images[0] if images else None,
        "created": created,
        "missing": missing,
    }


def process_check_stock(driver, req: dict, ref) -> dict:
    site = req.get("site", "all")
    sources = list(SITE_HOSTS) if site == "all" else [site]
    if any(s not in SITE_HOSTS for s in sources):
        raise ValueError(f"'{site}' isn't supported by the scraper.")

    dry_run = bool(req.get("dryRun", True))
    today = datetime.now(UTC).strftime("%d-%m-%y")

    docs = list(
        db.collection("cars")
        .where(filter=FieldFilter("listingSource", "in", sources))
        .stream()
    )
    logger.info(f"🧹 Stock check | sources={sources} | cars={len(docs)} | dryRun={dry_run}")

    checked = kept = 0
    gone = []

    for doc in docs:
        data = doc.to_dict() or {}
        url = data.get("navigationUrl") or data.get("sourceUrl")

        if data.get("scrapedDate") == today or not url:
            continue  # freshly scraped, or nothing to check

        if listing_exists(driver, data.get("listingSource"), url):
            kept += 1
        else:
            gone.append((doc, url))
        checked += 1

        if checked % 25 == 0:
            ref.update({"result": {"checked": checked, "gone": len(gone), "removed": 0}})

    blocked = checked >= MIN_CHECKED_FOR_RATIO and (len(gone) / checked) > MAX_GONE_RATIO
    removed = 0

    if gone and not dry_run and not blocked:
        for doc, url in gone:
            title = (doc.to_dict() or {}).get("title", "unknown")
            doc.reference.delete()
            removed += 1
            logger.info(f"   🗑️ Removed: '{title}' ({doc.id}) - {url}")
            try:
                with open(CLEANUP_AUDIT_LOG, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now().isoformat()} | {doc.id} | {title} | {url}\n")
            except Exception as exc:
                logger.warning(f"   ⚠️ Could not write audit log entry: {exc}")

    result = {
        "checked": checked,
        "kept": kept,
        "gone": len(gone),
        "removed": removed,
        "dryRun": dry_run,
        "blocked": blocked,
    }
    if blocked:
        result["note"] = (
            "Too many listings looked gone, so nothing was deleted. "
            "The site may be blocking the scraper. Try again later."
        )
    return result


@firestore.transactional
def _claim_request(transaction, ref):
    snap = ref.get(transaction=transaction)
    data = snap.to_dict() if snap.exists else None
    if not data or data.get("status") != "pending":
        return None
    transaction.update(ref, {"status": "processing", "startedAt": firestore.SERVER_TIMESTAMP})
    return data


def watch_requests():
    run_id = str(uuid.uuid4())
    pending = queue.Queue()

    logger.info("=" * 70)
    logger.info("👀 WATCH MODE - waiting for scrape_requests")
    logger.info("=" * 70)

    # Anything left "processing" from a crashed worker goes back in the queue.
    for stuck in (
        db.collection(REQUESTS_COLLECTION)
        .where(filter=FieldFilter("status", "==", "processing"))
        .stream()
    ):
        stuck.reference.update({"status": "pending"})

    def on_snapshot(docs, changes, read_time):
        for change in changes:
            if change.type.name == "ADDED":
                pending.put(change.document.id)

    listener = (
        db.collection(REQUESTS_COLLECTION)
        .where(filter=FieldFilter("status", "==", "pending"))
        .on_snapshot(on_snapshot)
    )

    driver = None
    last_used = time.time()

    try:
        while True:
            try:
                req_id = pending.get(timeout=30)
            except queue.Empty:
                if driver is not None and time.time() - last_used > WATCH_IDLE_QUIT_SECONDS:
                    logger.info("💤 Idle - closing Chrome until the next request.")
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    driver = None
                continue

            ref = db.collection(REQUESTS_COLLECTION).document(req_id)
            req = _claim_request(db.transaction(), ref)
            if req is None:
                continue  # already handled

            logger.info(f"📥 Request {req_id} | type={req.get('type')} | site={req.get('site')}")

            try:
                if driver is None:
                    driver = create_driver(WATCH_PROFILE)

                if req.get("type") == "import_url":
                    result = process_import_url(driver, req, run_id)
                elif req.get("type") == "check_stock":
                    result = process_check_stock(driver, req, ref)
                else:
                    raise ValueError(f"Unknown request type '{req.get('type')}'.")

                ref.update({
                    "status": "done",
                    "result": result,
                    "finishedAt": firestore.SERVER_TIMESTAMP,
                })

            except WebDriverException:
                logger.exception("❌ Chrome problem - restarting it for the next request.")
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = None
                ref.update({
                    "status": "error",
                    "error": "The browser crashed while loading the page. Please try again.",
                    "finishedAt": firestore.SERVER_TIMESTAMP,
                })

            except Exception as exc:
                logger.exception(f"❌ Request {req_id} failed.")
                ref.update({
                    "status": "error",
                    "error": str(exc)[:300],
                    "finishedAt": firestore.SERVER_TIMESTAMP,
                })

            last_used = time.time()

    except KeyboardInterrupt:
        logger.warning("🛑 Watcher stopped.")
    finally:
        listener.unsubscribe()
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


# =============================================================================
# Main
# =============================================================================

def run_cleanup_only(site: str | None = None):
    """Only the stale-car cleanup: no scraping at all."""
    logger.info("=" * 70)
    logger.info("🧹 CLEANUP ONLY (no scraping)")
    logger.info(f"   Log file : {LOG_FILE}")
    logger.info("=" * 70)

    driver = None
    try:
        driver = create_driver()
        driver, removed = cleanup_stale_cars(
            driver,
            confirm=CLEANUP_CONFIRM,
            limit=CLEANUP_LIMIT,
            sources=[site] if site else None,
            scope=f"{site} (cleanup only)" if site else "all cars (cleanup only)",
        )
        logger.info(f"✅ Cleanup only finished | {'removed' if CLEANUP_CONFIRM else 'would remove'}={removed}")
    except KeyboardInterrupt:
        logger.warning("🛑 Cleanup interrupted by user.")
    except Exception:
        logger.exception("❌ Cleanup-only run failed.")
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception as exc:
                logger.warning(f"⚠️ Error closing Chrome: {exc}")


def main():
    run_start = datetime.now()
    run_id = str(uuid.uuid4())

    logger.info("=" * 70)
    logger.info("🚦 RUN STARTED")
    logger.info(f"   Run ID   : {run_id}")
    logger.info(f"   Start    : {run_start.strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"   Log file : {LOG_FILE}")
    logger.info("=" * 70)

    driver = None

    total_cars_saved = 0
    targets_completed = 0
    targets_skipped = 0
    targets_failed = 0
    total_cars_removed = 0
    cleanup_mode = None

    try:
        targets = get_targets()

        if not targets:
            logger.error("❌ No enabled targets. Exiting.")
            return

        try:
            driver = create_driver()
        except Exception:
            logger.exception("❌ Could not start Chrome. Scraper cannot continue.")
            logger.error("ChromeDriver log should be here: %s", os.path.join(LOG_DIR, "chromedriver.log"))
            return

        if RUN_CLEANUP:
            cleanup_mode = get_cleanup_mode(CLEANUP_MODE)
            logger.info(f"🧹 Cleanup mode this run: {cleanup_mode}")

        for target in targets:
            label = target.get("label", "unknown")
            base_url = target.get("url", "")
            site = target.get("site", "carsza")

            try:
                max_pages = int(target.get("maxPages", 3))
            except (TypeError, ValueError):
                max_pages = 3

            if MAX_PAGES_OVERRIDE:
                max_pages = min(max_pages, MAX_PAGES_OVERRIDE)

            logger.info("-" * 70)
            logger.info(f"🎯 TARGET: '{label}' | site={site} | maxPages={max_pages}")

            if not base_url:
                logger.warning(f"⚠️ No URL for target '{label}' — skipping.")
                targets_skipped += 1
                continue

            try:
                adapter = get_adapter(site, driver)
            except Exception:
                logger.exception(f"❌ Failed to create adapter for site '{site}'.")
                targets_failed += 1
                continue

            if not adapter:
                logger.error(f"❌ No adapter registered for site '{site}'.")
                targets_failed += 1
                continue

            try:
                start_page = get_start_page(label)
            except Exception:
                logger.exception(f"❌ Could not read progress for '{label}'.")
                targets_failed += 1
                continue

            if start_page is None:
                logger.info(f"⏭️ Skipping '{label}' (already exhausted).")
                targets_skipped += 1
                continue

            end_page = start_page + max_pages - 1
            logger.info(f"   Pages    : {start_page}–{end_page}")

            last_page_scraped = start_page - 1
            exhausted = False

            cars_batch = []
            target_cars_saved = 0

            for page_number in range(start_page, end_page + 1):
                logger.info(f"📄 Scraping page {page_number}/{end_page}")

                cars_on_page, has_results = scrape_listing_page(adapter, base_url, page_number)

                logger.info(f"   Found {len(cars_on_page)} listing(s)")

                if not has_results:
                    exhausted = True
                    logger.info(f"🏁 '{label}' exhausted at page {page_number}")
                    break

                for car in cars_on_page:
                    navigation_url = car.get("navigationUrl")

                    try:
                        enriched = scrape_detail_page(adapter, car)

                        if enriched is None:
                            enriched = car

                        enriched["targetLabel"] = label
                        enriched.setdefault("listingSource", site)
                        cars_batch.append(enriched)

                        logger.info(f"   ✅ {enriched.get('stock_id', '?')} | page {page_number}")

                    except Exception as exc:
                        logger.warning(f"   ⚠️ Detail failed for {navigation_url}: {exc}")

                    if len(cars_batch) >= FLUSH_EVERY:
                        saved = save_cars_to_firestore(cars_batch, run_id)
                        target_cars_saved += saved
                        cars_batch = []

                last_page_scraped = page_number

                # Inline pass: after every page, re-check some of this target's
                # older cars (page, cleanup, page, cleanup...) to keep things balanced.
                if RUN_CLEANUP and cleanup_mode in ("inline", "both"):
                    if cars_batch:
                        saved = save_cars_to_firestore(cars_batch, run_id)
                        target_cars_saved += saved
                        cars_batch = []

                    try:
                        driver, removed = cleanup_stale_cars(
                            driver,
                            confirm=CLEANUP_CONFIRM,
                            limit=INLINE_CLEANUP_LIMIT if CLEANUP_LIMIT is None else CLEANUP_LIMIT,
                            sources=[site],
                            target_label=label,
                            scope=f"target '{label}' ({site}) after page {page_number}",
                        )
                        adapter.driver = driver  # Chrome may have been restarted
                        total_cars_removed += removed
                    except Exception:
                        logger.exception(f"❌ Inline cleanup failed for '{label}'.")

            if cars_batch:
                saved = save_cars_to_firestore(cars_batch, run_id)
                target_cars_saved += saved
                cars_batch = []

            try:
                save_progress(label, last_page_scraped, exhausted)
            except Exception:
                logger.exception(f"❌ Failed to save progress for '{label}'.")

            total_cars_saved += target_cars_saved
            targets_completed += 1

            logger.info(
                f"   ✔ Done | cars={target_cars_saved} | "
                f"lastPage={last_page_scraped} | exhausted={exhausted}"
            )

        # ---------------------------------------------------------------------
        # Cleanup pass — reuses the SAME Chrome driver, right after
        # scraping finishes and before Chrome closes. Chrome may be
        # recycled internally by this function; capture the (possibly
        # new) driver so the finally block closes the right one.
        # ---------------------------------------------------------------------
        if RUN_CLEANUP and cleanup_mode in ("full", "both"):
            try:
                driver, removed = cleanup_stale_cars(
                    driver,
                    confirm=CLEANUP_CONFIRM,
                    limit=CLEANUP_LIMIT,
                    scope="all cars (full sweep)",
                )
                total_cars_removed += removed
            except Exception:
                logger.exception("❌ Cleanup pass failed.")

    except KeyboardInterrupt:
        logger.warning("🛑 Scraper interrupted by user.")

    except Exception:
        logger.exception("❌ Fatal scraper error.")

    finally:
        if driver is not None:
            logger.info("🛑 Closing Chrome...")
            try:
                driver.quit()
                logger.info("✅ Chrome closed.")
            except Exception as exc:
                logger.warning(f"⚠️ Error closing Chrome: {exc}")

        run_end = datetime.now()
        elapsed_str = str(run_end - run_start).split(".")[0]

        logger.info("=" * 70)
        logger.info("🏁 RUN FINISHED")
        logger.info(f"   Run ID     : {run_id}")
        logger.info(f"   Start      : {run_start.strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info(f"   End        : {run_end.strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info(f"   Duration   : {elapsed_str}")
        logger.info(f"   Cars saved : {total_cars_saved}")
        logger.info(f"   Cars removed: {total_cars_removed}")
        logger.info(f"   Targets ✔  : {targets_completed}")
        logger.info(f"   Targets ⏭  : {targets_skipped}")
        logger.info(f"   Targets ✗  : {targets_failed}")
        logger.info(f"   Log file   : {LOG_FILE}")
        logger.info("=" * 70)


# =============================================================================
# Entrypoint
# =============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Multi-site car scraper")
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run the request worker (manual imports + stock checks) instead of a scrape run.",
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Skip the stale-listing cleanup pass entirely (it runs by default after scraping).",
    )
    parser.add_argument(
        "--cleanup-dry-run",
        action="store_true",
        help="Report stale listings without deleting them (cleanup deletes automatically by default).",
    )
    parser.add_argument(
        "--cleanup-limit",
        type=int,
        default=None,
        help="Only check this many candidate cars during cleanup (useful for testing).",
    )

    parser.add_argument(
        "--cleanup-mode",
        choices=["auto", "inline", "full", "both"],
        default="inline",
        help=(
            "inline (default): after every page scraped, re-check some of that target's older "
            "cars (page, cleanup, page, cleanup...). full: sweep all cars once at the end. "
            "both: inline plus the full sweep. auto: alternate inline and full every run."
        ),
    )

    parser.add_argument(
        "--cleanup-only",
        action="store_true",
        help="Skip scraping completely and only run the stale-car cleanup (use with --cleanup-dry-run to test).",
    )
    parser.add_argument(
        "--cleanup-site",
        choices=["carsza", "webuycars", "autotrader"],
        default=None,
        help="With --cleanup-only: only check cars from this site.",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Cap the pages scraped per target in this run (e.g. --max-pages 1 for a quick test).",
    )

    args = parser.parse_args()

    if args.watch:
        watch_requests()
    elif args.cleanup_only:
        CLEANUP_CONFIRM = not args.cleanup_dry_run
        CLEANUP_LIMIT = args.cleanup_limit
        run_cleanup_only(args.cleanup_site)
    else:
        RUN_CLEANUP = not args.no_cleanup
        CLEANUP_CONFIRM = not args.cleanup_dry_run
        CLEANUP_LIMIT = args.cleanup_limit
        CLEANUP_MODE = args.cleanup_mode
        MAX_PAGES_OVERRIDE = args.max_pages

        main()