---
name: local-seo
description: Make a local business show up for "trade + city" searches (kinésiologue Marseille, plumber Lyon) in Google, Google Maps and Bing. Covers the Google Business Profile, matching name/address/phone, the page that answers the search, LocalBusiness data, honest reviews and local links. Load it for any site of a business with an address, an office or a service area.
---

# Local SEO: being found for "trade + city"

A search like "kinésiologue Marseille" shows two things: a map with three businesses, then the web pages. The map comes
from **Google Business Profiles**, not from websites: without a complete profile the business is absent from the most
visible part of the page, whatever the site says. Tell the person this first; no code replaces it.

Start from facts. On a Mas site run `search_report` (is the page indexed? is it shown for the search, at which
position?) then `seo_report`. The answer decides the work:

| What the report says | What is missing |
|---|---|
| Not indexed | A technical cause (robots.txt, noindex, errors, redirect). Fix it, send the sitemap, request indexing |
| Indexed, never shown for the search | The page does not talk about it: title, h1, text (below) |
| Shown after position 10 | Too little content or trust: complete the page, reviews, local links |
| Shown in 4–10 | Better title and description, reviews, internal links |

## 1. The page that answers the search

- **Title**: trade and city first, name last: `Kinésiologue à Marseille 6e (Castellane) – Prénom Nom`. 50 to 60 characters.
- **One h1** that says trade and city in a natural sentence. A poetic line can stay as the visible tagline under it, never
  as the h1: nobody searches for it.
- **First paragraph**: who, what, where, for whom, in the words clients use.
- **Practical facts in text, not in a picture**: full address, metro and parking, prices, length of a session, languages,
  who it is for, how to book, what happens at the first visit.
- **One page per real service or need** when there is enough to say about each (300 useful words at least). Link it from the
  home page with its own words as the link text.
- **A visible FAQ** with the questions clients really ask. Short, exact answers.
- **Area**: name the neighbourhoods really served in one sentence. Never create one page per district with the same text:
  Google calls these doorway pages and removes them.

## 2. Same name, address and phone everywhere

Write the name, address and phone **exactly the same way** on the site (footer of every page), in the Google Business
Profile, Bing Places, Apple Business Connect, PagesJaunes, professional directories and social profiles. One old address
left somewhere is enough to make the engines doubt.

## 3. LocalBusiness data

JSON-LD on the home page with the most precise type that is true (`Dentist`, `Plumber`, `HealthAndBeautyBusiness`,
`ProfessionalService`…): `@id`, `name`, `url`, `telephone`, `image`, `address` (PostalAddress), `geo`, `openingHoursSpecification`,
`priceRange`, `areaServed`, `hasMap`, `sameAs` (Google profile, social pages), and an `Offer` per service with its price.
Only what the page shows and what is true: a missing opening hour stays missing, ask the person. Never write
`aggregateRating` on the business's own site for its own reviews: Google ignores or penalises it.

## 4. Google Business Profile (the person does it)

Give them this list, filled in with the facts of the site:

1. Create or claim the profile on https://business.google.com and finish the verification (video, post or phone).
2. Main category = the exact trade; a few secondary ones only if true. The name is the real name, without added keywords.
3. Address, phone, opening hours, website and booking link, the same as on the site.
4. Services with prices, a description, 10 real photos (front, entrance, room, person).
5. Ask every satisfied client for a review with the short link of the profile, and answer each one.
6. Import the profile into Bing Places (https://www.bingplaces.com): it takes a minute.

## 5. Local trust

Links and mentions that make sense: the professional federation's directory, the training school, partners and
neighbours, local associations and press, the marketplace that hosts the bookings. Never buy links or reviews, never
write a review oneself: it is illegal and profiles are suspended for it.

## Health and well-being trades

Trades outside the regulated professions (kinesiology, sophrology, naturopathy…) must not promise to heal, treat or
diagnose, nor suggest stopping a medical treatment. Say "accompagner", "aider à mieux comprendre", keep the sentence
that the practice does not replace a doctor, and do not list diseases as if they were treated to win a search. Google
applies stricter trust criteria to health pages: qualification, training, legal notice and real name must be visible.

## What to say to the person

Give the state found, what was changed, what only they can do (the profile, reviews, links) and the delay: a new or
changed page takes days to weeks to move, a local position usually months. Never promise a rank.
