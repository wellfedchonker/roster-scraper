import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials
from playwright.async_api import async_playwright

URL = "https://script.google.com/macros/s/AKfycbyipayfIkl9KS5zTDjXxc0ENaCagPk42zwkS81bkvErBz3a3SudO-bNaP1r3gqvtYx0pg/exec"
SPREADSHEET_ID = "1Kh2v6GRqyB5OGw4vOAgu_aE7SGCNW7fUz-ZjmK8dJi4"
WORKSHEET_NAME = "scraped data"

POPUP_1_KEYWORDS = ["CHANGE"]
POPUP_2_KEYWORDS = ["LEAVE"]
TOTAL_KEYWORDS = ["TOTAL"]

USERNAME = os.environ["SITE_USERNAME"]
PASSWORD = os.environ["SITE_PASSWORD"]
RAW_DATE = os.environ["TARGET_DATE"]  # e.g., "27-December-2026"

IST = timezone(timedelta(hours=5, minutes=30))


def split_date(raw_date: str):
    dt = datetime.strptime(raw_date.strip(), "%d-%B-%Y")
    return str(dt.year), dt.strftime("%B"), dt.strftime("%d-%m-%Y")


def extract_first_int(text: str):
    m = re.search(r"\d+", text or "")
    return int(m.group()) if m else None


async def find_frame_with_xpath(page, xpath, timeout_sec=30):
    end_time = asyncio.get_event_loop().time() + timeout_sec
    while asyncio.get_event_loop().time() < end_time:
        for frame in page.frames:
            try:
                if await frame.locator(f"xpath={xpath}").count() > 0:
                    return frame
            except Exception:
                pass
        await asyncio.sleep(0.4)
    raise TimeoutError(f"Could not find element {xpath} in any frame.")


async def get_dashboard_snapshot(frame):
    """
    Captures the current state of the dashboard in a single JS call:
    selected dropdown values, header text, all summary cards, and main table size/signature.
    """
    return await frame.evaluate(
        """() => {
            const val = (id) => {
                const el = document.getElementById(id);
                return el && el.selectedIndex >= 0 ? el.options[el.selectedIndex].text.trim() : '';
            };
            const header = (document.getElementById('headerDutyInfo')?.innerText || '').trim();
            const cards = [...document.querySelectorAll('#summaryCards > div')].map((c, idx) => ({
                index: idx + 1,
                text: (c.innerText || '').replace(/\\s+/g, ' ').trim()
            }));
            const tableEl = document.querySelector('#tableSection table');
            const tableRows = tableEl ? tableEl.querySelectorAll('tr').length : 0;
            const tableSig = tableEl ? (tableEl.innerText || '').trim().slice(0, 120) : '';
            return {
                year: val('yearSelect'),
                month: val('monthSelect'),
                date: val('dateSelect'),
                header,
                cards,
                tableRows,
                tableSig
            };
        }"""
    )


async def select_dropdown_by_text(frame, elem_id, target_text):
    loc = frame.locator(f"xpath=//*[@id='{elem_id}']")
    await loc.wait_for(state="visible", timeout=15000)
    options = await loc.evaluate(
        "sel => [...sel.options].map(o => ({ value: o.value, text: o.text.trim() }))"
    )
    target_lower = target_text.strip().lower()
    for o in options:
        if o["text"].lower() == target_lower or o["value"].lower() == target_lower:
            await loc.select_option(value=o["value"])
            await loc.dispatch_event("input")
            await loc.dispatch_event("change")
            return
    raise ValueError(f"Option '{target_text}' not found in #{elem_id}. Sample: {options[:5]}")


async def wait_for_option_present(frame, elem_id, target_text, timeout_sec=20):
    end_time = asyncio.get_event_loop().time() + timeout_sec
    loc = frame.locator(f"xpath=//*[@id='{elem_id}']")
    while asyncio.get_event_loop().time() < end_time:
        texts = await loc.evaluate("sel => [...sel.options].map(o => o.text.trim())")
        if target_text in texts:
            return
        await asyncio.sleep(0.4)
    raise TimeoutError(f"Timed out waiting for '{target_text}' in #{elem_id}")


async def select_and_stabilize(frame, year, month, day, max_attempts=3):
    """
    Only changes Year/Month if they don't already match the target date.
    Otherwise goes straight to selecting Date, then waits until dropdowns,
    headerDutyInfo, summary cards, and main table all match and stay stable.
    """
    for attempt in range(1, max_attempts + 1):
        snap_before = await get_dashboard_snapshot(frame)
        print(
            f"   Checking date (attempt {attempt}/{max_attempts}) — "
            f"current: {snap_before['year']} / {snap_before['month']} / {snap_before['date']}"
        )

        if snap_before["year"] != year:
            print(f"   [CHANGE] yearSelect -> {year}")
            await select_dropdown_by_text(frame, "yearSelect", year)
            await asyncio.sleep(0.5)

        if snap_before["month"].lower() != month.lower():
            print(f"   [CHANGE] monthSelect -> {month}")
            await select_dropdown_by_text(frame, "monthSelect", month)

        if snap_before["date"] != day:
            await wait_for_option_present(frame, "dateSelect", day)
            print(f"   [CHANGE] dateSelect -> {day}")
            await select_dropdown_by_text(frame, "dateSelect", day)

        end_time = asyncio.get_event_loop().time() + 18
        last_sig = None
        stable_hits = 0

        while asyncio.get_event_loop().time() < end_time:
            snap = await get_dashboard_snapshot(frame)
            matches_date = (
                snap["year"] == year
                and snap["month"].lower() == month.lower()
                and snap["date"] == day
                and day in snap["header"]
                and snap["tableRows"] > 1
                and len(snap["cards"]) > 0
            )
            current_sig = json.dumps(snap, sort_keys=True)

            if matches_date and current_sig == last_sig:
                stable_hits += 1
                if stable_hits >= 3:
                    print(
                        f"   [STABLE] {snap['header']} | "
                        f"Cards: {len(snap['cards'])} | Table rows: {snap['tableRows']}"
                    )
                    return snap
            else:
                stable_hits = 0
                last_sig = current_sig

            await asyncio.sleep(0.8)

        print(f"   [!] Dashboard did not stabilize on {day}, retrying...")

    raise RuntimeError(f"Failed to stabilize dashboard on {day} after {max_attempts} attempts.")


async def find_card_from_snapshot(snap, keywords):
    for c in snap["cards"]:
        text_lower = c["text"].lower()
        if any(k.lower() in text_lower for k in keywords):
            return {
                "xpath": f'//*[@id="summaryCards"]/div[{c["index"]}]/button',
                "text": c["text"],
                "expected_count": extract_first_int(c["text"]),
            }
    return None


async def extract_table(frame):
    container = frame.locator('xpath=//*[@id="tableSection"]/div[2]/table')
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


async def extract_and_verify_table(frame, snap, year, month, day, max_attempts=3):
    """
    Extracts the main manpower table and cross-checks its data row count
    (total rows minus 1 header row) against the TOTAL summary card.
    Retries after re-stabilizing the dashboard if counts don't match.
    """
    for attempt in range(1, max_attempts + 1):
        main_table = await extract_table(frame)
        total_card = await find_card_from_snapshot(snap, TOTAL_KEYWORDS)
        expected_total = total_card["expected_count"] if total_card else None

        # Exclude the header row when comparing against the TOTAL manpower count
        data_row_count = max(0, len(main_table) - 1) if main_table else 0

        if expected_total is None:
            print(
                f"   [TABLE] Rows extracted: {len(main_table)} "
                f"(data rows: {data_row_count}, no TOTAL card found to verify)"
            )
            return main_table, None, snap

        if data_row_count == expected_total:
            print(
                f"   [VERIFIED TABLE] Data rows: {data_row_count} "
                f"matches TOTAL card ({expected_total})!"
            )
            return main_table, expected_total, snap

        print(
            f"   [!] Table mismatch (attempt {attempt}/{max_attempts}): "
            f"extracted {data_row_count} data rows, expected TOTAL {expected_total}."
        )
        if attempt < max_attempts:
            snap = await select_and_stabilize(frame, year, month, day)

    return main_table, expected_total, snap


async def extract_modal_data(frame):
    return await frame.evaluate(
        """() => {
            const modal = document.getElementById('deploymentModal');
            if (!modal) return { title: '', rows: [] };
            const hdr = modal.querySelector('h1, h2, h3, h4, .modal-title, div:first-child > div:first-child');
            const title = (hdr ? hdr.innerText : modal.innerText.split('\\n')[0] || '')
                .replace(/\\s+/g, ' ').trim();
            const listEl = document.getElementById('deploymentModalList');
            const rows = [];
            if (listEl) {
                [...listEl.children].forEach(child => {
                    const parts = child.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
                    if (parts.length > 0) rows.push(parts);
                });
            }
            return { title, rows };
        }"""
    )


async def close_modal(frame):
    close_btn = frame.locator('xpath=//*[@id="deploymentModal"]/div/div[1]/button')
    if await close_btn.count() > 0 and await close_btn.is_visible():
        await close_btn.click(timeout=10000)
        await frame.locator('xpath=//*[@id="deploymentModal"]').wait_for(state="hidden", timeout=8000)
        await asyncio.sleep(0.5)


async def open_and_verify_popup(frame, keywords, year, month, day, max_attempts=3):
    """
    Re-checks the current card position, opens the modal, verifies that
    both the modal TITLE and ROW COUNT match the summary card, and retries
    by re-stabilizing the date if anything looks stale or reset.
    """
    best = {"title": "", "rows": []}
    for attempt in range(1, max_attempts + 1):
        snap = await get_dashboard_snapshot(frame)
        if snap["date"] != day or day not in snap["header"]:
            print(f"   [!] Dashboard drifted to '{snap['header']}' — restoring {day}...")
            snap = await select_and_stabilize(frame, year, month, day)

        card = await find_card_from_snapshot(snap, keywords)
        if not card:
            print(f"   [INFO] No card matching {keywords} on {day}.")
            return []

        print(f"   Opening {keywords} via {card['xpath']} ({card['text']}) [attempt {attempt}/{max_attempts}]...")
        await frame.locator(f"xpath={card['xpath']}").click(timeout=10000)
        await frame.locator('xpath=//*[@id="deploymentModal"]').wait_for(state="visible", timeout=10000)

        end_time = asyncio.get_event_loop().time() + 10
        while asyncio.get_event_loop().time() < end_time:
            data = await extract_modal_data(frame)
            best = data
            title_ok = any(k.lower() in data["title"].lower() for k in keywords)
            count_ok = (card["expected_count"] is None) or (len(data["rows"]) == card["expected_count"])
            if title_ok and count_ok:
                print(
                    f"   [VERIFIED] Title: '{data['title']}' | "
                    f"Rows: {len(data['rows'])} | Sample: {data['rows'][:2]}"
                )
                await close_modal(frame)
                return data["rows"]
            await asyncio.sleep(0.4)

        print(
            f"   [!] Modal mismatch (Title: '{best['title']}', "
            f"Rows: {len(best['rows'])}, Expected: {card['expected_count']}). Retrying..."
        )
        await close_modal(frame)
        await select_and_stabilize(frame, year, month, day)

    return best["rows"]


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
        await asyncio.sleep(1.5)

        print("3. Verifying/selecting target date and waiting for full stability...")
        snap = await select_and_stabilize(frame, year, month, day)

        print("4. Extracting & cross-checking main manpower table against TOTAL card...")
        main_table, expected_total, snap = await extract_and_verify_table(frame, snap, year, month, day)
        header_duty = snap["header"]

        print("5. Opening & verifying Popup 1 (CHANGE)...")
        popup1_data = await open_and_verify_popup(frame, POPUP_1_KEYWORDS, year, month, day)

        print("6. Opening & verifying Popup 2 (LEAVE)...")
        popup2_data = await open_and_verify_popup(frame, POPUP_2_KEYWORDS, year, month, day)

        print("7. Logging out...")
        logout_btn = frame.locator('xpath=//*[@id="dashboardPage"]/div/div[1]/button')
        if await logout_btn.count() > 0:
            await logout_btn.click(timeout=10000)
        await browser.close()

    return {
        "target_day": day,
        "header_duty": header_duty,
        "expected_total": expected_total,
        "main_table": main_table,
        "popup1": popup1_data,
        "popup2": popup2_data,
    }


def write_to_sheet(result):
    """
    Safely writes scraped data to Google Sheets.
    Refuses to clear or overwrite the sheet if the date, table, or TOTAL count looks incomplete.
    """
    target_day = result["target_day"]
    header_duty = result["header_duty"] or ""
    main_rows = result["main_table"] or []
    expected_total = result["expected_total"]
    data_row_count = max(0, len(main_rows) - 1) if main_rows else 0

    errors = []
    if target_day not in header_duty:
        errors.append(f"Header '{header_duty}' does not contain target date '{target_day}'")
    if data_row_count == 0:
        errors.append("Main manpower table returned 0 data rows")
    if expected_total is not None and data_row_count != expected_total:
        errors.append(
            f"Main table data rows ({data_row_count}) do not match TOTAL card ({expected_total})"
        )

    if errors:
        raise RuntimeError(
            "Aborting sheet write to protect existing data:\n  - " + "\n  - ".join(errors)
        )

    sa_info = json.loads(os.environ["GCP_SA_KEY"])
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds = Credentials.from_service_account_info(sa_info, scopes=scopes)
    gc = gspread.authorize(creds)

    sh = gc.open_by_key(SPREADSHEET_ID)
    ws = sh.worksheet(WORKSHEET_NAME)

    popup1_col = [[" ".join(row)] for row in result["popup1"]]
    popup2_col = [[" ".join(row)] for row in result["popup2"]]

    max_main_cols = max(len(r) for r in main_rows)
    main_padded = [r + [""] * (max_main_cols - len(r)) for r in main_rows]

    last_scraped = datetime.now(IST).strftime("%d-%m-%Y %I:%M:%S %p IST")

    ws.clear()
    updates = [
        {
            "range": "A1:D1",
            "values": [["Header Duty Info", header_duty, "Last Scraped", last_scraped]],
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
