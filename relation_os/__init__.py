"""relationOs: a voice-first personal CRM engine.

Layers, each usable without the ones above it:

  core      engine, er, extract, embed, db, correct, answer   (pip install relation-os)
  api       server — HTTP over the core, sole writer of its database
                                                    (pip install "relation-os[server]")
  clients   telegram_bot, and later any UI — they speak HTTP to the api and
            never open the database themselves

One command drives all of it: `relation-os --help`.
"""

__version__ = "0.1.0"
