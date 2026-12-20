"""Propose correction thresholds (T_RETRACT / T_ASK) for the ACTIVE embedder,
and ER weights (W_BITS / W_CTX / BIAS) from what users answered.

correct.py's 0.45/0.25 are calibrated to the lexical hashing embedder; CLAUDE.md
requires re-tuning when embed.py becomes semantic. This replays a fixture of
correction pairs — "same claim, new value" (should auto-supersede) vs "unrelated"
(should not) — through the configured embedder and proposes thresholds that
separate the two clusters. It also summarizes er_log P values if present.

  python -m relation_os.calibrate [config.yaml]

Copy the proposed lines into config.yaml under `embed:` — nothing is written
automatically (the human reviews the separation first).

The ER section fits the probability ER's decisions read, P(same) =
sigmoid(W_BITS·bits + W_CTX·s_ctx + BIAS), to the scoring passes users settled
(er_log.outcome — a tapped "which Arjun?", a merge, a split). It pools every
tenant of the deployment, as NUMBERS ONLY: the read selects bits, s_ctx and the
label — never a mention, an entity, a note — and the report prints aggregates.
A proposal needs answers from at least MIN_TENANTS users (a k-anonymity floor:
fewer, and the "pooled" weights describe a handful of people) and caps each
user's share (MAX_ROWS_PER_TENANT, newest first) so one heavy user cannot steer
everyone's matching. The output is evidence for changing er.py's math
constants (CLAUDE.md: with justification and tests) — never applied here.
Labels come from where the system asked or was corrected, so they describe the
gray zone, not the silent matches nobody questioned; the report says what the
proposal would change there, and the human decides.
"""
from __future__ import annotations

import math
import sys

from . import config as cfg_mod
from . import db
from . import embed as embed_mod

# (claim_a, claim_b, same): `same` pairs restate one claim with a new value and
# should retract; the rest are unrelated and must not. A clean embedder separates
# their cosine scores; the gap is where the thresholds belong.
CALIBRATION_PAIRS: list[tuple[str, str, bool]] = [
    ("works at Voicetech", "works at Voicestack", True),
    ("works as an analyst", "works as a manager", True),
    ("lives in Bangalore", "lives in Mumbai", True),
    ("her daughter is five", "her daughter is seven", True),
    ("moved to Zoho", "works at Infosys", True),          # semantic-only (hash: 0)
    ("collects fountain pens", "works at Goldman Sachs", False),
    ("loves marathon running", "had knee surgery", False),
    ("into vintage cars", "daughter got into med school", False),
    ("plays the violin", "allergic to peanuts", False),
]


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _cos(embedder, a: str, b: str) -> float:
    return embed_mod.cosine(embedder.embed(a), embedder.embed(b))


def propose_thresholds(embedder, pairs=CALIBRATION_PAIRS
                       ) -> tuple[float, float, dict]:
    """Return (t_retract, t_ask, stats). t_retract sits between the same-claim
    and unrelated clusters; t_ask opens the gray zone just above the unrelated
    cap. Both bounded to keep 0 < t_ask < t_retract < 1."""
    same = sorted(_cos(embedder, a, b) for a, b, s in pairs if s)
    diff = sorted(_cos(embedder, a, b) for a, b, s in pairs if not s)
    same_lo = min(same) if same else 0.5
    diff_hi = max(diff) if diff else 0.0
    if same_lo > diff_hi:                       # clean separation: split the gap
        t_retract = (same_lo + diff_hi) / 2
    else:                                       # overlap: fall back to cluster means
        t_retract = (_mean(same) + _mean(diff)) / 2
    t_retract = min(0.95, max(0.05, t_retract))
    t_ask = (diff_hi + t_retract) / 2
    t_ask = max(0.02, min(t_ask, t_retract - 0.05))
    stats = {"same_min": same_lo, "same_mean": _mean(same),
             "diff_max": diff_hi, "diff_mean": _mean(diff)}
    return round(t_retract, 2), round(t_ask, 2), stats


MIN_TENANTS = 20             # k-anonymity floor for a pooled proposal
MAX_ROWS_PER_TENANT = 500    # newest labelled rows one tenant contributes
MIN_PER_CLASS = 20           # both answers must be seen to fit a boundary
RIDGE = 1e-3                 # keeps a separable sample from diverging


def labelled_samples(con, per_tenant: int = MAX_ROWS_PER_TENANT
                     ) -> tuple[list[tuple[float, float, int]], int]:
    """(bits, s_ctx, same) for every labelled scoring row, at most
    `per_tenant` (newest) per tenant, and how many tenants answered. Numbers
    only. A context-skipped candidate (s_ctx NULL) scored with 0, as `resolve`
    did. An offline, operator-run read: it walks er_log once."""
    rows = con.execute(
        "SELECT tenant_id, bits, s_ctx, outcome FROM ("
        " SELECT tenant_id, bits, s_ctx, outcome, ROW_NUMBER() OVER ("
        "  PARTITION BY tenant_id ORDER BY id DESC) AS n FROM er_log"
        " WHERE outcome IN ('same', 'different') AND bits IS NOT NULL)"
        " WHERE n <= ?", (per_tenant,)).fetchall()
    tenants = len({r[0] for r in rows})
    return ([(float(r[1]), float(r[2] or 0.0), int(r[3] == "same"))
             for r in rows], tenants)


def _solve3(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (3x3: no numpy, invariant 8)."""
    m = [row[:] + [v] for row, v in zip(a, b)]
    for c in range(3):
        piv = max(range(c, 3), key=lambda r: abs(m[r][c]))
        m[c], m[piv] = m[piv], m[c]
        for r in range(3):
            if r != c and m[c][c]:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][3] / m[i][i] if m[i][i] else 0.0 for i in range(3)]


def fit_er_weights(samples, iterations: int = 50) -> tuple[float, float, float]:
    """(W_BITS, W_CTX, BIAS) maximizing the labels' likelihood — logistic
    regression by Newton's method with a small ridge, from er.py's current
    constants as the start."""
    from . import er
    w = [er.W_BITS, er.W_CTX, er.BIAS]
    for _ in range(iterations):
        grad = [-RIDGE * w[0], -RIDGE * w[1], 0.0]
        hess = [[RIDGE, 0.0, 0.0], [0.0, RIDGE, 0.0], [0.0, 0.0, 1e-9]]
        for bits, ctx, y in samples:
            x = (bits, ctx, 1.0)
            p = 1 / (1 + math.exp(-max(-30.0, min(30.0, sum(
                wi * xi for wi, xi in zip(w, x))))))
            for i in range(3):
                grad[i] += (y - p) * x[i]
                for j in range(3):
                    hess[i][j] += p * (1 - p) * x[i] * x[j]
        step = _solve3(hess, grad)
        w = [wi + si for wi, si in zip(w, step)]
        if max(abs(si) for si in step) < 1e-6:
            break
    return w[0], w[1], w[2]


def _quality(samples, w_bits: float, w_ctx: float, bias: float) -> dict:
    """What a weight set does to the labelled rows at the current thresholds
    (P alone — the margin and clash rules on top are unchanged): the share of
    `different` rows it would auto-merge (the silent-merge risk), the share of
    `same` rows it would still ask about (the ask burden), and the log-loss."""
    from . import er
    diff = [s for s in samples if not s[2]]
    same = [s for s in samples if s[2]]
    loss = 0.0

    def prob(s):
        z = w_bits * s[0] + w_ctx * s[1] + bias
        return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))
    for s in samples:
        p = min(1 - 1e-9, max(1e-9, prob(s)))
        loss -= math.log(p if s[2] else 1 - p)
    return {
        "silent_merge": sum(prob(s) >= er.T_MATCH for s in diff) / max(1, len(diff)),
        "asked_right": sum(er.T_CONFIRM <= prob(s) < er.T_MATCH for s in same)
        / max(1, len(same)),
        "log_loss": loss / max(1, len(samples))}


def propose_er_weights(con, min_tenants: int = MIN_TENANTS,
                       per_tenant: int = MAX_ROWS_PER_TENANT) -> dict:
    """The pooled proposal, or the reason there is none. Never writes."""
    from . import er
    samples, tenants = labelled_samples(con, per_tenant)
    out = {"tenants": tenants, "samples": len(samples), "proposal": None}
    n_same = sum(s[2] for s in samples)
    if tenants < min_tenants:
        out["reason"] = (f"needs answers from at least {min_tenants} users "
                         f"(have {tenants})")
        return out
    if min(n_same, len(samples) - n_same) < MIN_PER_CLASS:
        out["reason"] = (f"needs at least {MIN_PER_CLASS} answers of each kind "
                         f"(have {n_same} same, {len(samples) - n_same} different)")
        return out
    w_bits, w_ctx, bias = fit_er_weights(samples)
    if w_bits <= 0:
        out["reason"] = ("the answers do not support name evidence at all "
                         f"(fitted W_BITS={w_bits:.2f}) — no proposal")
        return out
    out["proposal"] = {"W_BITS": round(w_bits, 2), "W_CTX": round(w_ctx, 2),
                       "BIAS": round(bias, 2)}
    out["current"] = _quality(samples, er.W_BITS, er.W_CTX, er.BIAS)
    out["proposed"] = _quality(samples, w_bits, w_ctx, bias)
    return out


def er_report(con) -> str:
    """The ER section of `relation-os calibrate`: aggregates only."""
    r = propose_er_weights(con)
    head = f"ER answers: {r['samples']} labelled passes from {r['tenants']} user(s)"
    if r["proposal"] is None:
        return f"{head}\nER weights: {r['reason']}"
    from . import er
    p, cur, new = r["proposal"], r["current"], r["proposed"]
    return "\n".join((
        head,
        f"current  W_BITS={er.W_BITS} W_CTX={er.W_CTX} BIAS={er.BIAS}: "
        f"silent merges {cur['silent_merge']:.1%}, right answers asked "
        f"{cur['asked_right']:.1%}, log-loss {cur['log_loss']:.3f}",
        f"proposed W_BITS={p['W_BITS']} W_CTX={p['W_CTX']} BIAS={p['BIAS']}: "
        f"silent merges {new['silent_merge']:.1%}, right answers asked "
        f"{new['asked_right']:.1%}, log-loss {new['log_loss']:.3f}",
        "(er.py math constants: change them by hand, with the tests — "
        "nothing was written)"))


def _erlog_summary(con) -> str:
    rows = con.execute("SELECT p, decision FROM er_log").fetchall()
    if not rows:
        return "er_log: empty (no ER passes recorded yet)"
    ps = sorted(r["p"] for r in rows)
    return (f"er_log: {len(ps)} passes, P min/median/max = "
            f"{ps[0]:.2f}/{ps[len(ps)//2]:.2f}/{ps[-1]:.2f}")


def main(argv: list[str] | None = None) -> int:
    """`relation-os calibrate [--config PATH]`."""
    args = sys.argv[1:] if argv is None else argv
    cfg = cfg_mod.load_for_cli(cfg_mod.config_path(args))
    embedder = cfg_mod.build_embedder(cfg)
    t_retract, t_ask, stats = propose_thresholds(embedder)
    print(f"embedder: {embedder.tag}")
    print(f"same-claim cosine  min={stats['same_min']:.3f} mean={stats['same_mean']:.3f}")
    print(f"unrelated  cosine  max={stats['diff_max']:.3f} mean={stats['diff_mean']:.3f}")
    cur_r, cur_a = cfg_mod.correction_thresholds(cfg)
    print(f"current thresholds: t_retract={cur_r} t_ask={cur_a}")
    print("proposed config.yaml:")
    print("embed:")
    print(f"  provider: {cfg.embed.provider}")
    print(f"  t_retract: {t_retract}")
    print(f"  t_ask: {t_ask}")
    try:
        status = db.inspect(cfg.db_path)
        if not status.exists:
            raise LookupError(f"no database at {cfg.db_path}")
        if status.pending:
            raise LookupError("the file predates ER outcomes — run "
                              "`relation-os migrate` first")
        con = db.open_readonly(cfg.db_path)     # a reader: creates nothing
        try:
            print(_erlog_summary(con))
            print(er_report(con))
        finally:
            con.close()
    except Exception as exc:                                    # noqa: BLE001
        print(f"er_log: unavailable ({exc})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
