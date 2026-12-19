"""Private dev source smoke: counts only, no reports, uploads or work tickets."""
from time import perf_counter

MOON = "3097"
ROSTER_LIMIT = 32


def moon_account(mapping):
    """Select exactly one configured Moon account; never fall back to a default."""
    if not isinstance(mapping, list):
        return None
    rows = [row for row in mapping if isinstance(row, dict)
            and str(row.get("union_id", "")).strip() == MOON]
    if len(rows) != 1:
        return None
    name = rows[0].get("username")
    return name.strip() if isinstance(name, str) and name.strip() else None


async def check_moon_roster(ctx, *, read_identity, read_roster):
    """Use the existing two BlaBlaLink reads and expose only aggregate evidence."""
    start = perf_counter()
    reads = 0

    def result(state, **counts):
        return dict(state=state, source_reads=reads,
                    elapsed_ms=round((perf_counter() - start) * 1000), **counts)

    try:
        reads += 1
        guild, _, area = await read_identity(ctx)
        area = str(area or "").strip()
        if not guild or not area:
            return result("identity_unconfirmed")
        if str(guild).strip() != MOON:
            return result("wrong_alliance")
        reads += 1
        observed_guild, members = await read_roster(ctx, guild_id=MOON, nikke_area_id=area)
        if str(observed_guild).strip() != MOON or not isinstance(members, list):
            return result("roster_unconfirmed")
        if not 0 < len(members) <= ROSTER_LIMIT:
            return result("roster_unconfirmed", members=len(members))
        ids = []
        for row in members:
            raw = row.get("member_id") if isinstance(row, dict) else None
            if type(raw) not in (int, str) or not str(raw).strip():
                return result("roster_unconfirmed", members=len(members))
            ids.append(str(raw).strip())
        unique = len(set(ids))
        if unique != len(members):
            return result("roster_unconfirmed", members=len(members), unique_ids=unique)
        return result("roster_read", members=len(members), unique_ids=unique)
    except Exception:
        return result("read_unconfirmed")


async def check_using_existing_api(ctx):
    """Invoke only from an already authorized runner with its existing session."""
    from ..api import fetch_guild_members, fetch_union_info

    return await check_moon_roster(ctx, read_identity=fetch_union_info,
                                   read_roster=fetch_guild_members)
