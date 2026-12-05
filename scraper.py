import os
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from playwright.async_api import async_playwright

# Caché en memoria (5 minutos) para respuestas instantáneas al volver a consultar
_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 300


def _parse_price(text: str) -> Optional[float]:
    cleaned = text.replace("\xa0", " ").strip()
    match = re.search(r"(\d[\d.,]*)", cleaned)
    if not match:
        return None
    num_str = match.group(1)
    # Handle thousands vs decimal separators (e.g. "2,802.94" vs "2.802,94" vs "3,49")
    if "," in num_str and "." in num_str:
        if num_str.rfind(",") < num_str.rfind("."):
            num_str = num_str.replace(",", "")
        else:
            num_str = num_str.replace(".", "").replace(",", ".")
    elif "," in num_str:
        after_comma = num_str.split(",")[-1]
        if len(after_comma) == 3:
            num_str = num_str.replace(",", "")
        else:
            num_str = num_str.replace(",", ".")
    try:
        return float(num_str)
    except ValueError:
        return None


def _detect_currency(text: str) -> str:
    lower = text.lower()
    if "bs." in lower or "ves" in lower:
        return "VES"
    if "€" in text or "eur" in lower:
        return "EUR"
    return "USD"


def _parse_warranty_days(text: str) -> int:
    lower = text.lower()
    if "sin garantía" in lower or "no warranty" in lower:
        return 0
    if "garantía completa" in lower or "full warranty" in lower or "periodo completo" in lower:
        return 30
    days_match = re.search(r"(\d+)\s*(d[ií]as?|days?)", lower)
    if days_match:
        return int(days_match.group(1))
    months_match = re.search(r"(\d+)\s*(mes|meses|month|months)", lower)
    if months_match:
        return int(months_match.group(1)) * 30
    return 0


def _parse_duration_info(text: str) -> tuple[str, int]:
    """Extract human-friendly billing cycle (Mensual, Trimestral, Semestral, Anual) and months."""
    lower = text.lower()
    if "lifetime" in lower or "de por vida" in lower or "permanente" in lower:
        return ("De por vida", 120)
    year_match = re.search(r"(\d+)\s*(a[nñ]o|a[nñ]os|year|years)", lower)
    if year_match:
        yrs = int(year_match.group(1))
        if yrs == 1:
            return ("Anual (1 año)", 12)
        return (f"{yrs} años", yrs * 12)
    month_match = re.search(r"(\d+)\s*(mes|meses|month|months)", lower)
    if month_match:
        m = int(month_match.group(1))
        if m == 1:
            return ("Mensual (1 mes)", 1)
        if m == 3:
            return ("Trimestral (3 meses)", 3)
        if m == 6:
            return ("Semestral (6 meses)", 6)
        if m == 12:
            return ("Anual (12 meses)", 12)
        return (f"{m} meses", m)
    return ("Mensual (1 mes)", 1)


def _extract_highlights(text: str) -> List[str]:
    lower = text.lower()
    tags: List[str] = []
    checks = [
        ("4k", "4K UHD"),
        ("sin vpn", "Sin VPN"),
        ("no vpn", "Sin VPN"),
        ("sin anuncios", "Sin anuncios"),
        ("no ads", "Sin anuncios"),
        ("renovable", "Renovable"),
        ("garantía completa", "Garantía completa"),
        ("instant", "Entrega rápida"),
        ("global", "Global"),
    ]
    for kw, label in checks:
        if kw in lower and label not in tags:
            tags.append(label)
    return tags[:5]


def _extract_plan_tier(text: str) -> str:
    """Extract plan tier (Plus, Pro, Ultra, Premium, Extra, Standard, Basic, etc.)."""
    lower = text.lower()
    tiers = [
        ("ultra", "Ultra"),
        ("max", "Max"),
        ("pro", "Pro"),
        ("plus", "Plus"),
        ("team", "Team"),
        ("enterprise", "Enterprise"),
        ("premium", "Premium"),
        ("extra", "Extra"),
        ("standard", "Standard"),
        ("estándar", "Standard"),
        ("basic", "Basic"),
        ("básico", "Basic"),
        ("family", "Family"),
        ("familiar", "Family"),
        ("individual", "Individual"),
        ("vip", "VIP"),
        ("starter", "Starter"),
        ("go", "Go"),
    ]
    for kw, label in tiers:
        if re.search(rf"\b{re.escape(kw)}\b", lower):
            return label
    parts = [p.strip() for p in text.split("-") if p.strip()]
    if len(parts) >= 3:
        return parts[-1][:24]
    return "Estándar"


def _demo_response(service: Dict[str, Any], min_warranty_days: int) -> Dict[str, Any]:
    sid = service["id"]
    if sid == "mubi":
        return {
            "service_id": sid,
            "service_name": service["name"],
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "min_warranty_days": min_warranty_days,
            "direct": {"available": False, "price_usd": None, "status_text": "No disponible", "plan_label": "1 mes"},
            "best_marketplace": None,
            "marketplace_status": "No disponible",
            "rejected_short_warranty_count": 2,
            "source_url": service["url"],
            "demo_mode": True,
        }

    return {
        "service_id": sid,
        "service_name": service["name"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "min_warranty_days": min_warranty_days,
        "direct": {
            "available": True,
            "price_usd": 4.99 if sid == "netflix" else 5.49,
            "status_text": "Disponible",
            "plan_label": "1 mes · Perfil privado",
        },
        "best_marketplace": {
            "available": True,
            "seller_name": "TopAccounts_Pro",
            "rating": 4.9,
            "price_usd": 3.85 if sid == "netflix" else 4.20,
            "warranty_days": 30,
            "plan_label": "1 mes · Garantía completa",
        },
        "marketplace_status": "Disponible",
        "rejected_short_warranty_count": 4,
        "source_url": service["url"],
        "demo_mode": True,
    }


async def parse_gamsgo_page(
    page,
    service: Dict[str, Any],
    min_warranty_days: int,
    url_override: Optional[str] = None,
) -> Dict[str, Any]:
    url = url_override or page.url
    out_of_stock_markers = ["agotado", "sold out", "no disponible", "out of stock", "sin stock"]

    direct_available = False
    direct_price: Optional[float] = None
    direct_currency = "USD"
    direct_plan_label = "GamsGo Direct"
    direct_duration_label = "Mensual (1 mes)"
    direct_available_durations: List[str] = []

    # 1) Direct subscription (/es/details/...), Gift Cards (/es/gift-cards/...), or Top-ups (/es/top-up/...)
    if "/details/" in url or "/gift-cards/" in url or "/top-up/" in url:
        body_head = (await page.inner_text("body"))[:3000]
        for dur_pat in [r"1\s*mes", r"3\s*meses", r"6\s*meses", r"12\s*meses", r"1\s*año"]:
            m = re.search(dur_pat, body_head, re.IGNORECASE)
            if m:
                lbl, _ = _parse_duration_info(m.group(0))
                if lbl not in direct_available_durations:
                    direct_available_durations.append(lbl)

        for selector in [".average-price", ".total-price", ".price-container .price", ".ui-price"]:
            loc = page.locator(selector)
            if await loc.count() > 0:
                txt = (await loc.first.inner_text()).strip()
                parsed = _parse_price(txt)
                if parsed and parsed > 0:
                    direct_price = parsed
                    direct_currency = _detect_currency(txt)
                    direct_available = True
                    if "/month" in txt.lower() or "/ mes" in txt.lower():
                        direct_plan_label = "Suscripción mensual"
                        direct_duration_label = "Mensual (1 mes)"
                    elif "/gift-cards/" in url:
                        direct_plan_label = "Tarjeta de regalo"
                        direct_duration_label = "Pago único"
                    elif "/top-up/" in url:
                        direct_plan_label = "Recarga directa"
                        direct_duration_label = "Pago único"
                    elif direct_available_durations:
                        direct_duration_label = direct_available_durations[0]
                    break

        if direct_available:
            buy_area = page.locator("button, [class*='buy'], [class*='subscribe'], [class*='stock']")
            buy_count = await buy_area.count()
            for i in range(min(buy_count, 15)):
                btn_txt = (await buy_area.nth(i).inner_text()).lower()
                if any(m in btn_txt for m in out_of_stock_markers):
                    direct_available = False
                    break

    qualifying_sellers: List[Dict[str, Any]] = []
    private_sellers: List[Dict[str, Any]] = []
    shared_sellers: List[Dict[str, Any]] = []
    rejected_count = 0

    async def _extract_list_items() -> None:
        nonlocal rejected_count
        cards = page.locator(".list-content-item")
        cnt = await cards.count()
        for i in range(min(cnt, 50)):
            card = cards.nth(i)
            card_text = await card.inner_text()
            if any(m in card_text.lower() for m in out_of_stock_markers):
                continue

            warranty_loc = card.locator(".warranty-period-btn")
            warranty_text = (await warranty_loc.first.inner_text()) if await warranty_loc.count() > 0 else card_text
            warranty_days = _parse_warranty_days(warranty_text)

            price_loc = card.locator(".sku-price .ui-price")
            price_text = (await price_loc.first.inner_text()) if await price_loc.count() > 0 else card_text
            price = _parse_price(price_text)
            if price is None:
                continue

            if warranty_days < min_warranty_days:
                rejected_count += 1
                continue

            href = await card.get_attribute("href")
            if not href:
                a_loc = card.locator("a[href]")
                if await a_loc.count() > 0:
                    href = await a_loc.first.get_attribute("href")
            offer_url = f"https://www.gamsgo.com{href}" if href and href.startswith("/") else (href or url)

            seller_loc = card.locator(".sku-seller-name")
            seller_name = (await seller_loc.first.inner_text()).strip() if await seller_loc.count() > 0 else f"Vendedor #{i+1}"

            rate_loc = card.locator(".appraisal-rate")
            rating = None
            if await rate_loc.count() > 0:
                try:
                    rating = float((await rate_loc.first.inner_text()).strip())
                except ValueError:
                    rating = None

            plan_loc = card.locator(".sku-type")
            plan_label = (await plan_loc.first.inner_text()).strip() if await plan_loc.count() > 0 else "1 mes"
            plan_lower = (plan_label + " " + card_text[:200]).lower()
            duration_label, duration_months = _parse_duration_info(plan_label + " " + card_text[:180])

            time_loc = card.locator(".sku-time")
            delivery_time = "Instante"
            if await time_loc.count() > 0:
                t_raw = (await time_loc.first.inner_text()).strip().splitlines()[0]
                if t_raw and "día" not in t_raw.lower():
                    delivery_time = t_raw
            elif "instante" in card_text.lower():
                delivery_time = "Instante"

            pos_match = re.search(r"(\d+(?:\.\d+)?%)", card_text)
            positive_rate = pos_match.group(1) if pos_match else None

            sales_match = re.search(r"\(([\d,\.]+)\)", card_text)
            sales_count = sales_match.group(1) if sales_match else None

            is_shared = "compartid" in plan_lower or "shared" in plan_lower
            plan_tier = _extract_plan_tier(plan_label + " " + card_text[:150])

            offer = {
                "available": True,
                "seller_name": seller_name[:40],
                "rating": rating,
                "positive_rate": positive_rate,
                "sales_count": sales_count,
                "price_usd": price,
                "currency": _detect_currency(price_text),
                "warranty_days": warranty_days,
                "plan_label": plan_label,
                "plan_tier": plan_tier,
                "duration_label": duration_label,
                "duration_months": duration_months,
                "delivery_time": delivery_time,
                "highlights": _extract_highlights(card_text),
                "account_type": "Cuenta Compartida" if is_shared else "Cuenta Privada",
                "url": offer_url,
            }
            qualifying_sellers.append(offer)
            if is_shared:
                shared_sellers.append(offer)
            else:
                private_sellers.append(offer)

    # 2) Marketplace list (/es/accounts/...) -> .list-content-item
    list_cards = page.locator(".list-content-item")
    list_count = await list_cards.count()

    if list_count > 0:
        await _extract_list_items()

        # Si no aparecieron ofertas compartidas >= min_warranty en los primeros resultados,
        # activamos el filtro lateral "Perfil compartido" para buscarlas en vivo.
        if not shared_sellers:
            clicked_shared = await page.evaluate("""() => {
                const labels = Array.from(document.querySelectorAll('.checkbox-item-label'));
                const target = labels.find(el => /perfil compartido|shared/i.test(el.innerText.trim()));
                if (target) { target.click(); return true; }
                return false;
            }""")
            if clicked_shared:
                await page.wait_for_timeout(2500)
                await _extract_list_items()

        # Si no aparecieron ofertas privadas >= min_warranty, activamos "1 perfil privado"
        if not private_sellers:
            clicked_private = await page.evaluate("""() => {
                const labels = Array.from(document.querySelectorAll('.checkbox-item-label'));
                const target = labels.find(el => /perfil privado|private|acceso completo/i.test(el.innerText.trim()));
                if (target) { target.click(); return true; }
                return false;
            }""")
            if clicked_private:
                await page.wait_for_timeout(2500)
                await _extract_list_items()

    # 3) Single Marketplace product (/es/marketplace/...) -> .info-area
    info_rows = page.locator(".info-area")
    info_count = await info_rows.count()
    if list_count == 0 and info_count > 0:
        page_lower = (await page.inner_text("body"))[:2500].lower()
        for i in range(min(info_count, 40)):
            row = info_rows.nth(i)
            row_text = await row.inner_text()
            if any(m in row_text.lower() for m in out_of_stock_markers):
                continue

            warranty_days = _parse_warranty_days(row_text)

            price_loc = row.locator(".ui-price")
            price_text = (await price_loc.first.inner_text()) if await price_loc.count() > 0 else row_text
            price = _parse_price(price_text)
            if price is None:
                continue

            if warranty_days < min_warranty_days:
                rejected_count += 1
                continue

            lines = [l.strip() for l in row_text.splitlines() if l.strip()]
            seller_name = lines[0] if lines else f"Vendedor #{i+1}"
            rate_loc = row.locator(".appraisal-rate")
            rating = None
            if await rate_loc.count() > 0:
                try:
                    rating = float((await rate_loc.first.inner_text()).strip())
                except ValueError:
                    rating = None

            combined_lower = (row_text + " " + page_lower).lower()
            duration_label, duration_months = _parse_duration_info(row_text + " " + page_lower[:600])
            pos_match = re.search(r"(\d+(?:\.\d+)?%)", row_text)
            positive_rate = pos_match.group(1) if pos_match else None
            sales_match = re.search(r"\(([\d,\.]+)\)", row_text)
            sales_count = sales_match.group(1) if sales_match else None

            is_shared = "compartid" in combined_lower or "shared" in combined_lower
            plan_tier = _extract_plan_tier(row_text + " " + page_lower[:400])

            offer = {
                "available": True,
                "seller_name": seller_name[:40],
                "rating": rating,
                "positive_rate": positive_rate,
                "sales_count": sales_count,
                "price_usd": price,
                "currency": _detect_currency(price_text),
                "warranty_days": warranty_days,
                "plan_label": "Marketplace",
                "plan_tier": plan_tier,
                "duration_label": duration_label,
                "duration_months": duration_months,
                "delivery_time": "Entrega rápida",
                "highlights": _extract_highlights(row_text),
                "account_type": "Cuenta Compartida" if is_shared else "Cuenta Privada",
                "url": url,
            }
            qualifying_sellers.append(offer)
            if is_shared:
                shared_sellers.append(offer)
            else:
                private_sellers.append(offer)

    qualifying_sellers.sort(key=lambda s: s["price_usd"])
    private_sellers.sort(key=lambda s: s["price_usd"])
    shared_sellers.sort(key=lambda s: s["price_usd"])

    # Deduplicate all_offers by (seller_name, price_usd, account_type)
    seen_keys = set()
    unique_offers: List[Dict[str, Any]] = []
    for off in qualifying_sellers:
        k = (off["seller_name"], off["price_usd"], off["account_type"], off["duration_label"])
        if k not in seen_keys:
            seen_keys.add(k)
            unique_offers.append(off)

    best_marketplace = unique_offers[0] if unique_offers else None
    best_private = private_sellers[0] if private_sellers else (
        best_marketplace if best_marketplace and best_marketplace.get("account_type") != "Cuenta Compartida" else None
    )
    best_shared = shared_sellers[0] if shared_sellers else None
    is_marketplace_only = "/accounts/" in url or "/marketplace/" in url

    available_plans = sorted(
        {o["plan_tier"] for o in unique_offers if o.get("plan_tier")}
    )

    return {
        "service_id": service["id"],
        "service_name": service["name"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "min_warranty_days": min_warranty_days,
        "available_plans": available_plans,
        "direct": {
            "available": direct_available,
            "is_marketplace_only": is_marketplace_only,
            "price_usd": direct_price if direct_available else None,
            "currency": direct_currency,
            "status_text": "Solo Marketplace" if (is_marketplace_only and not direct_available) else ("Disponible" if direct_available else "No disponible"),
            "plan_label": direct_plan_label,
            "duration_label": direct_duration_label,
            "available_durations": direct_available_durations,
            "url": url,
        },
        "best_marketplace": best_marketplace,
        "best_private": best_private,
        "best_shared": best_shared,
        "all_offers": unique_offers[:25],
        "marketplace_status": "Disponible" if best_marketplace else f"No disponible (sin garantía >= {min_warranty_days} días)",
        "rejected_short_warranty_count": rejected_count,
        "source_url": url,
        "demo_mode": False,
    }


def parse_gamsgo_html_fast(
    html: str,
    service: Dict[str, Any],
    min_warranty_days: int,
    url: str,
) -> Dict[str, Any]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    out_of_stock_markers = ["agotado", "sold out", "no disponible", "out of stock", "sin stock"]

    direct_available = False
    direct_price: Optional[float] = None
    direct_currency = "USD"
    direct_plan_label = "GamsGo Direct"
    direct_duration_label = "Mensual (1 mes)"
    direct_available_durations: List[str] = []

    body_text = soup.get_text(" ", strip=True)
    body_head = body_text[:3000]
    if "/details/" in url or "/gift-cards/" in url or "/top-up/" in url:
        for dur_pat in [r"1\s*mes", r"3\s*meses", r"6\s*meses", r"12\s*meses", r"1\s*año"]:
            m = re.search(dur_pat, body_head, re.IGNORECASE)
            if m:
                lbl, _ = _parse_duration_info(m.group(0))
                if lbl not in direct_available_durations:
                    direct_available_durations.append(lbl)

        for selector in [".average-price", ".total-price", ".price-container .price", ".ui-price"]:
            el = soup.select_one(selector)
            if el:
                txt = el.get_text(" ", strip=True)
                parsed = _parse_price(txt)
                if parsed and parsed > 0:
                    direct_price = parsed
                    direct_currency = _detect_currency(txt)
                    direct_available = True
                    if "/month" in txt.lower() or "/ mes" in txt.lower():
                        direct_plan_label = "Suscripción mensual"
                        direct_duration_label = "Mensual (1 mes)"
                    elif "/gift-cards/" in url:
                        direct_plan_label = "Tarjeta de regalo"
                        direct_duration_label = "Pago único"
                    elif "/top-up/" in url:
                        direct_plan_label = "Recarga directa"
                        direct_duration_label = "Pago único"
                    elif direct_available_durations:
                        direct_duration_label = direct_available_durations[0]
                    break

    qualifying_sellers: List[Dict[str, Any]] = []
    private_sellers: List[Dict[str, Any]] = []
    shared_sellers: List[Dict[str, Any]] = []
    rejected_count = 0

    cards = soup.select(".list-content-item")
    for i, card in enumerate(cards[:50]):
        card_text = card.get_text(" ", strip=True)
        if any(m in card_text.lower() for m in out_of_stock_markers):
            continue

        w_el = card.select_one(".warranty-period-btn")
        warranty_days = _parse_warranty_days(w_el.get_text(" ", strip=True) if w_el else card_text)

        p_el = card.select_one(".sku-price .ui-price")
        price_text = p_el.get_text(" ", strip=True) if p_el else card_text
        price = _parse_price(price_text)
        if price is None:
            continue
        if warranty_days < min_warranty_days:
            rejected_count += 1
            continue

        href = card.get("href")
        if not href:
            a_el = card.select_one("a[href]")
            href = a_el.get("href") if a_el else None
        offer_url = f"https://www.gamsgo.com{href}" if isinstance(href, str) and href.startswith("/") else (href or url)

        s_el = card.select_one(".sku-seller-name")
        seller_name = s_el.get_text(" ", strip=True) if s_el else f"Vendedor #{i+1}"

        r_el = card.select_one(".appraisal-rate")
        rating = None
        if r_el:
            try:
                rating = float(r_el.get_text(" ", strip=True).split()[0])
            except ValueError:
                rating = None

        plan_el = card.select_one(".sku-type")
        plan_label = plan_el.get_text(" ", strip=True) if plan_el else "1 mes"
        plan_lower = (plan_label + " " + card_text[:200]).lower()
        duration_label, duration_months = _parse_duration_info(plan_label + " " + card_text[:180])

        t_el = card.select_one(".sku-time")
        delivery_time = "Instante"
        if t_el:
            t_raw = t_el.get_text(" ", strip=True).split()[0]
            if t_raw and "día" not in t_raw.lower():
                delivery_time = t_raw

        pos_match = re.search(r"(\d+(?:\.\d+)?%)", card_text)
        sales_match = re.search(r"\(([\d,\.]+)\)", card_text)
        is_shared = "compartid" in plan_lower or "shared" in plan_lower
        offer = {
            "available": True,
            "seller_name": seller_name[:40],
            "rating": rating,
            "positive_rate": pos_match.group(1) if pos_match else None,
            "sales_count": sales_match.group(1) if sales_match else None,
            "price_usd": price,
            "currency": _detect_currency(price_text),
            "warranty_days": warranty_days,
            "plan_label": plan_label,
            "plan_tier": _extract_plan_tier(plan_label + " " + card_text[:150]),
            "duration_label": duration_label,
            "duration_months": duration_months,
            "delivery_time": delivery_time,
            "highlights": _extract_highlights(card_text),
            "account_type": "Cuenta Compartida" if is_shared else "Cuenta Privada",
            "url": offer_url,
        }
        qualifying_sellers.append(offer)
        (shared_sellers if is_shared else private_sellers).append(offer)

    if not cards:
        info_rows = soup.select(".info-area")
        page_lower = body_head.lower()
        for i, row in enumerate(info_rows[:40]):
            row_text = row.get_text("\n", strip=True)
            if any(m in row_text.lower() for m in out_of_stock_markers):
                continue
            warranty_days = _parse_warranty_days(row_text)
            p_el = row.select_one(".ui-price")
            price_text = p_el.get_text(" ", strip=True) if p_el else row_text
            price = _parse_price(price_text)
            if price is None:
                continue
            if warranty_days < min_warranty_days:
                rejected_count += 1
                continue
            lines = [l.strip() for l in row_text.splitlines() if l.strip()]
            seller_name = lines[0] if lines else f"Vendedor #{i+1}"
            r_el = row.select_one(".appraisal-rate")
            rating = None
            if r_el:
                try:
                    rating = float(r_el.get_text(" ", strip=True).split()[0])
                except ValueError:
                    rating = None
            combined_lower = (row_text + " " + page_lower).lower()
            duration_label, duration_months = _parse_duration_info(row_text + " " + page_lower[:600])
            pos_match = re.search(r"(\d+(?:\.\d+)?%)", row_text)
            sales_match = re.search(r"\(([\d,\.]+)\)", row_text)
            is_shared = "compartid" in combined_lower or "shared" in combined_lower
            offer = {
                "available": True,
                "seller_name": seller_name[:40],
                "rating": rating,
                "positive_rate": pos_match.group(1) if pos_match else None,
                "sales_count": sales_match.group(1) if sales_match else None,
                "price_usd": price,
                "currency": _detect_currency(price_text),
                "warranty_days": warranty_days,
                "plan_label": "Marketplace",
                "plan_tier": _extract_plan_tier(row_text + " " + page_lower[:400]),
                "duration_label": duration_label,
                "duration_months": duration_months,
                "delivery_time": "Entrega rápida",
                "highlights": _extract_highlights(row_text),
                "account_type": "Cuenta Compartida" if is_shared else "Cuenta Privada",
                "url": url,
            }
            qualifying_sellers.append(offer)
            (shared_sellers if is_shared else private_sellers).append(offer)

    qualifying_sellers.sort(key=lambda s: s["price_usd"])
    private_sellers.sort(key=lambda s: s["price_usd"])
    shared_sellers.sort(key=lambda s: s["price_usd"])
    seen_keys = set()
    unique_offers: List[Dict[str, Any]] = []
    for off in qualifying_sellers:
        k = (off["seller_name"], off["price_usd"], off["account_type"], off["duration_label"])
        if k not in seen_keys:
            seen_keys.add(k)
            unique_offers.append(off)

    best_marketplace = unique_offers[0] if unique_offers else None
    best_private = private_sellers[0] if private_sellers else (
        best_marketplace if best_marketplace and best_marketplace.get("account_type") != "Cuenta Compartida" else None
    )
    best_shared = shared_sellers[0] if shared_sellers else None
    is_marketplace_only = "/accounts/" in url or "/marketplace/" in url
    available_plans = sorted({o["plan_tier"] for o in unique_offers if o.get("plan_tier")})

    return {
        "service_id": service["id"],
        "service_name": service["name"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "min_warranty_days": min_warranty_days,
        "available_plans": available_plans,
        "direct": {
            "available": direct_available,
            "is_marketplace_only": is_marketplace_only,
            "price_usd": direct_price if direct_available else None,
            "currency": direct_currency,
            "status_text": "Solo Marketplace" if (is_marketplace_only and not direct_available) else ("Disponible" if direct_available else "No disponible"),
            "plan_label": direct_plan_label,
            "duration_label": direct_duration_label,
            "available_durations": direct_available_durations,
            "url": url,
        },
        "best_marketplace": best_marketplace,
        "best_private": best_private,
        "best_shared": best_shared,
        "all_offers": unique_offers[:25],
        "marketplace_status": "Disponible" if best_marketplace else f"No disponible (sin garantía >= {min_warranty_days} días)",
        "rejected_short_warranty_count": rejected_count,
        "source_url": url,
        "demo_mode": False,
    }


async def check_service_on_demand(service: Dict[str, Any], min_warranty_days: int = 30) -> Dict[str, Any]:
    if os.getenv("DEMO_MODE", "false").lower() == "true":
        return _demo_response(service, min_warranty_days)

    cache_key = f"{service['id']}:{min_warranty_days}"
    cached = _CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _CACHE_TTL_SECONDS:
        return cached[1]

    zenrows_key = os.getenv("ZENROWS_API_KEY", "").strip()
    scraperapi_key = os.getenv("SCRAPERAPI_KEY", "").strip()
    if zenrows_key or scraperapi_key:
        import asyncio
        from urllib.parse import quote
        from urllib.request import urlopen, Request

        target_url = service["url"]
        def _build_api(u: str) -> str:
            if zenrows_key:
                return f"https://api.zenrows.com/v1/?apikey={zenrows_key}&url={quote(u, safe='')}&js_render=true&antibot=true&wait=2500"
            return f"https://api.scraperapi.com/?api_key={scraperapi_key}&url={quote(u, safe='')}&render=true"

        def _fetch(u: str) -> str:
            req = Request(_build_api(u), headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=45) as resp:
                return resp.read().decode("utf-8", errors="ignore")

        try:
            html = await asyncio.to_thread(_fetch, target_url)
            res = parse_gamsgo_html_fast(html, service, min_warranty_days, target_url)
            m_url = service.get("marketplace_url") or (target_url.replace("/details/", "/accounts/") if "/details/" in target_url else None)
            if m_url and not res.get("all_offers"):
                try:
                    m_html = await asyncio.to_thread(_fetch, m_url)
                    m_res = parse_gamsgo_html_fast(m_html, service, min_warranty_days, m_url)
                    if m_res.get("all_offers"):
                        for k in ("best_marketplace", "best_private", "best_shared", "all_offers", "marketplace_status", "rejected_short_warranty_count", "available_plans"):
                            res[k] = m_res[k]
                except Exception:
                    pass
            if res.get("direct", {}).get("available") or res.get("best_marketplace"):
                _CACHE[cache_key] = (time.monotonic(), res)
            return res
        except Exception as exc:
            return {
                "service_id": service["id"],
                "service_name": service["name"],
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "min_warranty_days": min_warranty_days,
                "direct": {"available": False, "price_usd": None, "status_text": "No disponible", "plan_label": ""},
                "best_marketplace": None,
                "marketplace_status": "No disponible",
                "rejected_short_warranty_count": 0,
                "error": str(exc),
                "source_url": target_url,
                "demo_mode": False,
            }

    proxy_url = os.getenv("PROXY_URL", "").strip()
    launch_kwargs: Dict[str, Any] = {}
    if proxy_url:
        from urllib.parse import urlparse
        parsed_proxy = urlparse(proxy_url)
        proxy_cfg: Dict[str, str] = {
            "server": f"{parsed_proxy.scheme}://{parsed_proxy.hostname}:{parsed_proxy.port}"
            if parsed_proxy.hostname and parsed_proxy.port
            else proxy_url
        }
        if parsed_proxy.username:
            proxy_cfg["username"] = parsed_proxy.username
        if parsed_proxy.password:
            proxy_cfg["password"] = parsed_proxy.password
        launch_kwargs["proxy"] = proxy_cfg

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(
                channel="chrome",
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
                **launch_kwargs,
            )
        except Exception:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
                **launch_kwargs,
            )

        context = await browser.new_context(
            locale="es-ES",
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        await context.add_cookies([
            {"name": "currency", "value": "USD", "domain": ".gamsgo.com", "path": "/"}
        ])
        page = await context.new_page()
        await page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        try:
            zenrows_key = os.getenv("ZENROWS_API_KEY", "").strip()
            scraperapi_key = os.getenv("SCRAPERAPI_KEY", "").strip()

            if zenrows_key or scraperapi_key:
                import asyncio
                from urllib.parse import quote
                from urllib.request import urlopen, Request

                target_url = service["url"]
                if zenrows_key:
                    api_url = (
                        f"https://api.zenrows.com/v1/?apikey={zenrows_key}"
                        f"&url={quote(target_url, safe='')}&js_render=true&antibot=true&wait=3000"
                    )
                else:
                    api_url = (
                        f"https://api.scraperapi.com/?api_key={scraperapi_key}"
                        f"&url={quote(target_url, safe='')}&render=true"
                    )

                def _fetch_html() -> str:
                    req = Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
                    with urlopen(req, timeout=45) as resp:
                        return resp.read().decode("utf-8", errors="ignore")

                html = await asyncio.to_thread(_fetch_html)
                await page.set_content(html, wait_until="domcontentloaded")
                res = await parse_gamsgo_page(
                    page, service, min_warranty_days, url_override=target_url
                )
                m_url = service.get("marketplace_url") or (
                    target_url.replace("/details/", "/accounts/")
                    if "/details/" in target_url
                    else None
                )
                if m_url and not res.get("all_offers"):
                    if zenrows_key:
                        m_api_url = (
                            f"https://api.zenrows.com/v1/?apikey={zenrows_key}"
                            f"&url={quote(m_url, safe='')}&js_render=true&antibot=true&wait=3000"
                        )
                    else:
                        m_api_url = (
                            f"https://api.scraperapi.com/?api_key={scraperapi_key}"
                            f"&url={quote(m_url, safe='')}&render=true"
                        )
                    def _fetch_m_html() -> str:
                        req = Request(m_api_url, headers={"User-Agent": "Mozilla/5.0"})
                        with urlopen(req, timeout=45) as resp:
                            return resp.read().decode("utf-8", errors="ignore")
                    try:
                        m_html = await asyncio.to_thread(_fetch_m_html)
                        await page.set_content(m_html, wait_until="domcontentloaded")
                        m_res = await parse_gamsgo_page(
                            page, service, min_warranty_days, url_override=m_url
                        )
                        if m_res.get("all_offers"):
                            res["best_marketplace"] = m_res["best_marketplace"]
                            res["best_private"] = m_res["best_private"]
                            res["best_shared"] = m_res["best_shared"]
                            res["all_offers"] = m_res["all_offers"]
                            res["marketplace_status"] = m_res["marketplace_status"]
                            res["rejected_short_warranty_count"] = m_res["rejected_short_warranty_count"]
                    except Exception:
                        pass
                if res.get("direct", {}).get("available") or res.get("best_marketplace"):
                    _CACHE[cache_key] = (time.monotonic(), res)
                return res

            await page.goto(service["url"], wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(3500)

            # Si abrió el listado general del Marketplace, intenta hacer clic en la marca
            if page.url.rstrip("/").endswith("/accounts"):
                term = service.get("search_term", service["name"])
                link = page.get_by_text(term, exact=False).first
                if await link.count() > 0:
                    await link.click(force=True)
                    await page.wait_for_timeout(3000)

            res = await parse_gamsgo_page(page, service, min_warranty_days)
            _CACHE[cache_key] = (time.monotonic(), res)
            return res
        except Exception as exc:
            return {
                "service_id": service["id"],
                "service_name": service["name"],
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "min_warranty_days": min_warranty_days,
                "direct": {"available": False, "price_usd": None, "status_text": "No disponible", "plan_label": ""},
                "best_marketplace": None,
                "marketplace_status": "No disponible",
                "rejected_short_warranty_count": 0,
                "error": str(exc),
                "source_url": service["url"],
                "demo_mode": False,
            }
        finally:
            await browser.close()
