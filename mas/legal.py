"""Drafts of the legal pages of a site, filled from what Mas knows: the company's details the owner gives and
the services the audit saw on the live site (analytics, embeds, cookies).

French and English. These are starting points to read, complete and have checked, not legal advice: every
field left empty shows as ``[TO COMPLETE]`` and is listed as missing.
"""

from __future__ import annotations

import json
import re
from datetime import date

from mas.db import Database

LANGS = ("fr", "en")
FIELDS = {  # key: (max length, required for the legal notice)
    "company": (120, True), "legal_form": (60, False), "address": (250, True), "siret": (40, False), "vat": (40, False),
    "capital": (40, False), "rcs": (80, False), "email": (120, True), "phone": (40, False),
    "director": (120, True), "host_name": (120, True), "host_address": (250, True), "host_phone": (40, False),
    "dpo": (120, False), "retention_months": (3, False), "newsletter": (5, False), "contact_form": (5, False),
    "extra_services": (300, False),
}
EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")
TODO = {"fr": "[À COMPLÉTER]", "en": "[TO COMPLETE]"}
PURPOSE = {
    "analytics": {"fr": "mesure d'audience", "en": "audience measurement"},
    "marketing": {"fr": "publicité et suivi des campagnes", "en": "advertising and campaign tracking"},
    "embed": {"fr": "affichage de contenus tiers (vidéos, cartes)", "en": "display of third-party content (videos, maps)"},
    "cdn": {"fr": "chargement de ressources (polices)", "en": "loading of resources (fonts)"},
    "exempt": {"fr": "mesure d'audience", "en": "audience measurement"},
}
TITLES = {
    "legal": {"fr": "Mentions légales", "en": "Legal notice"},
    "privacy": {"fr": "Politique de confidentialité", "en": "Privacy policy"},
    "cookies": {"fr": "Politique de cookies", "en": "Cookie policy"},
}
FILES = {"legal": {"fr": "mentions-legales.md", "en": "legal-notice.md"},
         "privacy": {"fr": "politique-de-confidentialite.md", "en": "privacy-policy.md"},
         "cookies": {"fr": "politique-de-cookies.md", "en": "cookie-policy.md"}}


def clean_profile(raw: dict) -> dict:
    out = {}
    for key, (limit, _) in FIELDS.items():
        value = raw.get(key, "")
        value = " ".join(str(value).split()) if not isinstance(value, bool) else ("true" if value else "")
        if len(value) > limit:
            raise ValueError(f"{key}: at most {limit} characters")
        out[key] = value
    for key in ("email", "dpo"):
        if out[key] and "@" in out[key] and not EMAIL_RE.fullmatch(out[key]):
            raise ValueError(f"{key}: an e-mail address")
    if out["retention_months"] and not out["retention_months"].isdigit():
        raise ValueError("retention_months: a number of months")
    return out


def load(db: Database, app_id: str) -> dict:
    try:
        return clean_profile(json.loads(db.get_setting(f"legal:{app_id}") or "{}"))
    except ValueError:
        return clean_profile({})


def save(db: Database, app_id: str, raw: dict) -> dict:
    profile = clean_profile(raw)
    db.set_setting(f"legal:{app_id}", json.dumps(profile))
    return profile


def _v(profile: dict, key: str, lang: str, missing: list[str]) -> str:
    value = profile.get(key, "")
    if not value:
        missing.append(key)
        return TODO[lang]
    return value


def _services(detected: dict, profile: dict) -> list[dict]:
    services = [s for s in detected.get("services", []) if s["category"] in PURPOSE]
    for name in [x.strip() for x in profile.get("extra_services", "").split(",") if x.strip()]:
        services.append({"name": name, "category": "analytics", "region": "?"})
    return services


_MD_SPECIAL = re.compile(r"([\\`*_\[\]()#!|~])")


def _plain(value: str) -> str:
    """A profile value as literal text in Markdown: HTML and Markdown syntax escaped."""
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MD_SPECIAL.sub(r"\\\1", value)


def generate(profile: dict, detected: dict, lang: str, host: str, today: date | None = None) -> list[dict]:
    """The three documents: [{id, title, filename, markdown, missing}]."""
    lang = lang if lang in LANGS else "en"
    today = today or date.today()
    # The pages are Markdown, and many site generators let raw HTML through: a "<script>" typed in a field
    # (by an editor of the site) must stay text on the published page, and so must Markdown itself: a
    # "[ACME](javascript:…)" would be a link running script on the site with renderers that keep any scheme.
    profile = {k: _plain(v) if isinstance(v, str) else v for k, v in profile.items()}
    services = _services(detected, profile)
    out = []
    for doc_id, fn in (("legal", _legal), ("privacy", _privacy), ("cookies", _cookies)):
        missing: list[str] = []
        body = fn(profile, services, lang, host, today, missing)
        out.append({"id": doc_id, "title": TITLES[doc_id][lang], "filename": FILES[doc_id][lang],
                    "markdown": f"<!-- Draft generated by Mas on {today.isoformat()}: read it, complete it and have it checked. -->\n\n" + body,
                    "missing": list(dict.fromkeys(missing))})
    return out


def _legal(p: dict, services: list, lang: str, host: str, today: date, miss: list[str]) -> str:
    g = lambda k: _v(p, k, lang, miss)  # noqa: E731
    reg = ", ".join(x for x in (f"SIRET {p['siret']}" if p["siret"] else "", f"RCS {p['rcs']}" if p["rcs"] else "",
                                f"TVA {p['vat']}" if p["vat"] else "", f"capital {p['capital']}" if p["capital"] else "") if x)
    if lang == "fr":
        return f"""# Mentions légales

*Dernière mise à jour : {today.strftime('%d/%m/%Y')}*

## Éditeur du site

Le site **{host}** est édité par **{g('company')}**{f", {p['legal_form']}" if p['legal_form'] else ""}{f" ({reg})" if reg else ""}.

- Adresse : {g('address')}
- E-mail : {g('email')}{f"{chr(10)}- Téléphone : {p['phone']}" if p['phone'] else ""}
- Directeur de la publication : {g('director')}

## Hébergeur

Le site est hébergé par **{g('host_name')}**, {g('host_address')}{f", téléphone : {p['host_phone']}" if p['host_phone'] else ""}.

## Propriété intellectuelle

L'ensemble des contenus du site (textes, images, logos, graphismes) est protégé par le droit d'auteur. Toute reproduction ou représentation, totale ou partielle, sans autorisation écrite de l'éditeur est interdite.

## Données personnelles

Le traitement des données personnelles est décrit dans la [politique de confidentialité](/politique-de-confidentialite). Les cookies sont décrits dans la [politique de cookies](/politique-de-cookies).

## Responsabilité

L'éditeur s'efforce de fournir des informations exactes mais ne peut garantir l'absence d'erreurs ni la disponibilité permanente du site. Les liens vers d'autres sites ne sauraient engager sa responsabilité.
"""
    return f"""# Legal notice

*Last updated: {today.isoformat()}*

## Publisher

The website **{host}** is published by **{g('company')}**{f", {p['legal_form']}" if p['legal_form'] else ""}{f" ({reg})" if reg else ""}.

- Address: {g('address')}
- E-mail: {g('email')}{f"{chr(10)}- Phone: {p['phone']}" if p['phone'] else ""}
- Publication director: {g('director')}

## Hosting

The site is hosted by **{g('host_name')}**, {g('host_address')}{f", phone: {p['host_phone']}" if p['host_phone'] else ""}.

## Intellectual property

All content of the site (texts, images, logos, graphics) is protected by copyright. Any reproduction, in whole or in part, without the publisher's written permission is forbidden.

## Personal data

How personal data is processed is described in the [privacy policy](/privacy-policy). Cookies are described in the [cookie policy](/cookie-policy).

## Liability

The publisher strives to provide accurate information but cannot guarantee that it is free of errors or that the site is always available. Links to other sites do not engage the publisher's liability.
"""


def _privacy(p: dict, services: list, lang: str, host: str, today: date, miss: list[str]) -> str:
    g = lambda k: _v(p, k, lang, miss)  # noqa: E731
    months = p["retention_months"] or None
    if not months:
        miss.append("retention_months")
    keep = months or TODO[lang]
    contact = p["contact_form"] == "true" or not p["contact_form"]
    names = {s["name"] for s in services}
    us = sorted(s["name"] for s in services if "US" in s["region"])
    dpo = p["dpo"]  # (no quote reuse inside f-strings: the server may run Python 3.11)
    dpo_fr = f" · Délégué à la protection des données : {dpo}" if dpo else ""
    dpo_en = f" · Data protection officer: {dpo}" if dpo else ""
    if lang == "fr":
        lines = [f"# Politique de confidentialité", "", f"*Dernière mise à jour : {today.strftime('%d/%m/%Y')}*", "",
                 "## Qui est responsable de vos données ?", "",
                 f"**{g('company')}**, {g('address')}, est responsable du traitement des données personnelles collectées sur **{host}**. "
                 f"Contact : {g('email')}{dpo_fr}.", "",
                 "## Quelles données, pourquoi et sur quelle base ?", "",
                 "| Finalité | Données | Base légale | Durée de conservation |", "|---|---|---|---|"]
        if contact:
            lines.append(f"| Répondre à vos messages (formulaire, e-mail) | nom, e-mail, message | intérêt légitime / mesures précontractuelles | {keep} mois après le dernier échange |")
        if p["newsletter"] == "true":
            lines.append("| Envoi de la lettre d'information | e-mail | consentement | jusqu'au retrait du consentement (3 ans sans activité) |")
        if any(s["category"] in ("analytics", "exempt") for s in services):
            lines.append("| Mesure d'audience | identifiants en ligne, pages vues | consentement (cookies) | 13 mois maximum |")
        if any(s["category"] == "marketing" for s in services):
            lines.append("| Publicité et suivi des campagnes | identifiants en ligne, navigation | consentement (cookies) | 13 mois maximum |")
        lines += ["", "## Destinataires", "",
                  f"Vos données sont destinées à {g('company')} et à ses prestataires techniques : l'hébergeur ({g('host_name')})"
                  + (f", ainsi que : {', '.join(sorted(names))}." if names else ".") + " Elles ne sont pas vendues.", ""]
        if us:
            lines += ["## Transferts hors de l'Union européenne", "",
                      f"Certains services ({', '.join(us)}) peuvent traiter des données aux États-Unis. Ces transferts s'appuient sur les garanties prévues par le RGPD (décision d'adéquation / clauses contractuelles types).", ""]
        lines += ["## Vos droits", "",
                  f"Vous disposez des droits d'accès, de rectification, d'effacement, de limitation, d'opposition et de portabilité, ainsi que du droit de retirer votre consentement à tout moment. Pour les exercer, écrivez à {g('email')}. Nous répondons sous un mois. "
                  "Vous pouvez aussi introduire une réclamation auprès de la CNIL (www.cnil.fr).", "",
                  "## Cookies", "", "Voir la [politique de cookies](/politique-de-cookies).", ""]
        return "\n".join(lines)
    lines = ["# Privacy policy", "", f"*Last updated: {today.isoformat()}*", "", "## Who is responsible for your data?", "",
             f"**{g('company')}**, {g('address')}, is the controller of the personal data collected on **{host}**. "
             f"Contact: {g('email')}{dpo_en}.", "",
             "## What data, why and on what basis?", "", "| Purpose | Data | Legal basis | Retention |", "|---|---|---|---|"]
    if contact:
        lines.append(f"| Answering your messages (form, e-mail) | name, e-mail, message | legitimate interest / pre-contractual steps | {keep} months after the last exchange |")
    if p["newsletter"] == "true":
        lines.append("| Sending the newsletter | e-mail | consent | until consent is withdrawn (3 years without activity) |")
    if any(s["category"] in ("analytics", "exempt") for s in services):
        lines.append("| Audience measurement | online identifiers, pages viewed | consent (cookies) | 13 months at most |")
    if any(s["category"] == "marketing" for s in services):
        lines.append("| Advertising and campaign tracking | online identifiers, browsing | consent (cookies) | 13 months at most |")
    lines += ["", "## Recipients", "",
              f"Your data is intended for {g('company')} and its technical providers: the host ({g('host_name')})"
              + (f", and: {', '.join(sorted(names))}." if names else ".") + " It is never sold.", ""]
    if us:
        lines += ["## Transfers outside the European Union", "",
                  f"Some services ({', '.join(us)}) may process data in the United States. These transfers rely on the safeguards of the GDPR (adequacy decision / standard contractual clauses).", ""]
    lines += ["## Your rights", "",
              f"You have the rights of access, rectification, erasure, restriction, objection and portability, and the right to withdraw consent at any time. To exercise them, write to {g('email')}. We answer within one month. "
              "You may also lodge a complaint with your data protection authority.", "", "## Cookies", "", "See the [cookie policy](/cookie-policy).", ""]
    return "\n".join(lines)


def _cookies(p: dict, services: list, lang: str, host: str, today: date, miss: list[str]) -> str:
    fr = lang == "fr"
    head = ("# Politique de cookies" if fr else "# Cookie policy")
    intro = (f"Un cookie est un petit fichier déposé sur votre appareil. Le site **{host}** utilise les cookies décrits ci-dessous. "
             "Ceux qui ne sont pas strictement nécessaires ne sont déposés qu'avec votre consentement, que vous pouvez modifier à tout moment."
             if fr else f"A cookie is a small file stored on your device. **{host}** uses the cookies described below. "
             "Those that are not strictly necessary are only set with your consent, which you can change at any time.")
    lines = [head, "", f"*{'Dernière mise à jour' if fr else 'Last updated'} : {today.strftime('%d/%m/%Y') if fr else today.isoformat()}*", "", intro, "",
             "## " + ("Cookies strictement nécessaires" if fr else "Strictly necessary cookies"), "",
             ("Ils font fonctionner le site (sécurité, mémorisation de votre choix de cookies). Ils ne demandent pas de consentement." if fr else
              "They make the site work (security, remembering your cookie choice). They do not require consent."), ""]
    if services:
        lines += ["## " + ("Services soumis à votre consentement" if fr else "Services subject to your consent"), "",
                  "| " + ("Service" if fr else "Service") + " | " + ("Finalité" if fr else "Purpose") + " | " + ("Pays" if fr else "Country") + " |", "|---|---|---|"]
        for s in services:
            lines.append(f"| {s['name']} | {PURPOSE[s['category']][lang]} | {s['region']} |")
        lines.append("")
    else:
        lines += [("Aucun service soumis à consentement n'a été détecté sur le site." if fr else "No service subject to consent was detected on the site."), ""]
    lines += ["## " + ("Gérer vos choix" if fr else "Managing your choices"), "",
              ('Vous pouvez modifier votre choix à tout moment avec le lien « Gérer les cookies » du site (`data-mas-cookie-settings`), ou depuis les réglages de votre navigateur.'
               if fr else 'You can change your choice at any time with the "Manage cookies" link of the site (`data-mas-cookie-settings`), or from your browser settings.'), ""]
    return "\n".join(lines)
