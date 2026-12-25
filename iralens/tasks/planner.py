# -*- coding: utf-8 -*-
"""Deterministic task interpretation and evidence-oriented route planning."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from ..search.schema import FilterError
from ..search.urls import domain_of
from .schema import TaskOptions, TaskPlan, TaskQuestion, TaskRequirement

_ARXIV = re.compile(r"\b(?:arxiv\s*[:/]?\s*)?((?:\d{4}\.\d{4,5}|[a-z][a-z.-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)\b", re.IGNORECASE)
_ARXIV_URL = re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}(?:v\d+)?|[a-z][a-z.-]*(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)(?:\.pdf)?", re.IGNORECASE)
_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_GITHUB = re.compile(r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.IGNORECASE)
_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
            "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15,
            "twenty": 20, "twenty-five": 25, "thirty": 30, "fifty": 50}
_STOP = frozenset("a an and are as at by can did do does find for from how in is it latest list me of on or please provide show tell that the these this to was what when where which who with would".split())
_PRODUCT_WORDS = frozenset("supplier suppliers vendor vendors manufacturer manufacturers distributor distributors wholesaler wholesalers dealer dealers company companies business businesses".split())
_LOCATIONS = ("Assam", "Guwahati", "Shillong", "Dibrugarh", "Silchar", "Jorhat", "Tezpur", "Nagaon",
             "Delhi", "Mumbai", "Bengaluru", "Bangalore", "Kolkata", "Chennai", "Hyderabad", "Pune",
             "London", "New York", "Paris", "Tokyo", "Singapore", "Dubai", "India", "United Kingdom",
             "United States", "Canada", "Australia")
_AIRPORTS = {
    "GAU": ("Guwahati", "Lokpriya Gopinath Bordoloi International Airport", "https://www.aai.aero/en/airports/guwahati"),
    "SHL": ("Shillong", "Shillong Airport", "https://www.aai.aero/en/airports/shillong"),
    "DIB": ("Dibrugarh", "Dibrugarh Airport", "https://www.aai.aero/en/airports/dibrugarh"),
    "DEL": ("Delhi", "Indira Gandhi International Airport", "https://www.aai.aero/en/airports/delhi"),
    "BOM": ("Mumbai", "Chhatrapati Shivaji Maharaj International Airport", "https://www.aai.aero/en/airports/mumbai"),
    "BLR": ("Bengaluru", "Kempegowda International Airport", "https://www.bengaluruairport.com/"),
    "CCU": ("Kolkata", "Netaji Subhas Chandra Bose International Airport", "https://www.aai.aero/en/airports/kolkata"),
    "LHR": ("London", "London Heathrow Airport", "https://www.heathrow.com/"),
    "LGW": ("London", "London Gatwick Airport", "https://www.gatwickairport.com/"),
    "JFK": ("New York", "John F. Kennedy International Airport", "https://www.jfkairport.com/"),
    "EWR": ("New York", "Newark Liberty International Airport", "https://www.newarkairport.com/"),
    "CDG": ("Paris", "Paris Charles de Gaulle Airport", "https://www.parisaeroport.fr/en/charles-de-gaulle-airport"),
}


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())[:400]


def _count(text: str) -> int:
    m = re.search(r"\b(?:find|list|give|show|identify|recommend|need|want|provide|top|first|at least)\s+(?:(?:me|us|the|a|an|list of)\s+)*(\d{1,3}|twenty-five|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty|fifty)\b", text, re.IGNORECASE)
    if not m:
        m = re.search(r"\b(\d{1,3}|twenty-five|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty|fifty)\s+(?:distinct\s+)?(?:suppliers|vendors|manufacturers|distributors|wholesalers|dealers|companies|sources|papers)\b", text, re.IGNORECASE)
    if not m:
        return 1
    value = m.group(1).lower()
    count = int(value) if value.isdigit() else _NUMBERS.get(value, 1)
    return max(1, min(50, count))


def _identifier(text: str) -> Tuple[str, str, str]:
    match = _ARXIV_URL.search(text)
    if match:
        value = match.group(1)
        return "arxiv", value, f"https://arxiv.org/abs/{value}"
    match = re.search(r"\barxiv\s*[:/]?\s*((?:\d{4}\.\d{4,5}|[a-z][a-z.-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)\b", text, re.IGNORECASE)
    if match:
        value = match.group(1)
        return "arxiv", value, f"https://arxiv.org/abs/{value}"
    bare = re.search(r"(?<![\w.])(?:\d{4}\.\d{4,5}|[a-z][a-z.-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?(?![\w.])", text, re.IGNORECASE)
    if bare:
        value = bare.group(0)
        return "arxiv", value, f"https://arxiv.org/abs/{value}"
    match = _DOI.search(text)
    if match:
        value = match.group(0).rstrip(".,;:")
        return "doi", value, f"https://doi.org/{value}"
    match = _GITHUB.search(text)
    if match:
        value = match.group(1).rstrip(".")
        return "github", value, f"https://github.com/{value}"
    return "", "", ""


def _airport(text: str, context: Dict[str, Any]) -> Dict[str, str]:
    if not re.search(r"\b(airport|iata|icao|airfield)\b", text, re.IGNORECASE) and not context.get("airport"):
        return {}
    explicit = re.search(r"\b(?i:IATA(?:\s+(?:code|identifier))?\s*[:=]?\s*|airport\s+code\s*[:=]?\s*)([A-Z]{3})\b", text)
    explicit_lower = re.search(r"\b(?i:IATA(?:\s+(?:code|identifier))?|airport\s+code)\s*[:=]\s*([A-Za-z]{3})\b", text, re.IGNORECASE)
    bare = re.search(r"\b([A-Z]{3})\s+(?:international\s+)?airport\b", text)
    hint = _clean(context.get("airport"))
    hint_code = hint.upper() if re.fullmatch(r"[A-Z]{3}", hint, re.IGNORECASE) else ""
    code = _clean(context.get("iata") or context.get("airport_code") or hint_code or (explicit.group(1) if explicit else explicit_lower.group(1) if explicit_lower else bare.group(1) if bare else "")).upper()
    if code in {"FOR", "THE", "AND", "AIR", "NEW", "OF", "IN"}:
        code = ""
    combined = f"{text} {hint}"
    for key, (city, name, url) in _AIRPORTS.items():
        aliases = [name, city]
        if key in ("LHR", "LGW"):
            aliases.append("Heathrow" if key == "LHR" else "Gatwick")
        if (code == key or (not code and (any(alias.casefold() in combined.casefold() for alias in aliases if alias != city) or
                (city.casefold() in combined.casefold() and city not in ("London", "New York", "Paris"))))):
            return {"airport": name, "location": city, "identifier_type": "iata", "identifier": key,
                    "canonical_url": url}
    if code:
        return {"airport": _clean(context.get("airport")), "identifier_type": "iata", "identifier": code}
    names = re.search(r"\b([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,5})\s+(?:International\s+)?Airport\b", text)
    if names:
        return {"airport": names.group(0)}
    return {}


def _location(text: str) -> str:
    match = re.search(r"\b(?:ship(?:ping|s|ped)?|deliver(?:y|ies|s|ed)?|service(?:s|d)?|coverage)\s+(?:to|in|across|throughout)\s+([A-Z][A-Za-z'-]*(?:\s+[A-Z][A-Za-z'-]*){0,3})", text)
    if match:
        value = match.group(1)
        value = re.split(r"\s+(?:and|for|with|that|who|which|including)\b", value, flags=re.IGNORECASE)[0]
        if value.lower() not in {"the", "india", "a", "an"} or value.lower() == "india":
            return value
    for place in _LOCATIONS:
        if re.search(rf"\b{re.escape(place)}\b", text, re.IGNORECASE):
            return place
    return ""


def _product(text: str) -> str:
    match = re.search(r"\b(?:find|list|show|give|identify|recommend|provide|need|want)\b.*?\b(?:suppliers?|vendors?|manufacturers?|distributors?|wholesalers?|dealers?)\s+(?:of|for)\s+(.+?)(?=\s+(?:shipping|that ship|who ship|delivering|that deliver|who deliver|in|to|serving|based|with)\b|[?!.;]|$)", text, re.IGNORECASE)
    if match:
        return _clean(match.group(1))
    match = re.search(r"\b(?:find|list|show|give|identify|recommend|provide|need|want)\b.*?\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty|fifty)?\s*(.+?)\s+(?:suppliers?|vendors?|manufacturers?|distributors?|wholesalers?|dealers?)\b", text, re.IGNORECASE)
    if match:
        value = _clean(match.group(1))
        value = re.sub(r"^(?:(?:\d+|twenty-five|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty|fifty)\s+)?(?:distinct\s+|best\s+|top\s+)?", "", value, flags=re.IGNORECASE).strip()
        if value.lower() not in _STOP and value.lower() not in _PRODUCT_WORDS and value.lower() not in _NUMBERS and not value.isdigit():
            return value
    match = re.search(r"\b(?:suppliers?|vendors?|manufacturers?|distributors?|wholesalers?|dealers?)\s+of\s+(.+?)(?=\s+(?:shipping|that ship|who ship|delivering|that deliver|who deliver|in|to|serving|based|with)\b|[?!.;]|$)", text, re.IGNORECASE)
    return _clean(match.group(1)) if match else ""


def _date(text: str, identifier: str = "") -> str:
    from ..search.freshness_extract import extract_date
    found, _ = extract_date(text)
    if found:
        return found
    months = "January February March April May June July August September October November December"
    short = "Jan Feb Mar Apr May Jun Jul Aug Sep Sept Oct Nov Dec"
    match = re.search(rf"\b({'|'.join(months.split() + short.split())})\.?\s+((?:19|20)\d{{2}})\b", text, re.IGNORECASE)
    if match:
        month = match.group(1)[:3].casefold()
        number = {name[:3].casefold(): index for index, name in enumerate(months.split(), 1)}.get(month)
        if number:
            return f"{match.group(2)}-{number:02d}"
    for match in re.finditer(r"\b(?:19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?\b", text):
        if identifier and match.group(0) in identifier:
            continue
        return match.group(0)
    return ""


def _company(text: str) -> str:
    match = re.search(r"\b(?:does|do|did|can|will|has|have|is|was|when did|what did)\s+((?-i:[A-Z][A-Za-z0-9&'.-]*(?:\s+[A-Z][A-Za-z0-9&'.-]*){0,3}))\s+(?:ship|deliver|serve|announce|release|publish|offer|sell|provide|make|manufacture|operate|have|say|report|update)\b", text, re.IGNORECASE)
    if not match:
        match = re.search(r"\b(?:from|by|for|at|of)\s+((?-i:[A-Z][A-Za-z0-9&'.-]*(?:\s+[A-Z][A-Za-z0-9&'.-]*){0,5}))", text, re.IGNORECASE)
    if not match:
        return ""
    value = match.group(1)
    value = re.split(r"\s+(?:and|for|on|in|to|that|which|when|where|with|from|as|at|by)\b", value, flags=re.IGNORECASE)[0]
    if value.lower() in {"assam", "india", "the", "latest", "what", "when", "where", "which", "this", "that", "i", "we"}:
        return ""
    return value


def _route(role: str, query: str = "", engines: Tuple[str, ...] = (), url: str = "",
           filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"role": role, "query": query, "engines": list(engines), "url": url,
            "filters": dict(filters or {})}


def _unique_routes(routes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    seen = set()
    for route in routes:
        key = (route.get("role"), route.get("query"), tuple(route.get("engines", ())), route.get("url"))
        if key not in seen and (route.get("query") or route.get("url")):
            seen.add(key)
            result.append(route)
    return result


def _canonical(value: str) -> str:
    if not value:
        return ""
    try:
        from ..security import normalize_public_http_url
        return normalize_public_http_url(value)
    except ValueError as exc:
        raise FilterError(str(exc)) from exc


def interpret_task(request: str, options: Optional[TaskOptions] = None,
                   *, answer: str = "", planner: Any = None) -> TaskPlan:
    request = " ".join((request or "").split())
    if not request:
        raise FilterError("task requires a non-empty request")
    if len(request) > 4000:
        raise FilterError("task request must not exceed 4000 characters")
    opts = options or TaskOptions()
    context: Dict[str, Any] = {str(k): _clean(v) for k, v in opts.context.items() if isinstance(v, (str, int, float)) and v != ""}
    if isinstance(opts.context.get("expected"), (bool, list, tuple)):
        context["expected"] = opts.context["expected"]
    proposed_requirements: List[Any] = []
    if planner is not None:
        try:
            proposed = planner(request, dict(context))
        except Exception:
            proposed = None
        if isinstance(proposed, dict):
            if not opts.kind and proposed.get("kind") in ("commercial", "research", "monitoring", "general"):
                context["kind"] = proposed["kind"]
            if not opts.deliverable and isinstance(proposed.get("deliverable"), str):
                context["deliverable"] = proposed["deliverable"][:400]
            if isinstance(proposed.get("entity"), dict):
                for key in ("company", "product", "location", "date", "identifier", "url", "airport", "iata"):
                    if key not in context and isinstance(proposed["entity"].get(key), (str, int)):
                        context[key] = _clean(proposed["entity"][key])
            if isinstance(proposed.get("requirements"), list):
                proposed_requirements = []
                for raw in proposed["requirements"][:20]:
                    if isinstance(raw, str):
                        proposed_requirements.append(raw)
                    elif isinstance(raw, dict) and str(raw.get("text", "")).strip():
                        if raw.get("kind", "fact") not in ("fact", "custom", "date", "entity", "shipping", "candidate_count", "official_route", "release"):
                            continue
                        target = raw.get("target", 1)
                        if isinstance(target, bool) or not isinstance(target, int) or not 1 <= target <= 50:
                            continue
                        proposed_requirements.append(raw)
    kind = opts.kind or context.get("kind", "")
    low = request.casefold()
    commercial = bool(re.search(r"\b(suppliers?|vendors?|manufacturers?|distributors?|wholesalers?|dealers?|ship(?:s|ped|ping)?|deliver(?:s|ed|y|ies)?|serviceable|catalog(?:ue)?|buy|purchase)\b", low))
    monitoring = bool(re.search(r"\b(monitor|watch|track|updates?|latest|announc(?:e|es|ed|ement|ements)|release(?:s|d)?|decisions?|orders?|notifications?|feed|changelog)\b", low))
    if not kind:
        if commercial and (re.search(r"\b(suppliers?|vendors?|manufacturers?|distributors?|wholesalers?|dealers?)\b", low) or
                           re.search(r"\b(does|do|can|ship|shipping|deliver|delivery|serviceable)\b", low)):
            kind = "commercial"
        elif monitoring:
            kind = "monitoring"
        elif re.search(r"\b(paper|research|arxiv|doi|study|journal|scholarly|publication|airport|iata|who|what|when|where|why|how)\b", low):
            kind = "research"
        else:
            kind = "general"
    entity: Dict[str, Any] = {k: v for k, v in context.items() if k not in ("kind", "deliverable")}
    id_type, identifier, canonical = _identifier(request)
    if not id_type and entity.get("identifier"):
        id_type, identifier, canonical = _identifier(str(entity["identifier"]))
        if not id_type:
            identifier = entity["identifier"]
    if id_type:
        entity.update(identifier_type=id_type, identifier=identifier, canonical_url=canonical)
    if not entity.get("canonical_url") and entity.get("url"):
        entity["canonical_url"] = _canonical(entity["url"])
    urls = _URL.findall(request)
    if not entity.get("canonical_url") and urls:
        entity["canonical_url"] = _canonical(urls[0].rstrip(".,;:)"))
    if not entity.get("location"):
        location = _location(request)
        if location:
            entity["location"] = location
    if not entity.get("product") and kind == "commercial":
        product = _product(request)
        if product:
            entity["product"] = product
    if not entity.get("company") and (kind in ("commercial", "monitoring") or re.search(r"\b(company|agency|organization|organisation)\b", low)):
        company = _company(request)
        if company:
            entity["company"] = company
    if not entity.get("date"):
        resolved_date = _date(request, identifier)
        if resolved_date:
            entity["date"] = resolved_date
    airport = _airport(request, entity)
    if airport:
        for key, value in airport.items():
            if value and (key == "airport" or key not in entity or not entity[key]):
                entity[key] = value
    if id_type == "github" and (not entity.get("company") or entity.get("company", "").casefold() == "github"):
        entity["company"] = identifier
    if entity.get("canonical_url"):
        entity["canonical_url"] = _canonical(entity["canonical_url"])
    if answer.strip():
        default_field = "entity"
        if kind == "commercial" and not entity.get("product"):
            default_field = "company" if re.search(r"\b(?:the|this|that)\s+(?:supplier|vendor|manufacturer)\b", low) else "product"
        elif kind == "monitoring" and not entity.get("company") and not entity.get("canonical_url"):
            default_field = "company"
        elif re.search(r"\bairport\b", low) and not entity.get("airport"):
            default_field = "airport"
        elif re.search(r"\b(?:that|this|the)\s+(?:paper|preprint)\b", low):
            default_field = "title"
        question_field = str(context.get("clarify", default_field))
        if question_field not in entity or not entity[question_field]:
            entity[question_field] = _clean(answer)
        if question_field == "airport":
            for key, value in _airport(request, entity).items():
                if value and (key == "airport" or not entity.get(key)):
                    entity[key] = value
    question = None
    yes_no = bool(re.search(r"\b(does|do|can|did|will|is)\b", low) and not re.search(r"\b(find|list|show|give|identify|recommend)\b", low))
    referenced_entity = bool(re.search(r"\b(?:the|this|that)\s+(?:company|agency|organization|organisation|supplier|vendor|manufacturer)|\b(?:they|their)\b", low))
    if kind == "commercial" and referenced_entity and not entity.get("company") and not entity.get("canonical_url"):
        question = TaskQuestion("q1", "company", "Which supplier or company do you mean (name or official website)?")
    if kind == "commercial" and re.search(r"\b(suppliers?|vendors?|manufacturers?|distributors?|wholesalers?|dealers?)\b", low) and not entity.get("product") and not (yes_no and (entity.get("company") or referenced_entity)) and not question:
        question = TaskQuestion("q1", "product", "What product or supplier category should I look for?", ["solar panels", "industrial equipment", "packaging materials"])
    if kind == "commercial" and not entity.get("location") and re.search(r"\b(ship|shipping|deliver|delivery|serviceable)\b", low) and not question:
        question = TaskQuestion("q1", "location", "Where must the supplier ship to (state, city, or PIN code)?")
    if kind == "monitoring" and not entity.get("company") and not entity.get("canonical_url") and not entity.get("identifier") and not question:
        if referenced_entity or (re.search(r"\b(?:monitor|watch|track)\b", low) and not re.search(r"\b(?:agency|department|government|company|organization|organisation)\b", low)):
            question = TaskQuestion("q1", "company", "Which company, agency, or official site should I monitor?")
    if entity.get("airport") is None and re.search(r"\bairport\b", low) and not entity.get("identifier") and not entity.get("canonical_url"):
        if not entity.get("location") or entity.get("location") in ("London", "New York", "Paris"):
            question = TaskQuestion("q1", "airport", "Which airport do you mean (airport name, city, or IATA code)?")
    if kind == "research" and not entity.get("identifier") and not entity.get("canonical_url") and re.search(r"\b(?:paper|preprint|arxiv|doi)\b", low):
        if re.search(r"\b(?:that|this|the)\s+(?:paper|preprint)\b", low) and not re.search(r"[\"“]", request) and not entity.get("title"):
            question = TaskQuestion("q1", "title", "Which paper do you mean (title, DOI, or arXiv identifier)?")
    if not entity.get("date") and re.search(r"\b(?:that date|that day|at that time)\b", low) and not question:
        question = TaskQuestion("q1", "date", "Which date or time period do you mean?")
    target = _count(request) if kind == "commercial" else 1
    if kind == "commercial" and re.search(r"\b(does|do|can|did|will|is)\b", low) and not re.search(r"\b(find|list|show|give|identify|recommend)\b", low):
        target = 1
    deliverable = opts.deliverable or context.get("deliverable", "")
    if not deliverable:
        if kind == "commercial":
            if re.search(r"\b(does|do|can|did|will|is)\b", low) and not re.search(r"\b(find|list|show|give|identify|recommend)\b", low):
                deliverable = f"A sourced shipping-eligibility answer for {entity.get('company') or entity.get('product') or 'the supplier'} to {entity.get('location') or 'the requested destination'}"
            else:
                deliverable = f"A list of {target} distinct {entity.get('product') or 'supplier'} suppliers" + (f" verified to ship to {entity['location']}" if entity.get("location") else " with shipping eligibility verified")
        elif kind == "monitoring":
            deliverable = f"A dated, sourced update from the official feed or release page for {entity.get('company') or entity.get('airport') or entity.get('identifier') or 'the requested entity'}"
        else:
            deliverable = "A sourced answer to the requested fact, with the exact entity and evidence dates"
    requirements: List[TaskRequirement] = []
    for index, raw in enumerate(opts.requirements or proposed_requirements, start=1):
        if isinstance(raw, str):
            requirements.append(TaskRequirement(f"r{index}", raw, "fact"))
        else:
            requirements.append(TaskRequirement(
                str(raw.get("id") or f"r{index}"), _clean(raw.get("text")),
                str(raw.get("kind") or "fact"), int(raw.get("target") or 1), raw.get("expected"),
                _clean(raw.get("entity")), _clean(raw.get("location")), _clean(raw.get("date")), _clean(raw.get("domain")),
            ))
    if not requirements:
        if kind == "commercial":
            if re.search(r"\b(does|do|can|did|will|is)\b", low) and not re.search(r"\b(find|list|show|give|identify|recommend)\b", low):
                requirements.append(TaskRequirement("shipping", f"Establish whether {entity.get('company') or 'the supplier'} ships to {entity.get('location') or 'the requested destination'}", "shipping", 1, location=entity.get("location", ""), entity=entity.get("company", "")))
            else:
                requirements.append(TaskRequirement("eligible", f"Verify shipping eligibility to {entity.get('location') or 'the requested destination'} for {target} distinct suppliers", "shipping", target, location=entity.get("location", "")))
                requirements.append(TaskRequirement("identity", f"Identify {target} distinct {entity.get('product') or 'requested'} suppliers from their own sites or catalogs", "candidate_count", target))
        else:
            if entity.get("identifier") or entity.get("airport") or entity.get("company"):
                requirements.append(TaskRequirement("entity", f"Resolve the exact entity: {entity.get('identifier') or entity.get('airport') or entity.get('company')}", "entity", entity=entity.get("airport") or entity.get("company", ""), expected=entity.get("identifier")))
            if kind == "monitoring":
                requirements.append(TaskRequirement("official", "Find the organization's official feed or release page", "official_route"))
                requirements.append(TaskRequirement("release", "Verify the requested dated update from the official source", "release", date=entity.get("date", "")))
            else:
                requirements.append(TaskRequirement("fact", "Establish the requested fact from a supporting passage, not a keyword match", "fact", expected=context.get("expected"), entity=entity.get("airport") or entity.get("company", ""), date=entity.get("date", "")))
    routes = discovery_routes(kind, entity, request)
    return TaskPlan(kind, deliverable, entity, requirements, question, routes)


def discovery_routes(kind: str, entity: Dict[str, str], request: str) -> List[Dict[str, Any]]:
    routes: List[Dict[str, Any]] = []
    canonical = entity.get("canonical_url", "")
    if canonical:
        routes.append(_route("primary", url=canonical))
    identifier = entity.get("identifier", "")
    if entity.get("identifier_type") == "arxiv" and identifier:
        routes.append(_route("registry", f"arXiv:{identifier}", ("arxiv",)))
        routes.append(_route("independent", f'"{identifier}" arXiv paper', ("brave-web",)))
    elif entity.get("identifier_type") == "doi" and identifier:
        routes.append(_route("registry", identifier, ("crossref",)))
        routes.append(_route("independent", f'"{identifier}" DOI', ("bing",)))
    elif entity.get("identifier_type") == "github" and identifier:
        routes.append(_route("registry", f"site:github.com/{identifier} releases", ("github-search",)))
        routes.append(_route("independent", f'"{identifier}" GitHub releases', ("brave-web",)))
    elif kind == "commercial":
        product = entity.get("product", "")
        location = entity.get("location", "")
        company = entity.get("company", "")
        if company:
            routes.append(_route("primary_discovery", f'"{company}" official {product} shipping {location}'.strip(), ("bing",)))
            routes.append(_route("independent", f'"{company}" {location} shipping policy'.strip(), ("brave-web",)))
        else:
            if product and location:
                if location.casefold() in ("assam", "india", "guwahati"):
                    routes.append(_route("directory", f'site:indiamart.com {product} suppliers {location}', ("bing",)))
                    routes.append(_route("directory", f'site:tradeindia.com {product} suppliers {location}', ("brave-web",)))
                routes.append(_route("catalog", f'"{product}" suppliers "{location}" shipping delivery catalog', ("mwmbl",)))
                routes.append(_route("independent", f'{product} suppliers ship to {location} official shipping policy', ("duckduckgo",)))
                if location.casefold() not in ("assam", "india", "guwahati"):
                    routes.append(_route("discovery", f'{product} suppliers {location} official vendor websites', ("bing",)))
    elif kind == "monitoring":
        company = entity.get("company", "")
        domain = domain_of(canonical) if canonical else ""
        subject = company or entity.get("title", "") or entity.get("location", "") or request
        routes.append(_route("official_feed", f'{subject} official releases decisions feed', ("publisher-feeds",), filters={"include_domains": [domain]} if domain else {}))
        routes.append(_route("official_discovery", f'{subject} official releases announcements', ("bing",)))
        routes.append(_route("independent", f'{subject} decisions releases archive', ("brave-web",)))
        if domain:
            routes.append(_route("sitemap", subject, ("sitemaps",), filters={"include_domains": [domain]}))
    else:
        subject = entity.get("airport") or entity.get("title") or entity.get("company") or request
        if entity.get("identifier_type") == "iata":
            routes.append(_route("official_discovery", f'{subject} {identifier} IATA official airport', ("bing",)))
            routes.append(_route("independent", f'{identifier} airport IATA code', ("wikipedia",)))
        elif re.search(r"\b(paper|research|study|journal|scholarly|publication)\b", request, re.IGNORECASE):
            routes.append(_route("registry", subject, ("crossref",)))
            routes.append(_route("papers", subject, ("arxiv",)))
            routes.append(_route("independent", f'{subject} primary document', ("brave-web",)))
        else:
            routes.append(_route("discovery", subject, ("bing",)))
            routes.append(_route("independent", f'{subject} official source', ("brave-web",)))
    if canonical and domain_of(canonical):
        domain = domain_of(canonical)
        if not any(r["role"] == "sitemap" for r in routes):
            routes.append(_route("sitemap", entity.get("title", "") or entity.get("company", "") or entity.get("airport", "") or identifier or request,
                                 ("sitemaps",), filters={"include_domains": [domain]}))
    return _unique_routes(routes)
