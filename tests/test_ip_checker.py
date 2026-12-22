import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from curl_cffi.requests.exceptions import Timeout
from playwright.async_api import TimeoutError as PlaywrightTimeout

from core.ip_checker import IPChecker, check_google_region


IP = '203.0.113.10'
PAGE = f"""<script>window.ip = "{IP}";</script>
<div class="riskitem riskcurrent">
    <span class="value"> 15% </span>
</div><div usecount="100 - 1000 (风险)"></div>"""


def quality_result(source='ippure', **overrides):
    return {
        'ip': IP, 'source': source, 'pure_score': '27%', 'error': None,
        'full_string': '【🟢 机房|原生】', **overrides,
    }


class IPCheckerTests(unittest.IsolatedAsyncioTestCase):
    async def test_google_region_uses_node_and_country_version_only(self):
        proxy = 'http://127.0.0.1:7890'
        with patch('core.ip_checker.aiohttp.ClientSession') as factory:
            session = MagicMock()
            factory.return_value.__aenter__.return_value = session
            response = session.get.return_value.__aenter__.return_value
            response.status = 200
            response.text = AsyncMock(return_value=(
                '<p>中國</p><p><a data-name="country-version" role="button">國家/地區版本：</a> 美國</p>'
            ))
            self.assertEqual(await check_google_region(proxy), '美國')
            self.assertEqual(session.get.call_args.kwargs['proxy'], proxy)
            response.text.return_value = '<p>美國</p>'
            self.assertEqual(await check_google_region(proxy), '查询失败')
            response.text.side_effect = TimeoutError()
            self.assertEqual(await check_google_region(proxy), '查询失败')

    def setUp(self):
        self.checker = IPChecker()
        self.checker.get_simple_ip = AsyncMock(return_value=IP)
        self.checker.ippure.check = AsyncMock(return_value=quality_result())

    async def check_pages(self, *pages, fallback=True):
        with patch('core.sources.ping0.AsyncSession') as factory:
            get = factory.return_value.__aenter__.return_value.get
            get.side_effect = pages
            return await self.checker.check_fast(fallback=fallback)

    async def test_ping0_reads_formatted_page_even_with_cloudflare_script(self):
        page = PAGE + '<script src="/cdn-cgi/challenge-platform/script.js"></script>'
        result = await self.check_pages(Mock(status_code=200, text=page))
        self.assertEqual(result['source'], 'ping0')
        self.assertEqual(result['pure_score'], '15%')
        self.assertEqual(result['shared_users'], '100 - 1000 (风险)')

    async def test_ping0_verification_is_explained_without_retry(self):
        blocked = Mock(status_code=200, text='<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>')
        good = Mock(status_code=200, text=PAGE)
        result = await self.check_pages(blocked, good)
        self.assertEqual(result['source'], 'ippure')
        self.assertIn('Cloudflare', result['fallback_reason'])
        self.assertFalse(result.get('verification_required'))
        strict = await self.check_pages(blocked, good, fallback=False)
        self.assertIn('Cloudflare', strict['error'])
        self.assertTrue(strict['verification_required'])
        self.checker.ippure.check.assert_awaited_once()

    async def test_both_sources_failing_does_not_request_manual_verification(self):
        self.checker.ippure.check.return_value = None
        blocked = Mock(status_code=403, text='cf-turnstile')
        result = await self.check_pages(blocked, fallback=True)
        self.checker.ippure.check.assert_awaited_once()
        self.assertTrue(result['error'])
        self.assertFalse(result.get('verification_required'))

    async def test_manual_verification_reads_same_browser_page_and_closes_it(self):
        with patch('core.sources.ping0.async_playwright') as driver:
            launch = driver.return_value.__aenter__.return_value.chromium.launch
            browser = launch.return_value
            page = browser.new_page.return_value
            page.content.return_value = PAGE
            proxy = 'http://127.0.0.1:7890'
            result = await self.checker.ping0.verify(proxy)
            launch.assert_awaited_once_with(headless=False, proxy={'server': proxy})
            self.assertEqual(result['pure_score'], '15%')
            self.assertEqual(result['shared_users'], '100 - 1000 (风险)')
            browser.close.assert_awaited_once()
            page.wait_for_selector.side_effect = PlaywrightTimeout('timeout')
            failed = await self.checker.ping0.verify(proxy)
            self.assertTrue(failed['error'])
            self.assertEqual(browser.close.await_count, 2)

    async def test_ping0_transient_failure_retries_once(self):
        for failure in (Timeout('timeout'), Mock(status_code=502, text='')):
            self.checker.clear_cache()
            result = await self.check_pages(failure, Mock(status_code=200, text=PAGE))
            self.assertEqual(result['source'], 'ping0')
        self.checker.ippure.check.assert_not_awaited()

    async def test_ping0_rate_limit_is_not_retried(self):
        result = await self.check_pages(Mock(status_code=429, text=''), Mock(status_code=200, text=PAGE), fallback=False)
        self.assertIn('429', result['error'])
        self.checker.ippure.check.assert_not_awaited()

    async def test_ping0_ip_only_page_uses_fallback(self):
        session = AsyncMock()
        session.get.return_value = Mock(status_code=200, text=f"<script>window.ip = '{IP}';</script>")
        with patch('core.sources.ping0.AsyncSession') as factory:
            factory.return_value.__aenter__.return_value = session
            result = await self.checker.check_fast(source='ping0', fallback=True)
        self.assertEqual(result['pure_score'], '27%')
        self.assertEqual(result['source'], 'ippure')
        self.checker.ippure.check.assert_awaited_once()

    async def test_invalid_results_are_not_successful_or_cached(self):
        for invalid in (
            {'pure_score': '❓'}, {'pure_score': None}, {'pure_score': 'NaN%'},
            {'pure_score': '101%'}, {'pure_score': '-1%'}, {'pure_score': '27'},
            {'ip': '999.999.999.999'}, {'error': 'API error'},
        ):
            with self.subTest(invalid=invalid):
                self.checker.clear_cache()
                self.checker.ippure.check.return_value = quality_result(**invalid)
                result = await self.checker.check_fast(source='ippure', fallback=False)
                self.assertTrue(result['error'])
                self.assertEqual(self.checker.cache, {})

    async def test_valid_result_is_cached_for_the_same_policy(self):
        first = await self.checker.check_fast(source='ippure', fallback=False)
        cached = await self.checker.check_fast(source='ippure', fallback=False)
        self.assertEqual(cached, first)
        self.assertIsNot(cached, first)
        self.checker.ippure.check.assert_awaited_once()

    async def test_cache_does_not_override_selected_source(self):
        self.checker.ping0.check = AsyncMock(return_value=quality_result('ping0'))
        await self.checker.check_fast(source='ippure', fallback=False)
        result = await self.checker.check_fast(source='ping0', fallback=False)
        self.assertEqual(result['source'], 'ping0')
        self.checker.ping0.check.assert_awaited_once()

    async def test_cached_fallback_is_not_used_when_fallback_is_disabled(self):
        self.checker.ping0.check = AsyncMock(return_value=None)
        first = await self.checker.check_fast(source='ping0', fallback=True)
        cached = await self.checker.check_fast(source='ping0', fallback=True)
        strict = await self.checker.check_fast(source='ping0', fallback=False)
        self.assertEqual(first, cached)
        self.assertTrue(strict['error'])
        self.assertEqual(self.checker.ping0.check.await_count, 2)
        self.checker.ippure.check.assert_awaited_once()

    async def test_browser_and_fast_results_have_separate_caches(self):
        self.checker.browser_source.check = AsyncMock(return_value=quality_result(bot_score='20%'))
        browser = await self.checker.check_browser()
        fast = await self.checker.check_fast(source='ippure')
        cached_browser = await self.checker.check_browser()
        self.assertNotIn('bot_score', fast)
        self.assertEqual(browser, cached_browser)
        self.checker.ippure.check.assert_awaited_once()
        self.checker.browser_source.check.assert_awaited_once()

    async def test_browser_parse_failure_is_explicit_and_not_cached(self):
        self.checker.browser_source.check = AsyncMock(return_value=quality_result(
            ip='❓', pure_score='❓', bot_score='❓',
        ))
        result = await self.checker.check_browser()
        self.assertEqual(result['ip'], IP)
        self.assertTrue(result['error'])
        self.assertEqual(self.checker.cache, {})

    async def test_zero_risk_and_ipv6_are_valid(self):
        self.checker.ippure.check.return_value = quality_result(ip='2001:db8::1', pure_score='0%')
        result = await self.checker.check_fast(source='ippure', fallback=False)
        self.assertEqual(result['pure_score'], '0%')
        self.assertIsNone(result['error'])


if __name__ == '__main__':
    unittest.main()
