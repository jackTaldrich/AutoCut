"""Tiny interval algebra on lists of (start, end) tuples, in seconds."""


def merge(iv, eps=0.0):
    out = []
    for a, b in sorted((a, b) for a, b in iv if b > a):
        if out and a <= out[-1][1] + eps:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def dilate(iv, d, lo=0.0, hi=float("inf")):
    return merge([(max(lo, a - d), min(hi, b + d)) for a, b in iv])


def subtract(iv, other):
    """iv minus other. Both are merged first."""
    iv, other = merge(iv), merge(other)
    out = []
    for a, b in iv:
        cur = a
        for c, d in other:
            if d <= cur:
                continue
            if c >= b:
                break
            if c > cur:
                out.append((cur, c))
            cur = max(cur, d)
            if cur >= b:
                break
        if cur < b:
            out.append((cur, b))
    return out


def complement(iv, lo, hi):
    return subtract([(lo, hi)], iv)


def overlap_len(a, b, iv):
    """Total length of (a, b) covered by the merged intervals iv."""
    tot = 0.0
    for c, d in iv:
        if d <= a:
            continue
        if c >= b:
            break
        tot += min(b, d) - max(a, c)
    return tot
