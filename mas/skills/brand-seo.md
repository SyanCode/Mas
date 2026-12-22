---
name: brand-seo
description: Make a site come first for its own name, above all when Google corrects the name into another word ("Showing results for…", SXNWEB read as SUNWEB) or when it is spelled several ways. Covers one spelling, WebSite/Organization data, the About page, profiles and mentions. Load it when a person searches their brand and does not find their site.
---

# Brand SEO: being found by one's own name

A search engine corrects a word when it has almost never seen it and knows a close, frequent one. "SXNWEB" is one letter
away from "SUNWEB", a big brand: as long as no page writes "SXNWEB", the correction is logical. The way out is to become a **known entity**:
the exact spelling people type, on a page Google has indexed, repeated by other sites that link to it.

## Check first

1. Which spelling do people **type**? Often in one piece and without punctuation, while the logo shows two words. That
   spelling must exist as text on the site: "SXN Web" does not count as "SXNWEB".
2. Is the home page indexed? `search_report`, or search `site:example.com`. Not indexed: fix that first, nothing else counts.
3. Search `"thename"` in quotes: it switches the correction off. No result of yours means that no indexed page of yours writes it.

## On the site

- **Pick one main name** and keep the others as declared variants. Same letters, same spaces, same capitals everywhere.
- **Title of the home page**: contains the typed spelling once, naturally (`SXNWEB (SXN Web) : création de sites internet`).
- **`WebSite` JSON-LD on the home page** (Google takes the site name from it):

```json
{"@context": "https://schema.org", "@type": "WebSite", "@id": "https://www.example.com/#website",
 "name": "SXN Web", "alternateName": ["SXNWEB", "SXNWeb", "example.com"], "url": "https://www.example.com/"}
```

- **`Organization`** (or its precise type) with the same `name` and `alternateName`, `logo`, `url`, `founder`, and `sameAs`
  listing the real profiles (LinkedIn, GitHub, Instagram, Malt, Google profile…).
- `og:site_name` = the main name.
- **Visible text**: one sentence that explains the name, on the home page or in the footer ("SXNWEB, aussi écrit SXN Web, est…").
- **An About page** (`/a-propos`) whose title and h1 carry the name: what it is, who is behind it, since when, how to reach
  them. It is the best page to rank for a name and to be cited.
- A FAQ entry when people really ask how it is written or what it means. No list of misspellings, no hidden text.
- One address: `www` and the bare domain redirect to one of the two, canonical and sitemap use the same one.

## Outside the site (the person does it, this is what decides)

- **Profiles in the exact name**, each linking to the site: Google Business Profile (allowed when clients are met in person),
  LinkedIn company page, GitHub organisation, Instagram, Malt, directories of the trade.
- **Links from the sites made for clients**: a discreet, visible "Site réalisé par SXNWEB" credit in the footer, with the client's agreement. Each one is a page that writes the name.
- Search Console: request indexing of the home page and of the About page, then follow the query of the name every week.
- When Google shows "Showing results for…", click "Search instead for…" and then the site only when really looking for it.
  Never simulate searches or clicks: it does not work and breaks the rules.

## How long

The site name is refreshed when Google crawls the home page again (days to weeks). The correction stops when enough
searches and pages use the word: often one to three months for a new name. Say so, and never promise a date.
