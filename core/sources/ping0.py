from .base import BaseCheckSource
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import Timeout
import asyncio
from playwright.async_api import async_playwright, Error, TimeoutError as PlaywrightTimeout
import re
from typing import Dict, Optional

class Ping0Source(BaseCheckSource):
    url = "https://ping0.cc/"
    verification_error = "Ping0 需要 Cloudflare 人机验证"


    def get_shared_emoji(self, shared_str):
        if not shared_str or shared_str == "N/A":
            return "❓"
        try:
            nums = re.findall(r'\d+', shared_str)
            if not nums: return "❓"
            upper = int(nums[-1]) if len(nums) > 1 else int(nums[0])
            if "+" in shared_str: upper += 1
            if upper <= 10: return "🟢"
            if upper <= 100: return "🟡"
            if upper <= 1000: return "🟠"
            if upper <= 10000: return "🔴"
            return "⚫"
        except Exception:
            return "❓"

    async def check(self, proxy: Optional[str] = None) -> Dict:
        proxies = {"http": proxy, "https": proxy} if proxy else None
        
        try:
            async with AsyncSession(proxies=proxies, impersonate="chrome124", timeout=5) as session:
                for attempt in range(2):
                    if attempt:
                        await asyncio.sleep(1)
                    try:
                        resp = await session.get(self.url)
                    except Timeout:
                        if attempt:
                            return {"error": "Ping0 请求超时"}
                        continue

                    html = resp.text
                    challenge = any(marker in html for marker in (
                        "Just a moment...", "challenge-platform", "cf-turnstile", "challenges.cloudflare.com/turnstile",
                    ))
                    if resp.status_code == 200:
                        break
                    if challenge:
                        return {"error": self.verification_error}
                    if attempt or resp.status_code not in (502, 503, 504):
                        return {"error": f"Ping0 HTTP {resp.status_code}"}
                return self._parse(html, challenge)
        except Exception as e:
            return {"error": f"Ping0 检测异常 ({type(e).__name__})"}

    async def verify(self, proxy: str) -> Dict:
        try:
            async with async_playwright() as driver:
                browser = await driver.chromium.launch(headless=False, proxy={"server": proxy})
                try:
                    page = await browser.new_page()
                    await page.goto(self.url, wait_until="domcontentloaded")
                    await page.wait_for_selector(".riskcurrent .value", timeout=120000)
                    return self._parse(await page.content())
                finally:
                    await browser.close()
        except PlaywrightTimeout:
            return {"error": "等待 Ping0 验证或结果超时，请重试"}
        except Error:
            return {"error": "验证窗口已关闭或打开失败，请确认已安装 Playwright Chromium"}

    def _parse(self, html, challenge=False):
        result = {
            "ip": "❓", "ip_attr": "❓", "ip_src": "❓",
            "pure_score": "❓", "shared_users": "N/A",
            "pure_emoji": "❓", "shared_emoji": "❓",
            "full_string": "", "error": None, "source": "ping0"
        }

        # 1. IP
        ip_match = re.search(r"""window\.ip\s*=\s*['"]([^'"]+)['"]""", html)
        if not ip_match:
            ip_match = re.search(r'href="[^"]*?/ping/([0-9.]+)"', html)
        if ip_match:
            result["ip"] = ip_match.group(1).strip()

        # 2. Type
        type_match = re.search(r'<div class="line line-iptype">.*?<span class="label[^>]*>(.*?)</span>', html, re.DOTALL)
        if type_match:
            raw_type = type_match.group(1).strip()
            if "机房" in raw_type or "IDC" in raw_type: result["ip_attr"] = "机房"
            elif "家庭" in raw_type or "住宅" in raw_type: result["ip_attr"] = "住宅"
            else: result["ip_attr"] = raw_type

        # 3. Score
        score_match = re.search(r'class="riskitem\s+riskcurrent"[^>]*>\s*<span class="value">\s*(\d+)%\s*</span>', html)
        if not ip_match or not score_match:
            return {"error": self.verification_error if challenge else "Ping0 未返回完整的 IP 和风控值"}
        result["pure_score"] = f"{score_match.group(1)}%"
        result["pure_emoji"] = self.get_emoji(result["pure_score"])

        # 4. Native
        native_match = re.search(r'<div class="line line-nativeip">.*?<span class="label[^>]*>(.*?)</span>', html, re.DOTALL)
        if native_match:
            raw_native = native_match.group(1).strip()
            if "广播" in raw_native: result["ip_src"] = "广播"
            elif "原生" in raw_native: result["ip_src"] = "原生"
            else: result["ip_src"] = raw_native

        # 5. Shared
        shared_match = re.search(r'usecount="([^"]+)"', html)
        if not shared_match:
            shared_match = re.search(r'class="usecountbar"[^>]*>\s*(.*?)\s*</div>', html, re.DOTALL)
        if shared_match:
            result["shared_users"] = shared_match.group(1).strip()
            result["shared_emoji"] = self.get_shared_emoji(result["shared_users"])

        # Finish
        attr = result["ip_attr"] if result["ip_attr"] != "❓" else ""
        src = result["ip_src"] if result["ip_src"] != "❓" else ""
        info = f"{attr}|{src}".strip()
        if info == "|" or not info: info = "未知"

        result["full_string"] = f"【{result['pure_emoji']}{result['shared_emoji']} {info}】"

        return result
