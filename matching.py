"""Bounded API comparisons with complete pair coverage and conservative grouping."""

from itertools import combinations, product
from hashlib import sha256

from batching import encode, pack_records


def pair_key(left, right):
    return sha256(encode(sorted([left["revision"], right["revision"]])).encode("utf-8")).hexdigest()


def comparison_jobs(profiles, decisions, limit):
    indexed = {profile["id"]: profile for profile in profiles}
    wire = {id_: {key: value for key, value in profile.items() if key not in ("revision", "all_tags")}
            for id_, profile in indexed.items()}
    # Tags prioritize matching; all pairs are still covered, including disjoint tags.
    ordered = sorted(wire.values(), key=lambda profile: (tuple(profile.get("video_tags", [])[:2]), profile["id"]))
    packs = list(pack_records(ordered, limit // 3, max_records=40))

    def fit(pairs):
        ids = {id_ for pair in pairs for id_ in pair}
        payload = encode({"documents": [wire[id_] for id_ in sorted(ids)], "pairs": pairs})
        if len(payload) <= limit and len(ids) <= 100:
            yield pairs, payload
        elif len(pairs) > 1:
            middle = len(pairs) // 2
            yield from fit(pairs[:middle])
            yield from fit(pairs[middle:])
        else:
            raise ValueError("max_input_chars 无法容纳两份识别要点，请使用足够的单次请求预算。")

    for i, left_pack in enumerate(packs):
        for j in range(i, len(packs)):
            candidates = combinations(left_pack, 2) if i == j else product(left_pack, packs[j])
            pairs = [[left["id"], right["id"]] for left, right in candidates
                     if not (left["basis"] and right["basis"])
                     and pair_key(indexed[left["id"]], indexed[right["id"]]) not in decisions]
            pairs.sort(key=lambda pair: -len(set(indexed[pair[0]].get("all_tags", indexed[pair[0]]["video_tags"])) &
                                           set(indexed[pair[1]].get("all_tags", indexed[pair[1]]["video_tags"]))))
            if pairs:
                yield from fit(pairs)


def conservative_groups(profiles, decisions):
    indexed = {profile["id"]: profile for profile in profiles}
    neighbors = {id_: set() for id_ in indexed}
    labels = {}
    for left, right in combinations(profiles, 2):
        match = decisions.get(pair_key(left, right), {})
        if match.get("duplicate"):
            neighbors[left["id"]].add(right["id"])
            neighbors[right["id"]].add(left["id"])
            labels[frozenset([left["id"], right["id"]])] = match
    remaining = set(indexed)
    groups = []
    while remaining:
        first = min(remaining, key=lambda id_: (-len(neighbors[id_] & remaining), id_))
        group = [first]
        for id_ in sorted(neighbors[first] & remaining,
                          key=lambda id_: (-len(neighbors[id_] & remaining), id_)):
            if all(id_ in neighbors[member] for member in group):
                group.append(id_)
        remaining.difference_update(group)
        if len(group) >= 2 and any(not indexed[id_]["basis"] for id_ in group):
            label = labels[frozenset(group[:2])]
            groups.append({"ids": group, "title": label["title"], "reason": label["reason"]})
    return groups
