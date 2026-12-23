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

USERNAME = os.environ["SITE_USERNAME"]
PASSWORD = os.environ["SITE_PASSWORD"]
RAW_DATE = os.environ["TARGET_DATE"]  # e.g., "25-December-2026"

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
        # Wait for the page's initial default load to finish
        await page.wait_for_timeout(3000)

        # 3. Select date and verify headerDutyInfo actually updates (retry up to 3 times)
        header_duty = ""
        for attempt in range(1, 4):
            print(f"3. Selecting date (attempt {attempt}/3)...")
            await select_dropdown_smart(frame, '//*[@id="yearSelect"]', year)
            await page.wait_for_timeout(1000)
            await select_dropdown_smart(frame, '//*[@id="monthSelect"]', month)
            await page.wait_for_timeout(1000)

            await wait_for_date_option(frame, '//*[@id="dateSelect"]', day)
            await select_dropdown_smart(frame, '//*[@id="dateSelect"]', day)

            # Wait 10 seconds after selecting date before proceeding with further actions
            print("   Waiting 10 seconds for dashboard data to finish loading...")
            await page.wait_for_timeout(10000)

            header_duty = (await frame.locator('xpath=//*[@id="headerDutyInfo"]').inner_text()).strip()
            print(f"   Header Duty Info after attempt {attempt}: {header_duty}")

            if day in header_duty:
                break
            print(f"   [!] Expected '{day}' in header, retrying...")
            await page.wait_for_timeout(1500)

        if day not in header_duty:
            print(f"   [WARNING] Proceeding even though header shows '{header_duty}' instead of '{day}'")

        print("4. Copying main table...")
        main_table = await extract_table(frame, '//*[@id="tableSection"]/div[2]/table')

        print("5. Opening Popup 1...")
        await safe_click(frame, '//*[@id="summaryCards"]/div[10]/button')
        await page.wait_for_timeout(1000)
        popup1_data = await extract_modal_list(frame, '//*[@id="deploymentModalList"]')
        await safe_click(frame, '//*[@id="deploymentModal"]/div/div[1]/button')
        await page.wait_for_timeout(800)

        print("6. Opening Popup 2...")
        await safe_click(frame, '//*[@id="summaryCards"]/div[9]/button')
        await page.wait_for_timeout(1000)
        popup2_data = await extract_modal_list(frame, '//*[@id="deploymentModalList"]')
        await safe_click(frame, '//*[@id="deploymentModal"]/div/div[1]/button')
        await page.wait_for_timeout(800)

        print("7. Logging out...")
        await safe_click(frame, '//*[@id="dashboardPage"]/div/div[1]/button')
        await page.wait_for_timeout(1000)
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

    # Current timestamp in IST (e.g., "23-12-2026 07:05:12 PM IST")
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
