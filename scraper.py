import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials
from playwright.async_api import async_playwright

URL = "https://script.google.com/macros/s/AKfycbyipayfIkl9KS5zTDjXxc0ENaCagPk42zwkS81bkvErBz3a3SudO-bNaP1r3gqvtYx0pg/exec"
SPREADSHEET_ID = "1Kh2v6GRqyB5OGw4vOAgu_aE7SGCNW7fUz-ZjmK8dJi4"
WORKSHEET_NAME = "scraped data"

# Labels to look for inside #summaryCards to dynamically build the button XPath
POPUP_1_KEYWORDS = ["CHANGE"]
POPUP_2_KEYWORDS = ["LEAVE"]

USERNAME = os.environ["SITE_USERNAME"]
PASSWORD = os.environ["SITE_PASSWORD"]
RAW_DATE = os.environ["TARGET_DATE"]  # e.g., "27-December-2026"

IST = timezone(timedelta(hours=5, minutes=30))


def split_date(raw_date):
    dt = datetime.strptime(raw_date.strip(), "%d-%B-%Y")
    return str(dt.year), dt.strftime("%B"), dt.strftime("%d-%m-%Y")


async def find_frame_with_xpath(page, xpath, timeout_sec=30):
    end_time = asyncio.get_event_loop().time() + timeout_sec
    while asyncio.get_event_loop().time() < end_time:
        for frame in page.frames:
            try:
                if await frame.locator(f"xpath={xpath}").count() > 0:
                    return frame
            except Exception:
                pass
        await asyncio.sleep(0.5)
    raise TimeoutError(f"Could not find element {xpath} in any frame.")


async def safe_click(frame, xpath, retries=3):
    for attempt in range(retries):
        try:
            btn = frame.locator(f"xpath={xpath}")
            await btn.wait_for(state="visible", timeout=15000)
            await btn.click(timeout=10000)
            return
        except Exception as e:
            if attempt == retries - 1:
                raise e
            await asyncio.sleep(1.5)


async def select_dropdown_smart(frame, xpath, target):
    loc = frame.locator(f"xpath={xpath}")
    await loc.wait_for(state="visible", timeout=15000)
    options = await loc.evaluate(
        """sel => [...sel.options].map(o => ({
            value: o.value,
            text: o.text.trim()
        }))"""
    )

    target_lower = target.strip().lower()
    for o in options:
        if o["text"].lower() == target_lower or o["value"].lower() == target_lower:
            await loc.select_option(value=o["value"])
            await loc.dispatch_event("input")
            await loc.dispatch_event("change")
            print(f"   [OK] {xpath} -> '{o['text']}' (value='{o['value']}')")
            return
    raise ValueError(f"Could not find option '{target}' in {xpath}. Sample: {options[:5]}")


async def wait_for_date_option(frame, xpath, target_date_str, timeout_sec=20):
    end_time = asyncio.get_event_loop().time() + timeout_sec
    loc = frame.locator(f"xpath={xpath}")
    while asyncio.get_event_loop().time() < end_time:
        texts = await loc.evaluate("sel => [...sel.options].map(o => o.text.trim())")
        if target_date_str in texts:
            return
        await asyncio.sleep(0.4)
    raise TimeoutError(f"Timed out waiting for '{target_date_str}' in {xpath}")


async def wait_for_header_date(frame, target_day, timeout_sec=15):
    """Polls headerDutyInfo every 0.5s and returns immediately once the date updates."""
    end_time = asyncio.get_event_loop().time() + timeout_sec
    header_loc = frame.locator('xpath=//*[@id="headerDutyInfo"]')
    while asyncio.get_event_loop().time() < end_time:
        text = (await header_loc.inner_text()).strip()
        if target_day in text:
            return text
        await asyncio.sleep(0.5)
    return (await header_loc.inner_text()).strip()


async def wait_for_cards_to_settle(frame, stable_checks=2, interval=1.0, timeout_sec=12):
    """Waits until #summaryCards text stops changing across consecutive checks."""
    end_time = asyncio.get_event_loop().time() + timeout_sec
    last_snapshot = None
    stable_count = 0
    while asyncio.get_event_loop().time() < end_time:
        current = await frame.evaluate(
            """() => [...document.querySelectorAll('#summaryCards > div')]
                .map(c => (c.innerText || '').replace(/\\s+/g, ' ').trim())
                .join('|')"""
        )
        if current and current == last_snapshot:
            stable_count += 1
            if stable_count >= stable_checks:
                return
        else:
            stable_count = 0
            last_snapshot = current
        await asyncio.sleep(interval)


async def wait_for_table_to_settle(frame, xpath, stable_checks=2, interval=1.0, timeout_sec=12):
    """Waits until the main table HTML/text stops changing across consecutive checks."""
    end_time = asyncio.get_event_loop().time() + timeout_sec
    loc = frame.locator(f"xpath={xpath}")
    await loc.wait_for(state="visible", timeout=15000)
    last_snapshot = None
    stable_count = 0
    while asyncio.get_event_loop().time() < end_time:
        current = await loc.evaluate("el => el.innerText.trim()")
        if current and current == last_snapshot:
            stable_count += 1
            if stable_count >= stable_checks:
                return
        else:
            stable_count = 0
            last_snapshot = current
        await asyncio.sleep(interval)


async def find_card_xpath_by_label(frame, keywords):
    """
    Scans #summaryCards > div and returns the exact XPath for the button
    (e.g. '//*[@id="summaryCards"]/div[8]/button') whose card matches keywords.
    """
    result = await frame.evaluate(
        """(keywords) => {
            const cards = [...document.querySelectorAll('#summaryCards > div')];
            const labels = cards.map(c => (c.innerText || '').replace(/\\s+/g, ' ').trim());
            for (let i = 0; i < cards.length; i++) {
                const text = labels[i].toLowerCase();
                if (keywords.some(k => text.includes(k.toLowerCase()))) {
                    const btn = cards[i].querySelector('button');
                    if (btn) {
                        return {
                            xpath: `//*[@id="summaryCards"]/div[${i + 1}]/button`,
                            label: labels[i],
                            labels
                        };
                    }
                }
            }
            return { xpath: null, label: null, labels };
        }""",
        keywords,
    )
    if result["xpath"]:
        print(f"   [FOUND] {keywords} -> {result['xpath']} ({result['label']})")
    else:
        print(f"   [MISS] No card matched {keywords}. Available cards:")
        for idx, lbl in enumerate(result["labels"]):
            print(f"      div[{idx + 1}]: {lbl}")
    return result["xpath"]


async def wait_for_modal_title(frame, keywords, timeout_sec=10):
    """
    Waits until #deploymentModal is visible and its header text contains
    one of the expected keywords (prevents reading stale modal content).
    """
    modal = frame.locator('xpath=//*[@id="deploymentModal"]')
    await modal.wait_for(state="visible", timeout=timeout_sec * 1000)

    end_time = asyncio.get_event_loop().time() + timeout_sec
    last_title = ""
    while asyncio.get_event_loop().time() < end_time:
        last_title = await frame.evaluate(
            """() => {
                const m = document.getElementById('deploymentModal');
                if (!m) return '';
                const hdr = m.querySelector('h1, h2, h3, h4, .modal-title, div:first-child > div:first-child');
                return (hdr ? hdr.innerText : m.innerText.split('\\n')[0] || '')
                    .replace(/\\s+/g, ' ')
                    .trim();
            }"""
        )
        if any(k.lower() in last_title.lower() for k in keywords):
            return last_title
        await asyncio.sleep(0.3)
    return last_title


async def extract_table(frame, xpath):
    container = frame.locator(f"xpath={xpath}")
    await container.wait_for(state="visible", timeout=15000)
    return await container.evaluate(
        """el => {
            const rows = [];
            el.querySelectorAll('tr').forEach(tr => {
                const cells = [...tr.querySelectorAll('th, td')].map(c => c.innerText.trim());
                if (cells.length > 0 && cells.some(c => c !== '')) rows.push(cells);
            });
            return rows;
        }"""
    )


async def extract_modal_list(frame, xpath):
    container = frame.locator(f"xpath={xpath}")
    await container.wait_for(state="visible", timeout=15000)
    return await container.evaluate(
        """el => {
            const rows = [];
            [...el.children].forEach(child => {
                const parts = child.innerText
                    .split('\\n')
                    .map(s => s.trim())
                    .filter(Boolean);
                if (parts.length > 0) rows.push(parts);
            });
            return rows;
        }"""
    )


async def scrape_all(raw_date):
    year, month, day = split_date(raw_date)
    print(f"Target Date -> Raw: '{raw_date}' | Year: {year} | Month: {month} | Day: {day}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        print("1. Opening website...")
        await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        frame = await find_frame_with_xpath(page, '//*[@id="userId"]')

        print("2. Logging in...")
        await frame.locator('xpath=//*[@id="userId"]').fill(USERNAME)
        await frame.locator('xpath=//*[@id="password"]').fill(PASSWORD)
        await frame.locator('xpath=//*[@id="loginPage"]/div/button').click()

        await frame.locator('xpath=//*[@id="yearSelect"]').wait_for(state="visible", timeout=30000)
        await page.wait_for_timeout(1500)

        # 3. Select date and poll headerDutyInfo (retries up to 3 times if needed)
        header_duty = ""
        for attempt in range(1, 4):
            print(f"3. Selecting date (attempt {attempt}/3)...")
            await select_dropdown_smart(frame, '//*[@id="yearSelect"]', year)
            await select_dropdown_smart(frame, '//*[@id="monthSelect"]', month)

            await wait_for_date_option(frame, '//*[@id="dateSelect"]', day)
            await select_dropdown_smart(frame, '//*[@id="dateSelect"]', day)

            header_duty = await wait_for_header_date(frame, day, timeout_sec=12)
            print(f"   Header Duty Info after attempt {attempt}: {header_duty}")

            if day in header_duty:
                await page.wait_for_timeout(1500)
                break
            print(f"   [!] Expected '{day}' in header, retrying...")

        print("4a. Waiting for summary cards and main table to stabilize...")
        await wait_for_cards_to_settle(frame)
        await wait_for_table_to_settle(frame, '//*[@id="tableSection"]/div[2]/table')

        print("4b. Copying main table...")
        main_table = await extract_table(frame, '//*[@id="tableSection"]/div[2]/table')
        print(f"   [TABLE] Rows extracted: {len(main_table)}")

        print("4c. Detecting XPaths for CHANGE and LEAVE cards...")
        change_xpath = await find_card_xpath_by_label(frame, POPUP_1_KEYWORDS)
        leave_xpath = await find_card_xpath_by_label(frame, POPUP_2_KEYWORDS)

        print("5. Opening Popup 1 (CHANGE)...")
        popup1_data = []
        if change_xpath:
            await safe_click(frame, change_xpath)
            modal_title = await wait_for_modal_title(frame, POPUP_1_KEYWORDS, timeout_sec=10)
            await page.wait_for_timeout(800)
            popup1_data = await extract_modal_list(frame, '//*[@id="deploymentModalList"]')
            print(f"   [MODAL 1] Title: '{modal_title}' | Rows: {len(popup1_data)} | Sample: {popup1_data[:2]}")
            await safe_click(frame, '//*[@id="deploymentModal"]/div/div[1]/button')
            await frame.locator('xpath=//*[@id="deploymentModal"]').wait_for(state="hidden", timeout=5000)
            await page.wait_for_timeout(800)
        else:
            print("   [INFO] CHANGE card not present for this date.")

        print("6. Opening Popup 2 (LEAVE)...")
        popup2_data = []
        if leave_xpath:
            # Re-check if closing Popup 1 reset the dashboard / hid LEAVE
            check_leave = await find_card_xpath_by_label(frame, POPUP_2_KEYWORDS)
            if not check_leave:
                print("   [!] LEAVE card disappeared — re-selecting Year/Month/Date to restore cards...")
                await select_dropdown_smart(frame, '//*[@id="yearSelect"]', year)
                await select_dropdown_smart(frame, '//*[@id="monthSelect"]', month)
                await wait_for_date_option(frame, '//*[@id="dateSelect"]', day)
                await select_dropdown_smart(frame, '//*[@id="dateSelect"]', day)
                await wait_for_header_date(frame, day, timeout_sec=12)
                await wait_for_cards_to_settle(frame)
                check_leave = await find_card_xpath_by_label(frame, POPUP_2_KEYWORDS)

            target_leave_xpath = check_leave or leave_xpath
            await safe_click(frame, target_leave_xpath)
            modal_title = await wait_for_modal_title(frame, POPUP_2_KEYWORDS, timeout_sec=10)
            await page.wait_for_timeout(800)
            popup2_data = await extract_modal_list(frame, '//*[@id="deploymentModalList"]')
            print(f"   [MODAL 2] Title: '{modal_title}' | Rows: {len(popup2_data)} | Sample: {popup2_data[:2]}")
            await safe_click(frame, '//*[@id="deploymentModal"]/div/div[1]/button')
            await page.wait_for_timeout(400)
        else:
            print("   [INFO] LEAVE card not present for this date.")

        print("7. Logging out...")
        await safe_click(frame, '//*[@id="dashboardPage"]/div/div[1]/button')
        await browser.close()

    return {
        "header_duty": header_duty,
        "main_table": main_table,
        "popup1": popup1_data,
        "popup2": popup2_data,
    }


def write_to_sheet(result):
    sa_info = json.loads(os.environ["GCP_SA_KEY"])
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds = Credentials.from_service_account_info(sa_info, scopes=scopes)
    gc = gspread.authorize(creds)

    sh = gc.open_by_key(SPREADSHEET_ID)
    ws = sh.worksheet(WORKSHEET_NAME)

    popup1_col = [[" ".join(row)] for row in result["popup1"]]
    popup2_col = [[" ".join(row)] for row in result["popup2"]]

    main_rows = result["main_table"]
    max_main_cols = max(len(r) for r in main_rows) if main_rows else 0
    main_padded = [r + [""] * (max_main_cols - len(r)) for r in main_rows]

    last_scraped = datetime.now(IST).strftime("%d-%m-%Y %I:%M:%S %p IST")

    ws.clear()
    updates = [
        {
            "range": "A1:D1",
            "values": [["Header Duty Info", result["header_duty"], "Last Scraped", last_scraped]],
        },
        {"range": "A3", "values": main_padded},
        {"range": "L2", "values": [["POPUP 1"]]},
        {"range": "L3", "values": popup1_col},
        {"range": "M2", "values": [["POPUP 2"]]},
        {"range": "M3", "values": popup2_col},
    ]
    ws.batch_update(updates, value_input_option="USER_ENTERED")


if __name__ == "__main__":
    data = asyncio.run(scrape_all(RAW_DATE))
    write_to_sheet(data)
    print("Successfully updated Google Sheet!")
