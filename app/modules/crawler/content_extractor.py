"""Content extraction from rendered Playwright DOM."""
from dataclasses import dataclass
import logging
from typing import Optional
from urllib.parse import urlparse
from playwright.async_api import Page

from app.modules.crawler.models import (
    AuditSignals,
    CookieMeta,
    CoreWebVitals,
    HeadingItem,
    PageMetadata,
    VisibleContent,
)

logger = logging.getLogger(__name__)


@dataclass
class ExtractedPageData:
    page_title: str
    canonical_url: Optional[str]
    page_description: Optional[str]
    robots_meta: Optional[str]
    language: Optional[str]
    metadata: PageMetadata
    headings: list[HeadingItem]
    visible_content: VisibleContent
    rendered_html: str
    html_truncated: bool
    text_truncated: bool
    audit_signals: AuditSignals


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated, True


async def extract_page_content(
    page: Page,
    max_html_bytes: int = 2_000_000,
    max_text_bytes: int = 500_000,
    response_headers: Optional[dict[str, str]] = None,
    redirect_chain: Optional[list[str]] = None,
) -> ExtractedPageData:
    """
    Extract rendered DOM metadata, headings, visible content, and bounded rendered HTML.
    """
    dom_data = await page.evaluate(
        """() => {
            const getMeta = (selector) => {
                const el = document.querySelector(selector);
                return el ? (el.getAttribute('content') || '').trim() || null : null;
            };

            const canonicalEl = document.querySelector('link[rel="canonical"]');
            const canonicalUrl = canonicalEl ? (canonicalEl.getAttribute('href') || '').trim() || null : null;
            const language = (document.documentElement.getAttribute('lang') || '').trim() || null;

            const metaDescription = getMeta('meta[name="description" i]');
            const metaKeywords = getMeta('meta[name="keywords" i]');
            const robotsMeta = getMeta('meta[name="robots" i]');

            const ogTitle = getMeta('meta[property="og:title"]');
            const ogDescription = getMeta('meta[property="og:description"]');
            const ogUrl = getMeta('meta[property="og:url"]');
            const ogImage = getMeta('meta[property="og:image"]');

            const twitterCard = getMeta('meta[name="twitter:card"]');
            const twitterTitle = getMeta('meta[name="twitter:title"]');
            const twitterDescription = getMeta('meta[name="twitter:description"]');
            const twitterImage = getMeta('meta[name="twitter:image"]');

            const isVisible = (el) => {
                if (!el) return false;
                if (el.closest('script, style, noscript, template, svg, iframe, [hidden], [aria-hidden="true"]')) {
                    return false;
                }
                const style = window.getComputedStyle(el);
                if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
                    return false;
                }
                return true;
            };

            const cleanText = (str) => (str || '').replace(/\\s+/g, ' ').trim();

            // Headings H1, H2, H3 in exact document order
            const headings = [];
            document.querySelectorAll('h1, h2, h3').forEach(h => {
                if (!isVisible(h)) return;
                const txt = cleanText(h.innerText || h.textContent);
                if (txt) {
                    headings.push({ level: h.tagName.toLowerCase(), text: txt });
                }
            });

            // Paragraphs
            const paragraphs = [];
            document.querySelectorAll('p').forEach(p => {
                if (!isVisible(p)) return;
                const txt = cleanText(p.innerText || p.textContent);
                if (txt && txt.length > 1) paragraphs.push(txt);
            });

            // Lists
            const lists = [];
            document.querySelectorAll('ul li, ol li').forEach(li => {
                if (!isVisible(li)) return;
                if (li.closest('nav')) return;
                const txt = cleanText(li.innerText || li.textContent);
                if (txt) lists.push(txt);
            });

            // Tables
            const tables = [];
            document.querySelectorAll('table').forEach(table => {
                if (!isVisible(table)) return;
                const rows = [];
                table.querySelectorAll('tr').forEach(tr => {
                    const cells = Array.from(tr.querySelectorAll('th, td'))
                        .map(c => cleanText(c.innerText || c.textContent))
                        .filter(Boolean);
                    if (cells.length) rows.push(cells.join(' | '));
                });
                if (rows.length) tables.push(rows.join('\\n'));
            });

            // Image alternative text
            const imageAlts = [];
            document.querySelectorAll('img[alt]').forEach(img => {
                const alt = cleanText(img.getAttribute('alt'));
                if (alt) imageAlts.push(alt);
            });

            // Navigation text
            const navText = [];
            document.querySelectorAll('nav a').forEach(a => {
                if (!isVisible(a)) return;
                const txt = cleanText(a.innerText || a.textContent);
                if (txt) navText.push(txt);
            });

            // Main visible textual content: prefer page-level landmarks (main, [role="main"], body)
            // Avoid selecting a single <article> card on multi-card/listing pages
            const mainRoot = document.querySelector('main') || document.querySelector('[role="main"]') || document.body;
            const mainText = mainRoot ? (mainRoot.innerText || '').trim() : '';

            // --- Audit Signals ---
            const navEntry = performance.getEntriesByType('navigation')[0];
            const ttfbMs = navEntry && navEntry.responseStart > 0 ? Math.round(navEntry.responseStart - navEntry.requestStart) : null;
            const dclMs = navEntry && navEntry.domContentLoadedEventEnd > 0 ? Math.round(navEntry.domContentLoadedEventEnd) : null;
            const loadMs = navEntry && navEntry.loadEventEnd > 0 ? Math.round(navEntry.loadEventEnd) : null;

            const scripts = Array.from(document.querySelectorAll('script'));
            const stylesheets = Array.from(document.querySelectorAll('link[rel="stylesheet"]'));
            const imgs = Array.from(document.querySelectorAll('img'));
            const imagesMissingAlt = imgs.filter(img => !(img.getAttribute('alt') || '').trim()).length;

            const forms = Array.from(document.querySelectorAll('form'));
            const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="submit"]):not([type="button"]), select, textarea'));
            let inputsMissingLabel = 0;
            for (const inp of inputs) {
                const id = inp.getAttribute('id');
                const hasFor = id ? Boolean(document.querySelector(`label[for="${CSS.escape(id)}"]`)) : false;
                const hasWrapped = Boolean(inp.closest('label'));
                const hasAria = Boolean((inp.getAttribute('aria-label') || '').trim() || (inp.getAttribute('aria-labelledby') || '').trim());
                if (!hasFor && !hasWrapped && !hasAria) inputsMissingLabel++;
            }

            const buttons = Array.from(document.querySelectorAll('button, [role="button"], input[type="submit"], input[type="button"]'));
            let buttonsWithoutName = 0;
            for (const btn of buttons) {
                const name = cleanText(btn.innerText || btn.textContent || btn.getAttribute('value') || btn.getAttribute('aria-label') || btn.getAttribute('title'));
                if (!name) buttonsWithoutName++;
            }

            const viewportMeta = getMeta('meta[name="viewport" i]');
            const hasFavicon = Boolean(document.querySelector('link[rel~="icon"], link[rel="shortcut icon"]'));

            const schemaTypes = [];
            document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
                try {
                    const parsed = JSON.parse(s.textContent || '{}');
                    const items = Array.isArray(parsed) ? parsed : [parsed];
                    for (const item of items) {
                        if (item && item['@type']) {
                            if (Array.isArray(item['@type'])) schemaTypes.push(...item['@type']);
                            else schemaTypes.push(String(item['@type']));
                        }
                    }
                } catch {}
            });

            // Heading hierarchy check (e.g. h1 -> h3 skipping h2)
            let hasHeadingSkip = false;
            let prevLevel = 0;
            for (const h of headings) {
                const lvl = parseInt(h.level.slice(1), 10);
                if (prevLevel > 0 && lvl - prevLevel > 1) {
                    hasHeadingSkip = true;
                    break;
                }
                prevLevel = lvl;
            }
            const h1Count = headings.filter(h => h.level === 'h1').length;

            // Mixed content & third-party hosts
            const pageHost = window.location.hostname.toLowerCase();
            const isHttps = window.location.protocol === 'https:';
            const mixedContentUrls = [];
            const thirdPartySet = new Set();
            document.querySelectorAll('[src], link[href]').forEach(el => {
                const rawUrl = el.getAttribute('src') || el.getAttribute('href') || '';
                if (!rawUrl || rawUrl.startsWith('data:') || rawUrl.startsWith('blob:')) return;
                try {
                    const u = new URL(rawUrl, window.location.href);
                    if (isHttps && u.protocol === 'http:') mixedContentUrls.push(u.href);
                    const h = u.hostname.toLowerCase();
                    if (h && h !== pageHost && !h.endsWith('.' + pageHost)) {
                        thirdPartySet.add(h);
                    }
                } catch {}
            });

            // Observable analytics, consent, integrations, CMS indicators
            const htmlLower = document.documentElement.outerHTML.slice(0, 150000).toLowerCase();
            const scriptSrcs = scripts.map(s => (s.getAttribute('src') || '').toLowerCase()).join(' ');
            const analyticsIndicators = [];
            if (scriptSrcs.includes('googletagmanager.com') || htmlLower.includes('gtag(')) analyticsIndicators.push('Google Tag Manager / GA4');
            if (scriptSrcs.includes('google-analytics.com')) analyticsIndicators.push('Google Analytics');
            if (scriptSrcs.includes('connect.facebook.net') || htmlLower.includes('fbq(')) analyticsIndicators.push('Meta Pixel');
            if (scriptSrcs.includes('hotjar.com')) analyticsIndicators.push('Hotjar');
            if (scriptSrcs.includes('segment.com') || scriptSrcs.includes('segment.io')) analyticsIndicators.push('Segment');
            if (scriptSrcs.includes('mixpanel.com')) analyticsIndicators.push('Mixpanel');
            if (scriptSrcs.includes('plausible.io')) analyticsIndicators.push('Plausible');
            if (scriptSrcs.includes('clarity.ms')) analyticsIndicators.push('Microsoft Clarity');

            const consentIndicators = [];
            if (scriptSrcs.includes('onetrust') || htmlLower.includes('onetrust')) consentIndicators.push('OneTrust');
            if (scriptSrcs.includes('cookiebot') || htmlLower.includes('cookiebot')) consentIndicators.push('Cookiebot');
            if (scriptSrcs.includes('cookieyes') || htmlLower.includes('cookieyes')) consentIndicators.push('CookieYes');
            if (htmlLower.includes('cookie-consent') || htmlLower.includes('cookie banner') || htmlLower.includes('accept cookies')) consentIndicators.push('Cookie Consent UI');

            const integrationIndicators = [];
            if (scriptSrcs.includes('stripe.com') || scriptSrcs.includes('js.stripe.com')) integrationIndicators.push('Stripe');
            if (scriptSrcs.includes('paypal.com')) integrationIndicators.push('PayPal');
            if (scriptSrcs.includes('intercom') || htmlLower.includes('intercom')) integrationIndicators.push('Intercom');
            if (scriptSrcs.includes('hubspot') || scriptSrcs.includes('hs-scripts.com')) integrationIndicators.push('HubSpot');
            if (scriptSrcs.includes('zendesk')) integrationIndicators.push('Zendesk');
            if (scriptSrcs.includes('crisp.chat')) integrationIndicators.push('Crisp Chat');
            if (htmlLower.includes('maps.googleapis.com') || htmlLower.includes('google.com/maps')) integrationIndicators.push('Google Maps');
            if (htmlLower.includes('youtube.com/embed') || htmlLower.includes('player.vimeo.com')) integrationIndicators.push('Embedded Video');
            if (scriptSrcs.includes('fonts.googleapis.com') || htmlLower.includes('fonts.gstatic.com')) integrationIndicators.push('Google Fonts');

            const cmsIndicators = [];
            const generator = getMeta('meta[name="generator" i]');
            if (generator) cmsIndicators.push(generator);
            if (htmlLower.includes('wp-content/') || htmlLower.includes('wp-includes/')) cmsIndicators.push('WordPress');
            if (htmlLower.includes('cdn.shopify.com')) cmsIndicators.push('Shopify');
            if (htmlLower.includes('__next_data__') || htmlLower.includes('/_next/')) cmsIndicators.push('Next.js');
            if (htmlLower.includes('__nuxt') || htmlLower.includes('/_nuxt/')) cmsIndicators.push('Nuxt');
            if (document.querySelector('[data-reactroot], #root')) cmsIndicators.push('React');

            // CTAs, social links, privacy & terms links
            const ctaTexts = [];
            let privacyLink = null;
            let termsLink = null;
            const socialLinks = [];
            const socialDomains = ['linkedin.com', 'twitter.com', 'x.com', 'facebook.com', 'instagram.com', 'youtube.com', 'github.com'];

            document.querySelectorAll('a[href], button').forEach(el => {
                const txt = cleanText(el.innerText || el.textContent);
                const href = el.getAttribute('href') || '';
                const hrefLower = href.toLowerCase();
                if (el.tagName === 'A' && href) {
                    if (!privacyLink && (hrefLower.includes('privacy') || txt.toLowerCase().includes('privacy'))) {
                        try { privacyLink = new URL(href, window.location.href).href; } catch {}
                    }
                    if (!termsLink && (hrefLower.includes('terms') || txt.toLowerCase().includes('terms'))) {
                        try { termsLink = new URL(href, window.location.href).href; } catch {}
                    }
                    if (socialDomains.some(d => hrefLower.includes(d))) {
                        try { socialLinks.push(new URL(href, window.location.href).href); } catch {}
                    }
                }
                if (txt && txt.length <= 45 && /contact|get started|book|demo|sign up|signup|buy|add to basket|quote|pricing|subscribe|trial|learn more/i.test(txt)) {
                    ctaTexts.push(txt);
                }
            });

            const bodyStyle = window.getComputedStyle(document.body);
            const fontFamilies = bodyStyle && bodyStyle.fontFamily ? [bodyStyle.fontFamily] : [];

            return {
                title: (document.title || '').trim(),
                canonicalUrl,
                language,
                metaDescription,
                metaKeywords,
                robotsMeta,
                ogTitle,
                ogDescription,
                ogUrl,
                ogImage,
                twitterCard,
                twitterTitle,
                twitterDescription,
                twitterImage,
                headings,
                paragraphs: paragraphs.slice(0, 500),
                lists: lists.slice(0, 500),
                tables: tables.slice(0, 100),
                imageAlts: Array.from(new Set(imageAlts)).slice(0, 300),
                navText: Array.from(new Set(navText)).slice(0, 200),
                mainText,
                auditSignals: {
                    ttfbMs,
                    dclMs,
                    loadMs,
                    scriptsCount: scripts.length,
                    stylesheetsCount: stylesheets.length,
                    imagesTotal: imgs.length,
                    imagesMissingAlt,
                    formsCount: forms.length,
                    inputsMissingLabel,
                    buttonsWithoutName,
                    hasMainLandmark: Boolean(document.querySelector('main, [role="main"]')),
                    hasNavLandmark: Boolean(document.querySelector('nav, [role="navigation"]')),
                    hasHeaderLandmark: Boolean(document.querySelector('header, [role="banner"]')),
                    hasFooterLandmark: Boolean(document.querySelector('footer, [role="contentinfo"]')),
                    viewportMeta,
                    hasFavicon,
                    schemaTypes: Array.from(new Set(schemaTypes)),
                    wordCount: mainText ? mainText.split(/\\s+/).filter(Boolean).length : 0,
                    h1Count,
                    hasHeadingSkip,
                    mixedContentUrls: Array.from(new Set(mixedContentUrls)).slice(0, 30),
                    thirdPartyHosts: Array.from(thirdPartySet).slice(0, 50),
                    analyticsIndicators: Array.from(new Set(analyticsIndicators)),
                    consentIndicators: Array.from(new Set(consentIndicators)),
                    integrationIndicators: Array.from(new Set(integrationIndicators)),
                    cmsIndicators: Array.from(new Set(cmsIndicators)),
                    fontFamilies,
                    ctaTexts: Array.from(new Set(ctaTexts)).slice(0, 20),
                    socialLinks: Array.from(new Set(socialLinks)).slice(0, 15),
                    privacyLink,
                    termsLink,
                    vitals: window.__auditVitals || null,
                },
            };
        }"""
    )

    raw_html = await page.content()
    rendered_html_bytes = len((raw_html or "").encode("utf-8", errors="replace"))
    rendered_html, html_truncated = _truncate_utf8(raw_html or "", max_html_bytes)

    raw_main_text = dom_data.get("mainText") or ""
    main_text, text_truncated = _truncate_utf8(raw_main_text, max_text_bytes)

    cookie_names: list[str] = []
    cookie_metas: list[CookieMeta] = []
    page_host = (urlparse(page.url).hostname or "").lower()
    try:
        cookies = await page.context.cookies([page.url])
        for c in cookies:
            cname = c.get("name", "")
            if not cname:
                continue
            cookie_names.append(cname)
            cdomain = (c.get("domain") or "").lstrip(".").lower()
            is_third_party = bool(cdomain and page_host and cdomain != page_host and not page_host.endswith("." + cdomain))
            expires_val = c.get("expires")
            is_session = expires_val is None or expires_val == -1
            cookie_metas.append(
                CookieMeta(
                    name=cname,
                    domain=c.get("domain") or page_host,
                    path=c.get("path") or "/",
                    secure=bool(c.get("secure", False)),
                    http_only=bool(c.get("httpOnly", False)),
                    same_site=c.get("sameSite"),
                    is_session=is_session,
                    is_third_party=is_third_party,
                )
            )
        cookie_names = sorted(set(cookie_names))
    except Exception:
        pass

    sig = dom_data.get("auditSignals") or {}
    v_raw = sig.get("vitals") or {}
    vitals = CoreWebVitals(
        lcp_ms=v_raw.get("lcpMs"),
        lcp_status=v_raw.get("lcpStatus", "unavailable"),
        cls_score=v_raw.get("clsScore"),
        cls_status=v_raw.get("clsStatus", "unavailable"),
        inp_ms=v_raw.get("inpMs"),
        inp_status=v_raw.get("inpStatus", "unavailable"),
    )

    audit_signals = AuditSignals(
        response_headers={k.lower(): v for k, v in (response_headers or {}).items()},
        redirect_chain=list(redirect_chain or []),
        ttfb_ms=sig.get("ttfbMs"),
        dom_content_loaded_ms=sig.get("dclMs"),
        load_time_ms=sig.get("loadMs"),
        vitals=vitals,
        cookies=cookie_metas,
        scripts_count=sig.get("scriptsCount", 0),
        stylesheets_count=sig.get("stylesheetsCount", 0),
        images_total=sig.get("imagesTotal", 0),
        images_missing_alt=sig.get("imagesMissingAlt", 0),
        forms_count=sig.get("formsCount", 0),
        inputs_missing_label=sig.get("inputsMissingLabel", 0),
        buttons_without_name=sig.get("buttonsWithoutName", 0),
        has_main_landmark=sig.get("hasMainLandmark", False),
        has_nav_landmark=sig.get("hasNavLandmark", False),
        has_header_landmark=sig.get("hasHeaderLandmark", False),
        has_footer_landmark=sig.get("hasFooterLandmark", False),
        viewport_meta=sig.get("viewportMeta"),
        has_favicon=sig.get("hasFavicon", False),
        schema_types=sig.get("schemaTypes", []),
        word_count=sig.get("wordCount", 0),
        h1_count=sig.get("h1Count", 0),
        has_heading_skip=sig.get("hasHeadingSkip", False),
        mixed_content_urls=sig.get("mixedContentUrls", []),
        third_party_hosts=sig.get("thirdPartyHosts", []),
        analytics_indicators=sig.get("analyticsIndicators", []),
        consent_indicators=sig.get("consentIndicators", []),
        integration_indicators=sig.get("integrationIndicators", []),
        cms_indicators=sig.get("cmsIndicators", []),
        font_families=sig.get("fontFamilies", []),
        cta_texts=sig.get("ctaTexts", []),
        social_links=sig.get("socialLinks", []),
        privacy_link=sig.get("privacyLink"),
        terms_link=sig.get("termsLink"),
        cookie_names=cookie_names,
        rendered_html_bytes=rendered_html_bytes,
    )

    metadata = PageMetadata(
        meta_description=dom_data.get("metaDescription"),
        meta_keywords=dom_data.get("metaKeywords"),
        og_title=dom_data.get("ogTitle"),
        og_description=dom_data.get("ogDescription"),
        og_url=dom_data.get("ogUrl"),
        og_image=dom_data.get("ogImage"),
        twitter_card=dom_data.get("twitterCard"),
        twitter_title=dom_data.get("twitterTitle"),
        twitter_description=dom_data.get("twitterDescription"),
        twitter_image=dom_data.get("twitterImage"),
    )

    headings = [
        HeadingItem(level=h["level"], text=h["text"])
        for h in dom_data.get("headings", [])
    ]

    visible_content = VisibleContent(
        main_text=main_text,
        paragraphs=dom_data.get("paragraphs", []),
        lists=dom_data.get("lists", []),
        tables=dom_data.get("tables", []),
        image_alts=dom_data.get("imageAlts", []),
        nav_text=dom_data.get("navText", []),
    )

    page_description = metadata.meta_description or metadata.og_description

    return ExtractedPageData(
        page_title=dom_data.get("title") or "",
        canonical_url=dom_data.get("canonicalUrl"),
        page_description=page_description,
        robots_meta=dom_data.get("robotsMeta"),
        language=dom_data.get("language"),
        metadata=metadata,
        headings=headings,
        visible_content=visible_content,
        rendered_html=rendered_html,
        html_truncated=html_truncated,
        text_truncated=text_truncated,
        audit_signals=audit_signals,
    )
