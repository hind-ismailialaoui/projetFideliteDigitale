import re

import httpx


def verify_siret(value):
    siret = "".join(value.split())
    if not re.fullmatch(r"[0-9]{14}", siret):
        raise ValueError("Enter a 14-digit French SIRET number.")
    establishment = find_establishment(siret)
    if establishment is None:
        raise ValueError("This SIRET was not found in the public business register.")
    if establishment["status"] == "F":
        raise ValueError("This establishment is listed as closed.")
    return establishment


def find_establishment(siret):
    try:
        response = httpx.get(
            "https://recherche-entreprises.api.gouv.fr/search",
            params={"q": siret, "minimal": "true", "include": "matching_etablissements,siege"},
            headers={"User-Agent": "SOGRA (merchant establishment verification)"},
            timeout=5,
        )
        response.raise_for_status()
        results = response.json()["results"]
        if not isinstance(results, list):
            raise ValueError("Unexpected registry response")
        for company in results:
            for establishment in [*(company.get("matching_etablissements") or []), company.get("siege") or {}]:
                if establishment.get("siret") == siret:
                    status = establishment.get("etat_administratif")
                    if status not in {"A", "F"}:
                        raise ValueError("Unexpected establishment status")
                    signs = establishment.get("liste_enseignes") or []
                    return {
                        "siret": siret,
                        "siren": company.get("siren") or siret[:9],
                        "name": (company.get("nom_raison_sociale") or company.get("nom_complet") or "")[:180],
                        "trade_name": (establishment.get("nom_commercial") or next(iter(signs), ""))[:180],
                        "address": (establishment.get("adresse") or "")[:240],
                        "city": (establishment.get("libelle_commune") or "")[:120],
                        "postal_code": establishment.get("code_postal"),
                        "activity": establishment.get("activite_principale"),
                        "creation_date": establishment.get("date_creation"),
                        "head_office": establishment.get("est_siege"),
                        "status": status,
                    }
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("The public business register is temporarily unavailable. Please try again.") from None
    return None
