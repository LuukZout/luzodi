from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from apify import Actor
from crawlee import ConcurrencySettings, Request
from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext, PlaywrightPreNavCrawlingContext
from playwright_stealth import Stealth

SEARCH_BASE = 'https://www.b2bstars.com/nl/kompass/company'
LABEL_LISTING = 'LISTING'

ALLOWED_HOSTS = {'www.b2bstars.com', 'b2bstars.com'}
SEARCH_PATH = re.compile(r'/[a-z]{2}/kompass/company/?')

_stealth = Stealth()

CONTACT_FIELDS = ['website', 'phone', 'email', 'address', 'fax', 'employees', 'revenue', 'yearOfEstablishment', 'description']


def is_allowed_host(url: str) -> bool:
    parts = urlsplit(url)
    # Compare the whole netloc, so that credentials and ports are rejected too
    return parts.scheme == 'https' and parts.netloc.lower() in ALLOWED_HOSTS


def is_allowed_search_url(url: object) -> bool:
    return isinstance(url, str) and is_allowed_host(url) and SEARCH_PATH.fullmatch(urlsplit(url).path) is not None


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        search_query: str = actor_input.get('searchQuery', '')
        search_queries: list[str] = actor_input.get('searchQueries', [])
        countries_raw = actor_input.get('countries', ['NL'])
        max_results: int = actor_input.get('maxResults', 100)
        include_details: bool = actor_input.get('includeDetails', True)
        search_urls: list[str] = actor_input.get('searchUrls', [])

        # Accept countries as either a string ("NL,DE") or an array (["NL", "DE"])
        if isinstance(countries_raw, list):
            countries = ','.join(c.strip().upper() for c in countries_raw if c.strip())
        else:
            countries = countries_raw

        # searchQueries takes precedence over the single searchQuery
        if search_queries:
            queries = [q for q in search_queries if q.strip()]
        elif search_query:
            queries = [search_query]
        else:
            queries = ['']

        rejected = [u for u in search_urls if not is_allowed_search_url(u)]
        if rejected:
            raise ValueError(f'searchUrls must be https://www.b2bstars.com/<lang>/kompass/company URLs, got: {rejected}')

        if search_urls:
            start_urls = search_urls
        else:
            start_urls = []
            for q in queries:
                params: dict[str, str] = {}
                if q:
                    params['q'] = q
                if countries:
                    params['countries'] = countries
                start_urls.append(SEARCH_BASE + ('?' + urlencode(params) if params else ''))

        proxy_configuration = None
        if Actor.configuration.is_at_home:
            proxy_configuration = await Actor.create_proxy_configuration(
                groups=['RESIDENTIAL'],
            )

        # Persisted, so that retries and migrations do not deliver or charge a company twice
        state = await Actor.use_state(default_value={'delivered': []})
        charging = Actor.get_charging_manager()
        events = ['company-found', 'company-profile'] if include_details else ['company-found']

        is_pay_per_event = charging.get_pricing_info().is_pay_per_event
        out_of_budget = False

        def budget_exhausted() -> bool:
            return out_of_budget or any(charging.is_event_charge_limit_reached(event) for event in events)

        async def deliver(key: str, company: dict, enriched: bool) -> None:
            # Saves the record first and charges only for what was saved
            nonlocal out_of_budget
            result = await Actor.push_data(company, 'company-found')
            # With pay-per-event, nothing charged means the budget was too small to save the record.
            # event_charge_limit_reached can still be False then, because the dataset item fee counts too.
            if is_pay_per_event and result.charged_count == 0:
                out_of_budget = True
                return
            state['delivered'].append(key)
            if enriched:
                await Actor.charge(event_name='company-profile')

        crawler = PlaywrightCrawler(
            headless=True,
            max_requests_per_crawl=len(start_urls) + max_results,
            proxy_configuration=proxy_configuration,
            max_request_retries=5,
            max_session_rotations=15,
            request_handler_timeout=timedelta(minutes=10),
            concurrency_settings=ConcurrencySettings(
                min_concurrency=1,
                max_concurrency=1,
                desired_concurrency=1,
            ),
        )

        @crawler.pre_navigation_hook
        async def before_nav(context: PlaywrightPreNavCrawlingContext) -> None:
            await _stealth.apply_stealth_async(context.page.context)

        @crawler.router.handler(label=LABEL_LISTING)
        async def listing_handler(context: PlaywrightCrawlingContext) -> None:
            if len(state['delivered']) >= max_results or budget_exhausted():
                return

            page = context.page
            Actor.log.info(f'Page: {context.request.url}')

            if not is_allowed_host(page.url):
                Actor.log.warning('Redirected away from b2bstars.com, skipping page')
                return

            try:
                await page.wait_for_selector('li.ant-list-item h1.ant-typography', timeout=30_000)
            except Exception:
                content_preview = (await page.content())[:500]
                Actor.log.warning(f'No listing found. Page preview: {content_preview}')
                return

            companies = await page.evaluate('''() => {
                const items = document.querySelectorAll("li.ant-list-item");
                return Array.from(items).map(item => {
                    const nameEl = item.querySelector("h1.ant-typography");
                    if (!nameEl) return null;

                    // All tags: [0]=country, [1]=city, [2:]=sectors
                    const allTags = Array.from(item.querySelectorAll("span.ant-tag"));
                    const country = allTags.length > 0 ? allTags[0].textContent.trim() : "";
                    const city    = allTags.length > 1 ? allTags[1].textContent.trim() : "";
                    const sectors = allTags.slice(2).map(t => t.textContent.trim()).filter(Boolean).join(", ");
                    const stars   = item.querySelectorAll("li.ant-rate-star-full").length;

                    return { companyName: nameEl.textContent.trim(), city, country, sectors, rating: stars, url: "" };
                }).filter(Boolean);
            }''')

            listing_url = context.request.url
            seen: dict[str, int] = {}
            Actor.log.info(f'{len(companies)} companies found on this page')

            for company in companies:
                if len(state['delivered']) >= max_results or budget_exhausted():
                    break

                name = company['companyName']
                identity = f'{name}|{company["city"]}|{company["country"]}'
                seen[identity] = seen.get(identity, 0) + 1
                key = f'{listing_url}|{identity}|{seen[identity]}'
                if key in state['delivered']:
                    continue

                enriched = False
                if include_details:
                    try:
                        await page.wait_for_selector('li.ant-list-item h1.ant-typography', timeout=10_000)

                        target_h1 = None
                        for li in await page.query_selector_all('li.ant-list-item'):
                            h1 = await li.query_selector('h1.ant-typography')
                            if h1 and (await h1.inner_text()).strip() == name:
                                target_h1 = h1
                                break

                        if not target_h1:
                            raise LookupError('not found in DOM')

                        pre_url = page.url
                        await target_h1.click()
                        await page.wait_for_function(
                            f'window.location.href !== {repr(pre_url)}',
                            timeout=10_000,
                        )
                        company['url'] = page.url.split('?')[0]

                        await page.wait_for_selector('[data-track]', timeout=10_000)
                        contact = await page.evaluate(f'''() => {{
                            const CONTACT_FIELDS = {CONTACT_FIELDS};
                            const result = {{}};
                            for (const el of document.querySelectorAll("[data-track]")) {{
                                const track = el.dataset.track;
                                if (CONTACT_FIELDS.includes(track)) {{
                                    const text = el.textContent.trim();
                                    if (text && !result[track]) result[track] = text;
                                }}
                            }}
                            if (result.website && !result.website.startsWith("http")) {{
                                result.website = "https://" + result.website;
                            }}
                            return result;
                        }}''')
                        company.update(contact)
                        Actor.log.info(f'  {name}: {company["url"]} | web={contact.get("website", "")} tel={contact.get("phone", "")}')
                        enriched = True
                    except Exception as e:
                        Actor.log.warning(f'Detail capture failed for {name}: {e}')

                # Outside the try block: storage and charging errors must not be swallowed
                await deliver(key, company, enriched)

                if include_details and page.url != listing_url:
                    try:
                        await page.go_back(wait_until='domcontentloaded')
                    except Exception:
                        await page.goto(listing_url, wait_until='domcontentloaded')

            Actor.log.info(f'Total scraped: {len(state["delivered"])}/{max_results}')

            if budget_exhausted():
                Actor.log.info('Charge limit reached, stopping')
                crawler.stop()
                return

            if len(state['delivered']) >= max_results:
                return

            # Pagination
            next_page_li = await page.query_selector('li.ant-pagination-next:not(.ant-pagination-disabled)')
            if next_page_li:
                current_url = context.request.url
                sep = '&' if '?' in current_url else '?'
                if re.search(r'[?&]page=(\d+)', current_url):
                    next_url = re.sub(r'([?&]page=)(\d+)', lambda m: m.group(1) + str(int(m.group(2)) + 1), current_url)
                else:
                    next_url = current_url + sep + 'page=2'
                Actor.log.info(f'Next page: {next_url}')
                await context.add_requests([Request.from_url(next_url, label=LABEL_LISTING)])

        for url in start_urls:
            Actor.log.info(f'Start URL: {url}')

        await crawler.run([Request.from_url(u, label=LABEL_LISTING) for u in start_urls])


if __name__ == '__main__':
    asyncio.run(main())
