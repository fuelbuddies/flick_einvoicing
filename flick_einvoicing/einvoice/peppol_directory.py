"""Lookups in the public Peppol Directory, which lists participants on the live network.

Flick's pre-production lookup asks Peppol's test network, where real businesses are not
registered. The directory tells the user whether the ID is live. It lists only participants
whose access point publishes a business card, so a miss there proves nothing.
"""

import frappe
import requests
from frappe.utils import cint

DEFAULT_URL = "https://directory.peppol.eu/search/1.0/json"
SCHEME = "iso6523-actorid-upis"
TIMEOUT = 8


def lookup(peppol_id: str, settings) -> dict | None:
	"""{"is_registered", "participant_name", "country_code"} from the directory, or None
	when the check is off or the directory did not answer."""
	if not cint(settings.get("check_public_directory")):
		return None
	url = (settings.get("peppol_directory_url") or DEFAULT_URL).strip()
	try:
		resp = requests.get(url, params={"participant": f"{SCHEME}::{peppol_id}"}, timeout=TIMEOUT)
		resp.raise_for_status()
		data = resp.json()
	except Exception:
		frappe.log_error(f"Peppol Directory lookup for {peppol_id}")
		return None
	matches = (data.get("matches") if isinstance(data, dict) else None) or []
	match = next(
		(m for m in matches if ((m.get("participantID") or {}).get("value") or "").lower() == peppol_id.lower()),
		None,
	)
	if not match:
		return {"is_registered": False, "participant_name": None, "country_code": None}
	entity = (match.get("entities") or [{}])[0]
	names = entity.get("name") or []
	return {
		"is_registered": True,
		"participant_name": names[0].get("name") if names else None,
		"country_code": entity.get("countryCode"),
	}
