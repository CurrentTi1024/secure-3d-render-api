"""Conservative presentation hints for existing native link identifiers.

This does not introduce a new geometry or attachment constraint.  Explicit
flange names are preferred; unknown or ambiguous names remain manual choices.
API computes hints from verified native links, including legacy metadata.
"""


def recommended_mounts(links):
    groups = {"flange": [], "left_flange": [], "right_flange": []}
    aliases = {
        "flange": {"flange", "tool_flange"},
        "left_flange": {"left_flange", "l_flange", "flange_left", "left_tool_flange"},
        "right_flange": {"right_flange", "r_flange", "flange_right", "right_tool_flange"},
    }
    for link in links:
        # Only remove explicit namespaces; a manufacturer-specific alias
        # (e.g. fanuc_flange) can have a different orientation and is not
        # treated as interchangeable with the authored canonical flange.
        token = link.replace("::", "/").rsplit("/", 1)[-1].casefold()
        for kind, names in aliases.items():
            if token in names:
                groups[kind].append(link)
    sided = groups["left_flange"] or groups["right_flange"]
    if sided:
        if groups["flange"] or any(len(groups[k]) > 1 for k in ("left_flange", "right_flange")):
            return []
        return [
            {"linkId": groups[k][0], "kind": k}
            for k in ("left_flange", "right_flange") if groups[k]
        ]
    if len(groups["flange"]) == 1:
        return [{"linkId": groups["flange"][0], "kind": "flange"}]
    return []
