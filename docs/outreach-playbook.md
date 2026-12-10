# Context for building Allergenie's lead scraper and email outreach repo

I'm building a repo that finds UK food businesses, scores how well they fit my product, finds their contact email, writes a tailored cold email and sends it safely. Below is everything I learned doing this by hand in an earlier session. Treat it as requirements and hard-won lessons, not suggestions.

## The product being sold

Allergenie (allergenie.co.uk) is a digital allergen menu for restaurants. Guests scan a QR code, select what they need to avoid, and the menu adapts: unsafe dishes fade out, dishes that can be made safe by leaving something out are highlighted ("removable"), and "may contain" is supported. It covers the UK's 14 major allergens plus extra allergens and dietary options, photos per dish, themes, and venues (a venue groups menus behind one QR code). Staff use the same menu during service.

- **Plan limits (from the app code; don't hardcode, read from config):** 500 dishes, 30 menus, 50 sections per menu, 10 venues per account.
- **Pricing:** one fixed monthly price with no per-site fees. It's £4.99 in the code today and I'm considering £12.99, so keep price in config and **never put it in cold emails**.
- **Freeze:** accounts can be frozen in the off-season. Billing stops, menus are hidden, and unfreezing starts a new billing cycle. Seasonal traders love this.
- **Demo link:** https://allergenie.co.uk/menu/guest/14
- **Sender:** Alex Taietti, Founder, alex@allergenie.co.uk

## The source data (foodyas_uk_restaurants.csv)

- **Size:** 51,300 rows. Columns include name, city, category, description, address, phone, website, email, facebook, instagram, contacted, plus my added columns (message, fit_score, fit_tier, fit_reasons, final_score, web_checked, web_findings, social_activity, last_post).
- **Email coverage:** about 95% of rows have **no email**. 28,740 of those have their own website, and nearly every row has a Facebook page URL, which often shows an email in the page intro. Instagram is listed for only about 2% of rows.
- **Location:** the rows that do have an email are almost all in London.
- **Messy fields:**
  - Websites can have trailing commas, be http-only, or point to social or platform links (Facebook, Linktree, Deliveroo, Uber Eats, Just Eat, OpenTable, Etsy, Wix editor links, youtu.be).
  - Emails include placeholders (example@email.co.uk, admin@gmail.com), ordering-platform or agency domains shared across unrelated businesses (justorderonline.co.uk, zpos.co.uk), recruitment, press and privacy addresses, and tracking-code junk (sentry, wixpress).
- **Duplicates:** the same business appears under different names or branches, so dedupe by email domain and by normalised name.

## Disqualify (don't email)

- Large chains and franchises (small chains qualify: see Amendments below):
  - more than 10 sites sharing a name plus a website or business email domain (a venue listed twice counts once)
  - known chains: Nando's, Wagamama, Gordon Ramsay group, Coya, Gaucho, Comptoir Libanais, Filli Cafe, Brasserie Blanc and similar
  - addresses like franchise@
- Accommodation without a restaurant (B&Bs, guest houses, hostels, holiday lets), members' clubs, airport lounges, cinemas and theatres, festivals, and music venues without food. Hotels with a restaurant qualify (see Amendments below).
- Delivery platforms, meal kits, meal prep, manufacturers, wholesalers, coffee roasters, and online-only shops that sell products rather than a menu.
- Content creators, food bloggers and recipe accounts.
- **Buffets:** UK guidance requires allergen labelling per dish at the buffet, which Allergenie doesn't replace. That includes businesses whose website mentions a buffet (a Sunday buffet, buffets for private hire).
- Businesses already using an interactive allergen filter (a competitor's customer).
- Pubs whose kitchen is run by a separate business.
- Businesses confirmed closed.
- Anything already contacted. Match on email domain (for non-free domains) and normalised name, not just exact email.
- **Do NOT discard personal-looking emails** (a gmail address unrelated to the business name). Small independents are the best target and often use them.

## Fit scoring that worked

Text signals (category, name, description), roughly:
- **Base 3:** a food business category. Pubs only score 3 if the description mentions food.
- **+3:** already highlights allergies or free-from food (gluten free, coeliac, dairy free, free-from).
- **+2:** a cuisine with many hidden allergens: Indian and Pakistani, Lebanese and Middle Eastern, Turkish, Greek and Cypriot, Japanese, Chinese, Thai, Vietnamese, Korean, Southeast Asian, African, Caribbean, Georgian, bakeries, patisseries, cakes, desserts, ice cream.
- **+2:** street food, market stalls, vans, pop-ups, festivals. They benefit from phone updates and the off-season freeze.
- **+2:** several sites, because the fixed price has no per-site fee.
- **+1 each:** events, catering or private hire (a shareable menu link for guests); menus that change often; independent or family-run; vegan or vegetarian focus.
- **−2:** the email domain doesn't match the business name. This applies to business domains only; free email addresses are exempt.

Website signals (from visiting the site):
- **+2:** no allergen information online, or only a general "ask staff" notice.
- **+1:** allergen data already exists, such as an allergen PDF. Setup is quick, and this makes a good demo.
- **+2:** confirmed several sites. **+1:** confirmed street trading. **+1:** events or catering.
- **−8:** already uses an allergen filter tool. **−5:** retail only. **−6:** the kitchen is run by a third party. **−2:** offers a buffet.

Social activity (Facebook last post):
- **+2:** last post within 3 months.
- **0:** last post 3–12 months ago.
- **−2:** no post in over a year. Sanity-check against other signals: some groups simply neglect a branch's page.
- **−3:** the page has been deleted or hidden. Flag it for a manual check.
- **Exclude:** confirmed closed, such as a "goodbye drinks… then it's all over" post.
- **0 (not a closure signal):** age-gated "18+" pages, which is normal for venues serving alcohol.

## Checking activity and finding emails: what actually happens in practice

- **Facebook, logged out:** about 45–50 page loads, then every page goes to the login screen. "This page isn't available at the moment" often means rate limiting or a restricted page, so retry later with a pause between loads. Pages for alcohol-serving venues show "Log in to view this 18+ content". Respect the terms of service and keep a slow, steady pace. If you use a logged-in account, it risks being flagged.
- **Instagram and Facebook** can't be read by simple HTTP fetches. They need a real browser or an official API.
- **Google Places-style listings** don't expose closure status, and closed businesses still show their old hours and reviews. Don't rely on them to tell you whether a business is trading.
- **Website crawler that worked (I have a tested `find_emails.py` to port):**
  - Visit the homepage plus up to 3 same-host pages whose path matches contact, get-in-touch, about, find-us, book, reserve, enquire, catering, events or privacy. Prioritise contact pages.
  - Extract emails from `mailto:` links, Cloudflare-obfuscated `data-cfemail` (decode with XOR), "name [at] domain [dot] co [dot] uk" spellings, and a plain regex.
  - Filter junk: sentry, wixpress, image filenames like logo@2x.png, noreply, privacy, gdpr, webmaster, schema and library strings, percent-encoded addresses.
  - Pick the best address: prefer the site's own domain, then prefixes like info, hello, contact, enquiries, bookings, reservations, events, catering, orders, office, manager. Keep all found addresses in a separate column.
  - Be polite: respect robots.txt, use an honest User-Agent, wait 0.5 s between requests to a site, run about 8 workers, set a 12 s timeout, cap pages at 1.5 MB, and fall back to http if https fails.
  - Make it resumable: append results to a JSONL progress file and skip sites already done.
  - Write a status column: found, no email on site, blocked by robots.txt, or site unreachable.
- **Contact forms (hand checks, December 2026).** A static crawl reads only a page's HTML, so it misjudges forms both ways. Check a sample by hand after each change to the rules.
  - *First check, 12 sites flagged as having a form: 9 right.* The misses were a page whose only inputs were cookie-consent tick boxes, with Contact Form 7's script loaded on every page anyway (Smokin' Griddle); a hotel group's form reached through a redirect from the restaurant's own site (House of Ming); and a table-booking form next to a TripAdvisor review box (Tandoori Night Runcorn). Since then a form needs a message box *and* an email field, booking forms are recorded apart, and only forms on the business's own site count.
  - *CAPTCHAs that only load once the form is used (Ajab Gajab).* The crawler can't see them, so "no CAPTCHA" from the crawler means "none in the page's HTML", not "none". The fill-in button checks the live page again after filling and while waiting, and says when one appears.
  - *Pages flagged as having a form when they have none (The Olive Branch).* Cause not yet known, and it isn't known whether it was flagged before or after the first round of fixes. Re-check it after the next form check; if it's still flagged, save the page and add it to the tests.
  - A form that's found isn't proof a message will arrive: many submit by JavaScript to an address you can't see.
- **LESSON (this bug happened twice): key every result by a stable ID (a lead ID, website URL or Facebook URL), never by row position.** Re-sorting a file silently attached results to the wrong businesses, and a closed note ended up on an open restaurant.

## Email content rules

Structure, in this order:
1. `Subject: Allergen info for {name}`
2. `Hi {name} team,`, or a person's first name if known
3. `I run Allergenie, a digital allergen menu for {segment}.` followed by one sentence about the allergens in that cuisine or business type. **No compliment opener and no flattery.** I rejected lines like "X is a real institution" as insincere. Get straight to the point.
4. How it works (exact text below)
5. The compliance and staff paragraph (exact text below)
6. At most 2 tailored lines, then "I'd be happy to set it up for you." plus the demo link
7. "Would you be open to a quick 15-minute call?"
8. The opt-out line and signature (exact text below)

Rules:
- **Allergen names:** use only the 14 main allergen names: celery, gluten (cereals containing gluten), crustaceans, eggs, fish, lupin, milk, molluscs, mustard, nuts (tree nuts), peanuts, sesame, soya, sulphites. The app filters only by main allergens, so never imply guests can filter by specific ingredients like pine nuts or walnuts. Pine nuts are seeds and aren't covered by "nuts" anyway.
- **No price, no "free trial", no "free"** in cold emails. They trigger spam filters, and price belongs in replies.
- **Links and images:** at most one link (the demo). Some emails should have no link at all and end with "Would it be useful if I sent over a short demo?" No images or logos in the first email; plain text is safest.
- **Compliance wording:** the FSA "expects" written allergen information (it's best-practice guidance from March 2025). The legal duty is to provide information on the 14 allergens, which can be done verbally. So write "gives you that written information", never "keeps you compliant" or "required by law".
- **Greeting names:** clean them. Strip non-Latin scripts, emoji, "(Official)", "Ltd", "London", underscores, and anything after " - ", "|" or ",". Fix "'S" to "'s". Some names will still read oddly ("Hi Turkish Restaurant Peterborough team"), so put drafts in a review queue.

Exact reusable blocks:

> Guests scan a QR code, choose what they need to avoid, and the menu adapts instantly. Unsafe dishes fade out, dishes that can be made safe by leaving something out are highlighted, and vegetarian and vegan options are easy to find.

> It's also a matter of compliance, not just a nicer menu. Food businesses must give accurate information on the 14 major allergens, and since March 2025 the Food Standards Agency expects that information to be available in writing, alongside a conversation with staff. Allergenie gives you that written information, kept up to date in one place, and gives guests the easiest way to check what suits them. Your team can check the same menu during service too, so everyone works from the latest information, with fewer close calls and no out-of-date answers passed on to guests.

> If this isn't relevant for you, just let me know and I won't get in touch again.
>
> Best,
> Alex Taietti
> Founder, Allergenie
> alex@allergenie.co.uk

Tailored lines, choose up to 2:
- **Allergen data already exists:** "As you already have allergen information for each dish, moving it onto Allergenie would be quick, and guests could filter it instead of reading a chart."
- **Two sites:** "Both of your sites can share one menu from a single account at one fixed price, with no extra fees per site." For three or more: "All {n} of your locations…"
- **Stalls, vans or pop-ups:** "A QR code on the stall or van lets customers check while they queue, and you can update the menu from your phone for each market or event, or freeze the account in the off-season." Use this only for actual stalls, trucks or pop-ups, not restaurants that just describe themselves as "street food".
- **Events, catering or hire:** "Each event or catering menu can also be shared as a link with organisers and their guests before the day."
- **Bakeries:** "Your counter range and celebration cakes can sit in one account and be updated whenever the range changes."
- **Free-from businesses:** append "You already cater for guests with dietary needs, and Allergenie lets them check everything else, from nuts to sesame, before they order."
- **Fully vegan businesses** (only if 100% vegan, not just "vegan options"): "Being plant-based answers a lot of questions already, but gluten, nuts, soya, sesame and celery still turn up…"
- **Matching order for cuisine sentences:** match on category first, then the description. Otherwise a pub mentioning cake gets the bakery sentence.

**Contact-form version:** drop the subject and opt-out lines, keep it to about 1,400 characters, and write the demo link as plain text, since forms often strip links.

## Deliverability and legal

- **Domain setup:** SPF, DKIM and DMARC must pass. Send from a real mailbox, not a bulk tool, with no tracking pixels or open tracking.
- **Warm-up:** 5–10 a day in weeks 1–2, 10–20 a day in weeks 3–4 if replies come in and bounces stay low, then 20–40 a day. Stay at or below about 50 per mailbox. For scale, add a separate sending domain.
- **Bounces:** verify addresses before sending, and pause if bounces go above about 2–3%.
- **Sending pattern:** send individually (never multiple recipients in one email), in working hours, spread through the day. One follow-up only, 4–7 days later, in the same thread ("Re: …").
- **UK PECR:** limited companies can receive cold B2B email with an easy opt-out. Sole traders and partnerships are treated like individuals and generally need prior consent, and much of this list is sole traders, so store a field for business type and be cautious. Keep a permanent suppression list and honour opt-outs immediately. Check ICO guidance; this isn't legal advice.

## Human-in-the-loop requirements

- Nothing sends without my approval. Generate drafts into a review queue.
- Flag sensitive context for manual review. Example: a business's latest post was a tribute to a co-owner who had recently died.
- Flag: personal-looking addresses (keep them, just mark them), email-domain mismatches, deleted social pages, and odd greeting names.
- Track a state per lead: new → scored → email found → drafted → approved → sent → followed up → replied, bounced or unsubscribed. Log every send with a timestamp.

## Suggested pipeline shape

ingest CSV → normalise and dedupe (stable lead IDs) → disqualify → text fit score → find emails (website crawler; Facebook intro as a fallback) → website and activity checks → final score → draft emails (templates above) → review queue → rate-limited sending → reply, bounce and unsubscribe handling. Every stage should be idempotent and resumable, with cached results keyed by lead ID or URL.

## Amendments

**December 2026: A/B tests on the close and the subject.**
- *Close.* Half the first emails (without the link) end "I'd be happy to set it up for you. Would it be useful if I put together a sample with a few of your dishes, so you can see how it would look?" instead of offering a short demo. Seeing their own dishes is a smaller, more concrete step than a demo. The follow-up to those emails says the offer still stands rather than repeating it as new.
- *Subject.* Half use "Allergen questions at {name}" instead of "Allergen info for {name}". It names the problem guests and staff actually have.
- Both splits are independent of the short/full split and of each other. Compare them on the dashboard after 100+ sends per arm, then set the losing share to 0 (`sample_close_share`, `second_subject_share`).

**December 2026: hotels and small chains are leads.**
- *Hotels with a restaurant qualify.* One of Allergenie's few existing customers is a hotel with a restaurant. They score +3 as a food business when their listing mentions a restaurant or dining; otherwise they're flagged "check it has a restaurant". Their emails use a hotel opening ("hotels with restaurants") and the line "Your breakfast, restaurant, bar and event menus can each live in one account, grouped behind a single QR code." B&Bs, guest houses, hostels and holiday lets are still excluded.
- *Small chains qualify.* Plan Burrito, a small chain, is a customer, and the fixed price with no per-site fee suits them. Only large chains are excluded: the known national brands, or more than 10 distinct sites on Foodyas (`large_chain_listings`). Small chains score +2 for several sites, get one email per business (not per branch), and are flagged so the real site count and the decision-maker can be checked. An email domain shared by more than 5 listings with *unrelated* names is still treated as an agency or platform address.
