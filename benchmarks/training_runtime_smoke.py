import asyncio
from importlib.metadata import version

from google.oauth2.service_account import Credentials
from gspread import Client
from playwright.async_api import async_playwright


async def main():
    assert [version(p) for p in ("playwright","gspread","google-auth")] == ["1.65.3","5.12.0","2.23.4"]
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()
        await page.set_content("<title>synthetic startup</title>")
        assert await page.title() == "synthetic startup"
        request = await p.request.new_context()
        await request.dispose()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())