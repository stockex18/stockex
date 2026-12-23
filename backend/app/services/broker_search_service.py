"""Public broker directory for the signup broker-picker + the super-admin
visibility control (which admins' brokers are searchable).

Shared by the PUBLIC user endpoint (`GET /user/auth/brokers`) and the
super-admin settings endpoints, and by the signup / profile-change flows that
must validate a picked broker.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from beanie import PydanticObjectId

from app.models.platform_setting import PlatformSetting, SettingType
from app.services import branding_service, geo_service
from app.models.user import User, UserRole, UserStatus

logger = logging.getLogger(__name__)

# JSON PlatformSetting: list of ADMIN user-ids whose brokers are HIDDEN from
# the signup broker-search. Default [] = every admin's brokers are searchable.
HIDDEN_ADMINS_KEY = "broker_search.hidden_admin_ids"

#: The BROKER signup's own "Choose your admin" picker. A separate list from
#: the one above on purpose: an admin can be right for a client to find a
#: broker under and wrong to hand a brand-new broker to, and the operator
#: wants those two decided separately.
HIDDEN_SIGNUP_ADMINS_KEY = "broker_search.hidden_signup_admin_ids"

#: The USER signup's "Choose your admin" field (client request 25 Nov 2026).
#: Its own on/off switch plus its own hidden list, apart from the two above:
#: the operator decides separately which admins a client may pick, which
#: admins' brokers a client may find, and which admins a new broker may join.
USER_SIGNUP_ADMIN_PICKER_KEY = "user_signup.admin_picker_enabled"
USER_SIGNUP_HIDDEN_ADMINS_KEY = "user_signup.hidden_admin_ids"

#: Single BROKERS kept out of the signup broker-search (client request 22 Dec
#: 2026: "brokers under admins should also be visible" in Platform settings,
#: each with its own switch). Works alongside HIDDEN_ADMINS_KEY: a broker is
#: listed only when neither their admin nor they themselves are hidden.
HIDDEN_BROKERS_KEY = "broker_search.hidden_broker_ids"

_DESCRIPTIONS = {
    HIDDEN_ADMINS_KEY: "Admin ids whose brokers are HIDDEN from the signup broker-search.",
    HIDDEN_SIGNUP_ADMINS_KEY: "Admin ids HIDDEN from the broker signup's Choose-your-admin picker.",
    USER_SIGNUP_HIDDEN_ADMINS_KEY: "Admin ids HIDDEN from the user signup's Choose-your-admin field.",
    HIDDEN_BROKERS_KEY: "Broker ids HIDDEN from the signup broker-search.",
}


async def get_hidden_admin_ids(key: str = HIDDEN_ADMINS_KEY) -> list[str]:
    row = await PlatformSetting.find_one(PlatformSetting.setting_key == key)
    if row is None or not isinstance(row.setting_value, list):
        return []
    return [str(x) for x in row.setting_value]


async def get_hidden_signup_admin_ids() -> list[str]:
    """Admins kept out of the BROKER signup's admin picker."""
    return await get_hidden_admin_ids(HIDDEN_SIGNUP_ADMINS_KEY)


async def set_hidden_signup_admin_ids(ids: list[str]) -> list[str]:
    return await set_hidden_admin_ids(ids, key=HIDDEN_SIGNUP_ADMINS_KEY)


async def get_hidden_user_signup_admin_ids() -> list[str]:
    """Admins kept out of the USER signup's admin field."""
    return await get_hidden_admin_ids(USER_SIGNUP_HIDDEN_ADMINS_KEY)


async def set_hidden_user_signup_admin_ids(ids: list[str]) -> list[str]:
    return await set_hidden_admin_ids(ids, key=USER_SIGNUP_HIDDEN_ADMINS_KEY)


async def get_hidden_broker_ids() -> list[str]:
    """Single brokers kept out of the signup broker-search."""
    return await get_hidden_admin_ids(HIDDEN_BROKERS_KEY)


async def set_hidden_broker_ids(ids: list[str]) -> list[str]:
    # Same storage shape as the admin lists: a validated, deduped id list.
    return await set_hidden_admin_ids(ids, key=HIDDEN_BROKERS_KEY)


async def user_signup_admin_picker_enabled() -> bool:
    """Is the user signup's "Choose your admin" field switched ON?

    OFF until the super admin turns it on, and OFF when the row cannot be
    read: with the field off, signup is exactly what it was before it existed.
    """
    try:
        row = await PlatformSetting.find_one(
            PlatformSetting.setting_key == USER_SIGNUP_ADMIN_PICKER_KEY
        )
    except Exception:  # noqa: BLE001
        logger.warning("user_signup_admin_picker_unreadable", exc_info=True)
        return False
    if row is None:
        return False
    v = row.setting_value
    # bool("false") is True — a string written by any other path must not read as ON.
    return v.strip().lower() in ("1", "true", "on", "yes") if isinstance(v, str) else bool(v)


async def set_user_signup_admin_picker_enabled(on: bool) -> bool:
    row = await PlatformSetting.find_one(
        PlatformSetting.setting_key == USER_SIGNUP_ADMIN_PICKER_KEY
    )
    if row is None:
        row = PlatformSetting(
            setting_key=USER_SIGNUP_ADMIN_PICKER_KEY,
            setting_value=bool(on),
            setting_type=SettingType.BOOL,
            category="general",
            is_public=False,
            description="Show the 'Choose your admin' field on the user signup form.",
        )
        await row.insert()
    else:
        row.setting_value = bool(on)
        await row.save()
    return bool(on)


async def set_hidden_admin_ids(ids: list[str], key: str = HIDDEN_ADMINS_KEY) -> list[str]:
    """Upsert one of the hidden-admin lists (validated, deduped)."""
    clean: list[str] = []
    seen: set[str] = set()
    for x in ids or []:
        s = str(x).strip()
        if not s or s in seen:
            continue
        try:
            PydanticObjectId(s)  # reject junk ids
        except Exception:
            continue
        seen.add(s)
        clean.append(s)

    row = await PlatformSetting.find_one(PlatformSetting.setting_key == key)
    if row is None:
        row = PlatformSetting(
            setting_key=key,
            setting_value=clean,
            setting_type=SettingType.JSON,
            category="general",
            is_public=False,
            description=_DESCRIPTIONS.get(key, "Hidden admin ids."),
        )
        await row.insert()
    else:
        row.setting_value = clean
        await row.save()
    return clean


async def _hidden_set(key: str = HIDDEN_ADMINS_KEY) -> set[PydanticObjectId]:
    out: set[PydanticObjectId] = set()
    for x in await get_hidden_admin_ids(key):
        try:
            out.add(PydanticObjectId(x))
        except Exception:
            continue
    return out


#: What a broker search is matching on. "all" is the default and the widest
#: net; the other two exist because the picker offers them as separate modes.
SEARCH_FIELDS: dict[str, list[str]] = {
    # A client usually knows a broker by the brand they trade under, not by
    # the name on their account, so the brand is searched alongside it.
    "all": ["city", "pincode", "broker_brand_name", "full_name", "user_code"],
    "city": ["city"],
    "pincode": ["pincode"],
}


# ── Nearest brokers ─────────────────────────────────────────────────────
#
# "Agar us city ka broker nahi hai to jo sabse paas ho wo dikha dena, PIN code
# me bhi same flow." A client who searches a place with no broker in it should
# be shown who is NEAREST, not an empty list that reads as "nobody serves you".
#
# The rules, so they are not rediscovered:
#   * exact matches always come first and are never displaced;
#   * with NO exact match, the nearest few are shown however far they are — the
#     alternative is an empty screen;
#   * WITH exact matches, only genuinely close extras are added, so a client in
#     Mumbai is not offered a broker in Delhi beside the one in Mumbai.
NEARBY_MAX = 5
NEARBY_RADIUS_KM = 150
#: Closer than this is the SAME city under another name, not a neighbour.
SAME_CITY_KM = 5
#: A PIN shares its first digit with a broad region of India, its first two
#: with a state-sized area, its first three with a sorting district. That is the
#: only notion of "near" a PIN carries without a PIN-to-coordinates table.
_PIN_AREA = {3: "Same area", 2: "Same region", 1: "Same part of India"}
#: With a real match at the PIN already, only brokers this close are added.
#: Tighter than the city radius: a client who typed their PIN asked about
#: their own locality, not their district.
PIN_NEARBY_RADIUS_KM = 25


def rank_nearby_by_city(
    target: "geo_service.City",
    candidates: list[tuple[Any, str | None]],
    *,
    any_exact: bool,
) -> list[tuple[Any, float]]:
    """(broker, km) nearest first. `candidates` are (broker, the city text they
    typed). A broker whose city cannot be resolved is left out: ranking them by
    a guess would be worse than not ranking them."""
    scored: list[tuple[Any, float]] = []
    for broker, city_text in candidates:
        city = geo_service.resolve(city_text, allow_prefix=False)
        if city is None:
            continue
        scored.append((broker, geo_service.distance_km(target, city)))
    scored.sort(key=lambda t: t[1])
    # A broker who typed "Bombay" IS a Mumbai broker. Once one exists, the client
    # has a real match, and the "nothing here, so anyone however far" fallback no
    # longer applies — otherwise Mumbai would list its own broker and then Delhi.
    if any_exact or any(km < SAME_CITY_KM for _, km in scored):
        scored = [t for t in scored if t[1] <= NEARBY_RADIUS_KM]
    return scored[:NEARBY_MAX]


def common_prefix_len(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def rank_nearby_by_pin(
    needle_digits: str,
    candidates: list[tuple[Any, str | None]],
    *,
    any_exact: bool,
) -> list[tuple[Any, int]]:
    """(broker, shared-prefix length) closest first. A longer shared PIN prefix
    is a smaller area; ties are broken by how close the numbers are, because
    neighbouring sorting districts have neighbouring numbers."""
    padded = (needle_digits + "000000")[:6]
    scored: list[tuple[Any, int, int]] = []
    for broker, raw_pin in candidates:
        pin = (raw_pin or "").strip()
        if len(pin) != 6 or not pin.isdigit():
            continue
        scored.append((broker, common_prefix_len(needle_digits, pin), abs(int(pin) - int(padded))))
    # Anything sharing the WHOLE typed prefix is already an exact match.
    scored = [t for t in scored if t[1] < len(needle_digits)]
    floor = 2 if any_exact else 1
    scored = [t for t in scored if t[1] >= floor]
    scored.sort(key=lambda t: (-t[1], t[2]))
    return [(b, cp) for b, cp, _ in scored[:NEARBY_MAX]]


def rank_nearby_by_pin_km(
    needle: str,
    candidates: list[tuple[Any, str | None]],
    *,
    any_exact: bool,
) -> list[tuple[Any, float | None, int]] | None:
    """(broker, km or None, shared-prefix length), nearest first — by where
    the PINs actually are, not by their digits. None when the typed PIN is not
    a full one we have a position for; the caller then falls back to
    `rank_nearby_by_pin`.

    The digits alone get this wrong: 110025 is numerically nearer 110019 than
    110048 is, and further away on the map. Distances are compared to the
    whole km; a tie — usually two PINs sharing one coarse point in the data —
    is broken by the old digit rule, so the order is never worse than it was.
    A broker whose PIN has no position is ranked by digits, after the rest.
    """
    origin = geo_service.pin_point(needle)
    if origin is None:
        return None
    located: list[tuple[Any, float, int, int]] = []
    unlocated: list[tuple[Any, None, int, int]] = []
    for broker, raw_pin in candidates:
        pin = (raw_pin or "").strip()
        if len(pin) != 6 or not pin.isdigit() or pin == needle:
            continue
        cp = common_prefix_len(needle, pin)
        diff = abs(int(pin) - int(needle))
        pt = geo_service.pin_point(pin)
        if pt is None:
            unlocated.append((broker, None, cp, diff))
        else:
            located.append((broker, geo_service.distance_km(origin, pt), cp, diff))
    located.sort(key=lambda t: (round(t[1]), -t[2], t[3]))
    unlocated.sort(key=lambda t: (-t[2], t[3]))
    if any_exact:
        located = [t for t in located if t[1] <= PIN_NEARBY_RADIUS_KM]
        unlocated = [t for t in unlocated if t[2] >= 2]
    else:
        unlocated = [t for t in unlocated if t[2] >= 1]
    ranked = [*located, *unlocated][:NEARBY_MAX]
    return [(b, km, cp) for b, km, cp, _ in ranked]


def rank_nearby_by_locality(
    loc: "geo_service.Locality",
    candidates: list[tuple[Any, str | None, str | None]],
    *,
    any_exact: bool,
) -> list[tuple[Any, float | None, str]]:
    """(broker, km, how) for an AREA search, closest first. `candidates` are
    (broker, PIN, city). `how` is "pin" for a broker at one of the area's own
    PINs — a real match — "city" for one who gave no usable PIN but whose city
    is the area's city, else "km".

    A broker is placed by their PIN when it has a position, else by their
    city: most brokers give both, and a PIN is the finer of the two. One that
    can be placed by neither is left out, as in the city search."""
    in_area: list[tuple[Any, float | None, str]] = []
    scored: list[tuple[Any, float | None, str]] = []
    for broker, raw_pin, city_text in candidates:
        pin = (raw_pin or "").strip()
        if pin in loc.pins:
            in_area.append((broker, 0.0, "pin"))
            continue
        pt = geo_service.pin_point(pin)
        if pt is not None:
            scored.append((broker, geo_service.distance_km(loc.point, pt), "km"))
            continue
        city = geo_service.resolve(city_text, allow_prefix=False)
        if city is None:
            continue
        if loc.city is not None and city == loc.city:
            scored.append((broker, None, "city"))
        else:
            scored.append((broker, geo_service.distance_km(loc.point, city), "km"))
    # Same city with no finer position sorts as "close, distance unknown".
    scored.sort(key=lambda t: 0.0 if t[1] is None else t[1])
    if any_exact or in_area:
        scored = [t for t in scored if t[1] is None or t[1] <= PIN_NEARBY_RADIUS_KM]
    return [*in_area, *scored][:NEARBY_MAX]


async def _nearby(
    needle: str, by: str, exact: list[Any], base: dict[str, Any], hidden: set
) -> list[dict[str, Any]]:
    """Extra rows (as dicts of extra fields keyed by user id) for a search that
    deserves them, else []."""
    digits = "".join(c for c in needle if c.isdigit())
    is_pin_query = needle.replace(" ", "").isdigit() and len(digits) >= 3
    if by == "pincode":
        if len(digits) < 3:
            return []
        mode = "pin"
    elif by == "city":
        mode = "city"
    else:  # "all": a rescue only, so it never competes with real name/code hits
        if exact:
            return []
        mode = "pin" if is_pin_query else "city"

    exact_ids = {r.id for r in exact}
    pool = await User.find(base).limit(500).to_list()
    pool = [
        r for r in pool
        if r.id not in exact_ids and not (r.assigned_admin_id and r.assigned_admin_id in hidden)
    ]
    if not pool:
        return []

    if mode == "pin":
        by_km = (
            rank_nearby_by_pin_km(
                digits, [(r, getattr(r, "pincode", None)) for r in pool], any_exact=bool(exact)
            )
            if len(digits) == 6
            else None
        )
        if by_km is not None:
            return [
                {
                    "user": r,
                    "nearby": True,
                    # Under a km is "the same point in our data", not a
                    # distance worth printing — say "Same area" instead of
                    # "0 km". A broker with no position gets the digit label.
                    "distance_km": int(round(km)) if km is not None and km >= 1 else None,
                    "area": (
                        "Same area" if km is not None and km < 1
                        else None if km is not None
                        else _PIN_AREA.get(cp, "Nearby")
                    ),
                    "near": digits,
                }
                for r, km, cp in by_km
            ]
        ranked = rank_nearby_by_pin(
            digits, [(r, getattr(r, "pincode", None)) for r in pool], any_exact=bool(exact)
        )
        return [
            {"user": r, "nearby": True, "distance_km": None, "area": _PIN_AREA.get(cp, "Nearby"), "near": digits}
            for r, cp in ranked
        ]

    # A city, or failing that an area: "Andheri" becomes Andheri's PIN and is
    # ranked by distance from it, like a PIN search.
    target = geo_service.resolve_place(needle, allow_prefix=(by == "city"))
    if target is None:
        return []
    if isinstance(target, geo_service.Locality):
        loc = target
        city_of = loc.city.name if loc.city else "the same city"

        def area_row(r: Any, km: float | None, how: str) -> dict[str, Any]:
            far = km if how == "km" and km is not None else None
            return {
                "user": r,
                # At one of the area's own PINs: a real match, listed with
                # the others and told so.
                "nearby": how != "pin",
                "distance_km": int(round(far)) if far is not None and far >= 1 else None,
                "area": (
                    f"In {loc.name}"
                    if how == "pin"
                    else f"Same city — {city_of}"
                    if how == "city"
                    else "Same area"
                    if far is not None and far < 1
                    else None
                ),
                "near": loc.name,
            }

        return [
            area_row(r, km, how)
            for r, km, how in rank_nearby_by_locality(
                loc,
                [(r, getattr(r, "pincode", None), r.city) for r in pool],
                any_exact=bool(exact),
            )
        ]
    ranked = rank_nearby_by_city(
        target, [(r, r.city) for r in pool], any_exact=bool(exact)
    )
    return [
        {
            "user": r,
            # Same city under another name is a real match, not a neighbour: it
            # is listed with the real matches, with no "nearby" heading over it.
            "nearby": km >= SAME_CITY_KM,
            "distance_km": 0 if km < SAME_CITY_KM else int(round(km)),
            "area": None, "near": target.name,
        }
        for r, km in ranked
    ]


def _listed_broker_filter() -> dict[str, Any]:
    """Who the signup broker-search can list at all, before any hidden list.
    Shared with `list_admin_brokers`, so the super admin's switches cover
    exactly the brokers a client could otherwise find."""
    return {
        "role": UserRole.BROKER.value,
        "status": UserStatus.ACTIVE.value,
        # A "Try a Broker Demo" account is a sandbox, not a broker a real
        # client can sign up under. `base` also feeds the nearby pool.
        "is_demo": {"$ne": True},
    }


async def list_admin_brokers(admin_id: str) -> list[dict[str, Any]]:
    """One admin's brokers (and sub-brokers) for the super admin's per-broker
    switches in Platform settings, each with its own `hidden` flag. A junk id
    lists nobody."""
    try:
        oid = PydanticObjectId(str(admin_id))
    except Exception:  # noqa: BLE001
        return []
    rows = await User.find({**_listed_broker_filter(), "assigned_admin_id": oid}).to_list()
    rows.sort(key=lambda r: (r.full_name or r.user_code or "").lower())
    hidden = await _hidden_set(HIDDEN_BROKERS_KEY)
    names = {r.id: r.full_name or r.user_code for r in rows}
    return [
        {
            "id": str(r.id),
            "full_name": r.full_name,
            "user_code": r.user_code,
            "brand_name": getattr(r, "broker_brand_name", None),
            "city": r.city,
            # A sub-broker's direct parent, so the list reads as a tree.
            "parent_name": names.get(r.assigned_broker_id) if r.assigned_broker_id else None,
            "hidden": r.id in hidden,
        }
        for r in rows
    ]


async def search_brokers(
    q: str | None = None,
    limit: int = 30,
    by: str = "all",
    gender: str | None = None,
    admin_id: str | None = None,
) -> list[dict[str, Any]]:
    """Active brokers + sub-brokers across all admins (minus hidden admins).
    Platform-pool brokers (no owning admin) are always shown.

    `by` picks which fields the needle is matched against — see
    `SEARCH_FIELDS`. The signup picker offers All / City / PIN code as three
    modes rather than one box, because a bare number means different things
    in each: typed into "All" it would also hit a user_code, and a client who
    knows their PIN wants the brokers near them, not a code that happens to
    contain those digits.

    An EMPTY needle is not an error in any mode — it lists everyone, which is
    the picker's "all brokers" state. A client who does not know a city or a
    PIN still has to be able to browse.

    PIN matching is a PREFIX match, not a substring one: "5600" should find
    560001 and 560034, which share a locality, and must not find 125600,
    which is a different state entirely.

    `admin_id` narrows the list to that admin's brokers — the user signup's
    "Choose your admin" field picks the admin first. A junk id lists nobody
    rather than everyone.
    """
    hidden = await _hidden_set()
    base = _listed_broker_filter()
    # Single brokers the super admin switched off. In `base`, so they stay
    # out of the nearby pool as well as the real matches.
    hidden_brokers = await _hidden_set(HIDDEN_BROKERS_KEY)
    if hidden_brokers:
        base["_id"] = {"$nin": list(hidden_brokers)}
    # The picker's "Female" tab: only brokers who said so, matched on every
    # field like "All". In `base`, so the nearby pool is female-only too.
    # `gender` picks the LIST: FEMALE = female brokers, MALE = everyone else
    # (a broker who has not said is listed there). Any client may join any
    # broker — operator: female clients may choose male brokers too.
    g = (gender or "").strip().upper()
    if by == "female" or g == "FEMALE":
        base["gender"] = "FEMALE"
    elif g == "MALE":
        base["gender"] = {"$ne": "FEMALE"}
    # In `base`, so the nearby pool stays inside the chosen admin too.
    if admin_id:
        try:
            base["assigned_admin_id"] = PydanticObjectId(str(admin_id))
        except Exception:  # noqa: BLE001
            return []
    # Owners with sign-ups closed (Rajesh) and brokers under them: their
    # clients only come from them adding them, never from this picker (sign-up
    # or profile switch). Client request, 23 Dec 2026.
    closed = await branding_service.signup_closed_owner_ids()
    if closed:
        base["$nor"] = [
            {"_id": {"$in": closed}},
            {"assigned_admin_id": {"$in": closed}},
            {"broker_ancestry": {"$in": closed}},
        ]
    query: dict[str, Any] = dict(base)
    needle = (q or "").strip()
    if needle:
        fields = SEARCH_FIELDS.get(by, SEARCH_FIELDS["all"])
        esc = re.escape(needle)
        query["$or"] = [
            {f: re.compile(("^" + esc) if f == "pincode" else esc, re.IGNORECASE)}
            for f in fields
        ]

    rows = await User.find(query).limit(200).to_list()
    rows = [r for r in rows if not (r.assigned_admin_id and r.assigned_admin_id in hidden)]
    rows.sort(key=lambda r: ((r.city or "￿").lower(), (r.full_name or "").lower()))
    rows = rows[:limit]

    extras: list[dict[str, Any]] = []
    if needle:
        try:
            extras = await _nearby(needle, by, rows, base, hidden)
        except Exception:  # noqa: BLE001 — never lose the real answer to the extra one
            logger.warning("broker_nearby_failed q=%r by=%s", needle, by, exc_info=True)

    admin_ids = {r.assigned_admin_id for r in rows if r.assigned_admin_id}
    admin_ids |= {e["user"].assigned_admin_id for e in extras if e["user"].assigned_admin_id}
    admins: dict[str, str] = {}
    if admin_ids:
        for a in await User.find({"_id": {"$in": list(admin_ids)}}).to_list():
            admins[str(a.id)] = a.full_name or a.user_code

    def _row(r: Any, **extra: Any) -> dict[str, Any]:
        return {
            "id": str(r.id),
            "user_code": r.user_code,
            "full_name": r.full_name,
            "city": r.city,
            "pincode": getattr(r, "pincode", None),
            # What the client is shown FIRST. `full_name` stays in the payload
            # so the picker can still say whose brand it is.
            "brand_name": getattr(r, "broker_brand_name", None),
            "gender": getattr(r, "gender", None),
            "admin_name": admins.get(str(r.assigned_admin_id)) if r.assigned_admin_id else "Platform",
            # Not a match for what was typed, but the closest there is.
            "nearby": False,
            "distance_km": None,
            "area": None,
            "near": None,
            **extra,
        }

    out = [_row(r) for r in rows]
    out += [
        _row(e["user"], nearby=e["nearby"], distance_km=e["distance_km"], area=e["area"], near=e["near"])
        for e in extras
    ]
    # Real matches (including same-city synonyms) first, neighbours after.
    out.sort(key=lambda r: r["nearby"])
    return out


async def resolve_active_visible_broker(broker_id: str) -> User | None:
    """Return the active, non-hidden BROKER for `broker_id`, else None.
    Used by signup + profile-change to validate the picked broker."""
    try:
        b = await User.get(PydanticObjectId(str(broker_id)))
    except Exception:
        return None
    if b is None or b.role != UserRole.BROKER or b.status != UserStatus.ACTIVE:
        return None
    # Same rule as the picker: a demo broker is not offered, and an id posted
    # by hand does not get round that.
    if getattr(b, "is_demo", False):
        return None
    hidden = await _hidden_set()
    if b.assigned_admin_id and b.assigned_admin_id in hidden:
        return None
    # A broker switched off on their own is refused too, or the id could
    # still be posted by hand.
    if b.id in await _hidden_set(HIDDEN_BROKERS_KEY):
        return None
    # Nor a broker of an owner with sign-ups closed (see search_brokers).
    closed = await branding_service.signup_closed_owner_ids()
    return None if branding_service.is_under_closed_owner(b, closed) else b

# ── Admin directory for the BROKER signup picker ─────────────────────
async def search_admins(
    q: str | None = None, limit: int = 30, key: str = HIDDEN_SIGNUP_ADMINS_KEY
) -> list[dict[str, Any]]:
    """ADMINs a broker may sign up under — active, minus the hidden ones.

    Its OWN list, not the client-side broker directory's: the super admin
    decides separately which admins a brand-new broker may land under.
    `key` picks the hidden list; the user signup's admin field passes its own.
    """
    hidden = await _hidden_set(key)
    rows = await User.find(
        {"role": UserRole.ADMIN.value, "status": UserStatus.ACTIVE.value}
    ).to_list()
    rows = [r for r in rows if r.id not in hidden]
    term = (q or "").strip()
    if term:
        rx = re.compile(re.escape(term), re.IGNORECASE)
        rows = [
            r
            for r in rows
            if rx.search(r.full_name or "")
            or rx.search(r.user_code or "")
            or rx.search(getattr(r, "city", "") or "")
        ]
    rows.sort(key=lambda r: (r.full_name or r.user_code or "").lower())
    return [
        {
            "id": str(r.id),
            "full_name": r.full_name,
            "user_code": r.user_code,
            "city": getattr(r, "city", None),
        }
        for r in rows[: max(1, int(limit or 30))]
    ]


async def resolve_signup_admin(admin_id: str) -> User | None:
    """The active, non-hidden ADMIN for `admin_id`, else None. Mirrors
    `resolve_active_visible_broker` — the picker's list and what a signup is
    allowed to name must be the same set."""
    try:
        oid = PydanticObjectId(str(admin_id))
    except Exception:  # noqa: BLE001 — junk id resolves to nothing
        return None
    u = await User.get(oid)
    if u is None or u.role != UserRole.ADMIN or u.status != UserStatus.ACTIVE:
        return None
    if oid in await _hidden_set(HIDDEN_SIGNUP_ADMINS_KEY):
        return None
    return u


# ── Admin field on the USER signup ────────────────────────────────────
async def search_user_signup_admins(q: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """ADMINs a client may pick at signup. Empty while the field is OFF, so a
    stale app that still asks gets nothing to show."""
    if not await user_signup_admin_picker_enabled():
        return []
    return await search_admins(q=q, limit=limit, key=USER_SIGNUP_HIDDEN_ADMINS_KEY)


async def resolve_user_signup_admin(admin_id: str) -> User | None:
    """The active, non-hidden ADMIN a client picked at signup, else None.
    Same set as `search_user_signup_admins` lists."""
    try:
        oid = PydanticObjectId(str(admin_id))
    except Exception:  # noqa: BLE001 — junk id resolves to nothing
        return None
    u = await User.get(oid)
    if u is None or u.role != UserRole.ADMIN or u.status != UserStatus.ACTIVE:
        return None
    if oid in await _hidden_set(USER_SIGNUP_HIDDEN_ADMINS_KEY):
        return None
    return u
