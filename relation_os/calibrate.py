"""Propose correction thresholds (T_RETRACT / T_ASK) for the ACTIVE embedder.

correct.py's 0.45/0.25 are calibrated to the lexical hashing embedder; CLAUDE.md
requires re-tuning when embed.py becomes semantic. This replays a fixture of
correction pairs — "same claim, new value" (should auto-supersede) vs "unrelated"
(should not) — through the configured embedder and proposes thresholds that
separate the two clusters. It also summarizes er_log P values if present.

  python -m relation_os.calibrate [config.yaml]

Copy the proposed lines into config.yaml under `embed:` — nothing is written
automatically (the human reviews the separation first).
"""
from __future__ import annotations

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
        con = db.connect(cfg.db_path)
        print(_erlog_summary(con))
    except Exception as exc:                                    # noqa: BLE001
        print(f"er_log: unavailable ({exc})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
